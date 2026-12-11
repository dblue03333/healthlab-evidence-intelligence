"""Run the Friday weekly-v2 collector on a Mac, or stage its LaunchAgent offline.

Use the pinned Python 3.11 venv with Signal and its cloud extra installed:
    <python> -I <checkout>/scripts/mac/weekly_collect.py --config <private.json>
Append 'render-agent --output <new.plist>' to prepare the logs and render the plist.

The owner-only (0600) JSON file lives outside the checkout. Required fields:
    checkout, python, gcloud, storage_config, log_dir: usable absolute paths
    main_stream: the approved main stream ID
    secret_project, secret_name, secret_version: Secret Manager identifiers;
        secret_version is a positive numbered version written as a string
    handoff_after_minutes: integer from 1 to 2580, measured from Friday 17:00
        Asia/Ho_Chi_Minh. Use the handoff confirmed in L1.

Create log_dir with mode 0700. For a manual run, use the same config and the
renderer-prepared 0600 collector-result.log and collector-diagnostics.log.
The Mac timezone must match the calendar schedule. The launcher supplies
HEALTHLAB_SIGNAL_DATABASE_URL to the collector only. Use the storage config
with that environment key, and stage gcloud login and GCS ADC separately.
The secret lookup disables gcloud HTTP tracing and file logging.
"""

import argparse
import fcntl
import json
import logging
import os
import plistlib
import re
import selectors
import signal
import stat
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import IO, Any, NoReturn
from xml.parsers.expat import ExpatError

from healthlab.data.weekly_context import DIGEST, STREAM, TIMEZONE, canonical, cycle

logger = logging.getLogger(__name__)
REGISTRY = Path("config/signal_sources.json")
LAUNCHER = Path("scripts/mac/weekly_collect.py")
LABEL = "com.healthlab.collector-weekly"
RESULT_LOG = "collector-result.log"
DIAGNOSTICS_LOG = "collector-diagnostics.log"
DATABASE_URL = "HEALTHLAB_SIGNAL_DATABASE_URL"
BACKOFF = (15, 30, 60, 120, 120)
SHUTDOWN_RESERVE = 5
CHECK_INTERVAL = 0.25
SECRET_LIMIT = 16_384
RESULT_LIMIT = 65_536
BUSY = {"status": "failed", "error_code": "collection_busy"}
WEEKLY_ERROR_CODES = {
    "cache_corrupt",
    "cache_missing",
    "cloud_configuration",
    "cloud_credentials",
    "cloud_dependencies",
    "cloud_object_io",
    "cloud_schema",
    "cloud_state_io",
    "collection_busy",
    "dataset_lineage",
    "invalid_reference",
    "invalid_run",
    "invalid_run_id",
    "weekly_configuration_or_io",
    "weekly_lineage",
}
COLLECTION_ID = re.compile(r"[a-f0-9]{32}")
SOURCE_ID = re.compile(r"[a-z0-9_-]{1,64}")
ISSUE_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
ISSUE_LIMIT = 10
PLACEHOLDER = re.compile(r"@[A-Z][A-Z0-9_]*@")


class Stop(Exception):
    def __init__(self, code: int, reason: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason
        self.details = details


def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def invalid_constant(_value: str) -> Any:
    raise ValueError("non_json_constant")


def parse_object(data: bytes) -> dict[str, Any]:
    result = json.loads(
        data.decode("utf-8"), object_pairs_hook=unique_object, parse_constant=invalid_constant
    )
    if not isinstance(result, dict):
        raise ValueError("expected_json_object")
    return result


def usable_file(value: str, *, executable: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("unusable_file")
    if not os.access(path, os.X_OK if executable else os.R_OK):
        raise ValueError("inaccessible_file")
    return path


def absolute_dir(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or not path.is_dir() or not os.access(path, os.X_OK):
        raise ValueError("unusable_directory")
    return path


def require_private(fd: int, *, directory: bool = False) -> None:
    info = os.fstat(fd)
    if directory:
        safe = stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
    else:
        safe = (
            stat.S_ISREG(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1
        )
    if not safe or info.st_uid != os.getuid():
        raise ValueError("unsafe_private_path")


@contextmanager
def private_fd(name: str | Path, flags: int, *, directory_fd: int | None = None) -> Iterator[int]:
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=directory_fd)
    try:
        require_private(fd)
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Config:
    checkout: Path
    python: Path
    gcloud: Path
    storage_config: Path
    log_dir: Path
    main_stream: str
    secret_project: str
    secret_name: str
    secret_version: str
    handoff_after_minutes: int

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.is_absolute():
            raise ValueError("relative_config_path")
        with private_fd(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(RESULT_LIMIT + 1)
        if len(raw) > RESULT_LIMIT:
            raise ValueError("oversized_config")
        data = parse_object(raw)
        if set(data) != set(cls.__annotations__):
            raise ValueError("unexpected_config_fields")
        minutes = data.pop("handoff_after_minutes")
        if type(minutes) is not int or not 1 <= minutes <= 2580:
            raise ValueError("invalid_handoff")
        if any(not isinstance(value, str) or not value or "\0" in value for value in data.values()):
            raise ValueError("invalid_config_value")
        for key, pattern in (
            ("main_stream", STREAM),
            ("secret_project", re.compile(r"[a-z0-9][a-z0-9-]{0,62}")),
            ("secret_name", re.compile(r"[A-Za-z0-9_-]{1,255}")),
            ("secret_version", re.compile(r"[1-9][0-9]{0,18}")),
        ):
            if not pattern.fullmatch(data[key]):
                raise ValueError("invalid_identifier")
        checkout = absolute_dir(data["checkout"])
        if path.resolve().is_relative_to(checkout.resolve()):
            raise ValueError("config_inside_checkout")
        usable_file(str(checkout / REGISTRY))
        usable_file(str(checkout / LAUNCHER))
        return cls(
            checkout=checkout,
            python=usable_file(data["python"], executable=True),
            gcloud=usable_file(data["gcloud"], executable=True),
            storage_config=usable_file(data["storage_config"]),
            log_dir=absolute_dir(data["log_dir"]),
            main_stream=data["main_stream"],
            secret_project=data["secret_project"],
            secret_name=data["secret_name"],
            secret_version=data["secret_version"],
            handoff_after_minutes=minutes,
        )

    @contextmanager
    def open_logs(self) -> Iterator[int]:
        directory = os.open(self.log_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            require_private(directory, directory=True)
            for name in (RESULT_LOG, DIAGNOSTICS_LOG):
                with private_fd(name, os.O_WRONLY | os.O_CREAT, directory_fd=directory):
                    pass
            yield directory
        finally:
            os.close(directory)


def render_agent(config: Config, config_path: Path, output: Path) -> None:
    if not output.is_absolute():
        raise ValueError("relative_output_path")
    template = (config.checkout / LAUNCHER).with_name(f"{LABEL}.plist.template")
    raw = template.read_text(encoding="utf-8")
    values = {
        "@PYTHON@": str(config.python),
        "@LAUNCHER@": str(config.checkout / LAUNCHER),
        "@CONFIG@": str(config_path),
        "@RESULT_LOG@": str(config.log_dir / RESULT_LOG),
        "@DIAGNOSTICS_LOG@": str(config.log_dir / DIAGNOSTICS_LOG),
    }
    if sorted(PLACEHOLDER.findall(raw)) != sorted(values):
        raise ValueError("invalid_agent_placeholders")
    agent = plistlib.loads(raw.encode("utf-8"))
    if (
        agent["ProgramArguments"] != ["@PYTHON@", "-I", "@LAUNCHER@", "--config", "@CONFIG@"]
        or agent["StandardOutPath"] != "@RESULT_LOG@"
        or agent["StandardErrorPath"] != "@DIAGNOSTICS_LOG@"
    ):
        raise ValueError("invalid_agent_template")
    agent["StandardOutPath"] = values["@RESULT_LOG@"]
    agent["StandardErrorPath"] = values["@DIAGNOSTICS_LOG@"]
    agent["ProgramArguments"] = [values.get(arg, arg) for arg in agent["ProgramArguments"]]
    rendered = plistlib.dumps(agent)
    with (
        config.open_logs(),
        private_fd(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd,
        os.fdopen(fd, "wb", closefd=False) as handle,
    ):
        handle.write(rendered)


class Clock:
    def now(self) -> datetime:
        return datetime.now(TIMEZONE)

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


@dataclass(frozen=True)
class Window:
    clock: Clock
    anchor: datetime
    deadline: datetime
    monotonic_deadline: float

    def remaining(self) -> float:
        now = self.clock.now()
        if now < self.anchor:
            return 0
        return min(
            (self.deadline - now).total_seconds(),
            self.monotonic_deadline - self.clock.monotonic(),
        )

    def child_budget(self) -> float:
        remaining = self.remaining() - SHUTDOWN_RESERVE
        if remaining <= 0:
            raise Stop(124, "handoff_deadline")
        return remaining


@dataclass
class Run:
    cycle_id: str | None = None
    attempts: int = 0
    interrupted: int | None = None

    def interrupt(self, signum: int, _frame: object) -> None:
        self.interrupted = signum

    def check_signal(self) -> None:
        if self.interrupted is not None:
            raise Stop(128 + self.interrupted, "interrupted")


def signal_group(process: subprocess.Popen[bytes], signum: int) -> bool:
    try:
        os.killpg(process.pid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        # macOS can deny the existence probe while a signalled group is exiting.
        # Keep the grace period bounded and surface permission errors on real signals.
        if signum != 0:
            raise
    return True


def stop_child(process: subprocess.Popen[bytes], window: Window) -> None:
    # Reap the leader and check the group separately: descendants can outlive it.
    process.poll()
    if window.remaining() > 0:
        if not signal_group(process, signal.SIGTERM):
            process.wait()
            return
        clock = window.clock
        grace = clock.monotonic() + SHUTDOWN_RESERVE
        while True:
            process.poll()
            if not signal_group(process, 0):
                process.wait()
                return
            remaining = min(window.remaining(), grace - clock.monotonic())
            if remaining <= 0:
                break
            clock.sleep(min(remaining, CHECK_INTERVAL))
    signal_group(process, signal.SIGKILL)
    process.wait()


def read_child(
    process: subprocess.Popen[bytes],
    stdout: IO[bytes],
    window: Window,
    run: Run,
    limit: int,
    invalid: Stop,
) -> tuple[int, bytes]:
    output = bytearray()
    fd = stdout.fileno()
    os.set_blocking(fd, False)
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        while True:
            run.check_signal()
            wait = min(window.child_budget(), CHECK_INTERVAL)
            rc = process.poll()
            if not selector.get_map():
                if rc is not None:
                    return rc, bytes(output)
                # EOF can precede process exit. Keep checking the deadline while we wait.
                try:
                    process.wait(timeout=wait)
                except subprocess.TimeoutExpired:
                    pass  # The next iteration rechecks the wall clock and signals.
            elif rc is not None or selector.select(wait):
                run.check_signal()
                window.child_budget()
                try:
                    chunk = os.read(fd, min(4096, limit + 1 - len(output)))
                except BlockingIOError:
                    # Drain the leader's buffered output without waiting on a descendant's pipe.
                    if rc is not None:
                        return rc, bytes(output)
                    continue
                if not chunk:
                    selector.unregister(fd)
                output.extend(chunk)
                if len(output) > limit:
                    raise invalid


def run_child(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    window: Window,
    run: Run,
    no_start: Stop,
    invalid: Stop,
    max_output: int,
    lock_fd: int | None = None,
) -> tuple[int, bytes]:
    run.check_signal()
    if window.remaining() <= SHUTDOWN_RESERVE:
        raise no_start
    try:
        process = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=() if lock_fd is None else (lock_fd,),
        )
        if lock_fd is not None:
            run.attempts += 1
        assert process.stdout is not None
        with process.stdout:
            try:
                result = read_child(process, process.stdout, window, run, max_output, invalid)
            finally:
                # Also clean up surviving descendants when the leader exits normally.
                stop_child(process, window)
        return result
    except OSError as exc:
        raise invalid from exc


def fetch_secret(config: Config, env: dict[str, str], window: Window, run: Run) -> str:
    unavailable = Stop(69, "secret_unavailable")
    rc, data = run_child(
        [
            str(config.gcloud),
            "secrets",
            "versions",
            "access",
            config.secret_version,
            "--secret",
            config.secret_name,
            "--project",
            config.secret_project,
            "--quiet",
        ],
        cwd=config.checkout,
        env={
            **env,
            "CLOUDSDK_CORE_LOG_HTTP": "false",
            "CLOUDSDK_CORE_DISABLE_FILE_LOGGING": "true",
        },
        window=window,
        run=run,
        no_start=Stop(0, "window_closed"),
        invalid=unavailable,
        max_output=SECRET_LIMIT,
    )
    run.check_signal()
    window.child_budget()
    try:
        secret = data.decode("utf-8").removesuffix("\n")
    except UnicodeError as exc:
        raise unavailable from exc
    if rc != 0 or not secret or any(char.isspace() or char == "\0" for char in secret):
        raise unavailable
    return secret


def wait_to_retry(delay: int, window: Window, run: Run) -> None:
    clock = window.clock
    retry_at = clock.monotonic() + delay
    while True:
        run.check_signal()
        until_retry = retry_at - clock.monotonic()
        if window.remaining() <= max(until_retry, 0) + SHUTDOWN_RESERVE:
            raise Stop(75, "busy_window_exhausted")
        if until_retry <= 0:
            return
        clock.sleep(min(until_retry, CHECK_INTERVAL))


def collect(config: Config, clock: Clock, run: Run) -> dict[str, Any]:
    started = clock.monotonic()
    now = clock.now()
    expected_cycle = cycle(now, config.main_stream)
    run.cycle_id = expected_cycle["cycle_id"]
    anchor = datetime.fromisoformat(expected_cycle["cutoff"])
    deadline = anchor + timedelta(minutes=config.handoff_after_minutes)
    window = Window(clock, anchor, deadline, started + (deadline - now).total_seconds())
    run.check_signal()
    if window.remaining() <= SHUTDOWN_RESERVE:
        raise Stop(0, "window_closed")
    with (
        config.open_logs() as directory,
        private_fd("collector.lock", os.O_RDWR | os.O_CREAT, directory_fd=directory) as lock_fd,
    ):
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Stop(0, "local_lock_held") from exc
        # Close our descriptor to release the lock. An active child keeps its own copy.
        env = os.environ.copy()
        secret = fetch_secret(config, env, window, run)
        env[DATABASE_URL] = secret
        argv = [
            str(config.python),
            "-I",
            "-m",
            "healthlab.data.weekly",
            "--storage-config",
            str(config.storage_config),
            "--registry",
            str(REGISTRY),
            "--stream",
            config.main_stream,
            "--cutoff",
            anchor.isoformat(),
        ]
        return attempts(argv, env, window, run, lock_fd, config.checkout, expected_cycle)


def receipt_ids(result: dict[str, Any], secret: str) -> dict[str, str]:
    ids = {}
    for key, pattern in (("collection_id", COLLECTION_ID), ("dataset_id", DIGEST)):
        value = result.get(key)
        if isinstance(value, str) and pattern.fullmatch(value) and secret not in value:
            ids[key] = value
    return ids


def receipt_issues(sources: Any, secret: str) -> list[dict[str, str]]:
    if not isinstance(sources, list):
        return []
    issues = []
    seen = set()
    for source in sources:
        if not isinstance(source, dict):
            continue
        source_id = source.get("source_id")
        source_issues = source.get("issues")
        if (
            not isinstance(source_id, str)
            or not SOURCE_ID.fullmatch(source_id)
            or secret in source_id
            or not isinstance(source_issues, list)
        ):
            continue
        for issue in source_issues:
            issue_code = issue.get("code") if isinstance(issue, dict) else None
            if (
                not isinstance(issue_code, str)
                or not ISSUE_CODE.fullmatch(issue_code)
                or secret in issue_code
                or (source_id, issue_code) in seen
            ):
                continue
            seen.add((source_id, issue_code))
            issues.append({"source_id": source_id, "issue_code": issue_code})
            if len(issues) == ISSUE_LIMIT:
                return issues
    return issues


def attempts(
    argv: list[str],
    env: dict[str, str],
    window: Window,
    run: Run,
    lock_fd: int,
    checkout: Path,
    expected_cycle: dict[str, Any],
) -> dict[str, Any]:
    for attempt in range(len(BACKOFF) + 1):
        if attempt:
            wait_to_retry(BACKOFF[attempt - 1], window, run)
        invalid = Stop(1, "invalid_weekly_result")
        rc, raw = run_child(
            argv,
            cwd=checkout,
            env=env,
            window=window,
            run=run,
            no_start=Stop(75, "busy_window_exhausted")
            if attempt
            else Stop(124, "handoff_deadline"),
            invalid=invalid,
            max_output=RESULT_LIMIT,
            lock_fd=lock_fd,
        )
        run.check_signal()
        if window.remaining() <= 0:
            raise Stop(124, "handoff_deadline")
        try:
            result = parse_object(raw)
            if rc == 0 and result.get("status") == "ready":
                if canonical(result.get("weekly_cycle")) != canonical(expected_cycle):
                    raise invalid
                return {"status": "ready", **receipt_ids(result, env[DATABASE_URL])}
        except (ValueError, RecursionError) as exc:
            raise invalid from exc
        if rc == 1 and result == BUSY:
            logger.info("collection_busy (attempt %d)", run.attempts)
            continue
        if rc == 1 and result.get("status") in ("failed", "partial"):
            secret = env[DATABASE_URL]
            details = {
                "child_status": result["status"],
                **receipt_ids(result, secret),
                "issues": receipt_issues(result.get("sources"), secret),
            }
            error_code = result.get("error_code")
            if isinstance(error_code, str) and error_code in WEEKLY_ERROR_CODES:
                details["error_code"] = error_code
            raise Stop(1, "weekly_failed", details)
        raise invalid
    raise Stop(75, "busy_attempts_exhausted")


class ArgumentParser(argparse.ArgumentParser):
    def error(self, _message: str) -> NoReturn:
        raise Stop(78, "invalid_arguments")


def main(argv: list[str] | None = None, *, clock: Clock | None = None) -> int:
    os.umask(0o077)
    os.environ.pop(DATABASE_URL, None)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    render = parser.add_subparsers(dest="command").add_parser("render-agent")
    render.add_argument("--output", required=True, type=Path)
    run = Run()
    result: dict[str, Any]
    try:
        args = parser.parse_args(argv)
        config = Config.load(args.config)
        if args.command == "render-agent":
            render_agent(config, args.config, args.output)
            result = {"status": "rendered"}
        else:
            previous = {
                sig: signal.signal(sig, run.interrupt) for sig in (signal.SIGINT, signal.SIGTERM)
            }
            try:
                result = collect(config, clock or Clock(), run)
                run.check_signal()
            finally:
                for sig, handler in previous.items():
                    signal.signal(sig, handler)
        code = 0
    except Stop as exc:
        code = exc.code
        result = {"status": "skipped" if code == 0 else "failed", "reason": exc.reason}
        if exc.details is not None:
            result.update(exc.details)
        logger.log(logging.INFO if code == 0 else logging.ERROR, "%s", exc.reason)
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        RecursionError,
        ExpatError,
        plistlib.InvalidFileException,
    ):
        # Local config and plist errors can contain private paths or input values.
        code = 78
        result = {"status": "failed", "reason": "invalid_local_configuration"}
        logger.error("invalid_local_configuration")
    if run.cycle_id is not None:
        result.update(cycle_id=run.cycle_id, attempts=run.attempts)
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
