"""Durable private operation state. Schema installation is always explicit."""

import base64
import hashlib
import json
from collections.abc import Iterable
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from healthlab.common import utc_now
from healthlab.data.weekly_context import canonical, digest

SCHEMA = Path(__file__).with_name("orchestration_schema.sql")
BACKUP_VERSION = "healthlab-orchestration-backup-1"
TABLES = ("streams", "operations", "objects", "attempts")
ABANDONED_VERSION = "healthlab-abandoned-attempt-1"
READ_BATCH = 50


class OrchestrationError(ValueError):
    """Only this stable code may cross the CLI/status boundary."""

    @property
    def code(self) -> str:
        return str(self)


class Journal:
    def __init__(
        self, connection: Any, stream: str, operation: str, *, alternate: str | None = None
    ) -> None:
        self.alternate = alternate
        self.connection = connection
        self.stream, self.operation = stream, operation
        self.epoch = self.pid = 0
        self.key = int(digest(["healthlab-orchestration-1", stream])[:15], 16)
        self.data: dict[str, Any] = {}

    @contextmanager
    def claim(self, pins: dict[str, Any], *, existing_only: bool = False) -> Any:
        c = self.connection
        if not c.autocommit:
            raise OrchestrationError("orchestration_autocommit_required")
        if not c.execute("SELECT pg_try_advisory_lock(%s)", (self.key,)).fetchone()[0]:
            raise OrchestrationError("orchestration_busy")
        try:
            with c.transaction():
                if self.alternate and not existing_only:
                    # Commit the route and operation together. A competing claim must
                    # see the winner even after a crash before the first checkpoint.
                    pair = sorted([self.stream, self.alternate])
                    key = int(digest(["weekly-route", pair])[:15], 16)
                    if not c.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()[0]:
                        raise OrchestrationError("orchestration_busy")
                    other = f"weekly-v2:{self.alternate}:{pins['cutoff'][:10]}"
                    if c.execute(
                        "SELECT 1 FROM healthlab_orchestration.operations "
                        "WHERE stream_id=%s AND operation_id=%s",
                        (self.alternate, other),
                    ).fetchone():
                        raise OrchestrationError("orchestration_route_conflict")
                    if c.execute(
                        "SELECT 1 FROM healthlab_orchestration.attempts "
                        "WHERE stream_id=%s AND status='started' LIMIT 1",
                        (self.alternate,),
                    ).fetchone():
                        raise OrchestrationError("orchestration_reconciliation_required")
                self.epoch, self.pid = c.execute(
                    "INSERT INTO healthlab_orchestration.streams(stream_id,epoch,owner_pid,lock_key) VALUES(%s,1,pg_backend_pid(),%s) "
                    "ON CONFLICT(stream_id) DO UPDATE SET epoch=healthlab_orchestration.streams.epoch+1,"
                    "owner_pid=pg_backend_pid() RETURNING epoch,owner_pid",
                    (self.stream, self.key),
                ).fetchone()
                # Opening a stored operation (editor, sender, recovery) dispatches no model
                # call, so another week's unknown attempt must not lock it out.
                if (
                    not existing_only
                    and c.execute(
                        "SELECT 1 FROM healthlab_orchestration.attempts WHERE stream_id=%s AND operation_id<>%s AND status='started' LIMIT 1",
                        (self.stream, self.operation),
                    ).fetchone()
                ):
                    raise OrchestrationError("orchestration_reconciliation_required")
                if not existing_only:
                    c.execute(
                        "INSERT INTO healthlab_orchestration.operations VALUES(%s,%s,%s,%s::jsonb) "
                        "ON CONFLICT DO NOTHING",
                        (
                            self.stream,
                            self.operation,
                            digest(pins),
                            json.dumps({"pins": pins, "state": "claimed", "stores": {}}),
                        ),
                    )
                row = c.execute(
                    "SELECT pins_sha256,data FROM healthlab_orchestration.operations "
                    "WHERE stream_id=%s AND operation_id=%s",
                    (self.stream, self.operation),
                ).fetchone()
                if row is None and existing_only:
                    raise OrchestrationError("orchestration_operation_missing")
                if row[0] != digest(pins):
                    raise OrchestrationError("orchestration_configuration_conflict")
                self.data = row[1]
            yield self
        finally:
            if not c.closed:
                c.execute("SELECT pg_advisory_unlock(%s)", (self.key,))
            self.epoch = self.pid = 0

    def fence(self) -> None:
        if not self.epoch or self.connection.closed:
            raise OrchestrationError("orchestration_owner_lost")
        self.connection.execute(
            "SELECT healthlab_orchestration.assert_owner(%s,%s,%s)",
            (self.stream, self.epoch, self.pid),
        )

    def save(self) -> None:
        with self.connection.transaction():
            self.fence()
            self.connection.execute(
                "UPDATE healthlab_orchestration.operations SET data=%s::jsonb "
                "WHERE stream_id=%s AND operation_id=%s",
                (json.dumps(self.data), self.stream, self.operation),
            )

    def reload(self) -> None:
        self.data = self.connection.execute(
            "SELECT data FROM healthlab_orchestration.operations WHERE stream_id=%s AND operation_id=%s",
            (self.stream, self.operation),
        ).fetchone()[0]

    def put(self, content: bytes) -> str:
        ref = hashlib.sha256(content).hexdigest()
        with self.connection.transaction():
            self.fence()
            existing = self.connection.execute(
                "SELECT 1 FROM healthlab_orchestration.objects WHERE sha256=%s", (ref,)
            ).fetchone()
            if not existing:
                # Serialize the shared object allowance across different streams.
                self.connection.execute(
                    "LOCK TABLE healthlab_orchestration.objects IN SHARE ROW EXCLUSIVE MODE"
                )
                size = self.connection.execute(
                    "SELECT coalesce(sum(octet_length(content)),0) FROM healthlab_orchestration.objects"
                ).fetchone()[0]
                if size + len(content) > self.data["pins"]["limits"]["storage_bytes"]:
                    raise OrchestrationError("orchestration_storage_budget_exceeded")
            self.connection.execute(
                "INSERT INTO healthlab_orchestration.objects VALUES(%s,%s) ON CONFLICT DO NOTHING",
                (ref, content),
            )
            if self.read(ref) != content:
                raise OrchestrationError("orchestration_object_collision")
        return ref

    def read(self, ref: str) -> bytes:
        row = self.connection.execute(
            "SELECT content FROM healthlab_orchestration.objects WHERE sha256=%s",
            (ref,),
        ).fetchone()
        if not row or hashlib.sha256(bytes(row[0])).hexdigest() != ref:
            raise OrchestrationError("orchestration_object_missing_or_corrupt")
        return bytes(row[0])

    def read_many(self, refs: Iterable[str]) -> dict[str, bytes]:
        """Read verified objects in bounded batches instead of one round trip each."""
        wanted = list(dict.fromkeys(refs))
        found: dict[str, bytes] = {}
        for start in range(0, len(wanted), READ_BATCH):
            rows = self.connection.execute(
                "SELECT sha256,content FROM healthlab_orchestration.objects WHERE sha256=ANY(%s)",
                (wanted[start : start + READ_BATCH],),
            ).fetchall()
            for ref, content in rows:
                if hashlib.sha256(bytes(content)).hexdigest() != ref:
                    raise OrchestrationError("orchestration_object_missing_or_corrupt")
                found[ref] = bytes(content)
        if len(found) != len(wanted):
            raise OrchestrationError("orchestration_object_missing_or_corrupt")
        return found

    def attempts(self) -> list[Any]:
        return self.connection.execute(
            "SELECT attempt_id,status,result_sha256,reserved_tokens,reserved_cost "
            "FROM healthlab_orchestration.attempts WHERE stream_id=%s AND operation_id=%s",
            (self.stream, self.operation),
        ).fetchall()

    def current_attempt(self, base: str) -> str:
        """Follow recorded recoveries from the request digest to the attempt now in use."""
        superseded = {r["attempt_id"] for r in self.data.get("recoveries", [])}
        current, generation = base, 0
        while current in superseded:
            generation += 1
            current = digest([base, "retry", generation])
        return current

    def supersede(self, attempt: str, *, kind: str, reason: str, actor: str) -> None:
        """Retire one attempt so the same request can be sent again.

        The old row and receipt stay. An ``unknown`` attempt keeps its full reservation
        because the provider may have charged it. ``not_sent`` is only for a request that
        the provider certainly did not process.
        """
        if kind not in {"unknown", "invalid_answer", "not_sent"} or not reason or not actor:
            raise OrchestrationError("orchestration_recovery_invalid")
        with self.connection.transaction():
            self.fence()
            row = next((r for r in self.attempts() if r[0] == attempt), None)
            recoveries = self.data.get("recoveries", [])
            if (
                row is None
                or row[1] != ("completed" if kind == "invalid_answer" else "started")
                or any(r["attempt_id"] == attempt for r in recoveries)
            ):
                raise OrchestrationError("orchestration_recovery_invalid")
            entry = {
                "attempt_id": attempt,
                "kind": kind,
                "reason": reason,
                "actor": actor,
                "at": utc_now(),
            }
            if kind == "invalid_answer":
                answer = json.loads(self.read(row[2]))["content"]
                entry["content_sha256"] = hashlib.sha256(answer.encode()).hexdigest()
            else:
                ref = self.put(canonical({"schema_version": ABANDONED_VERSION, **entry}))
                tokens, cost = (1, 1) if kind == "not_sent" else (row[3], row[4])
                self.connection.execute(
                    "UPDATE healthlab_orchestration.attempts SET status='completed',"
                    "result_sha256=%s,reserved_tokens=%s,reserved_cost=%s "
                    "WHERE stream_id=%s AND operation_id=%s AND attempt_id=%s AND status='started'",
                    (ref, tokens, cost, self.stream, self.operation, attempt),
                )
            self.data["recoveries"] = [*recoveries, entry]
            self.save()

    def reserve(self, attempt: str, limits: dict[str, int]) -> str | None:
        with self.connection.transaction():
            self.fence()
            rows = self.attempts()
            old = next((r for r in rows if r[0] == attempt), None)
            if old:
                if old[1] != "completed":
                    raise OrchestrationError("orchestration_reconciliation_required")
                return old[2]
            if any(r[1] != "completed" for r in rows):
                raise OrchestrationError("orchestration_reconciliation_required")
            if (
                len(rows) + 1 > limits["calls"]
                or sum(r[3] for r in rows) + limits["request_tokens"] > limits["tokens"]
                or sum(r[4] for r in rows) + limits["request_cost"] > limits["cost"]
            ):
                raise OrchestrationError("orchestration_budget_exceeded")
            self.connection.execute(
                "INSERT INTO healthlab_orchestration.attempts VALUES(%s,%s,%s,'started',NULL,%s,%s)",
                (
                    self.stream,
                    self.operation,
                    attempt,
                    limits["request_tokens"],
                    limits["request_cost"],
                ),
            )
        return None

    def complete_attempt(
        self, attempt: str, result: dict[str, Any], *, charged_tokens: int, charged_cost: int
    ) -> None:
        with self.connection.transaction():
            self.fence()
            row = next((r for r in self.attempts() if r[0] == attempt and r[1] == "started"), None)
            if row is None or not (1 <= charged_tokens <= row[3] and 1 <= charged_cost <= row[4]):
                raise OrchestrationError("orchestration_settlement_invalid")
            ref = self.put(canonical(result))
            # After completion these columns hold the settled charge. The CHECKs require > 0.
            self.connection.execute(
                "UPDATE healthlab_orchestration.attempts SET status='completed',result_sha256=%s,"
                "reserved_tokens=%s,reserved_cost=%s "
                "WHERE stream_id=%s AND operation_id=%s AND attempt_id=%s AND status='started'",
                (ref, charged_tokens, charged_cost, self.stream, self.operation, attempt),
            )


def backup(connection: Any) -> bytes:
    """Explicit companion to review backup3, including all native/cache bytes."""
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        tables = {}
        for name in TABLES:
            rows = connection.execute(
                f"SELECT row_to_json(t) FROM healthlab_orchestration.{name} t"
            ).fetchall()
            values = [row[0] for row in rows]
            if name == "objects":
                for row in values:
                    raw = bytes.fromhex(row["content"][2:])
                    if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                        raise OrchestrationError("orchestration_backup_corrupt")
                    row["content"] = base64.b64encode(raw).decode()
            tables[name] = sorted(values, key=canonical)
        value = {
            "schema_version": BACKUP_VERSION,
            "schema_sha256": hashlib.sha256(SCHEMA.read_bytes()).hexdigest(),
            "tables": tables,
        }
        return canonical({"payload": value, "sha256": digest(value)})


def restore(connection: Any, content: bytes) -> None:
    """Only an explicit empty-target recovery call may create this schema."""
    envelope = json.loads(content)
    value = envelope["payload"]
    if (
        digest(value) != envelope["sha256"]
        or value["schema_version"] != BACKUP_VERSION
        or value["schema_sha256"] != hashlib.sha256(SCHEMA.read_bytes()).hexdigest()
        or set(value["tables"]) != set(TABLES)
    ):
        raise OrchestrationError("orchestration_backup_invalid")
    with connection.transaction():
        connection.execute(SCHEMA.read_text())
        for name in TABLES:
            for original in value["tables"][name]:
                row = dict(original)
                if name == "streams":
                    row["owner_pid"] = 0  # A restored backend is never a current owner.
                if name == "objects":
                    raw = base64.b64decode(row["content"], validate=True)
                    if hashlib.sha256(raw).hexdigest() != row["sha256"]:
                        raise OrchestrationError("orchestration_backup_invalid")
                    row["content"] = "\\x" + raw.hex()
                connection.execute(
                    f"INSERT INTO healthlab_orchestration.{name} SELECT * FROM "
                    f"json_populate_record(NULL::healthlab_orchestration.{name},%s::json)",
                    (json.dumps(row),),
                )
