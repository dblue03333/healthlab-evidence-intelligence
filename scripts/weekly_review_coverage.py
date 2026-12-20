"""Append coverage to an admitted supervised weekly round. No model or scheduler calls."""

import argparse
import hashlib
import json
from typing import Any
from uuid import UUID

from healthlab.data.weekly_context import digest, validate_history

POLICY = "scope-plus-five-v1"


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("weekly_coverage_conflict")


def rank(kind: str, seed: str, doc: str) -> str:
    return hashlib.sha256("\0".join((kind, seed, doc)).encode()).hexdigest()


def identifier(*parts: str) -> str:
    h = digest("\0".join(parts))
    return str(UUID(h[:12] + "4" + h[13:16] + "a" + h[17:32]))


def groups(request: dict) -> tuple[set[str], set[str]]:
    required, pool = set(), set()
    fresh = set(request["context"]["document_ids"])
    seen: set[str] = set()
    for row in request["candidates"]:
        doc = row["document_id"]
        require(doc not in seen)
        seen.add(doc)
        if doc not in fresh:
            continue
        labels = [x["decision"] for x in row["ai"]["layers"] if x["layer_id"] == "classification"]
        require(len(labels) == 1 and labels[0] in ("relevant", "uncertain", "irrelevant"))
        if labels[0] == "irrelevant":
            require(row["selected"] is False)
            pool.add(doc)
        else:
            required.add(doc)
    require(required | pool == fresh)
    sample = sorted(pool, key=lambda doc: rank("sample", request["seed"], doc))[:5]
    return required, set(sample)


def expand(db: Any, operation: str, expected_round: str, expected_count: int) -> dict:
    from psycopg.types.json import Jsonb

    db.execute("SET LOCAL search_path=pg_catalog,healthlab_review")
    db.execute("SET LOCAL lock_timeout='5s'")
    data, pins = db.execute(
        "SELECT data,pins_sha256 FROM healthlab_orchestration.operations WHERE operation_id=%s",
        (operation,),
    ).fetchone()
    req = data["admission_request"]
    require(
        data["state"] == "complete"
        and digest(data["pins"]) == pins
        and digest(req) == data["admission_request_sha256"]
        and req["operation_id"] == operation
    )
    rid = req["round"]["round_id"]
    require(rid == expected_round and req["sample_size"] == 5)
    stream = req["context"]["cycle"]["stream_id"]
    extra = operation + ":" + POLICY
    history, checksum = db.execute(
        """SELECT history,history_sha256 FROM review_weekly_streams
        WHERE stream_id=%s FOR UPDATE""",
        (stream,),
    ).fetchone()
    consumed = validate_history(history, stream, checksum)
    decisions = dict(
        db.execute(
            """SELECT operation_id,response FROM review_weekly_operations
        WHERE stream_id=%s AND operation_id IN (%s,%s)""",
            (stream, operation, extra),
        )
    )
    original = decisions[operation]
    require(original == data["decision"] and original["admission"]["round_id"] == rid)
    require(
        db.execute(
            """SELECT 1 FROM review_rounds r JOIN review_round_issues m
        USING(round_id,dataset_id) WHERE round_id=%s AND m.issue_id=%s AND r.state='open'
        AND r.weekly_context=%s AND r.kind='weekly_release' AND clock_timestamp()>=opens_at
        AND clock_timestamp()<due_at FOR UPDATE OF r""",
            (rid, data["issue_id"], Jsonb(req["context"])),
        ).fetchone()
        == (1,)
    )
    require(not db.execute("SELECT 1 FROM review_round_seals WHERE round_id=%s", (rid,)).fetchone())
    reviewers = sorted(req["reviewers"])
    require(
        [
            r[0]
            for r in db.execute(
                """SELECT email FROM review_users WHERE email=ANY(%s)
        AND active AND role='annotator' ORDER BY email FOR SHARE""",
                (reviewers,),
            )
        ]
        == reviewers
    )
    main, sample = groups(req)
    target = main | sample
    old = set(original["admission"]["document_ids"])
    require(old <= target and len(target) == expected_count)
    missing = target - old
    candidates = {x["document_id"]: x for x in req["candidates"]}
    strata = {"scope": sorted(main), "random_irrelevant": sorted(sample)}
    summary = {
        "scope": len(main),
        "sample": len(sample),
        "total": len(target),
        "reviewers": len(reviewers),
    }

    def verify(ids: set[str]) -> None:
        pairs = db.execute(
            """SELECT i.document_id,a.reviewer_email FROM review_items i
            LEFT JOIN review_assignments a USING(item_id) WHERE round_id=%s""",
            (rid,),
        ).fetchall()
        require(set(pairs) == {(doc, email) for doc in ids for email in reviewers})

    if extra in decisions:
        saved = decisions[extra]
        require(
            saved["coverage"] == strata
            and saved["admission"] in history["admissions"]
            and set(saved["admission"]["document_ids"]) == missing
        )
        verify(target)
        return {**summary, "added": 0}
    verify(old)
    require(history == original["history"] and not missing & consumed)
    if not missing:
        return {**summary, "added": 0}
    items = []
    assignments = {}
    for pos, doc in enumerate(
        sorted(missing, key=lambda d: rank("order", req["seed"], d)), len(old)
    ):
        row = candidates[doc]
        require(row["selected"] is False)
        iid = identifier(stream, operation, doc)
        # Legacy two-bucket editor groups every held article together. The separate
        # immutable coverage record identifies the actual probability sample.
        item = {**row, "item_id": iid, "position": pos, "ai_bucket": "random_rejected"}
        items.append(item)
        assignments[doc] = {email: identifier(stream, operation, doc, email) for email in reviewers}
    with db.cursor() as cur:
        cur.executemany(
            """INSERT INTO review_items(item_id,round_id,document_id,content_sha256,
            body_sha256,content_length,title,source,ai_bucket,position)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            [
                (
                    x["item_id"],
                    rid,
                    x["document_id"],
                    x["content_sha256"],
                    x["body_sha256"],
                    x["content_length"],
                    x["title"],
                    x["source"],
                    x["ai_bucket"],
                    x["position"],
                )
                for x in items
            ],
        )
        cur.executemany(
            "INSERT INTO review_ai_results(item_id,result) VALUES(%s,%s)",
            [(x["item_id"], Jsonb(x["ai"])) for x in items],
        )
        cur.executemany(
            """INSERT INTO review_assignments(assignment_id,item_id,reviewer_email)
            VALUES(%s,%s,%s)""",
            [
                (assignments[x["document_id"]][email], x["item_id"], email)
                for x in items
                for email in reviewers
            ],
        )
    entry = {**original["admission"], "operation_id": extra, "document_ids": sorted(missing)}
    updated = {
        **history,
        "revision": history["revision"] + 1,
        "admissions": [*history["admissions"], entry],
    }
    new_hash = digest(updated)
    require(validate_history(updated, stream, new_hash) == consumed | missing)
    response = {
        "status": "admitted",
        "admission": entry,
        "weekly_context": req["context"],
        "items": items,
        "assignment_ids": assignments,
        "coverage": strata,
        "history": updated,
        "history_sha256": new_hash,
    }
    require(
        db.execute(
            """UPDATE review_weekly_streams SET history=%s,history_sha256=%s
        WHERE stream_id=%s AND history_sha256=%s RETURNING weekly_hash(history)""",
            (Jsonb(updated), new_hash, stream, checksum),
        ).fetchone()
        == (new_hash,)
    )
    db.execute(
        """INSERT INTO review_weekly_operations(stream_id,operation_id,request_sha256,response)
        VALUES(%s,%s,%s,%s)""",
        (stream, extra, digest([POLICY, digest(req), strata]), Jsonb(response)),
    )
    verify(target)
    require(
        db.execute(
            "SELECT clock_timestamp()<due_at FROM review_rounds WHERE round_id=%s", (rid,)
        ).fetchone()
        == (True,)
    )
    return {**summary, "added": len(missing)}


def main() -> None:
    import psycopg

    parser = argparse.ArgumentParser()
    parser.add_argument("operation")
    parser.add_argument("round")
    parser.add_argument("count", type=int)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        with psycopg.connect("service=review_staging_admin", connect_timeout=20) as db:
            result = expand(db, args.operation, args.round, args.count)
            if not args.apply:
                db.rollback()
        print(json.dumps({**result, "applied": args.apply}))
    except (psycopg.Error, ValueError, KeyError, TypeError) as exc:
        raise SystemExit(
            f"coverage_failed {type(exc).__name__} {getattr(exc, 'sqlstate', None)}"
        ) from None


if __name__ == "__main__":
    main()
