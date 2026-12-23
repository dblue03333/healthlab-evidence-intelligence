"""Build pinned weekly requests and select a stream for each scheduler invocation."""

import argparse
import json
import logging
from collections.abc import Callable
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import NoReturn

from healthlab.common import JsonObject, configure_logging
from healthlab.data import orchestration_runtime, weekly
from healthlab.data.orchestration import package_manifest, validate_request
from healthlab.data.orchestration_journal import OrchestrationError
from healthlab.data.weekly_context import DIGEST, STREAM, TIMEZONE, cycle, digest
from healthlab.signal.cloud_storage import storage_from_config
from healthlab.signal.contracts import Registry

logger = logging.getLogger(__name__)
TEMPLATE_KEYS = {
    "schema_version",
    "streams",
    "opens_after_minutes",
    "fallback_after_minutes",
    "due_after_minutes",
    "seed",
    "reviewers",
    "sample_size",
    "policy",
    "main_provider",
    "recall_provider",
    "limits",
    "package_sha256",
    "source_config_sha256",
    "pricing",
}


def _template_streams(raw: JsonObject) -> dict[str, str]:
    streams = raw.get("streams") if isinstance(raw, dict) else None
    if (
        not isinstance(streams, dict)
        or set(streams) != {"main", "fallback"}
        or any(
            not isinstance(stream, str) or not STREAM.fullmatch(stream)
            for stream in streams.values()
        )
        or streams["main"] == streams["fallback"]
    ):
        raise OrchestrationError("schedule_template_invalid")
    return streams


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and DIGEST.fullmatch(value) is not None


def load_template(raw: JsonObject) -> JsonObject:
    if (
        not isinstance(raw, dict)
        or set(raw) != TEMPLATE_KEYS
        or raw["schema_version"] != "healthlab-weekly-request-template-1"
    ):
        raise OrchestrationError("schedule_template_invalid")
    streams = _template_streams(raw)
    opens, fallback, due = (
        raw[key] for key in ("opens_after_minutes", "fallback_after_minutes", "due_after_minutes")
    )
    seed = raw["seed"]
    policy = raw["policy"]
    config_pins = raw["source_config_sha256"]
    if (
        any(type(minutes) is not int for minutes in (opens, fallback, due))
        or opens < 0
        or fallback <= 0
        or due <= max(opens, fallback)
        or not isinstance(seed, str)
        or not 16 <= len(seed) <= 200
        or not isinstance(policy, dict)
        or set(policy) != {"policy_version", "definition"}
        or not isinstance(policy["policy_version"], str)
        or not isinstance(policy["definition"], dict)
        or not _is_digest(raw["package_sha256"])
        or not isinstance(config_pins, dict)
        or set(config_pins) != set(streams.values())
        or any(not _is_digest(pin) for pin in config_pins.values())
    ):
        raise OrchestrationError("schedule_template_invalid")
    return raw


def build_request(template: JsonObject, *, now: datetime, role: str) -> JsonObject:
    stream = template["streams"][role]
    context = cycle(now, stream)
    cutoff = datetime.fromisoformat(context["cutoff"])
    policy = template["policy"]
    request = {
        "stream": stream,
        "cutoff": context["cutoff"],
        "opens_at": (cutoff + timedelta(minutes=template["opens_after_minutes"])).isoformat(),
        "due_at": (cutoff + timedelta(minutes=template["due_after_minutes"])).isoformat(),
        "seed": digest([template["seed"], context["cycle_id"]]),
        "policy": {**policy, "sha256": digest(policy["definition"])},
        "reviewers": template["reviewers"],
        "sample_size": template["sample_size"],
        "main_provider": template["main_provider"],
        "recall_provider": template["recall_provider"],
        "limits": template["limits"],
        "pricing": template["pricing"],
        "package_sha256": template["package_sha256"],
        "source_config_sha256": template["source_config_sha256"][stream],
    }
    validate_request(request, now)
    return request


def compute_pins(
    worker_root: Path, storage_config: Path, registries: dict[str, Path]
) -> JsonObject:
    """Compute reviewable pins from registry paths keyed by stream ID."""
    return {
        "package_sha256": package_manifest(worker_root)["sha256"],
        "source_config_sha256": {
            stream: orchestration_runtime.source_config_digest(registry, storage_config)
            for stream, registry in registries.items()
        },
    }


def _reject_json_constant(_: str) -> NoReturn:
    raise ValueError("invalid_json_constant")


def run_schedule(
    template: JsonObject,
    *,
    now: datetime,
    worker_root: Path,
    storage_config: Path,
    registries: dict[str, Path],
    execute: bool,
    runtime: Callable[[list[str]], int] = orchestration_runtime.main,
) -> tuple[JsonObject, int]:
    streams = template["streams"]
    cutoff = datetime.fromisoformat(cycle(now, streams["main"])["cutoff"])
    if now >= cutoff + timedelta(minutes=template["due_after_minutes"]):
        return {"status": "idle", "reason": "outside_review_window"}, 0

    def drive(role: str) -> tuple[JsonObject, int]:
        request = build_request(template, now=now, role=role)
        output = StringIO()
        with TemporaryDirectory(prefix="healthlab-schedule-") as work:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=work, delete=False) as handle:
                json.dump(request, handle)
            argv = [
                "--request",
                handle.name,
                "--worker-root",
                str(worker_root),
                "--storage-config",
                str(storage_config),
                "--registry",
                str(registries[role]),
            ]
            if role == "main":
                argv.append("--reuse-only")
            if execute:
                argv.extend(
                    [
                        "--execute",
                        "--alternate-stream",
                        streams["fallback" if role == "main" else "main"],
                    ]
                )
            with redirect_stdout(output):
                code = runtime(argv)

        line = output.getvalue().removesuffix("\n")
        try:
            if "\n" in line:
                raise ValueError("runtime_output_multiline")
            result = json.loads(line, parse_constant=_reject_json_constant)
            if not isinstance(result, dict) or not isinstance(result.get("status"), str):
                raise ValueError("runtime_result_invalid")
        except ValueError as exc:
            logger.error("Weekly runtime output invalid type=%s", type(exc).__name__)
            return {"status": "blocked", "error_code": "schedule_runtime_output_invalid"}, 1
        return {
            "status": result["status"],
            "role": role,
            "stream": streams[role],
            "result": result,
        }, code

    existing = weekly.find_friday_collection(
        storage_from_config(storage_config),
        Registry.model_validate_json(registries["fallback"].read_bytes()),
        now=now,
        stream_id=streams["fallback"],
        cutoff=cutoff,
    )
    if existing is not None and existing["status"] == "busy":
        return {"status": "waiting", "error_code": "collection_busy"}, 3
    if existing is not None:
        return drive("fallback")

    result, code = drive("main")
    if (
        code != 3
        or result["status"] != "waiting"
        or result["result"].get("error_code") != "orchestration_collection_missing"
        or now < cutoff + timedelta(minutes=template["fallback_after_minutes"])
    ):
        return result, code
    return drive("fallback")


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    pins = subparsers.add_parser("pins", help="Compute the package and source configuration pins")
    run = subparsers.add_parser("run", help="Drive the current weekly cycle")
    for command in (pins, run):
        command.add_argument("--template", type=Path, required=True)
        command.add_argument("--worker-root", type=Path, required=True)
        command.add_argument("--storage-config", type=Path, required=True)
        command.add_argument("--main-registry", type=Path, required=True)
        command.add_argument("--fallback-registry", type=Path, required=True)
    run.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        raw = json.loads(args.template.read_bytes())
        registries = {"main": args.main_registry, "fallback": args.fallback_registry}
        if args.command == "pins":
            streams = _template_streams(raw)
            result = compute_pins(
                args.worker_root,
                args.storage_config,
                {stream: registries[role] for role, stream in streams.items()},
            )
            code = 0
        else:
            result, code = run_schedule(
                load_template(raw),
                now=datetime.now(TIMEZONE),
                worker_root=args.worker_root,
                storage_config=args.storage_config,
                registries=registries,
                execute=args.execute,
            )
            if (code, result["status"]) == (3, "waiting"):
                # The hourly job only looked too early. Cloud Run alerts on any other exit
                # code, and weekly_watch reports a week that waits too long.
                code = 0
    except Exception as exc:
        # Config, storage and runtime errors may contain reviewer or credential data.
        error_code = str(exc) if isinstance(exc, OrchestrationError) else "schedule_failed"
        logger.error("Weekly schedule stopped type=%s", type(exc).__name__)
        result, code = {"status": "blocked", "error_code": error_code}, 1
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
