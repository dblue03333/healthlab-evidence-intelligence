import json
import logging
import os
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from healthlab.data.weekly_context import TIMEZONE, cycle
from scripts.mac import weekly_collect as launcher

ANCHOR = datetime(2026, 12, 11, 17, tzinfo=TIMEZONE)
STREAM = "synthetic-main"
SECRET = "postgresql://synthetic-credential@database.invalid/example"
CONTEXT = cycle(ANCHOR, STREAM)
ROOT = Path(__file__).resolve().parents[1]
STUB = """
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

root = Path(__file__).parent
settings = json.loads((root / 'stub.json').read_bytes())
secret = settings['secret']
events = root / 'events.jsonl'
previous = [json.loads(row) for row in events.read_text().splitlines()] if events.exists() else []
kind = 'gcloud' if Path(sys.argv[0]).name == 'gcloud stub' else 'weekly'
with events.open('a') as log:
    print(json.dumps({
        'kind': kind, 'argv': sys.argv[1:], 'cwd': os.getcwd(),
        'secret_present': 'HEALTHLAB_SIGNAL_DATABASE_URL' in os.environ,
        'secret_matches': os.environ.get('HEALTHLAB_SIGNAL_DATABASE_URL') == secret,
        'http_logging': os.environ.get('CLOUDSDK_CORE_LOG_HTTP'),
        'file_logging_disabled': os.environ.get('CLOUDSDK_CORE_DISABLE_FILE_LOGGING'),
        'pid': os.getpid(),
    }), file=log)
print(secret, file=sys.stderr, flush=True)
if kind == 'gcloud':
    print(settings['secret_output'])
    sys.exit(settings['secret_exit'])

responses = settings['responses']
attempt = sum(row['kind'] == 'weekly' for row in previous)
code, output = responses[min(attempt, len(responses) - 1)]
if output == 'hold':
    def term(_signum, _frame):
        (root / 'terminated').touch()
    signal.signal(signal.SIGTERM, term)
    (root / 'active').touch()
    while True:
        time.sleep(0.01)
if output == 'hold_group':
    child = subprocess.Popen([sys.executable, '-c', settings['descendant'], str(root)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while True:
        time.sleep(0.01)
if output == 'ready_group':
    child = subprocess.Popen([sys.executable, '-c', settings['descendant'], str(root)])
    while not (root / 'active').exists():
        time.sleep(0.01)
    output = 'ready'
if output == 'signal':
    os.kill(os.getpid(), signal.SIGTERM)
if output == 'ready':
    output = json.dumps({
        'status': 'ready', 'weekly_cycle': settings['cycle'],
        'collection_id': 'a' * 32, 'dataset_id': 'd' * 64,
        'reused': attempt > 0, 'raw_detail': secret,
    })
print(output)
sys.exit(code)
"""
DESCENDANT = """
import signal
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
def term(_signum, _frame):
    (root / 'descendant_terminated').touch()
    sys.exit(0)
signal.signal(signal.SIGTERM, term)
(root / 'active').touch()
while True:
    time.sleep(0.01)
"""


class FakeClock(launcher.Clock):
    def __init__(
        self,
        start: datetime = ANCHOR,
        *,
        adjust: Callable[[datetime, float], datetime] | None = None,
        yield_to_child: bool = False,
    ) -> None:
        self.start = start
        self.elapsed = 0.0
        self.adjust = adjust
        self.yield_to_child = yield_to_child

    def now(self) -> datetime:
        wall = self.start + timedelta(seconds=self.elapsed)
        return self.adjust(wall, self.elapsed) if self.adjust else wall

    def monotonic(self) -> float:
        return self.elapsed

    def sleep(self, seconds: float) -> None:
        self.elapsed += seconds
        if self.yield_to_child:
            time.sleep(0.005)


@dataclass
class Harness:
    root: Path
    checkout: Path
    config: Path
    log_dir: Path
    events_path: Path
    settings_path: Path

    def configure(self, **changes: object) -> None:
        data = json.loads(self.config.read_bytes())
        self.config.write_text(json.dumps({**data, **changes}))

    def stub(
        self,
        *responses: tuple[int, str],
        secret_output: str = SECRET,
        secret_exit: int = 0,
    ) -> None:
        self.settings_path.write_text(
            json.dumps(
                {
                    "responses": responses,
                    "secret": SECRET,
                    "secret_output": secret_output,
                    "secret_exit": secret_exit,
                    "cycle": CONTEXT,
                    "descendant": DESCENDANT,
                }
            )
        )

    def events(self) -> list[dict]:
        if not self.events_path.exists():
            return []
        return [json.loads(line) for line in self.events_path.read_text().splitlines()]

    def invoke(self, clock: launcher.Clock) -> int:
        return launcher.main(["--config", str(self.config)], clock=clock)

    def process(self, stdout: int, stderr: int) -> subprocess.Popen[bytes]:
        # Exercise the real launcher in a separate process with a deterministic Friday clock.
        driver = (
            "import runpy, sys; from datetime import datetime; "
            "script = runpy.run_path(sys.argv[1]); "
            "clock = script['Clock'](); clock.now = lambda: datetime.fromisoformat(sys.argv[3]); "
            "raise SystemExit(script['main'](['--config', sys.argv[2]], clock=clock))"
        )
        return subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-I",
                "-c",
                driver,
                str(self.checkout / launcher.LAUNCHER),
                str(self.config),
                ANCHOR.isoformat(),
            ],
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
        )


@pytest.fixture
def harness(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    checkout = tmp_path / "stable & checkout"
    (checkout / "config").mkdir(parents=True)
    (checkout / launcher.REGISTRY).write_text("{}")
    (checkout / launcher.LAUNCHER).parent.mkdir(parents=True)
    for file in (
        launcher.LAUNCHER,
        launcher.LAUNCHER.with_name(f"{launcher.LABEL}.plist.template"),
    ):
        shutil.copyfile(ROOT / file, checkout / file)
    storage = tmp_path / "storage config.json"
    storage.write_text("{}")
    log_dir = tmp_path / "private & logs"
    log_dir.mkdir(mode=0o700)
    for name in ("gcloud stub", "python stub"):
        stub = tmp_path / name
        stub.write_text(f"#!{sys.executable}\n{STUB}")
        stub.chmod(0o700)
    config = tmp_path / "private & config.json"
    config.write_text(
        json.dumps(
            {
                "checkout": str(checkout),
                "python": str(tmp_path / "python stub"),
                "gcloud": str(tmp_path / "gcloud stub"),
                "storage_config": str(storage),
                "log_dir": str(log_dir),
                "main_stream": STREAM,
                "secret_project": "synthetic-project",
                "secret_name": "synthetic-secret",
                "secret_version": "7",
                "handoff_after_minutes": 2520,
            }
        )
    )
    config.chmod(0o600)
    monkeypatch.setenv(launcher.DATABASE_URL, "inherited-credential")
    item = Harness(
        tmp_path, checkout, config, log_dir, tmp_path / "events.jsonl", tmp_path / "stub.json"
    )
    item.stub((0, "ready"))
    old_umask = os.umask(0o077)
    try:
        yield item
    finally:
        os.umask(old_umask)


def busy() -> tuple[int, str]:
    return 1, json.dumps(launcher.BUSY)


def test_busy_retry_then_ready_keeps_secret_out_of_logs_and_argv(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=launcher.__name__)
    harness.stub(busy(), (0, "ready"))
    clock = FakeClock()
    with (
        (harness.log_dir / launcher.RESULT_LOG).open("w") as stdout,
        (harness.log_dir / launcher.DIAGNOSTICS_LOG).open("w") as stderr,
        redirect_stdout(stdout),
    ):
        handler = logging.StreamHandler(stderr)
        launcher.logger.addHandler(handler)
        try:
            rc = harness.invoke(clock)
        finally:
            launcher.logger.removeHandler(handler)
    result_log = (harness.log_dir / launcher.RESULT_LOG).read_text()
    diagnostics = (harness.log_dir / launcher.DIAGNOSTICS_LOG).read_text()
    assert rc == 0
    assert clock.elapsed == 15
    assert json.loads(result_log) == {
        "status": "ready",
        "cycle_id": CONTEXT["cycle_id"],
        "attempts": 2,
        "collection_id": "a" * 32,
        "dataset_id": "d" * 64,
    }
    events = harness.events()
    assert [row["kind"] for row in events] == ["gcloud", "weekly", "weekly"]
    assert events[0]["argv"] == [
        "secrets",
        "versions",
        "access",
        "7",
        "--secret",
        "synthetic-secret",
        "--project",
        "synthetic-project",
        "--quiet",
    ]
    assert not events[0]["secret_present"]
    assert events[0]["http_logging"] == "false"
    assert events[0]["file_logging_disabled"] == "true"
    assert stat.S_IMODE((harness.log_dir / "collector.lock").stat().st_mode) == 0o600
    for row in events[1:]:
        assert row["secret_matches"]
        assert row["argv"] == [
            "-I",
            "-m",
            "healthlab.data.weekly",
            "--storage-config",
            str(harness.root / "storage config.json"),
            "--registry",
            "config/signal_sources.json",
            "--stream",
            STREAM,
            "--cutoff",
            ANCHOR.isoformat(),
        ]
    assert all(row["cwd"] == str(harness.checkout) for row in events)
    assert launcher.DATABASE_URL not in os.environ
    assert "collection_busy" in caplog.text
    assert "collection_busy" in diagnostics
    observable = result_log + diagnostics + caplog.text + json.dumps(events)
    assert SECRET not in observable
    assert "inherited-credential" not in observable


@pytest.mark.parametrize(
    ("start", "expected_attempts", "expected_sleep", "reason"),
    [
        (ANCHOR, 6, 345, "busy_attempts_exhausted"),
        (ANCHOR + timedelta(seconds=41), 1, 0, "busy_window_exhausted"),
    ],
)
def test_busy_returns_temporary_failure(
    harness: Harness,
    capsys: pytest.CaptureFixture[str],
    start: datetime,
    expected_attempts: int,
    expected_sleep: int,
    reason: str,
) -> None:
    harness.configure(handoff_after_minutes=10 if start == ANCHOR else 1)
    harness.stub(busy())
    clock = FakeClock(start)
    assert harness.invoke(clock) == 75
    assert clock.elapsed == expected_sleep
    assert [row["kind"] for row in harness.events()] == ["gcloud"] + ["weekly"] * expected_attempts
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "reason": reason,
        "attempts": expected_attempts,
        "cycle_id": CONTEXT["cycle_id"],
    }


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        ((1, '{"status":"failed","error_code":"other"}'), "weekly_failed"),
        ((1, '{"status":"partial"}'), "weekly_failed"),
        ((1, '{"status":"failed","error_code":"collection_busy","detail":true}'), "weekly_failed"),
        ((2, busy()[1]), "invalid_weekly_result"),
        ((0, busy()[1]), "invalid_weekly_result"),
        ((1, busy()[1] + "\n{}"), "invalid_weekly_result"),
        (
            (1, '{"status":"partial","status":"failed","error_code":"collection_busy"}'),
            "invalid_weekly_result",
        ),
        ((1, "x" * (launcher.RESULT_LIMIT + 1)), "invalid_weekly_result"),
        ((0, '{"status":"ready","weekly_cycle":{}}'), "invalid_weekly_result"),
        ((0, "signal"), "invalid_weekly_result"),
    ],
    ids=[
        "other",
        "partial",
        "busy-extra-field",
        "busy-wrong-exit",
        "busy-zero-exit",
        "malformed",
        "duplicate-key",
        "oversized",
        "wrong-cycle",
        "child-signal",
    ],
)
def test_other_weekly_results_fail_once(
    harness: Harness, capsys: pytest.CaptureFixture[str], response: tuple[int, str], reason: str
) -> None:
    harness.stub(response, (0, "ready"))
    clock = FakeClock()
    assert harness.invoke(clock) == 1
    assert json.loads(capsys.readouterr().out)["reason"] == reason
    assert [row["kind"] for row in harness.events()] == ["gcloud", "weekly"]
    assert clock.elapsed < 15


def test_partial_receipt_has_only_validated_ids_and_bounded_issues(
    harness: Harness, capsys: pytest.CaptureFixture[str]
) -> None:
    private_url = "https://private.invalid/article"
    error_detail = "synthetic exception text"
    harness.stub(
        (
            1,
            json.dumps(
                {
                    "status": "partial",
                    "collection_id": "a" * 32,
                    "dataset_id": "d" * 64,
                    "detail": error_detail,
                    "secret": SECRET,
                    "sources": [
                        None,
                        {"source_id": private_url, "issues": [{"code": "ignored"}]},
                        {"source_id": "bad_shape", "issues": {"code": "ignored"}},
                        {
                            "source_id": "who_ageing",
                            "url": private_url,
                            "issues": [
                                None,
                                {"code": SECRET},
                                {"code": private_url},
                                {"code": error_detail},
                                {
                                    "code": "who_ageing_widget_invalid",
                                    "url": private_url,
                                    "detail": error_detail,
                                },
                                {"code": "who_ageing_widget_invalid"},
                                {"code": "ReadTimeout"},
                                *[{"code": f"listing_issue_{n}"} for n in range(12)],
                            ],
                        },
                    ],
                }
            ),
        )
    )
    assert harness.invoke(FakeClock()) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "status": "failed",
        "reason": "weekly_failed",
        "child_status": "partial",
        "attempts": 1,
        "cycle_id": CONTEXT["cycle_id"],
        "collection_id": "a" * 32,
        "dataset_id": "d" * 64,
        "issues": [
            {"source_id": "who_ageing", "issue_code": "who_ageing_widget_invalid"},
            {"source_id": "who_ageing", "issue_code": "ReadTimeout"},
            *[{"source_id": "who_ageing", "issue_code": f"listing_issue_{n}"} for n in range(8)],
        ],
    }
    assert all(
        value not in captured.out + captured.err for value in (SECRET, private_url, error_detail)
    )


@pytest.mark.parametrize(
    ("child_code", "expected"),
    [
        ("weekly_lineage", {"error_code": "weekly_lineage"}),
        ("synthetic_unknown_error", {}),
        ({"data": SECRET}, {}),
        (SECRET, {}),
    ],
    ids=["allowed", "unknown", "wrong-type", "secret"],
)
def test_failed_receipt_only_keeps_allowlisted_error_code(
    harness: Harness,
    capsys: pytest.CaptureFixture[str],
    child_code: object,
    expected: dict[str, str],
) -> None:
    harness.stub(
        (
            1,
            json.dumps(
                {
                    "status": "failed",
                    "error_code": child_code,
                    "collection_id": "A" * 32,
                    "dataset_id": SECRET,
                    "sources": None,
                }
            ),
        ),
    )
    assert harness.invoke(FakeClock()) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "status": "failed",
        "reason": "weekly_failed",
        "child_status": "failed",
        "attempts": 1,
        "cycle_id": CONTEXT["cycle_id"],
        "issues": [],
        **expected,
    }
    assert SECRET not in captured.out + captured.err


@pytest.mark.parametrize(
    ("output", "exit_code"),
    [(SECRET, 1), ("", 0), (SECRET + "\nsecond-line", 0), ("x" * (launcher.SECRET_LIMIT + 1), 0)],
    ids=["gcloud-failed", "empty", "multiline", "oversized"],
)
def test_secret_failure_never_starts_collector(
    harness: Harness, capsys: pytest.CaptureFixture[str], output: str, exit_code: int
) -> None:
    harness.stub((0, "ready"), secret_output=output, secret_exit=exit_code)
    assert harness.invoke(FakeClock()) == 69
    captured = capsys.readouterr()
    assert json.loads(captured.out)["reason"] == "secret_unavailable"
    assert SECRET not in captured.out + captured.err
    assert [row["kind"] for row in harness.events()] == ["gcloud"]


@pytest.mark.parametrize(
    ("offset", "runs"),
    [
        (timedelta(seconds=-1), False),
        (timedelta(), True),
        (timedelta(days=1), True),
        (timedelta(minutes=2520), False),
        (timedelta(minutes=2521), False),
    ],
    ids=["early-friday", "friday-anchor", "saturday-wake", "exact-cutoff", "past-cutoff"],
)
def test_initial_cutoff_guard(
    harness: Harness, capsys: pytest.CaptureFixture[str], offset: timedelta, runs: bool
) -> None:
    assert harness.invoke(FakeClock(ANCHOR + offset)) == 0
    result = json.loads(capsys.readouterr().out)
    if runs:
        assert result["status"] == "ready"
        assert result["cycle_id"] == CONTEXT["cycle_id"]
        assert harness.events()[-1]["argv"][-1] == ANCHOR.isoformat()
    else:
        assert result["reason"] == "window_closed"
        assert harness.events() == []


@pytest.mark.parametrize("jump", [timedelta(minutes=4), timedelta(days=7), timedelta(seconds=-70)])
def test_busy_backoff_does_not_restart_after_wake_or_clock_jump(
    harness: Harness, capsys: pytest.CaptureFixture[str], jump: timedelta
) -> None:
    harness.configure(handoff_after_minutes=2)
    harness.stub(busy())
    # A backward jump stays within the original Friday window but cannot extend monotonic time.
    start = ANCHOR + timedelta(seconds=90)
    clock = FakeClock(start, adjust=lambda wall, elapsed: wall + jump if elapsed >= 2 else wall)
    assert harness.invoke(clock) == 75
    result = json.loads(capsys.readouterr().out)
    assert result["reason"] == "busy_window_exhausted"
    assert result["cycle_id"] == CONTEXT["cycle_id"]
    expected_attempts = 2 if jump < timedelta() else 1
    assert [row["kind"] for row in harness.events()] == ["gcloud"] + ["weekly"] * expected_attempts


def test_window_rechecked_after_secret_retrieval(
    harness: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.configure(handoff_after_minutes=1)
    clock = FakeClock()
    fetch = launcher.fetch_secret

    def secret_at_deadline(*args: object) -> str:
        secret = fetch(*args)
        clock.elapsed = 60
        return secret

    monkeypatch.setattr(launcher, "fetch_secret", secret_at_deadline)
    assert harness.invoke(clock) == 124
    assert json.loads(capsys.readouterr().out)["attempts"] == 0
    assert [row["kind"] for row in harness.events()] == ["gcloud"]


@pytest.mark.parametrize(
    ("jump", "mode", "term_marker"),
    [(55, "hold", "terminated"), (65, "hold", None), (55, "hold_group", "descendant_terminated")],
    ids=["term-then-kill", "immediate-kill", "group-term"],
)
def test_active_child_is_stopped_and_reaped_at_handoff(
    harness: Harness,
    capsys: pytest.CaptureFixture[str],
    jump: int,
    mode: str,
    term_marker: str | None,
) -> None:
    harness.configure(handoff_after_minutes=1)
    harness.stub((0, mode))
    active = harness.root / "active"
    clock = FakeClock(
        adjust=lambda wall, _elapsed: wall + timedelta(seconds=jump) if active.exists() else wall,
        yield_to_child=True,
    )
    assert harness.invoke(clock) == 124
    assert json.loads(capsys.readouterr().out)["reason"] == "handoff_deadline"
    pid = harness.events()[-1]["pid"]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    if term_marker is None:
        assert not (harness.root / "terminated").exists()
    else:
        assert (harness.root / term_marker).exists()


def wait_active(harness: Harness, process: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 10
    while not (harness.root / "active").exists():
        assert process.poll() is None
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_ready_child_cleans_up_descendant_holding_stdout(
    harness: Harness, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.stub((0, "ready_group"))
    deadline = time.monotonic() + 5
    killpg = os.killpg
    denied_probe = False

    def deny_first_probe(pgid: int, signum: int) -> None:
        nonlocal denied_probe
        if signum == 0 and not denied_probe:
            denied_probe = True
            raise PermissionError("synthetic exit race")
        killpg(pgid, signum)

    def bounded_now(wall: datetime, _elapsed: float) -> datetime:
        return wall if time.monotonic() < deadline else wall + timedelta(days=3)

    monkeypatch.setattr(os, "killpg", deny_first_probe)
    clock = FakeClock(adjust=bounded_now, yield_to_child=True)
    assert harness.invoke(clock) == 0
    assert denied_probe
    assert json.loads(capsys.readouterr().out)["status"] == "ready"
    assert (harness.root / "descendant_terminated").exists()


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGKILL])
def test_simultaneous_starts_and_lock_surviving_launcher_exit(
    harness: Harness, capsys: pytest.CaptureFixture[str], signum: signal.Signals
) -> None:
    harness.stub((0, "hold"))
    worker_pid = None
    with harness.process(subprocess.PIPE, subprocess.PIPE) as process:
        try:
            wait_active(harness, process)
            worker_pid = harness.events()[-1]["pid"]
            assert harness.invoke(FakeClock()) == 0
            assert json.loads(capsys.readouterr().out)["reason"] == "local_lock_held"
            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=10)
            if signum == signal.SIGKILL:
                assert process.returncode == -signum
                assert harness.invoke(FakeClock()) == 0
                assert json.loads(capsys.readouterr().out)["reason"] == "local_lock_held"
                os.killpg(worker_pid, signal.SIGKILL)
            else:
                assert process.returncode == 128 + signum
                assert json.loads(stdout)["reason"] == "interrupted"
                assert b"interrupted" in stderr
                with pytest.raises(ProcessLookupError):
                    os.kill(worker_pid, 0)
            assert [row["kind"] for row in harness.events()] == ["gcloud", "weekly"]
            harness.stub((0, "ready"))
            deadline = time.monotonic() + 10
            while True:
                assert harness.invoke(FakeClock()) == 0
                if json.loads(capsys.readouterr().out)["status"] == "ready":
                    break
                assert time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            if process.poll() is None:
                process.terminate()
            if worker_pid is not None:
                try:
                    os.killpg(worker_pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass  # The launcher or test has already stopped the group.
