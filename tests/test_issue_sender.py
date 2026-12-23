"""Offline sealed weekly issue delivery, with independent committed journal snapshots."""

import copy
import hashlib
import json
import smtplib
from contextlib import contextmanager
from email import message_from_bytes, policy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
from psycopg.pq import TransactionStatus

from healthlab.common import JsonObject, utc_now
from healthlab.data import editor_host, issue_sender
from healthlab.data.orchestration_journal import OrchestrationError
from healthlab.data.weekly_context import digest
from healthlab.editorial import issue, runs
from healthlab.editorial.review_bridge import ISSUER
from healthlab.store import RunStore, json_bytes
from tests.test_editor_host import PACKAGE, STREAMS, fixture_round
from tests.test_weekly_stage2 import draft

EDITOR = "owner-editor@example.test"
OWNER = "owner-inbox@example.test"
GMAIL = "synthetic-sender@gmail.com"
PRIVATE = "SYNTHETIC_PRIVATE_REPLY postgresql://secret@example.test BODY"
ENV = {
    "HEALTHLAB_OWNER_EDITOR_EMAIL": EDITOR,
    "HEALTHLAB_OWNER_EMAIL": OWNER,
    "HEALTHLAB_EMAIL_TO": OWNER,
    "HEALTHLAB_GMAIL_USER": GMAIL,
    "HEALTHLAB_GMAIL_APP_PASSWORD": "synthetic password",
}


class Crash(BaseException):
    """Simulate termination that skips the mail outcome write."""


class MemoryJournal:
    def __init__(self, row: list[Any], objects: dict[str, bytes]) -> None:
        self.row, self.objects = row, objects
        self.sync = "off"
        self.supervision = None
        self.write_settings: list[str] = []
        self.write_attempts = 0
        self.fail_write = 0
        self.lose_ack = 0
        self.loss = False

    @contextmanager
    def connect(self):
        yield MemorySession(self)

    def put(self, raw: bytes) -> str:
        ref = hashlib.sha256(raw).hexdigest()
        self.objects[ref] = raw
        return ref

    def snapshot(self) -> JsonObject:
        return self.row[3]["stores"]["native"]

    def manifest(self) -> JsonObject:
        return self.snapshot()["runs"][self.row[4]]

    def receipt(self) -> JsonObject:
        entries = json.loads(self.objects[self.manifest()["delivery_ledger_sha256"]])
        return next(iter(entries.values()))


class MemorySession:
    def __init__(self, db: MemoryJournal) -> None:
        self.db = db
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.local_sync = db.sync
        self.rows = None

    def execute(self, sql: str, args: tuple = ()) -> SimpleNamespace:
        row = self.db.row
        if sql == editor_host.RESOLVE:
            selected_round, streams = args
            matched = selected_round == issue_sender_round(row) and row[0] in streams
            rows = [row]
        elif sql == editor_host.RESOLVE_ISSUE:
            matched = args == (row[4], row[0])
            rows = [[*row, issue_sender_round(row)]]
        elif sql == "SHOW synchronous_commit":
            return SimpleNamespace(fetchone=lambda: (self.local_sync,))
        elif sql == "SET LOCAL synchronous_commit = on":
            assert self.info.transaction_status == TransactionStatus.INTRANS
            self.local_sync = "on"
            return SimpleNamespace()
        else:
            assert "SELECT supervision_sha256" in sql
            return SimpleNamespace(fetchone=lambda: (self.db.supervision,))
        if self.rows is not None:
            rows = self.rows
        return SimpleNamespace(fetchall=lambda: copy.deepcopy(rows if matched else []))

    @contextmanager
    def transaction(self):
        if self.info.transaction_status == TransactionStatus.INTRANS:
            yield
            return
        self.info.transaction_status = TransactionStatus.INTRANS
        self.local_sync = self.db.sync
        journal = self.journal
        journal.staged = {}
        try:
            yield
            self.db.write_attempts += 1
            self.db.write_settings.append(self.local_sync)
            if self.db.write_attempts == self.db.fail_write:
                raise OSError(PRIVATE)
            self.db.objects.update(journal.staged)
            self.db.row[3] = copy.deepcopy(journal.data)
            if self.db.write_attempts == self.db.lose_ack:
                raise OSError(PRIVATE)
        finally:
            self.info.transaction_status = TransactionStatus.IDLE
            self.local_sync = self.db.sync


class ClaimedMemoryJournal:
    def __init__(self, connection: MemorySession, stream: str, operation: str) -> None:
        self.connection, self.stream, self.operation = connection, stream, operation
        connection.journal = self
        self.staged: dict[str, bytes] = {}

    @contextmanager
    def claim(self, pins, *, existing_only=False):
        assert existing_only and pins == self.connection.db.row[3]["pins"]
        self.data = copy.deepcopy(self.connection.db.row[3])
        yield

    def fence(self) -> None:
        if self.connection.db.loss:
            raise OrchestrationError("orchestration_owner_lost")

    def read(self, ref: str) -> bytes:
        raw = self.connection.db.objects.get(ref)
        if raw is None or hashlib.sha256(raw).hexdigest() != ref:
            raise OrchestrationError("orchestration_object_missing_or_corrupt")
        return raw

    def read_many(self, refs) -> dict[str, bytes]:
        return {ref: self.read(ref) for ref in refs}

    def put(self, raw: bytes) -> str:
        ref = hashlib.sha256(raw).hexdigest()
        self.staged[ref] = raw
        return ref

    def save(self) -> None:
        assert self.connection.info.transaction_status == TransactionStatus.INTRANS


def issue_sender_round(row: list[Any]) -> str:
    return editor_host.round_id(row[1])


def build_round(tmp_path: Path, stream: str, kind: str) -> MemoryJournal:
    command, row = fixture_round(stream)
    operation = row[3]
    context = operation["context"]
    runtime = runs.fingerprint()
    row[9] = runtime
    store = RunStore(tmp_path / "seed")
    record = {"document_id": "synthetic:1", "body": PRIVATE}
    context["document_ids"] = [record["document_id"]]
    question = {**context["cycle"]["reporting_window"], "weekly_context": context}
    run = store.new("editorial", question)
    run.update(
        version=runs.WEEKLY_VERSION,
        runtime_sha256=runtime,
        dataset_id=command["dataset_id"],
        prepared_id=command["prepared_id"],
        input_sha256=store.put(json_bytes([record])),
    )
    store.save(run)
    manifest = store.new(issue.MODE, question)
    if kind == "draft":
        evidence = {
            "evidence_id": "E1",
            "document_id": record["document_id"],
            "start": 0,
            "end": len(PRIVATE),
            "quote": PRIVATE,
            "title": "Nguồn thử nghiệm",
            "url": "https://source.example.test",
        }
        payload = draft("Nội dung thử nghiệm.")
        manifest["evidence_sha256"] = store.put(json_bytes([evidence]))
    else:
        payload = {
            "articles": 1,
            "classified": 1,
            "relevant": 0,
            "reviewed": 0,
            "scope_assessed": 0,
            "watchlist": [],
        }
    manifest.update(
        status="completed",
        stage="draft_ready",
        kind=kind,
        version=issue.VERSION,
        editorial_version=runs.WEEKLY_VERSION,
        editorial_run_id=run["run_id"],
        issue_sha256=store.put(json_bytes(payload)),
        dataset_id=run["dataset_id"],
        prepared_id=run["prepared_id"],
        sources=[],
    )
    row[4] = operation["issue_id"] = manifest["run_id"]
    operation["native_run_id"] = run["run_id"]
    objects = {f.name: f.read_bytes() for f in (store.root / "objects").iterdir()}
    operation["stores"] = {
        "native": {
            "runs": {r["run_id"]: r for r in (run, manifest)},
            "objects": list(objects),
            "files": {},
        },
        "source": {"runs": {}, "objects": [], "files": {}},
    }
    db = MemoryJournal(row, objects)
    approve(db)
    return db


def approve(db: MemoryJournal, **changes: Any) -> None:
    _, _, _, data, issue_id, _, prepared, policy_version, policy_sha, runtime, seal, context = (
        db.row
    )
    event = {
        "issue_id": issue_id,
        "issue_sha256": db.manifest()["issue_sha256"],
        "reviewer": EDITOR,
        "created_at": utc_now(),
        "identity": "gateway_verified_editor",
        "gateway": {
            "issuer": ISSUER,
            "actor": EDITOR,
            "round_id": issue_sender_round(db.row),
            "seal_sha256": seal,
            "policy_version": policy_version,
            "policy_sha256": policy_sha,
            "pipeline_fingerprint": runtime,
            "prepared_id": prepared,
            "weekly_context": context,
        },
        **changes,
    }
    ref = db.put(json_bytes(event))
    db.snapshot()["objects"].append(ref)
    db.manifest()["approval_sha256"] = ref


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> MemoryJournal:
    monkeypatch.setattr(issue_sender, "Journal", ClaimedMemoryJournal)
    return build_round(tmp_path, STREAMS[0], issue.NO_RELEASE)


def arguments(db: MemoryJournal, mode: str, *, explicit: bool = False) -> list[str]:
    flags = (
        ["--issue-id", db.row[4], "--stream", db.row[0]]
        if explicit
        else [
            "--round-id",
            issue_sender_round(db.row),
            "--stream",
            STREAMS[0],
            "--stream",
            STREAMS[1],
        ]
    )
    flags = ["--worker-root", "/synthetic/worker", *flags, mode]
    if mode == "send":
        flags.extend(["--send", "--expected-version", db.manifest()["issue_sha256"]])
    return flags


def invoke(
    db: MemoryJournal, mode: str, smtp: Mock, environ: JsonObject | None = None, **kwargs: Any
) -> tuple[int, JsonObject]:
    args = issue_sender._arguments(arguments(db, mode, **kwargs))
    return issue_sender.run(
        args, ENV if environ is None else environ, db.connect, PACKAGE, smtp_factory=smtp
    )


@pytest.mark.parametrize(
    ("stream", "kind"), [(STREAMS[0], issue.NO_RELEASE), (STREAMS[1], "draft")]
)
def test_status_and_export_json_and_private_cleanup(tmp_path, monkeypatch, capsys, stream, kind):
    monkeypatch.setattr(issue_sender, "Journal", ClaimedMemoryJournal)
    db = build_round(tmp_path, stream, kind)
    before = copy.deepcopy(db.row[3]), copy.deepcopy(db.objects)
    env = {k: v for k, v in ENV.items() if k != "HEALTHLAB_GMAIL_APP_PASSWORD"}
    monkeypatch.setattr(issue_sender, "_connection_factory", lambda _: db.connect)
    monkeypatch.setattr(issue_sender, "package_manifest", lambda _: {"sha256": PACKAGE})
    prepared = {}
    real_fdopen = issue_sender.os.fdopen

    @contextmanager
    def preview(*args):
        with real_fdopen(*args) as f:
            yield f
        [path] = list(tmp_path.glob("healthlab-issue-*/preview.eml"))
        assert path.stat().st_mode & 0o777 == 0o600
        prepared["path"] = path
        prepared["mime"] = message_from_bytes(path.read_bytes(), policy=policy.default)

    real_temporary = issue_sender.TemporaryDirectory
    monkeypatch.setattr(
        issue_sender, "TemporaryDirectory", lambda **kw: real_temporary(dir=tmp_path, **kw)
    )
    real_os = issue_sender.os
    monkeypatch.setattr(
        issue_sender,
        "os",
        SimpleNamespace(
            environ=env,
            fdopen=preview,
            open=real_os.open,
            O_WRONLY=real_os.O_WRONLY,
            O_CREAT=real_os.O_CREAT,
            O_EXCL=real_os.O_EXCL,
        ),
    )
    smtp = Mock(side_effect=AssertionError("unexpected SMTP"))
    monkeypatch.setattr("healthlab.editorial.mail.smtp_gmail", smtp)
    for mode, code in [("status", "status"), ("export", "exported")]:
        assert issue_sender.main(arguments(db, mode, explicit=mode == "export")) == 0
        captured = capsys.readouterr()
        [line] = captured.out.splitlines()
        result = json.loads(line)
        assert result["status"] == code and result["approval_valid"]
        assert result["version"] == db.manifest()["issue_sha256"]
        assert result["delivery_state"] == "none"
        assert PRIVATE not in captured.out + captured.err
    message = prepared["mime"]
    assert str(message["Message-ID"]).strip() == f"<{result['message_key']}@gmail.com>"
    assert result["subject_sha256"] == hashlib.sha256(str(message["Subject"]).encode()).hexdigest()
    assert result["recipient"] == message["To"] == OWNER
    assert not prepared["path"].exists()
    assert (db.row[3], db.objects) == before
    assert not db.write_attempts
    smtp.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value", "status"),
    [
        ("HEALTHLAB_EMAIL_TO", "", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", "other@example.test", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", f"{OWNER},{OWNER}", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", f"{OWNER};{OWNER}", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", f"Group:{OWNER};", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", f"Owner <{OWNER}>", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", f"{OWNER}\r\nBcc:a@b.test", "recipient_denied"),
        ("HEALTHLAB_EMAIL_TO", "owner..inbox@example.test", "recipient_denied"),
        ("HEALTHLAB_GMAIL_USER", "sender@example.test", "sender_denied"),
        ("HEALTHLAB_GMAIL_USER", "sender@gmail.com(comment)", "sender_denied"),
        ("HEALTHLAB_OWNER_EDITOR_EMAIL", "", "approval_owner_mismatch"),
        ("HEALTHLAB_OWNER_EDITOR_EMAIL", OWNER, "approval_owner_mismatch"),
        ("HEALTHLAB_GMAIL_APP_PASSWORD", " ", "configuration_required"),
    ],
)
def test_denies_ineligible_configuration(db, key, value, status):
    smtp = Mock()
    env = {**ENV, key: value}
    if key == "HEALTHLAB_EMAIL_TO" and value not in {"", "other@example.test"}:
        # A matching pin must still fail syntax checking.
        env["HEALTHLAB_OWNER_EMAIL"] = value
    code, result = invoke(db, "send", smtp, env)
    assert code == (3 if status == "approval_owner_mismatch" else 2)
    assert result == {"status": status} and db.write_attempts == 0
    smtp.assert_not_called()


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("missing", "approval_missing"),
        ("stale", "approval_stale"),
        ("local", "approval_owner_mismatch"),
        ("wrong_seal", "approval_owner_mismatch"),
        ("wrong_actor", "approval_owner_mismatch"),
        ("legacy", "binding_mismatch"),
        ("prepared_id", "binding_mismatch"),
        ("expected_version", "version_conflict"),
    ],
)
def test_approval_binds_current_weekly_issue(db, change, status):
    manifest = db.manifest()
    event = json.loads(db.objects[manifest["approval_sha256"]])
    args = issue_sender._arguments(arguments(db, "send"))
    if change == "missing":
        del manifest["approval_sha256"]
    elif change == "stale":
        approve(db, issue_sha256="0" * 64)
    elif change == "local":
        approve(db, identity="self_declared_local_operator")
    elif change == "wrong_seal":
        approve(db, gateway={**event["gateway"], "seal_sha256": "0" * 64})
    elif change == "wrong_actor":
        approve(db, gateway={**event["gateway"], "actor": OWNER})
    elif change == "legacy":
        db.snapshot()["runs"][manifest["editorial_run_id"]]["version"] = runs.VERSION
    elif change == "prepared_id":
        manifest["prepared_id"] = "0" * 64
    else:
        args.expected_version = "0" * 64
    smtp = Mock()
    assert issue_sender.run(args, ENV, db.connect, PACKAGE, smtp_factory=smtp) == (
        3,
        {"status": status},
    )
    smtp.assert_not_called()


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ("missing_seal", "round_not_ready"),
        ("two_rows", "round_ambiguous"),
        ("wrong_stream", "round_not_ready"),
        ("incomplete", "binding_mismatch"),
        ("pins_digest", "binding_mismatch"),
        ("malformed_pins", "binding_mismatch"),
        ("package", "package_mismatch"),
        ("explicit_wrong_round", "binding_mismatch"),
        ("reload", "round_not_ready"),
    ],
)
def test_resolver_stops_before_smtp(db, change, status):
    args = issue_sender._arguments(arguments(db, "send", explicit=change == "explicit_wrong_round"))
    smtp = Mock()
    row = db.row
    session = MemorySession(db)
    if change == "missing_seal":
        session.rows = []
    elif change == "two_rows":
        session.rows = [row, row]
    elif change == "wrong_stream":
        args.stream = ("other-main", "other-fallback")
    elif change == "incomplete":
        row[3]["state"] = "waiting"
    elif change == "pins_digest":
        row[2] = "0" * 64
    elif change == "malformed_pins":
        row[3]["pins"]["cutoff"] = None
        row[2] = digest(row[3]["pins"])
    elif change == "package":
        row[3]["pins"]["package_sha256"] = "0" * 64
        row[2] = digest(row[3]["pins"])
    elif change == "explicit_wrong_round":
        session.rows = [[*row, "00000000-0000-4000-8000-000000000000"]]
    else:
        original = session.execute
        session.execute = Mock(
            side_effect=[
                original(editor_host.RESOLVE, (args.round_id, list(args.stream))),
                SimpleNamespace(fetchall=lambda: []),
            ]
        )

    @contextmanager
    def connect():
        yield session

    assert issue_sender.run(args, ENV, connect, PACKAGE, smtp_factory=smtp) == (
        3,
        {"status": status},
    )
    smtp.assert_not_called()


@pytest.mark.parametrize(
    "change", ["missing_flag", "bad_digest", "duplicate_stream", "bad_id", "extra"]
)
def test_invalid_arguments_are_sanitized_before_open(db, monkeypatch, capsys, change):
    argv = arguments(db, "send")
    if change == "missing_flag":
        argv.remove("--send")
    elif change == "bad_digest":
        argv[-1] = PRIVATE
    elif change == "duplicate_stream":
        argv[7] = argv[5]
    elif change == "bad_id":
        argv[3] = PRIVATE
    else:
        argv.append(PRIVATE)
    connect = Mock()
    monkeypatch.setattr(issue_sender, "_connection_factory", connect)
    assert issue_sender.main(argv) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "invalid_arguments"}
    assert PRIVATE not in captured.out + captured.err
    connect.assert_not_called()


def test_driver_and_cleanup_errors_are_sanitized(db, monkeypatch, capsys, caplog):
    @contextmanager
    def connect():
        with db.connect() as session:
            yield session
        raise OSError(PRIVATE)

    monkeypatch.setattr(issue_sender, "_connection_factory", lambda _: connect)
    monkeypatch.setattr(issue_sender, "package_manifest", lambda _: {"sha256": PACKAGE})
    assert issue_sender.main(arguments(db, "status")) == 5
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"status": "sender_unavailable"}
    assert PRIVATE not in captured.out + captured.err + caplog.text


@pytest.mark.parametrize("sync", ["off", "local", "on", "remote_write", "remote_apply"])
def test_acceptance_with_committed_pending_and_atomic_sent(db, sync):
    db.sync = sync
    original = copy.deepcopy(db.row[3])
    smtp = Mock()
    smtp.send_message.return_value = {}

    def factory():
        assert db.receipt()["status"] == "pending"
        assert db.manifest()["stage"] == "draft_ready"
        return smtp

    code, result = invoke(db, "send", Mock(side_effect=factory))
    assert (code, result["status"], result["delivery_state"], result["stage"]) == (
        0,
        "delivery_accepted",
        "accepted",
        "sent",
    )
    smtp.login.assert_called_once_with(GMAIL, "syntheticpassword")
    assert smtp.send_message.call_count == 1
    assert smtp.send_message.call_args.kwargs == {"from_addr": GMAIL, "to_addrs": [OWNER]}
    assert db.receipt()["key"] == result["message_key"]
    assert db.manifest()["delivery_ledger_sha256"] == result["ledger_sha256"]
    assert db.receipt()["status"] == "accepted" and db.manifest()["stage"] == "sent"
    assert db.write_settings == [("on" if sync == "off" else sync)] * 2 and db.sync == sync
    updated = copy.deepcopy(db.row[3])
    assert (
        updated["stores"]["native"]["objects"][: len(original["stores"]["native"]["objects"])]
        == original["stores"]["native"]["objects"]
    )
    updated["stores"]["native"]["objects"] = original["stores"]["native"]["objects"]
    changed = updated["stores"]["native"]["runs"][db.row[4]]
    del changed["delivery_ledger_sha256"]
    changed["stage"] = "draft_ready"
    assert updated == original


@pytest.mark.parametrize(
    ("failure", "state", "code"),
    [
        ("crash_after_pending", "pending", 6),
        ("crash_after_acceptance", "pending", 6),
        ("unknown", "unknown", 6),
        ("failed_final_commit", "pending", 6),
        ("lost_fence", "pending", 6),
        ("accepted", "accepted", 3),
    ],
)
def test_issue_wide_hold_survives_interruption_version_and_address_changes(
    db, monkeypatch, failure, state, code
):
    smtp = Mock()
    smtp.send_message.return_value = {}
    factory = Mock(return_value=smtp)
    if failure == "crash_after_pending":
        factory.side_effect = Crash
    elif failure == "crash_after_acceptance":
        smtp.close.side_effect = Crash
    elif failure == "unknown":
        smtp.send_message.side_effect = smtplib.SMTPServerDisconnected(PRIVATE)
    elif failure == "failed_final_commit":
        db.fail_write = 2
    elif failure == "lost_fence":

        def lose(*args, **kwargs):
            db.loss = True
            return {}

        smtp.send_message.side_effect = lose
    if failure.startswith("crash"):
        with pytest.raises(Crash):
            invoke(db, "send", factory)
    else:
        first, result = invoke(db, "send", factory)
        assert first == (0 if state == "accepted" else 6)
        if failure in {"failed_final_commit", "lost_fence"}:
            assert result["status"] == "delivery_commit_uncertain"
    assert db.receipt()["status"] == state
    # A subsequent issue revision and sender/recipient rotation cannot clear a hold.
    new_body = {**json.loads(db.objects[db.manifest()["issue_sha256"]]), "classified": 2}
    new_version = db.put(json_bytes(new_body))
    db.snapshot()["objects"].append(new_version)
    db.manifest().update(issue_sha256=new_version, stage="draft_ready")
    del db.manifest()["approval_sha256"]
    next_smtp = Mock()
    new_env = {
        **ENV,
        "HEALTHLAB_GMAIL_USER": "rotated@gmail.com",
        "HEALTHLAB_EMAIL_TO": "new@example.test",
        "HEALTHLAB_OWNER_EMAIL": "new@example.test",
    }
    assert invoke(db, "status", next_smtp, {})[1]["delivery_state"] == state
    returned, result = invoke(db, "send", next_smtp, new_env)
    assert returned == code and result["delivery_state"] == state
    assert result["message_key"] == db.receipt()["key"]
    next_smtp.assert_not_called()


def test_pending_commit_failure_prevents_factory_and_leaks_no_error(db, caplog):
    db.fail_write = 1
    smtp = Mock()
    assert invoke(db, "send", smtp) == (6, {"status": "delivery_commit_uncertain"})
    assert "delivery_ledger_sha256" not in db.manifest()
    assert PRIVATE not in caplog.text
    smtp.assert_not_called()


def test_delivery_does_not_checkpoint_stream_supervision_into_source(db, monkeypatch):
    source = copy.deepcopy(db.row[3]["stores"]["source"])
    db.supervision = db.put(b"synthetic stream supervision")
    ref = db.put(b"synthetic incident object")
    monkeypatch.setattr("healthlab.data.orchestration_store.incident_objects", lambda *_: [ref])
    smtp = Mock()
    smtp.send_message.return_value = {}
    assert invoke(db, "send", Mock(return_value=smtp))[0] == 0
    assert db.row[3]["stores"]["source"] == source


@pytest.mark.parametrize(("write", "state"), [(1, "pending"), (2, "accepted")])
def test_lost_commit_ack_uses_fresh_authoritative_status(db, write, state):
    db.lose_ack = write
    smtp = Mock()
    smtp.send_message.return_value = {}
    factory = Mock(return_value=smtp)
    assert invoke(db, "send", factory) == (6, {"status": "delivery_commit_uncertain"})
    assert factory.call_count == (0 if write == 1 else 1)
    denied = Mock()
    assert invoke(db, "status", denied)[1]["delivery_state"] == state
    assert invoke(db, "send", denied)[1]["delivery_state"] == state
    denied.assert_not_called()


def test_definitive_refusal_can_be_retried_manually(db):
    smtp = Mock()
    smtp.send_message.side_effect = smtplib.SMTPDataError(550, PRIVATE.encode())
    assert invoke(db, "send", Mock(return_value=smtp))[0] == 4
    assert db.receipt()["status"] == "failed" and db.manifest()["stage"] == "draft_ready"
    smtp.send_message.side_effect = None
    smtp.send_message.return_value = {}
    assert invoke(db, "send", Mock(return_value=smtp))[0] == 0
    assert db.receipt()["status"] == "accepted"


@pytest.mark.parametrize(
    "defect",
    [
        "bad_pointer",
        "object_gone",
        "object_corrupt",
        "malformed",
        "sent_without_receipt",
        "sent_with_failed",
    ],
)
def test_corrupt_ledger_fails_closed(db, defect):
    manifest = db.manifest()
    if defect == "sent_without_receipt":
        manifest["stage"] = "sent"
    else:
        key = "e" * 64
        ledger = {
            key: {
                "key": key,
                "recipient": OWNER,
                "status": "failed",
                "started_at": utc_now(),
                "finished_at": utc_now(),
            }
        }
        if defect == "sent_with_failed":
            manifest["stage"] = "sent"
        elif defect == "malformed":
            ledger[key]["status"] = "delivered"
        ref = db.put(json_bytes(ledger))
        manifest["delivery_ledger_sha256"] = ref
        if defect == "bad_pointer":
            manifest["delivery_ledger_sha256"] = PRIVATE
        elif defect == "object_corrupt":
            db.objects[ref] = b"corrupt"
        elif defect == "object_gone":
            del db.objects[ref]
    smtp = Mock()
    assert invoke(db, "send", smtp) == (3, {"status": "ledger_invalid"})
    smtp.assert_not_called()
