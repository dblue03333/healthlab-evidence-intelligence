"""Versioned Friday capture, cumulative review history and eligibility contracts.

These pure functions never collect, infer, admit or bootstrap a database stream.
"""

import hashlib
import json
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo("Asia/Ho_Chi_Minh")
DIGEST = re.compile(r"[a-f0-9]{64}")
STREAM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")


def canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value)).hexdigest()


def cycle(now: datetime, stream_id: str, cutoff: datetime | None = None) -> dict[str, Any]:
    if now.tzinfo is None or not STREAM.fullmatch(stream_id):
        raise ValueError("invalid_weekly_cycle")
    local = now.astimezone(TIMEZONE)
    if cutoff is None:
        cutoff = (local - timedelta(days=(local.weekday() - 4) % 7)).replace(
            hour=17, minute=0, second=0, microsecond=0
        )
        if cutoff > local:
            cutoff -= timedelta(days=7)
    if cutoff.tzinfo is None:
        raise ValueError("invalid_weekly_cutoff")
    cutoff = cutoff.astimezone(TIMEZONE)
    if (
        cutoff.weekday() != 4
        or (cutoff.hour, cutoff.minute, cutoff.second, cutoff.microsecond) != (17, 0, 0, 0)
        or cutoff > local
    ):
        raise ValueError("invalid_weekly_cutoff")
    end = cutoff.date()
    return {
        "schema_version": "healthlab-weekly-cycle-2",
        "stream_id": stream_id,
        "cycle_id": f"weekly-v2:{stream_id}:{end.isoformat()}",
        "cutoff": cutoff.isoformat(),
        "previous_cutoff": (cutoff - timedelta(days=7)).isoformat(),
        "timezone": "Asia/Ho_Chi_Minh",
        "capture_window": {
            "mindate": (end - timedelta(days=13)).isoformat(),
            "maxdate": end.isoformat(),
            "inclusive": True,
        },
        "reporting_window": {
            "mindate": (end - timedelta(days=6)).isoformat(),
            "maxdate": end.isoformat(),
            "inclusive": True,
        },
    }


def validate_cycle(value: dict[str, Any]) -> None:
    try:
        cutoff = datetime.fromisoformat(value["cutoff"])
        expected = cycle(cutoff, value["stream_id"], cutoff)
        if value != expected:
            raise ValueError("weekly_cycle_mismatch")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid_weekly_cycle") from exc


def validate_history(history: dict[str, Any], stream_id: str, expected_hash: str) -> set[str]:
    if set(history) != {"schema_version", "stream_id", "revision", "admissions"} or (
        history["schema_version"] != "healthlab-weekly-history-1"
        or history["stream_id"] != stream_id
        or not STREAM.fullmatch(stream_id)
        or type(history["revision"]) is not int
        or history["revision"] < 0
        or not isinstance(history["admissions"], list)
        or digest(history) != expected_hash
    ):
        raise ValueError("weekly_history_mismatch")
    consumed: set[str] = set()
    operations: set[str] = set()
    for admission in history["admissions"]:
        if set(admission) != {
            "operation_id",
            "round_id",
            "cycle_id",
            "dataset_id",
            "prepared_id",
            "document_ids",
        } or (
            not isinstance(admission["operation_id"], str)
            or admission["operation_id"] in operations
            or not isinstance(admission["cycle_id"], str)
            or not DIGEST.fullmatch(admission["dataset_id"])
            or not DIGEST.fullmatch(admission["prepared_id"])
            or not isinstance(admission["document_ids"], list)
            or any(not isinstance(i, str) or not i for i in admission["document_ids"])
            or admission["document_ids"] != sorted(set(admission["document_ids"]))
        ):
            raise ValueError("invalid_weekly_history")
        operations.add(admission["operation_id"])
        consumed.update(admission["document_ids"])
    if history["revision"] != len(history["admissions"]):
        raise ValueError("incomplete_weekly_history")
    return consumed


def withheld_reason(record: dict[str, Any]) -> str | None:
    """Why one article cannot be reviewed. The rest of the week continues without it."""
    from healthlab.editorial.contracts import MAX_BODY_CHARS

    body = record.get("body")
    if not body:
        return "body_missing"
    return "body_too_long" if len(body) > MAX_BODY_CHARS else None


def _fresh(
    capture: dict[str, Any], consumed: set[str], records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        r
        for r in records
        if r["document_id"] not in consumed
        and capture["mindate"]
        <= (r.get("selection_date") or r.get("publication_date") or "")
        <= capture["maxdate"]
    ]


def withheld(value: dict[str, Any], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """List fresh articles that eligibility left out, so an operator can see each one."""
    consumed = validate_history(
        value["history"], value["cycle"]["stream_id"], value["history_sha256"]
    )
    return [
        {
            "document_id": r["document_id"],
            "source_id": r.get("source_id"),
            "reason": reason,
            "characters": len(r.get("body") or ""),
        }
        for r in sorted(
            _fresh(value["cycle"]["capture_window"], consumed, records),
            key=lambda r: r["document_id"],
        )
        if (reason := withheld_reason(r))
    ]


def eligibility(
    cycle_value: dict[str, Any],
    history: dict[str, Any],
    history_sha256: str,
    dataset_id: str,
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    validate_cycle(cycle_value)
    consumed = validate_history(history, cycle_value["stream_id"], history_sha256)
    if not DIGEST.fullmatch(dataset_id) or len({r["document_id"] for r in records}) != len(records):
        raise ValueError("invalid_weekly_input")
    ids = sorted(
        r["document_id"]
        for r in _fresh(cycle_value["capture_window"], consumed, records)
        if withheld_reason(r) is None
    )
    return {
        "schema_version": "healthlab-weekly-eligibility-1",
        "cycle": cycle_value,
        "history": history,
        "history_sha256": history_sha256,
        "dataset_id": dataset_id,
        "document_ids": ids,
    }


def validate_eligibility(
    value: dict[str, Any], dataset_id: str, records: list[dict[str, Any]] | None = None
) -> None:
    if (
        set(value)
        != {"schema_version", "cycle", "history", "history_sha256", "dataset_id", "document_ids"}
        or value["schema_version"] != "healthlab-weekly-eligibility-1"
    ):
        raise ValueError("invalid_weekly_eligibility")
    validate_cycle(value["cycle"])
    consumed = validate_history(
        value["history"], value["cycle"]["stream_id"], value["history_sha256"]
    )
    ids = value["document_ids"]
    if (
        value["dataset_id"] != dataset_id
        or not DIGEST.fullmatch(dataset_id)
        or (
            not isinstance(ids, list)
            or any(not isinstance(i, str) or not i for i in ids)
            or ids != sorted(set(ids))
            or consumed.intersection(ids)
        )
    ):
        raise ValueError("weekly_eligibility_mismatch")
    if (
        records is not None
        and eligibility(
            value["cycle"], value["history"], value["history_sha256"], dataset_id, records
        )
        != value
    ):
        raise ValueError("weekly_membership_mismatch")


def article_context(value: dict[str, Any], row: dict[str, Any]) -> dict[str, Any]:
    """Absolute source attribution, never a manufactured event/publication timestamp."""
    publication = row.get("publication_date")
    selected = row.get("selection_date") or publication
    supplement = bool(
        (publication or selected)
        and (publication or selected) < value["cycle"]["reporting_window"]["mindate"]
    )
    return {
        "supplement": supplement,
        "label": "Bổ sung từ kỳ trước" if supplement else None,
        "publication_date": publication,
        "attribution": f"Theo bài đăng ngày {publication}" if publication else None,
    }
