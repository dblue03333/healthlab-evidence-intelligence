"""Collect one reporting week on a shared GCS/PostgreSQL staging store."""

import argparse
import json
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from healthlab.common import JsonObject, configure_logging
from healthlab.data.datasets import build_dataset
from healthlab.data.pilot import TIMEZONE
from healthlab.data.weekly_context import cycle
from healthlab.models import IngestionError
from healthlab.signal.cloud_storage import PostgresCollectionState, storage_from_config
from healthlab.signal.collection import collect, resume_collection
from healthlab.signal.contracts import Registry
from healthlab.signal.storage import CollectionStorage

logger = logging.getLogger(__name__)


def weekly_window(today: date, week_ending: date | None = None) -> tuple[date, date]:
    end = week_ending or (today - timedelta(days=today.weekday() + 1))
    if end.weekday() != 6 or end >= today:
        raise ValueError("Reporting week must end on a completed Sunday")
    return end - timedelta(days=13), end


def run_weekly(
    storage: CollectionStorage,
    registry: Registry,
    *,
    today: date,
    week_ending: date | None = None,
    client: httpx.Client | None = None,
) -> JsonObject:
    start, end = weekly_window(today, week_ending)
    return _run_window(storage, registry, start, end, f"weekly-v1:{end.isoformat()}", client)


def run_friday(
    storage: CollectionStorage,
    registry: Registry,
    *,
    now: datetime,
    stream_id: str,
    cutoff: datetime | None = None,
    client: httpx.Client | None = None,
    collection_operation: str | None = None,
) -> JsonObject:
    context = cycle(now, stream_id, cutoff)
    window = context["capture_window"]
    result = _run_window(
        storage,
        registry,
        date.fromisoformat(window["mindate"]),
        date.fromisoformat(window["maxdate"]),
        _collection_operation(context["cycle_id"], collection_operation),
        client,
        reuse_only=collection_operation is not None,
    )
    return {**result, "weekly_cycle": context}


def find_friday_collection(
    storage: CollectionStorage,
    registry: Registry,
    *,
    now: datetime,
    stream_id: str,
    cutoff: datetime | None = None,
    collection_operation: str | None = None,
) -> JsonObject | None:
    """Look up a stored Friday collection and its dataset without collecting."""
    context = cycle(now, stream_id, cutoff)
    window = context["capture_window"]
    operation = _collection_operation(context["cycle_id"], collection_operation)
    question = {"mindate": window["mindate"], "maxdate": window["maxdate"]}
    state = storage.state
    if not isinstance(state, PostgresCollectionState):
        raise ValueError("Weekly cloud collection requires PostgreSQL state")
    try:
        with state.runner_lock():
            collection = _matching_collection(storage, registry, question, operation)
            if collection is None:
                return None
            if collection["status"] == "running":
                return {"status": "running"}
            collection_id = collection["run_id"]
            return _completed_dataset_summary(storage, collection_id, question) or {
                "status": "collected_without_dataset",
                "collection_id": collection_id,
            }
    except IngestionError as exc:
        # The nonblocking runner lock is unavailable while a writer holds it.
        if exc.code == "collection_busy":
            return {"status": "busy"}
        raise


def _collection_operation(cycle_id: str, override: str | None) -> str:
    """Use the cycle's own collection, or one repair of that same cycle named by an operator."""
    if override is None:
        return cycle_id
    if not re.fullmatch(re.escape(f"repair:{cycle_id}:") + r"[a-z0-9][a-z0-9-]{0,63}", override):
        raise IngestionError("weekly_lineage", "Repair does not belong to this weekly cycle")
    return override


def _matching_collection(
    storage: CollectionStorage, registry: Registry, question: JsonObject, operation: str
) -> JsonObject | None:
    collections = (storage.load(run_id) for run_id in storage.state.list_runs("signal_collection"))
    matches = [run for run in collections if run.get("operation_id") == operation]
    if len(matches) > 1 or (
        matches
        and (matches[0]["question"] != question or matches[0]["registry"] != registry.model_dump())
    ):
        raise IngestionError("weekly_lineage", "Stored weekly collection lineage differs")
    return matches[0] if matches else None


def _completed_dataset_summary(
    storage: CollectionStorage, collection_id: str, question: JsonObject
) -> JsonObject | None:
    for dataset_run_id in storage.state.list_runs("signal_dataset"):
        dataset = storage.load(dataset_run_id)
        if dataset.get("collection_id") == collection_id and dataset["status"] == "completed":
            return {
                "dataset_id": dataset["dataset_sha256"],
                "status": dataset["dataset_status"],
                "collection_id": collection_id,
                "window": question,
                "reused": True,
            }
    return None


def _run_window(
    storage: CollectionStorage,
    registry: Registry,
    start: date,
    end: date,
    operation: str,
    client: httpx.Client | None,
    *,
    reuse_only: bool = False,
) -> JsonObject:
    state = storage.state
    if not isinstance(state, PostgresCollectionState):
        raise ValueError("Weekly cloud collection requires PostgreSQL state")
    enabled = [source for source in registry.sources if source.enabled]
    if not enabled or any(source.kind != "html" for source in enabled):
        raise ValueError("Weekly collection requires enabled HTML/API sources")
    question = {"mindate": start.isoformat(), "maxdate": end.isoformat()}
    with state.runner_lock():
        collection = _matching_collection(storage, registry, question, operation)
        if reuse_only and (collection is None or collection["status"] == "running"):
            raise IngestionError("weekly_lineage", "The named repair is not a finished collection")
        if collection is not None:
            if collection["status"] == "running":
                logger.info("Resuming weekly collection %s", collection["run_id"])
                collection = resume_collection(storage, collection["run_id"], rss_client=client)
        else:
            logger.info("Starting weekly collection for %s through %s", start, end)
            collection = collect(
                storage,
                registry,
                mindate=start,
                maxdate=end,
                rss_client=client,
                remember_candidates=True,
                operation_id=operation,
            )
        collection_id = collection["run_id"]
        result = _completed_dataset_summary(storage, collection_id, question)
        if result is not None:
            return result
        return {
            **build_dataset(storage, collection_id),
            "collection_id": collection_id,
            "reused": False,
        }


def main() -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--storage-config", required=True, type=Path)
    parser.add_argument("--registry", type=Path, default=Path("config/signal_sources.json"))
    parser.add_argument("--week-ending", type=date.fromisoformat, help="Legacy Sunday/v1 only")
    parser.add_argument("--stream", help="Stable named weekly-v2 stream")
    parser.add_argument(
        "--cutoff", type=datetime.fromisoformat, help="Explicit timezone-aware Friday retry"
    )
    args = parser.parse_args()
    try:
        if args.stream:
            if args.week_ending:
                raise ValueError("Cannot mix Sunday and Friday contracts")
            result = run_friday(
                storage_from_config(args.storage_config),
                Registry.model_validate_json(args.registry.read_bytes()),
                now=datetime.now(ZoneInfo(TIMEZONE)),
                stream_id=args.stream,
                cutoff=args.cutoff,
            )
        else:
            if args.cutoff:
                raise ValueError("Friday cutoff requires named stream")
            result = run_weekly(
                storage_from_config(args.storage_config),
                Registry.model_validate_json(args.registry.read_bytes()),
                today=datetime.now(ZoneInfo(TIMEZONE)).date(),
                week_ending=args.week_ending,
            )
    except (IngestionError, OSError, ValueError, KeyError, TypeError) as exc:
        code = exc.code if isinstance(exc, IngestionError) else "weekly_configuration_or_io"
        logger.error("Weekly collector stopped (%s)", code)
        result = {"status": "failed", "error_code": code}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "ready" else 1


if __name__ == "__main__":
    raise SystemExit(main())
