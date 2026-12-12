"""Validate the Mac launcher with synthetic subprocesses and offline plist rendering."""

import json
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.mac import weekly_canary as launcher

ROOT = Path(__file__).resolve().parents[1]
SENTINEL = "https://synthetic.invalid/private-launcher-sentinel"


@pytest.fixture
def deployment(tmp_path):
    checkout = tmp_path / "pinned checkout & tools"
    (checkout / launcher.LAUNCHER.parent).mkdir(parents=True)
    (checkout / launcher.REGISTRY.parent).mkdir()
    (checkout / launcher.REGISTRY).write_text("{}")
    shutil.copyfile(ROOT / launcher.LAUNCHER, checkout / launcher.LAUNCHER)
    template = launcher.LAUNCHER.with_name(f"{launcher.LABEL}.plist.template")
    shutil.copyfile(ROOT / template, checkout / template)
    log_dir = tmp_path / "private logs & output"
    log_dir.mkdir(mode=0o700)
    python = Path(sys.executable)
    cfg = tmp_path / "canary config.json"
    cfg.write_text(
        json.dumps({"checkout": str(checkout), "python": str(python), "log_dir": str(log_dir)})
    )
    cfg.chmod(0o600)
    return launcher.Config(checkout, python, log_dir), cfg


def _child_result(code):
    return {
        "canary_version": "source-canary-1",
        "checked_at": "2026-12-09T02:00:00+00:00",
        "window": {"mindate": "2026-12-02", "maxdate": "2026-12-09"},
        "status": "gap" if code == 1 else "ok",
        "fingerprint_changed": code in (1, 3),
        "sources": [
            {
                "source_id": "who_ageing",
                "status": "gap" if code == 1 else "ok",
                "gap_codes": ["who_ageing_widget_invalid"] if code == 1 else [],
                "counts": {
                    "candidates": 0,
                    "in_window_candidates": 0,
                    "discovered_links": 0,
                    "listing_pages": 2,
                    "failed_pages": int(code == 1),
                },
                "fingerprint": {
                    "sha256": "1" * 64,
                    "baseline_sha256": "0" * 64,
                    "changed": code in (1, 3),
                    "changed_parts": ["who_ageing.widget_declaration"] if code in (1, 3) else [],
                },
            }
        ],
    }


@pytest.mark.parametrize(("code", "status"), [(0, "ok"), (1, "gap"), (3, "changed")])
def test_launch_uses_pinned_environment_and_private_logs(deployment, monkeypatch, code, status):
    config, cfg = deployment
    alerts = []
    child_result = _child_result(code)
    monkeypatch.setenv("HEALTHLAB_SIGNAL_DATABASE_URL", SENTINEL)
    monkeypatch.setenv("PYTHONPATH", SENTINEL)

    def runner(args, **kwargs):
        assert args == [
            str(config.python),
            "-I",
            "-B",
            "-m",
            "healthlab.signal",
            "source-canary",
            "--registry",
            str(config.checkout / launcher.REGISTRY),
            "--state",
            str(config.log_dir / "state.json"),
        ]
        assert kwargs["cwd"] == config.checkout
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin"}
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["capture_output"] is True
        return subprocess.CompletedProcess(
            args,
            code,
            json.dumps(child_result).encode(),
            (
                b"2026-12-09 09:00:00,000 WARNING healthlab.signal.source_canary: "
                b"source_id=who_ageing code=who_ageing_widget_invalid error_type=None\n"
                if code == 1
                else b""
            ),
        )

    assert launcher.main(["--config", str(cfg)], runner=runner, notify=alerts.append) == code
    assert alerts == ([] if code == 0 else [status])
    receipt = json.loads((config.log_dir / launcher.RECEIPT).read_bytes())
    assert receipt == {
        "status": status,
        "exit_code": code,
        "changed_source_ids": ["who_ageing"] if code in (1, 3) else [],
        "gap_codes": {"who_ageing": ["who_ageing_widget_invalid"]} if code == 1 else {},
    }
    assert json.loads((config.log_dir / launcher.RESULT_LOG).read_bytes()) == child_result
    diagnostics = (config.log_dir / launcher.DIAGNOSTICS_LOG).read_text()
    assert ("who_ageing_widget_invalid" in diagnostics) is (code == 1)
    for name in (launcher.RECEIPT, launcher.RESULT_LOG, launcher.DIAGNOSTICS_LOG):
        artifact = config.log_dir / name
        assert stat.S_IMODE(artifact.stat().st_mode) == 0o600
        assert SENTINEL not in artifact.read_text()


@pytest.mark.parametrize(
    "defect", ["bad_output", "unexpected_exit", "spawn_error", "unexpected_fields"]
)
def test_launcher_sanitizes_child_failure_and_notifies(deployment, defect):
    config, cfg = deployment
    alerts = []

    def runner(args, **kwargs):
        if defect == "spawn_error":
            raise OSError(SENTINEL)
        result = _child_result(0)
        result["sources"][0]["title"] = SENTINEL
        return subprocess.CompletedProcess(
            args,
            7 if defect == "unexpected_exit" else 0,
            SENTINEL.encode() if defect == "bad_output" else json.dumps(result).encode(),
            SENTINEL.encode(),
        )

    assert launcher.main(["--config", str(cfg)], runner=runner, notify=alerts.append) == 1
    receipt = json.loads((config.log_dir / launcher.RECEIPT).read_bytes())
    assert receipt == {
        "status": "error",
        "exit_code": 1,
        "changed_source_ids": [],
        "gap_codes": {},
        "error_code": "canary_child_failed",
    }
    assert alerts == ["error"]
    assert (config.log_dir / launcher.RESULT_LOG).read_text() == ""
    diagnostics = (config.log_dir / launcher.DIAGNOSTICS_LOG).read_text()
    assert "canary_child_failed" in diagnostics
    assert SENTINEL not in diagnostics


def test_notification_failure_preserves_result(deployment):
    config, cfg = deployment

    def runner(args, **kwargs):
        return subprocess.CompletedProcess(args, 3, json.dumps(_child_result(3)).encode(), b"")

    def notify(_status):
        raise OSError(SENTINEL)

    assert launcher.main(["--config", str(cfg)], runner=runner, notify=notify) == 3
    diagnostics = (config.log_dir / launcher.DIAGNOSTICS_LOG).read_text()
    assert diagnostics == "code=canary_notification_failed\n"
    assert json.loads((config.log_dir / launcher.RECEIPT).read_bytes())["exit_code"] == 3


@pytest.mark.parametrize("had_state", [True, False])
def test_receipt_failure_keeps_old_baseline(deployment, monkeypatch, had_state):
    config, cfg = deployment
    state = config.log_dir / launcher.STATE
    alerts = []
    if had_state:
        state.write_text('{"synthetic": "old baseline"}\n')
        state.chmod(0o600)

    def runner(args, **kwargs):
        state.write_text('{"synthetic": "new baseline"}\n')
        state.chmod(0o600)
        return subprocess.CompletedProcess(args, 3, json.dumps(_child_result(3)).encode(), b"")

    def fail_receipt(_path, _receipt):
        raise OSError(SENTINEL)

    monkeypatch.setattr(launcher, "_write_receipt", fail_receipt)
    assert launcher.main(["--config", str(cfg)], runner=runner, notify=alerts.append) == 1
    assert alerts == ["error"]
    if had_state:
        assert state.read_text() == '{"synthetic": "old baseline"}\n'
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
    else:
        assert not state.exists()
    assert not list(config.log_dir.glob(".canary-state-*"))


def test_child_failure_keeps_old_baseline(deployment):
    config, cfg = deployment
    state = config.log_dir / launcher.STATE
    state.write_text('{"synthetic": "old baseline"}\n')
    state.chmod(0o600)

    def runner(args, **kwargs):
        state.write_text('{"synthetic": "new baseline"}\n')
        return subprocess.CompletedProcess(args, 3, SENTINEL.encode(), b"")

    assert launcher.main(["--config", str(cfg)], runner=runner, notify=lambda _s: None) == 1
    assert state.read_text() == '{"synthetic": "old baseline"}\n'


def test_render_is_offline_and_template_escapes_absolute_paths(deployment, tmp_path):
    config, cfg = deployment
    output = tmp_path / "candidate & unused.plist"

    def unexpected(*args, **kwargs):
        pytest.fail("Rendering must not launch a subprocess or notification")

    assert (
        launcher.main(
            ["--config", str(cfg), "render-agent", "--output", str(output)],
            runner=unexpected,
            notify=unexpected,
        )
        == 0
    )
    result = plistlib.loads(output.read_bytes())
    assert result["Label"] == "com.healthlab.source-canary"
    assert result["StartCalendarInterval"] == {"Weekday": 3, "Hour": 9, "Minute": 0}
    assert result["ProgramArguments"] == [
        str(config.python),
        "-I",
        "-B",
        str(config.checkout / launcher.LAUNCHER),
        "--config",
        str(cfg),
    ]
    assert result["StandardOutPath"] == str(config.log_dir / launcher.RESULT_LOG)
    assert result["StandardErrorPath"] == str(config.log_dir / launcher.DIAGNOSTICS_LOG)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert all(
        stat.S_IMODE((config.log_dir / name).stat().st_mode) == 0o600
        for name in (launcher.RESULT_LOG, launcher.DIAGNOSTICS_LOG)
    )
    assert not (config.log_dir / launcher.RECEIPT).exists()


def test_render_entry_point_under_isolated_python(deployment, tmp_path):
    config, cfg = deployment
    output = tmp_path / "isolated.plist"
    result = subprocess.run(
        [
            str(config.python),
            "-I",
            "-B",
            str(config.checkout / launcher.LAUNCHER),
            "--config",
            str(cfg),
            "render-agent",
            "--output",
            str(output),
        ],
        cwd=tmp_path,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert plistlib.loads(output.read_bytes())["Label"] == launcher.LABEL


def test_launcher_rejects_symlink_log_without_starting_child(deployment, tmp_path):
    config, cfg = deployment
    target = tmp_path / "untouched.txt"
    target.write_text(SENTINEL)
    (config.log_dir / launcher.RESULT_LOG).symlink_to(target)
    alerts = []

    def unexpected(*args, **kwargs):
        pytest.fail("Unsafe logs should prevent starting the child")

    assert launcher.main(["--config", str(cfg)], runner=unexpected, notify=alerts.append) == 1
    assert alerts == ["error"]
    assert target.read_text() == SENTINEL
