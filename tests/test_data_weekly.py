from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import httpx
import pytest

from healthlab.common import JsonObject
from healthlab.data.weekly import find_friday_collection, run_friday, weekly_window
from healthlab.data.weekly_context import cycle
from healthlab.models import IngestionError
from healthlab.signal.cloud_storage import PostgresCollectionState
from healthlab.signal.contracts import Registry
from healthlab.signal.storage import CollectionStorage
from healthlab.store import RunStore
from tests.test_signal_discovery import source
from tests.test_weekly_stage2 import NOW


def test_weekly_window_is_anchored_to_the_last_completed_sunday():
    expected = date(2026, 11, 9), date(2026, 11, 22)
    assert weekly_window(date(2026, 11, 23)) == expected
    assert weekly_window(date(2026, 11, 25)) == expected
    assert weekly_window(date(2026, 11, 30), date(2026, 11, 22)) == expected
    with pytest.raises(ValueError, match="completed Sunday"):
        weekly_window(date(2026, 11, 22), date(2026, 11, 22))
    with pytest.raises(ValueError, match="completed Sunday"):
        weekly_window(date(2026, 11, 25), date(2026, 11, 21))


class StoredWeeklyState(PostgresCollectionState):
    def __init__(self, runs: list[JsonObject], *, busy: bool) -> None:
        self.runs = {run["run_id"]: run for run in runs}
        self.busy = busy
        self.locked = False

    @contextmanager
    def runner_lock(self) -> Iterator[None]:
        if self.busy:
            raise IngestionError("collection_busy", "Synthetic writer holds the lock")
        self.locked = True
        try:
            yield
        finally:
            self.locked = False

    def list_runs(self, mode: str) -> list[str]:
        assert self.locked
        return [run_id for run_id, run in self.runs.items() if run["mode"] == mode]

    def load(self, run_id: str) -> JsonObject:
        assert self.locked
        return self.runs[run_id]


def stored_weekly_storage(
    path: Path,
    registry: Registry,
    context: JsonObject,
    *,
    collection_status: str | None,
    dataset_status: str | None = None,
    busy: bool = False,
) -> CollectionStorage:
    runs = []
    if collection_status is not None:
        window = context["capture_window"]
        runs.append(
            {
                "run_id": "a" * 32,
                "mode": "signal_collection",
                "operation_id": context["cycle_id"],
                "question": {"mindate": window["mindate"], "maxdate": window["maxdate"]},
                "registry": registry.model_dump(),
                "status": collection_status,
            }
        )
    if dataset_status is not None:
        runs.append(
            {
                "run_id": "b" * 32,
                "mode": "signal_dataset",
                "collection_id": "a" * 32,
                "status": "completed",
                "dataset_sha256": "d" * 64,
                "dataset_status": dataset_status,
            }
        )
    return CollectionStorage(RunStore(path), StoredWeeklyState(runs, busy=busy))


@pytest.mark.parametrize(
    ("collection_status", "dataset_status", "busy", "expected"),
    [
        (None, None, False, None),
        ("running", None, False, {"status": "running"}),
        ("running", None, True, {"status": "busy"}),
        (
            "completed",
            None,
            False,
            {"status": "collected_without_dataset", "collection_id": "a" * 32},
        ),
        (
            "completed",
            "ready",
            False,
            {
                "dataset_id": "d" * 64,
                "status": "ready",
                "collection_id": "a" * 32,
                "window": {"mindate": "2026-11-28", "maxdate": "2026-12-11"},
                "reused": True,
            },
        ),
    ],
)
def test_find_friday_collection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    collection_status: str | None,
    dataset_status: str | None,
    busy: bool,
    expected: JsonObject | None,
) -> None:
    def forbid_send(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Stored collection lookup attempted HTTP")

    monkeypatch.setattr(httpx.Client, "send", forbid_send)
    registry = Registry(schema_version="signal-registry-3", sources=[source()])
    stream = "synthetic-weekly"
    context = cycle(NOW, stream)
    storage = stored_weekly_storage(
        tmp_path,
        registry,
        context,
        collection_status=collection_status,
        dataset_status=dataset_status,
        busy=busy,
    )
    assert find_friday_collection(storage, registry, now=NOW, stream_id=stream) == expected
    if expected is not None and expected["status"] == "ready":
        with httpx.Client() as client:
            assert run_friday(storage, registry, now=NOW, stream_id=stream, client=client) == {
                **expected,
                "weekly_cycle": context,
            }


def test_find_friday_collection_rejects_registry_conflict(tmp_path: Path) -> None:
    registry = Registry(schema_version="signal-registry-3", sources=[source()])
    stream = "synthetic-weekly"
    storage = stored_weekly_storage(
        tmp_path,
        registry,
        cycle(NOW, stream),
        collection_status="completed",
        dataset_status="ready",
    )
    changed = Registry(
        schema_version="signal-registry-3", sources=[source(organization="Different source")]
    )
    with pytest.raises(IngestionError) as conflict:
        find_friday_collection(storage, changed, now=NOW, stream_id=stream)
    assert conflict.value.code == "weekly_lineage"


def test_named_repair_replaces_only_its_own_cycle_and_never_collects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbid_send(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Repair lookup attempted HTTP")

    monkeypatch.setattr(httpx.Client, "send", forbid_send)
    registry = Registry(schema_version="signal-registry-3", sources=[source()])
    stream = "synthetic-weekly"
    context = cycle(NOW, stream)
    repair = f"repair:{context['cycle_id']}:who-1"

    def stored(name: str, status: str | None) -> CollectionStorage:
        return stored_weekly_storage(
            tmp_path / name,
            registry,
            {**context, "cycle_id": repair},
            collection_status=status,
            dataset_status="ready" if status == "completed" else None,
        )

    ready = stored("ready", "completed")
    # The original lookup does not see the repair unless the operator names it.
    assert find_friday_collection(ready, registry, now=NOW, stream_id=stream) is None
    found = find_friday_collection(
        ready, registry, now=NOW, stream_id=stream, collection_operation=repair
    )
    assert found is not None and found["status"] == "ready"
    used = run_friday(ready, registry, now=NOW, stream_id=stream, collection_operation=repair)
    assert used == {**found, "weekly_cycle": context}
    for storage, operation in (
        (stored("missing", None), repair),
        (stored("running", "running"), repair),
        (ready, context["cycle_id"]),
        (ready, "repair:weekly-v2:synthetic-weekly:2020-01-03:who-1"),
        (ready, f"{repair}:extra"),
        (ready, f"repair:{context['cycle_id']}:"),
    ):
        with pytest.raises(IngestionError) as refused:
            run_friday(storage, registry, now=NOW, stream_id=stream, collection_operation=operation)
        assert refused.value.code == "weekly_lineage"


def test_cloud_registry_only_disables_moh_portal() -> None:
    config = Path(__file__).resolve().parents[1] / "config"
    main_bytes = (config / "signal_sources.json").read_bytes()
    cloud_bytes = (config / "signal_sources_cloud.json").read_bytes()
    main = Registry.model_validate_json(main_bytes)
    cloud = Registry.model_validate_json(cloud_bytes)
    assert [source.source_id for source in cloud.sources if not source.enabled] == ["moh_portal"]
    next(source for source in main.sources if source.source_id == "moh_portal").enabled = False
    assert cloud == main
    assert cloud_bytes == main_bytes.replace(b'"enabled": true', b'"enabled": false', 1)


def test_weekly_cli_busy_json_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json
    import sys

    from healthlab.data import weekly

    def forbid_send(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Busy collection attempted HTTP")

    monkeypatch.setattr(httpx.Client, "send", forbid_send)
    registry = Registry(schema_version="signal-registry-3", sources=[source()])
    stream = "synthetic-weekly"
    storage = stored_weekly_storage(
        tmp_path, registry, cycle(NOW, stream), collection_status=None, busy=True
    )
    config = tmp_path / "registry.json"
    config.write_text(registry.model_dump_json())
    monkeypatch.setattr(weekly, "storage_from_config", lambda _: storage)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "weekly",
            "--storage-config",
            str(tmp_path / "unused-storage.json"),
            "--registry",
            str(config),
            "--stream",
            stream,
        ],
    )
    assert (weekly.main(), json.loads(capsys.readouterr().out)) == (
        1,
        {"status": "failed", "error_code": "collection_busy"},
    )
