"""List and retire model attempts that stop a weekly operation. Never calls a model."""

import argparse
import hashlib
import json
import logging
import os
from typing import Any

from healthlab.common import configure_logging
from healthlab.data.orchestration_journal import ABANDONED_VERSION, Journal, OrchestrationError
from healthlab.data.weekly_context import DIGEST, STREAM

logger = logging.getLogger(__name__)
MAX_TEXT = 500


def _failed_answers(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Failed native jobs and recall results, keyed by the digest of the received answer."""
    found: dict[str, dict[str, Any]] = {}
    for manifest in data.get("stores", {}).get("native", {}).get("runs", {}).values():
        rows = [manifest, *manifest.get("results", {}).values()]
        for row in rows:
            if row.get("status") == "failed" and row.get("content_sha256"):
                found[row["content_sha256"]] = {
                    "role": manifest.get("role", "recall"),
                    "error_code": row.get("error_code"),
                }
    return found


def _models(pins: dict[str, Any]) -> set[str]:
    return {pins["main_provider"]["model"], pins["recall_provider"]["model"]}


def candidates(journal: Journal) -> list[dict[str, Any]]:
    """Attempts that an operator may retire, without any article or answer text."""
    data = journal.data
    retired = {r["attempt_id"] for r in data.get("recoveries", [])}
    rows = [r for r in journal.attempts() if r[0] not in retired]
    result = [
        {"attempt_id": r[0], "kind": "unknown", "reserved_tokens": r[3], "reserved_cost": r[4]}
        for r in rows
        if r[1] == "started"
    ]
    failed = _failed_answers(data)
    receipts = journal.read_many(r[2] for r in rows if r[1] == "completed")
    for row in rows:
        if row[1] != "completed":
            continue
        receipt = json.loads(receipts[row[2]])
        if receipt.get("schema_version") == ABANDONED_VERSION:
            continue
        content_sha256 = hashlib.sha256(receipt["content"].encode()).hexdigest()
        why = failed.get(content_sha256)
        if why is None and receipt["actual_model"] not in _models(data["pins"]):
            why = {"role": None, "error_code": "orchestration_provider_model_mismatch"}
        if why is not None:
            result.append(
                {
                    "attempt_id": row[0],
                    "kind": "invalid_answer",
                    "charged_tokens": row[3],
                    "charged_cost": row[4],
                    **why,
                }
            )
    return sorted(result, key=lambda r: (r["kind"], r["attempt_id"]))


def recover(
    connection: Any,
    stream: str,
    operation: str,
    *,
    attempts: list[str],
    actor: str,
    reason: str,
    execute: bool,
) -> dict[str, Any]:
    """Inspect without a claim, or retire exactly the named attempts under the claim."""
    journal = Journal(connection, stream, operation)
    if not connection.execute(
        "SELECT 1 FROM healthlab_orchestration.operations WHERE stream_id=%s AND operation_id=%s",
        (stream, operation),
    ).fetchone():
        raise OrchestrationError("orchestration_operation_missing")
    journal.reload()
    found = candidates(journal)
    kinds = {c["attempt_id"]: c["kind"] for c in found}
    if len(set(attempts)) != len(attempts) or not set(attempts) <= set(kinds):
        raise OrchestrationError("orchestration_recovery_invalid")
    result = {
        "status": "validated_only",
        "operation_id": operation,
        "state": journal.data["state"],
        "last_error": journal.data.get("last_error"),
        "candidates": found,
        "selected": attempts,
    }
    if not execute:
        return result
    if not attempts:
        raise OrchestrationError("orchestration_recovery_invalid")
    with journal.claim(journal.data["pins"], existing_only=True):
        # The list was read before the claim. supersede() rejects an attempt that changed.
        with connection.transaction():
            for attempt in attempts:
                journal.supersede(attempt, kind=kinds[attempt], reason=reason, actor=actor)
    return {
        **result,
        "status": "recovered",
        "candidates": [c for c in found if c["attempt_id"] not in attempts],
    }


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", required=True)
    parser.add_argument("--operation", required=True)
    parser.add_argument("--attempt", action="append", default=[])
    parser.add_argument("--actor", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if (
            not STREAM.fullmatch(args.stream)
            or not all(DIGEST.fullmatch(a) for a in args.attempt)
            or len(args.actor) > MAX_TEXT
            or len(args.reason) > MAX_TEXT
            or (args.execute and not (args.attempt and args.actor.strip() and args.reason.strip()))
        ):
            raise OrchestrationError("orchestration_recovery_invalid")
        import psycopg

        with psycopg.connect(
            os.environ["HEALTHLAB_ORCHESTRATION_DATABASE_URL"], autocommit=True
        ) as connection:
            result = recover(
                connection,
                args.stream,
                args.operation,
                attempts=args.attempt,
                actor=args.actor.strip(),
                reason=args.reason.strip(),
                execute=args.execute,
            )
    except Exception as exc:
        # Driver errors can contain a connection string.
        logger.error("Recovery stopped type=%s", type(exc).__name__)
        code = str(exc) if isinstance(exc, OrchestrationError) else "orchestration_recovery_failed"
        print(json.dumps({"status": "blocked", "error_code": code}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
