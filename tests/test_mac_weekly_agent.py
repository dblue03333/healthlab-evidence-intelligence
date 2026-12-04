import json
import plistlib
import stat
from pathlib import Path

import pytest

from scripts.mac import weekly_collect as launcher
from tests import test_mac_weekly_collect as collect_tests
from tests.test_mac_weekly_collect import FakeClock, Harness

harness = collect_tests.harness


def render(harness: Harness, output: Path) -> int:
    return launcher.main(["--config", str(harness.config), "render-agent", "--output", str(output)])


def test_agent_render_uses_private_paths_and_calendar_only(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    output = harness.root / "candidate.plist"
    assert render(harness, output) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "rendered"}
    assert harness.events() == []
    agent = plistlib.loads(output.read_bytes())
    assert agent == {
        "Label": launcher.LABEL,
        "ProgramArguments": [
            str(harness.root / "python stub"),
            "-I",
            str(harness.checkout / launcher.LAUNCHER),
            "--config",
            str(harness.config),
        ],
        "StartCalendarInterval": {"Weekday": 5, "Hour": 17, "Minute": 0},
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "StandardOutPath": str(harness.log_dir / launcher.RESULT_LOG),
        "StandardErrorPath": str(harness.log_dir / launcher.DIAGNOSTICS_LOG),
    }
    assert b"&amp;" in output.read_bytes()
    assert stat.S_IMODE(harness.log_dir.stat().st_mode) == 0o700
    for path in (
        output,
        harness.log_dir / launcher.RESULT_LOG,
        harness.log_dir / launcher.DIAGNOSTICS_LOG,
    ):
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    before = output.read_bytes()
    assert render(harness, output) == 78
    assert output.read_bytes() == before


@pytest.mark.parametrize(
    "unsafe",
    [
        "config-mode",
        "config-link",
        "directory-mode",
        "directory-link",
        "log-mode",
        "log-link",
        "lock-mode",
        "lock-link",
    ],
)
def test_unsafe_paths_fail_closed(
    harness: Harness, capsys: pytest.CaptureFixture[str], unsafe: str
) -> None:
    kind, issue = unsafe.split("-")
    path = {
        "config": harness.config,
        "directory": harness.log_dir,
        "log": harness.log_dir / launcher.RESULT_LOG,
        "lock": harness.log_dir / "collector.lock",
    }[kind]
    if not path.exists():
        path.touch(mode=0o600)
    if issue == "mode":
        path.chmod(0o755 if kind == "directory" else 0o644)
    else:
        target = path.with_name(path.name + ".target")
        path.rename(target)
        path.symlink_to(target)
    if kind == "lock":
        assert harness.invoke(FakeClock()) == 78
    else:
        output = harness.root / "candidate.plist"
        assert render(harness, output) == 78
        assert not output.exists()
    assert json.loads(capsys.readouterr().out)["reason"] == "invalid_local_configuration"
    assert harness.events() == []


@pytest.mark.parametrize("minutes", [0, 2581, True, "2520"])
def test_rejects_invalid_handoff(harness: Harness, minutes: object) -> None:
    harness.configure(handoff_after_minutes=minutes)
    assert harness.invoke(FakeClock()) == 78
    assert harness.events() == []


def test_rejects_unresolved_placeholder(harness: Harness) -> None:
    template = (harness.checkout / launcher.LAUNCHER).with_name(f"{launcher.LABEL}.plist.template")
    template.write_text(template.read_text().replace("@CONFIG@", "@UNKNOWN@"))
    output = harness.root / "candidate.plist"
    assert render(harness, output) == 78
    assert not output.exists()
