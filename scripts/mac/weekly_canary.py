"""Run the Wednesday source canary or render its LaunchAgent without installing it.

Use the private JSON config with absolute checkout, python and log_dir paths:
    <python> -I -B <checkout>/scripts/mac/weekly_canary.py --config <private.json>
Append 'render-agent --output <new.plist>' to prepare the private logs and plist.
"""

import argparse
import fcntl
import json
import logging
import os
import plistlib
import re
import stat
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from xml.parsers.expat import ExpatError

logger = logging.getLogger(__name__)
REGISTRY = Path("config/signal_sources.json")
LAUNCHER = Path("scripts/mac/weekly_canary.py")
LABEL = "com.healthlab.source-canary"
RESULT_LOG = "canary-result.log"
DIAGNOSTICS_LOG = "canary-diagnostics.log"
RECEIPT = "canary-receipt.json"
STATE = "state.json"
OUTPUT_LIMIT = 65_536
CHILD_ENV = {"PATH": "/usr/bin:/bin"}
RUN_STATUS = {0: "ok", 1: "gap", 3: "changed"}
ID = re.compile(r"[a-z0-9_-]{1,64}")
CODE = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,63}")
SHA256 = re.compile(r"[a-f0-9]{64}")
FACT = re.compile(r"[a-zA-Z0-9_.-]{1,160}")
DIAGNOSTIC = re.compile(
    r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} (WARNING|ERROR) "
    r"healthlab\.signal\.source_canary: "
    r"(source_id=[a-z0-9_-]{1,64} )?code=[A-Za-z][A-Za-z0-9_]{0,63} "
    r"error_type=[A-Za-z][A-Za-z0-9_]{0,63}"
)


class Runner(Protocol):
    def __call__(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        stdin: int,
        capture_output: Literal[True],
        timeout: int,
    ) -> subprocess.CompletedProcess[bytes]: ...


def _require_private(fd: int, *, directory: bool = False) -> None:
    info = os.fstat(fd)
    private = (
        stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
        if directory
        else stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_nlink == 1
    )
    if not private or info.st_uid != os.getuid():
        raise ValueError("unsafe_private_path")


@contextmanager
def _private_file(path: Path, flags: int) -> Iterator[int]:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        _require_private(fd)
        yield fd
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Config:
    checkout: Path
    python: Path
    log_dir: Path

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.is_absolute():
            raise ValueError("relative_config_path")
        with _private_file(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(OUTPUT_LIMIT + 1)
        if len(raw) > OUTPUT_LIMIT:
            raise ValueError("oversized_config")
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != {"checkout", "python", "log_dir"}:
            raise ValueError("unexpected_config_fields")
        if any(not isinstance(v, str) or not v or "\0" in v for v in data.values()):
            raise ValueError("invalid_config_value")
        checkout, python, log_dir = (Path(data[name]) for name in ("checkout", "python", "log_dir"))
        if not all(p.is_absolute() for p in (checkout, python, log_dir)):
            raise ValueError("relative_config_value")
        if path.resolve().is_relative_to(checkout.resolve()):
            raise ValueError("config_inside_checkout")
        if not (checkout / REGISTRY).is_file() or not (checkout / LAUNCHER).is_file():
            raise ValueError("invalid_checkout")
        if not python.is_file() or not os.access(python, os.X_OK):
            raise ValueError("invalid_python")
        return cls(checkout, python, log_dir)

    @contextmanager
    def open_logs(self) -> Iterator[tuple[int, int]]:
        directory = os.open(self.log_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _require_private(directory, directory=True)
            with (
                _private_file(
                    self.log_dir / RESULT_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                ) as result,
                _private_file(
                    self.log_dir / DIAGNOSTICS_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT
                ) as diagnostics,
            ):
                yield result, diagnostics
        finally:
            os.close(directory)


def render_agent(config: Config, config_path: Path, output: Path) -> None:
    if not output.is_absolute():
        raise ValueError("relative_output_path")
    template = (config.checkout / LAUNCHER).with_name(f"{LABEL}.plist.template")
    agent = plistlib.loads(template.read_bytes())
    placeholders = ["@PYTHON@", "-I", "-B", "@LAUNCHER@", "--config", "@CONFIG@"]
    if (
        agent["Label"] != LABEL
        or agent["ProgramArguments"] != placeholders
        or agent["StandardOutPath"] != "@RESULT_LOG@"
        or agent["StandardErrorPath"] != "@DIAGNOSTICS_LOG@"
        or agent["StartCalendarInterval"] != {"Weekday": 3, "Hour": 9, "Minute": 0}
    ):
        raise ValueError("invalid_agent_template")
    agent["ProgramArguments"] = [
        str(config.python),
        "-I",
        "-B",
        str(config.checkout / LAUNCHER),
        "--config",
        str(config_path),
    ]
    agent["StandardOutPath"] = str(config.log_dir / RESULT_LOG)
    agent["StandardErrorPath"] = str(config.log_dir / DIAGNOSTICS_LOG)
    with (
        config.open_logs(),
        _private_file(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL) as fd,
        os.fdopen(fd, "wb", closefd=False) as handle,
    ):
        plistlib.dump(agent, handle)


def _matches(value: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _tokens(values: Any, pattern: re.Pattern[str]) -> bool:
    return isinstance(values, list) and all(_matches(value, pattern) for value in values)


def _count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _source_valid(source: dict[str, Any]) -> bool:
    counts, finger = source["counts"], source["fingerprint"]
    return (
        set(source) <= {"source_id", "status", "gap_codes", "counts", "fingerprint", "error_type"}
        and _matches(source["source_id"], ID)
        and source["status"] in ("ok", "gap", "skipped")
        and _tokens(source["gap_codes"], CODE)
        and ("error_type" not in source or _matches(source["error_type"], CODE))
        and set(counts)
        == {
            "candidates",
            "in_window_candidates",
            "discovered_links",
            "listing_pages",
            "failed_pages",
        }
        and all(_count(value) for value in counts.values())
        and set(finger) == {"sha256", "baseline_sha256", "changed", "changed_parts"}
        and all(
            finger[key] is None or _matches(finger[key], SHA256)
            for key in ("sha256", "baseline_sha256")
        )
        and (finger["changed"] is None or type(finger["changed"]) is bool)
        and _tokens(finger["changed_parts"], FACT)
    )


def _parse_result(data: bytes, exit_code: int) -> dict[str, Any]:
    if len(data) > OUTPUT_LIMIT:
        raise ValueError("oversized_result")
    result = json.loads(data)
    required = {
        "canary_version",
        "checked_at",
        "window",
        "status",
        "fingerprint_changed",
        "sources",
    }
    if (
        not isinstance(result, dict)
        or not required <= result.keys() <= required | {"error_code", "error_type"}
        or result["canary_version"] != "source-canary-1"
        or result["status"] != ("gap" if exit_code == 1 else "ok")
        or type(result["fingerprint_changed"]) is not bool
        or (exit_code != 1 and result["fingerprint_changed"] != (exit_code == 3))
        or not isinstance(result["sources"], list)
        or not all(isinstance(s, dict) and _source_valid(s) for s in result["sources"])
        or ("error_code" in result and not _matches(result["error_code"], CODE))
        or ("error_type" in result and not _matches(result["error_type"], CODE))
        or set(result["window"]) != {"mindate", "maxdate"}
    ):
        raise ValueError("invalid_result")
    if datetime.fromisoformat(result["checked_at"]).isoformat() != result["checked_at"]:
        raise ValueError("invalid_result_time")
    for value in result["window"].values():
        if date.fromisoformat(value).isoformat() != value:
            raise ValueError("invalid_result_window")
    return result


def _log_diagnostics(fd: int, data: bytes) -> None:
    if len(data) > OUTPUT_LIMIT:
        os.write(fd, b"code=oversized_child_diagnostics\n")
        return
    dropped = False
    for line in data.decode("utf-8", errors="replace").splitlines():
        if DIAGNOSTIC.fullmatch(line):
            os.write(fd, line.encode() + b"\n")
        else:
            dropped = True
    if dropped:
        os.write(fd, b"code=unrecognized_child_diagnostics\n")


def _write_receipt(path: Path, receipt: dict[str, Any]) -> None:
    try:
        with _private_file(path, os.O_RDONLY):
            pass
    except FileNotFoundError:
        # The first receipt has no existing file to validate.
        pass
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".canary-receipt-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _state_snapshot(path: Path) -> bytes | None:
    try:
        with _private_file(path, os.O_RDONLY) as fd, os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def _restore_state(path: Path, snapshot: bytes | None) -> None:
    # Keep the old baseline so the next run reports the same change again.
    if snapshot is None:
        path.unlink(missing_ok=True)
        return
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".canary-state-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(snapshot)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def notify_local(status: str) -> None:
    if status not in {"gap", "changed", "error"}:
        raise ValueError("invalid_notification_status")
    subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            f'display notification "HealthLab canary: {status}, see log"',
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=CHILD_ENV,
        check=True,
        timeout=15,
    )


def _receipt(exit_code: int, result: dict[str, Any]) -> dict[str, Any]:
    sources = result["sources"]
    receipt = {
        "status": RUN_STATUS[exit_code],
        "exit_code": exit_code,
        "changed_source_ids": sorted(
            {s["source_id"] for s in sources if s["fingerprint"]["changed"]}
        ),
        "gap_codes": {
            s["source_id"]: sorted(set(s["gap_codes"])) for s in sources if s["gap_codes"]
        },
    }
    if "error_code" in result:
        receipt["error_code"] = result["error_code"]
    return receipt


def _alert(notify: Callable[[str], None], status: str, diagnostics: int | None = None) -> None:
    try:
        notify(status)
    except (OSError, ValueError, subprocess.SubprocessError):
        if diagnostics is None:
            logger.error("code=canary_notification_failed")
        else:
            os.write(diagnostics, b"code=canary_notification_failed\n")


def run_canary(config: Config, *, runner: Runner, notify: Callable[[str], None]) -> int:
    with config.open_logs() as (log, diagnostics):
        fcntl.flock(log, fcntl.LOCK_EX)
        state = config.log_dir / STATE
        snapshot = _state_snapshot(state)
        try:
            child = runner(
                [
                    str(config.python),
                    "-I",
                    "-B",
                    "-m",
                    "healthlab.signal",
                    "source-canary",
                    "--registry",
                    str(config.checkout / REGISTRY),
                    "--state",
                    str(config.log_dir / STATE),
                ],
                cwd=config.checkout,
                env=CHILD_ENV.copy(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=1800,
            )
            _log_diagnostics(diagnostics, child.stderr)
            if child.returncode not in RUN_STATUS:
                raise ValueError("invalid_exit_code")
            result = _parse_result(child.stdout, child.returncode)
            receipt = _receipt(child.returncode, result)
            os.write(log, (json.dumps(result, ensure_ascii=True) + "\n").encode())
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            RecursionError,
            subprocess.SubprocessError,
        ):
            # Invalid process output and exceptions may contain unsafe text.
            receipt = {
                "status": "error",
                "exit_code": 1,
                "changed_source_ids": [],
                "gap_codes": {},
                "error_code": "canary_child_failed",
            }
            os.write(diagnostics, b"code=canary_child_failed\n")
            _restore_state(state, snapshot)
        try:
            _write_receipt(config.log_dir / RECEIPT, receipt)
        except OSError:
            _restore_state(state, snapshot)
            raise
        if receipt["exit_code"] in (1, 3):
            _alert(notify, receipt["status"], diagnostics)
        return receipt["exit_code"]


def main(
    argv: list[str] | None = None,
    *,
    runner: Runner = subprocess.run,
    notify: Callable[[str], None] = notify_local,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    render = parser.add_subparsers(dest="command").add_parser("render-agent")
    render.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.config)
        if args.command == "render-agent":
            render_agent(config, args.config, args.output)
            return 0
        return run_canary(config, runner=runner, notify=notify)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, ExpatError):
        # A bad local path or plist may contain private inputs.
        logger.error("code=canary_launcher_failed")
        if args.command != "render-agent":
            _alert(notify, "error")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
