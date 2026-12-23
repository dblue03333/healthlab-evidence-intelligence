"""Say when the weekly run needs a person.

A failed Cloud Run job sends its own alert. This read-only check finds the quiet
failures: a week that never started, a run that stopped half way, a review round
close to its deadline. Exit 0 means nothing to do, 1 means a problem or no answer.
"""

import argparse
import json
import logging
import os
import re
from datetime import datetime, timedelta
from typing import Any

from healthlab.common import configure_logging, utc_now
from healthlab.data.weekly_context import STREAM, TIMEZONE, cycle

logger = logging.getLogger(__name__)
DONE = {"complete", "no_new_items"}
CODE = re.compile(r"[a-z0-9_]{1,80}")

# A process that is still working holds the lock of its stream.
ATTEMPTS = """
SELECT a.stream_id, a.operation_id, count(*)
FROM healthlab_orchestration.attempts a JOIN healthlab_orchestration.streams s USING (stream_id)
WHERE a.status = 'started' AND NOT EXISTS (
  SELECT 1 FROM pg_locks l WHERE l.locktype = 'advisory' AND l.granted
   AND l.database = (SELECT oid FROM pg_database WHERE datname = current_database())
   AND l.classid = (s.lock_key >> 32)::oid AND l.objid = (s.lock_key & 4294967295)::oid)
GROUP BY a.stream_id, a.operation_id ORDER BY 1, 2"""
ROUNDS = """
SELECT r.round_id::text, r.due_at, count(a.assignment_id),
 count(a.assignment_id) FILTER (WHERE l.status IS DISTINCT FROM 'submitted')
FROM healthlab_review.review_rounds r
LEFT JOIN healthlab_review.review_items i USING (round_id)
LEFT JOIN healthlab_review.review_assignments a USING (item_id)
LEFT JOIN healthlab_review.review_labels l
 ON l.assignment_id = a.assignment_id AND l.revision = a.latest_revision
WHERE r.kind = 'weekly_release' AND NOT EXISTS (
  SELECT 1 FROM healthlab_review.review_round_seals s WHERE s.round_id = r.round_id)
GROUP BY r.round_id, r.due_at ORDER BY r.due_at"""


def read(connection: Any, streams: list[str], now: datetime) -> dict[str, Any]:
    """One consistent snapshot, without titles, reviewer addresses or labels."""
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        operations = {}
        for stream in streams:
            row = connection.execute(
                "SELECT data->>'state', data->>'last_error' FROM healthlab_orchestration.operations "
                "WHERE stream_id=%s AND operation_id=%s",
                (stream, cycle(now, stream)["cycle_id"]),
            ).fetchone()
            if row:
                operations[stream] = {"state": row[0], "last_error": row[1]}
        return {
            "operations": operations,
            "attempts": connection.execute(ATTEMPTS).fetchall(),
            "rounds": connection.execute(ROUNDS).fetchall(),
        }


def _local(value: datetime) -> str:
    return value.astimezone(TIMEZONE).isoformat(timespec="minutes")


def problems(
    snapshot: dict[str, Any],
    streams: list[str],
    now: datetime,
    *,
    grace_hours: int,
    due_hours: int,
) -> list[dict[str, Any]]:
    """The first stream is the main one. A second stream is its fallback."""
    found: list[dict[str, Any]] = []
    if streams:
        cutoff = datetime.fromisoformat(cycle(now, streams[0])["cutoff"])
        operations = snapshot["operations"]
        if now >= cutoff + timedelta(hours=grace_hours):
            week = cutoff.date().isoformat()
            if not operations:
                found.append({"code": "weekly_run_missing", "week": week})
            elif streams[0] not in operations:
                # The fallback has no sources that only the Mac can reach.
                found.append({"code": "weekly_main_missing", "week": week})
            for stream, operation in operations.items():
                if operation["state"] not in DONE:
                    error = operation["last_error"]
                    found.append(
                        {
                            "code": "weekly_run_incomplete",
                            "stream": stream,
                            "week": week,
                            "state": operation["state"],
                            "last_error": error if error and CODE.fullmatch(error) else None,
                        }
                    )
    for stream, operation_id, count in snapshot["attempts"]:
        found.append(
            {
                "code": "ai_call_unknown",
                "stream": stream,
                "operation_id": operation_id,
                "attempts": count,
            }
        )
    for round_id, due_at, total, missing in snapshot["rounds"]:
        detail = {"round_id": round_id, "due_at": _local(due_at), "missing": missing}
        if not total:
            found.append({"code": "review_round_empty", **detail})
        elif now >= due_at:
            code = "review_overdue" if missing else "review_waiting_for_seal"
            found.append({"code": code, **detail})
        elif missing and now >= due_at - timedelta(hours=due_hours):
            found.append({"code": "review_due_soon", **detail})
    return found


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stream", action="append", default=[], help="Main, then fallback")
    parser.add_argument("--rounds-only", action="store_true", help="While the schedule is paused")
    parser.add_argument("--grace-hours", type=int, default=19, help="After Friday 17:00")
    parser.add_argument("--due-hours", type=int, default=48, help="Before the review deadline")
    args = parser.parse_args(argv)
    try:
        if (
            bool(args.stream) == args.rounds_only
            or len(args.stream) > 2
            or len(set(args.stream)) != len(args.stream)
            or not all(STREAM.fullmatch(s) for s in args.stream)
            or args.grace_hours < 0
            or args.due_hours < 0
        ):
            raise ValueError("weekly_watch_invalid")
        import psycopg

        now = datetime.fromisoformat(utc_now())
        with psycopg.connect(
            os.environ["HEALTHLAB_ORCHESTRATION_DATABASE_URL"],
            autocommit=True,
            connect_timeout=30,
            options="-c default_transaction_read_only=on -c statement_timeout=30000",
        ) as connection:
            snapshot = read(connection, args.stream, now)
        found = problems(
            snapshot,
            args.stream,
            now,
            grace_hours=args.grace_hours,
            due_hours=args.due_hours,
        )
    except Exception as exc:
        # Driver errors can contain a connection string. No answer is also an alert.
        logger.error("Weekly watch failed type=%s", type(exc).__name__)
        print(json.dumps({"status": "failed", "error_code": "weekly_watch_failed"}))
        return 1
    for problem in found:
        logger.error("Weekly watch problem code=%s", problem["code"])
    print(json.dumps({"status": "attention" if found else "ok", "problems": found}))
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
