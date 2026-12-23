"""Explicit opt-in batch runtime with an optional read-only collection check."""

import argparse
import hashlib
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from healthlab.common import configure_logging
from healthlab.data.datasets import verify_objects
from healthlab.data.orchestration import (
    Coordinator,
    NodeAdmin,
    package_manifest,
    prepare_module,
    validate_request,
)
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.weekly import find_friday_collection, run_friday
from healthlab.data.weekly_context import digest
from healthlab.signal.cloud_storage import storage_from_config
from healthlab.signal.contracts import Registry
from healthlab.store import RunStore

logger = logging.getLogger(__name__)


def source_config_digest(registry: Path, storage_config: Path) -> str:
    return digest(
        [
            hashlib.sha256(registry.read_bytes()).hexdigest(),
            hashlib.sha256(storage_config.read_bytes()).hexdigest(),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--worker-root", type=Path, required=True)
    parser.add_argument("--storage-config", type=Path, required=True)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument(
        "--execute", action="store_true", help="Explicit separately authorized live execution"
    )
    parser.add_argument(
        "--reuse-only",
        action="store_true",
        help="Never collect; wait for a stored weekly collection",
    )
    parser.add_argument("--alternate-stream")
    parser.add_argument(
        "--collection-operation",
        help="Use this finished repair of the same week instead of its original collection",
    )
    args = parser.parse_args(argv)
    try:
        now = datetime.now(ZoneInfo("Asia/Ho_Chi_Minh"))
        pins = validate_request(json.loads(args.request.read_bytes()), now)
        manifest = package_manifest(args.worker_root)
        config_hash = source_config_digest(args.registry, args.storage_config)
        if (
            manifest["sha256"] != pins["package_sha256"]
            or config_hash != pins["source_config_sha256"]
        ):
            raise OrchestrationError("orchestration_configuration_conflict")
        if args.reuse_only:
            collection = find_friday_collection(
                storage_from_config(args.storage_config),
                Registry.model_validate_json(args.registry.read_bytes()),
                now=now,
                stream_id=pins["stream"],
                cutoff=datetime.fromisoformat(pins["cutoff"]),
                collection_operation=args.collection_operation,
            )
            if collection is None or collection["status"] != "ready":
                code = (
                    "orchestration_collection_missing"
                    if collection is None
                    else "orchestration_collection_not_ready"
                )
                print(json.dumps({"status": "waiting", "error_code": code}))
                return 3
        if not args.execute:
            print(json.dumps({"status": "validated_only", "package_sha256": manifest["sha256"]}))
            return 0
        # No environment file is loaded by the runner. Secrets are injected by the
        # separately approved runtime identity; no credential enters the request.
        import psycopg

        from healthlab.config import FPTSettings
        from healthlab.provider import FPTProvider

        dsn = os.environ["HEALTHLAB_ORCHESTRATION_DATABASE_URL"]
        providers = []
        with (
            psycopg.connect(dsn, autocommit=True) as connection,
            TemporaryDirectory(prefix="healthlab-weekly-") as work,
        ):
            workspace = Path(work)
            operation = "weekly-v2:" + pins["stream"] + ":" + pins["cutoff"][:10]
            journal = Journal(
                connection, pins["stream"], operation, alternate=args.alternate_stream
            )

            def collect(request: dict) -> tuple[RunStore, dict]:
                storage = storage_from_config(args.storage_config)
                try:
                    result = run_friday(
                        storage,
                        Registry.model_validate_json(args.registry.read_bytes()),
                        now=now,
                        stream_id=request["stream"],
                        cutoff=datetime.fromisoformat(request["cutoff"]),
                        collection_operation=args.collection_operation,
                    )
                    local = RunStore(workspace / "capture")
                    for ref in verify_objects(storage, result["dataset_id"]):
                        local.put(storage.read(ref))
                    return local, result
                finally:
                    # The existing adapters open scoped sessions; no pool or job is retained.
                    pass

            def provider(role: str) -> FPTProvider:
                expected = pins[role + "_provider"]
                settings = FPTSettings(
                    _env_file=None,
                    model=expected["model"],
                    max_tokens=expected["max_tokens"],
                    base_url=expected["base_url"],
                    thinking_mode=expected.get("request_options", {})
                    .get("thinking", {})
                    .get("type", "provider_default"),
                )
                result = FPTProvider(settings, lazy=True)
                providers.append(result)
                return result

            def publish(objects: dict[str, bytes]) -> None:
                from google.cloud import storage

                prep = prepare_module(args.worker_root)
                prep.publish(storage.Client(project="healthlab-pilot").bucket(prep.BUCKET), objects)

            try:
                result = Coordinator(
                    journal,
                    args.worker_root,
                    NodeAdmin(args.worker_root, dsn),
                    collect,
                    publish,
                    provider,
                ).run(pins, workspace / "cache", now=now)
            finally:
                cleanup_failed = False
                for instance in providers:
                    try:
                        instance.close()
                    except Exception as exc:
                        # Close every owned client, then fail without exposing
                        # a provider's exception text or acknowledging success.
                        cleanup_failed = True
                        logger.error("Weekly provider cleanup failed type=%s", type(exc).__name__)
                if cleanup_failed:
                    raise OrchestrationError("orchestration_provider_cleanup_failed")
        # Connection and temporary-directory teardown must succeed too. A late
        # failure reaches the single blocked-result handler below.
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except Exception as exc:
        # Third-party exceptions may contain DSNs, SQL, model text or credentials.
        code = str(exc) if isinstance(exc, OrchestrationError) else "orchestration_failed"
        logger.error("Weekly orchestration stopped type=%s", type(exc).__name__)
        print(json.dumps({"status": "blocked", "error_code": code}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
