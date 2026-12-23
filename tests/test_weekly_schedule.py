"""Offline tests for weekly request generation and stream selection."""

import json
import stat
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TypedDict
from unittest.mock import Mock

import pytest

from healthlab.common import JsonObject
from healthlab.data import orchestration_runtime, weekly_schedule
from healthlab.data.orchestration import validate_request
from healthlab.data.orchestration_journal import OrchestrationError
from healthlab.data.weekly_context import cycle, digest
from healthlab.signal.contracts import Registry
from scripts.stage3_context import create_context
from tests.test_data_weekly import stored_weekly_storage
from tests.test_orchestration_offline import write_validation_request
from tests.test_signal_discovery import source

CUTOFF = datetime.fromisoformat("2026-12-04T17:00:00+07:00")
NOW = datetime.fromisoformat("2026-12-05T10:00:00+07:00")
STREAMS = {"main": "synthetic-main", "fallback": "synthetic-fallback"}
WAITING = {"status": "waiting", "error_code": "orchestration_collection_missing"}
OK = {"status": "validated_only"}
BLOCKED = {"status": "blocked", "error_code": "orchestration_configuration_conflict"}


class SchedulePaths(TypedDict):
    worker_root: Path
    storage_config: Path
    registries: dict[str, Path]


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz: object = None) -> datetime:
        assert str(tz) == "Asia/Ho_Chi_Minh"
        return NOW


@pytest.fixture
def paths(tmp_path: Path) -> SchedulePaths:
    worker = tmp_path / "worker"
    for rel in (
        "cloud/prepare_review.py",
        "scripts/weekly-admin.mjs",
        "worker/fixture.ts",
        "package.json",
        "package-lock.json",
    ):
        path = worker / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    storage = tmp_path / "storage.json"
    storage.write_text("{}", encoding="utf-8")
    registries = {}
    for role in STREAMS:
        path = tmp_path / f"{role}.json"
        registry = Registry(schema_version="signal-registry-3", sources=[source(source_id=role)])
        path.write_text(registry.model_dump_json(), encoding="utf-8")
        registries[role] = path
    return {"worker_root": worker, "storage_config": storage, "registries": registries}


@pytest.fixture
def template(tmp_path: Path, paths: SchedulePaths) -> JsonObject:
    request = json.loads(
        write_validation_request(
            tmp_path,
            paths["registries"]["main"],
            paths["storage_config"],
            "a" * 64,
            {"synthetic": True},
        ).read_bytes()
    )
    return {
        "schema_version": "healthlab-weekly-request-template-1",
        "streams": STREAMS.copy(),
        "opens_after_minutes": 60,
        "fallback_after_minutes": 120,
        "due_after_minutes": 1440,
        "seed": request["seed"],
        "policy": {k: request["policy"][k] for k in ("policy_version", "definition")},
        "source_config_sha256": {STREAMS["main"]: "b" * 64, STREAMS["fallback"]: "c" * 64},
        **{
            key: request[key]
            for key in (
                "reviewers",
                "sample_size",
                "main_provider",
                "recall_provider",
                "limits",
                "pricing",
                "package_sha256",
            )
        },
    }


def cli_args(command: str, template_path: Path, paths: SchedulePaths) -> list[str]:
    return [
        command,
        "--template",
        str(template_path),
        "--worker-root",
        str(paths["worker_root"]),
        "--storage-config",
        str(paths["storage_config"]),
        "--main-registry",
        str(paths["registries"]["main"]),
        "--fallback-registry",
        str(paths["registries"]["fallback"]),
    ]


def test_load_template_preserves_operator_values(template: JsonObject) -> None:
    assert weekly_schedule.load_template(template) == template


@pytest.mark.parametrize(
    "changes",
    [
        {"extra": True},
        {"schema_version": "wrong"},
        {"opens_after_minutes": -1},
        {"fallback_after_minutes": True},
        {"due_after_minutes": 120},
        {"opens_after_minutes": 1440},
        {"streams": {"main": "same", "fallback": "same"}},
        {"streams": {"main": "invalid stream", "fallback": "fallback"}},
        {"seed": "too-short"},
        {"policy": {"policy_version": "test", "definition": "not-an-object"}},
        {"package_sha256": "A" * 64},
        {"source_config_sha256": {STREAMS["main"]: "b" * 64}},
        {"source_config_sha256": {STREAMS["main"]: "b" * 64, STREAMS["fallback"]: "g" * 64}},
    ],
)
def test_load_template_rejects_invalid_values(template: JsonObject, changes: JsonObject) -> None:
    with pytest.raises(OrchestrationError, match="^schedule_template_invalid$"):
        weekly_schedule.load_template({**template, **changes})


def test_load_template_rejects_missing_key(template: JsonObject) -> None:
    del template["reviewers"]
    with pytest.raises(OrchestrationError, match="^schedule_template_invalid$"):
        weekly_schedule.load_template(template)


def test_build_request_uses_weekly_dates_seed_and_operator_pins(template: JsonObject) -> None:
    main = weekly_schedule.build_request(
        weekly_schedule.load_template(template), now=NOW, role="main"
    )
    assert validate_request(main, NOW) == main
    assert main["cutoff"] == "2026-12-04T17:00:00+07:00"
    assert main["opens_at"] == "2026-12-04T18:00:00+07:00"
    assert main["due_at"] == "2026-12-05T17:00:00+07:00"
    assert main["seed"] == digest([template["seed"], "weekly-v2:synthetic-main:2026-12-04"])
    assert main["policy"] == {
        **template["policy"],
        "sha256": digest(template["policy"]["definition"]),
    }
    assert main["package_sha256"] == template["package_sha256"]
    assert main["source_config_sha256"] == template["source_config_sha256"][STREAMS["main"]]
    same_week = weekly_schedule.build_request(template, now=NOW + timedelta(hours=1), role="main")
    next_week = weekly_schedule.build_request(template, now=NOW + timedelta(days=7), role="main")
    fallback = weekly_schedule.build_request(template, now=NOW, role="fallback")
    assert main == same_week
    assert len({request["seed"] for request in (main, next_week, fallback)}) == 3
    assert fallback["source_config_sha256"] == template["source_config_sha256"][STREAMS["fallback"]]


def test_build_request_validates_passthrough_fields(template: JsonObject) -> None:
    template["sample_size"] = 100
    with pytest.raises(OrchestrationError, match="^orchestration_request_invalid$"):
        weekly_schedule.build_request(weekly_schedule.load_template(template), now=NOW, role="main")


def test_pins_cli_and_runtime_agree(
    template: JsonObject,
    paths: SchedulePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(orchestration_runtime, "datetime", FixedDatetime)
    names_only = tmp_path / "names.json"
    names_only.write_text(json.dumps({"streams": STREAMS}), encoding="utf-8")
    assert weekly_schedule.main(cli_args("pins", names_only, paths)) == 0
    pins = json.loads(capsys.readouterr().out)
    assert pins == weekly_schedule.compute_pins(
        paths["worker_root"],
        paths["storage_config"],
        {stream: paths["registries"][role] for role, stream in STREAMS.items()},
    )
    assert set(pins["source_config_sha256"]) == set(STREAMS.values())
    assert len(set(pins["source_config_sha256"].values())) == 2
    for role, registry in paths["registries"].items():
        request = weekly_schedule.build_request(
            weekly_schedule.load_template({**template, **pins}), now=NOW, role=role
        )
        path = tmp_path / f"{role}-request.json"
        path.write_text(json.dumps(request), encoding="utf-8")
        assert (
            orchestration_runtime.main(
                [
                    "--request",
                    str(path),
                    "--registry",
                    str(registry),
                    "--worker-root",
                    str(paths["worker_root"]),
                    "--storage-config",
                    str(paths["storage_config"]),
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out) == {
            "status": "validated_only",
            "package_sha256": pins["package_sha256"],
        }


@pytest.mark.parametrize("minutes", [1440, 1441])
def test_outside_window_never_touches_storage_or_runtime(
    template: JsonObject, paths: SchedulePaths, monkeypatch: pytest.MonkeyPatch, minutes: int
) -> None:
    storage, probe, runtime = Mock(), Mock(), Mock()
    monkeypatch.setattr(weekly_schedule, "storage_from_config", storage)
    monkeypatch.setattr(weekly_schedule.weekly, "find_friday_collection", probe)
    assert weekly_schedule.run_schedule(
        template, now=CUTOFF + timedelta(minutes=minutes), execute=True, runtime=runtime, **paths
    ) == ({"status": "idle", "reason": "outside_review_window"}, 0)
    storage.assert_not_called()
    probe.assert_not_called()
    runtime.assert_not_called()


@pytest.mark.parametrize(
    ("minutes", "existing", "execute", "roles", "responses"),
    [
        pytest.param(60, True, False, ("fallback",), [(OK, 0)], id="fallback-exists"),
        pytest.param(119, False, False, ("main",), [(WAITING, 3)], id="main-waiting"),
        pytest.param(
            120, False, True, ("main", "fallback"), [(WAITING, 3), (OK, 0)], id="at-fallback"
        ),
        pytest.param(
            121, False, False, ("main", "fallback"), [(WAITING, 3), (OK, 0)], id="after-fallback"
        ),
        pytest.param(
            121,
            False,
            True,
            ("main",),
            [({"status": "waiting", "error_code": "orchestration_collection_not_ready"}, 3)],
            id="no-partial-fallback",
        ),
        pytest.param(121, False, True, ("main",), [(OK, 0)], id="main-ok"),
        pytest.param(121, False, False, ("main",), [(BLOCKED, 1)], id="main-blocked"),
    ],
)
def test_schedule_decision_table(
    template: JsonObject,
    paths: SchedulePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    minutes: int,
    existing: bool,
    execute: bool,
    roles: tuple[str, ...],
    responses: list[tuple[JsonObject, int]],
) -> None:
    now = CUTOFF + timedelta(minutes=minutes)
    registry = Registry.model_validate_json(paths["registries"]["fallback"].read_bytes())
    storage = stored_weekly_storage(
        tmp_path / "stored",
        registry,
        cycle(now, STREAMS["fallback"]),
        collection_status="completed" if existing else None,
    )
    storage_factory = Mock(return_value=storage)
    probe = Mock(wraps=weekly_schedule.weekly.find_friday_collection)
    monkeypatch.setattr(weekly_schedule, "storage_from_config", storage_factory)
    monkeypatch.setattr(weekly_schedule.weekly, "find_friday_collection", probe)
    request_paths = []

    def runtime(argv: list[str]) -> int:
        index = len(request_paths)
        role = roles[index]
        path = Path(argv[1])
        assert argv[0] == "--request"
        assert argv[2:] == [
            "--worker-root",
            str(paths["worker_root"]),
            "--storage-config",
            str(paths["storage_config"]),
            "--registry",
            str(paths["registries"][role]),
            *(["--reuse-only"] if role == "main" else []),
            *(
                [
                    "--execute",
                    "--alternate-stream",
                    STREAMS["fallback" if role == "main" else "main"],
                ]
                if execute
                else []
            ),
        ]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert json.loads(path.read_bytes()) == weekly_schedule.build_request(
            template, now=now, role=role
        )
        request_paths.append(path)
        result, code = responses[index]
        print(json.dumps(result))
        return code

    result, code = responses[-1]
    assert weekly_schedule.run_schedule(
        template, now=now, execute=execute, runtime=runtime, **paths
    ) == (
        {
            "status": result["status"],
            "role": roles[-1],
            "stream": STREAMS[roles[-1]],
            "result": result,
        },
        code,
    )
    storage_factory.assert_called_once_with(paths["storage_config"])
    probe.assert_called_once_with(
        storage, registry, now=now, stream_id=STREAMS["fallback"], cutoff=CUTOFF
    )
    assert len(request_paths) == len(roles)
    assert all(not path.exists() and not path.parent.exists() for path in request_paths)


@pytest.mark.parametrize(
    ("runtime_output", "expected", "exit_code"),
    [
        (
            json.dumps(OK),
            {"status": OK["status"], "role": "main", "stream": STREAMS["main"], "result": OK},
            0,
        ),
        (
            "synthetic-secret@example.test",
            {"status": "blocked", "error_code": "schedule_runtime_output_invalid"},
            1,
        ),
        (
            '{"status":"ok"}\n{"status":"ok"}',
            {"status": "blocked", "error_code": "schedule_runtime_output_invalid"},
            1,
        ),
        ("[]", {"status": "blocked", "error_code": "schedule_runtime_output_invalid"}, 1),
        (
            '{"status":"ok","value":NaN}',
            {"status": "blocked", "error_code": "schedule_runtime_output_invalid"},
            1,
        ),
    ],
)
def test_cli_run_prints_exactly_one_json_line(
    template: JsonObject,
    paths: SchedulePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    runtime_output: str,
    expected: JsonObject,
    exit_code: int,
) -> None:
    def runtime(_argv: list[str]) -> int:
        print(runtime_output)
        return 0

    path = tmp_path / "template.json"
    path.write_text(json.dumps(template), encoding="utf-8")
    monkeypatch.setattr(weekly_schedule, "datetime", FixedDatetime)
    monkeypatch.setattr(weekly_schedule, "storage_from_config", Mock())
    monkeypatch.setattr(weekly_schedule.weekly, "find_friday_collection", Mock(return_value=None))
    monkeypatch.setattr(
        weekly_schedule, "run_schedule", partial(weekly_schedule.run_schedule, runtime=runtime)
    )
    assert weekly_schedule.main(cli_args("run", path, paths)) == exit_code
    captured = capsys.readouterr()
    assert [json.loads(line) for line in captured.out.splitlines()] == [expected]
    assert "synthetic-secret@example.test" not in captured.err


@pytest.mark.parametrize("valid_template", [True, False])
def test_cli_run_errors_are_sanitized(
    template: JsonObject,
    paths: SchedulePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    valid_template: bool,
) -> None:
    path = tmp_path / "template.json"
    path.write_text(json.dumps(template if valid_template else {}), encoding="utf-8")
    monkeypatch.setattr(weekly_schedule, "datetime", FixedDatetime)
    reviewer = template["reviewers"][0]
    monkeypatch.setattr(
        weekly_schedule, "storage_from_config", Mock(side_effect=RuntimeError(reviewer))
    )
    assert weekly_schedule.main(cli_args("run", path, paths)) == 1
    captured = capsys.readouterr()
    assert [json.loads(line) for line in captured.out.splitlines()] == [
        {
            "status": "blocked",
            "error_code": "schedule_failed" if valid_template else "schedule_template_invalid",
        }
    ]
    assert reviewer not in captured.err


def test_stage3_context_copies_cloud_registry(paths: SchedulePaths, tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "context"
    manifest = create_context(root, paths["worker_root"], output, {})
    path = "pipeline/config/signal_sources_cloud.json"
    assert path in manifest["files"]
    assert (output / path).read_bytes() == (root / "config/signal_sources_cloud.json").read_bytes()


def test_busy_collector_after_handoff_cannot_start_fallback(
    template: JsonObject, paths: SchedulePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = CUTOFF + timedelta(minutes=121)
    registry = Registry.model_validate_json(paths["registries"]["fallback"].read_bytes())
    storage = stored_weekly_storage(
        tmp_path / "busy",
        registry,
        cycle(now, STREAMS["fallback"]),
        collection_status=None,
        busy=True,
    )
    monkeypatch.setattr(weekly_schedule, "storage_from_config", lambda _: storage)
    runtime = Mock()
    assert weekly_schedule.run_schedule(
        template, now=now, execute=True, runtime=runtime, **paths
    ) == ({"status": "waiting", "error_code": "collection_busy"}, 3)
    runtime.assert_not_called()


@pytest.mark.parametrize(
    ("result", "code", "exit_code"),
    [
        ({"status": "waiting", "error_code": "collection_busy"}, 3, 0),
        ({"status": "waiting", "error_code": "collection_busy"}, 1, 1),
        ({"status": "blocked", "error_code": "orchestration_busy"}, 3, 3),
        ({"status": "blocked", "error_code": "schedule_failed"}, 1, 1),
    ],
)
def test_only_waiting_is_a_quiet_exit(
    template: JsonObject,
    paths: SchedulePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result: JsonObject,
    code: int,
    exit_code: int,
) -> None:
    path = tmp_path / "template.json"
    path.write_text(json.dumps(template), encoding="utf-8")
    monkeypatch.setattr(weekly_schedule, "run_schedule", lambda *a, **kw: (result, code))
    assert weekly_schedule.main(cli_args("run", path, paths)) == exit_code
    assert json.loads(capsys.readouterr().out) == result
