"""Import a pinned local incident packet before the first weekly operation."""

import argparse
import hashlib
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from healthlab.common import configure_logging
from healthlab.data.incidents import VERSION
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.supervision import VERSION as ASSESSMENT_VERSION
from healthlab.data.weekly_context import DIGEST, STREAM

logger = logging.getLogger(__name__)
MAX_BYTES = 16 * 1024 * 1024
MAX_OBJECTS = 10_000


def _mapping(content: bytes, version: str) -> dict[str, Any]:
    value = json.loads(content)
    if not isinstance(value, dict) or value.get("schema_version") != version:
        raise OrchestrationError("incident_packet_invalid_schema")
    return value


def incident_objects(pointer: bytes, read: Callable[[str], bytes]) -> dict[str, bytes]:
    """Check the complete history and assessment references before exposing its pointer."""
    size = len(pointer)
    if size > MAX_BYTES:
        raise OrchestrationError("incident_packet_limit")
    head = _mapping(pointer, VERSION)
    if set(head) != {"schema_version", "state_sha256"} or head["state_sha256"] is None:
        raise OrchestrationError("incident_packet_invalid_pointer")
    objects: dict[str, bytes] = {}
    visited: set[str] = set()

    def load(ref: Any, version: str) -> dict[str, Any]:
        nonlocal size
        if not isinstance(ref, str) or not DIGEST.fullmatch(ref):
            raise OrchestrationError("incident_packet_invalid_reference")
        if ref not in objects:
            if len(objects) >= MAX_OBJECTS:
                raise OrchestrationError("incident_packet_limit")
            content = read(ref)
            size += len(content)
            if size > MAX_BYTES:
                raise OrchestrationError("incident_packet_limit")
            if hashlib.sha256(content).hexdigest() != ref:
                raise OrchestrationError("incident_packet_hash_mismatch")
            objects[ref] = content
        return _mapping(objects[ref], version)

    ref = head["state_sha256"]
    while ref is not None:
        state = load(ref, VERSION)
        if ref in visited:
            raise OrchestrationError("incident_packet_history_cycle")
        visited.add(ref)
        incidents, events, observations = (
            state.get(k) for k in ("incidents", "events", "observations")
        )
        if (
            not isinstance(incidents, dict)
            or not isinstance(events, list)
            or not isinstance(observations, list)
            or "previous_state_sha256" not in state
            or any(not isinstance(v, str) or not DIGEST.fullmatch(v) for v in observations)
        ):
            raise OrchestrationError("incident_packet_invalid_state")
        if state.get("latest_assessment_sha256") is not None:
            load(state["latest_assessment_sha256"], ASSESSMENT_VERSION)
        for rows, field in (
            (incidents.values(), "latest_assessment_sha256"),
            (events, "assessment_sha256"),
        ):
            for row in rows:
                if not isinstance(row, dict):
                    raise OrchestrationError("incident_packet_invalid_state")
                if row.get(field) is not None:
                    load(row[field], ASSESSMENT_VERSION)
        ref = state["previous_state_sha256"]
    return objects


def import_incidents(
    connection: Any, stream: str, pointer: bytes, objects: dict[str, bytes], *, storage_limit: int
) -> dict[str, Any]:
    """Install the exact closure atomically under the normal stream lock."""
    if not connection.autocommit or not STREAM.fullmatch(stream) or storage_limit <= 0:
        raise OrchestrationError("incident_import_invalid_config")
    verified = incident_objects(pointer, objects.__getitem__)
    if verified != objects:
        raise OrchestrationError("incident_import_unexpected_objects")
    pointer_ref = hashlib.sha256(pointer).hexdigest()
    key = Journal(connection, stream, "").key
    with connection.transaction():
        if not connection.execute("SELECT pg_try_advisory_xact_lock(%s)", (key,)).fetchone()[0]:
            raise OrchestrationError("orchestration_busy")
        connection.execute(
            "INSERT INTO healthlab_orchestration.streams(stream_id,epoch,owner_pid,lock_key) "
            "VALUES(%s,0,0,%s) ON CONFLICT DO NOTHING",
            (stream, key),
        )
        stored_key, existing = connection.execute(
            "SELECT lock_key,supervision_sha256 FROM healthlab_orchestration.streams "
            "WHERE stream_id=%s FOR UPDATE",
            (stream,),
        ).fetchone()
        if stored_key != key or existing not in (None, pointer_ref):
            raise OrchestrationError("orchestration_supervision_checkpoint_conflict")
        if (
            existing is None
            and connection.execute(
                "SELECT 1 FROM healthlab_orchestration.operations WHERE stream_id=%s LIMIT 1",
                (stream,),
            ).fetchone()
        ):
            raise OrchestrationError("incident_import_existing_operations")
        connection.execute("LOCK TABLE healthlab_orchestration.objects IN SHARE ROW EXCLUSIVE MODE")
        added: list[tuple[str, bytes]] = []
        for ref, content in {**verified, pointer_ref: pointer}.items():
            old = connection.execute(
                "SELECT content FROM healthlab_orchestration.objects WHERE sha256=%s", (ref,)
            ).fetchone()
            if old is None:
                added.append((ref, content))
            elif bytes(old[0]) != content:
                raise OrchestrationError("orchestration_object_collision")
        current = connection.execute(
            "SELECT coalesce(sum(octet_length(content)),0) FROM healthlab_orchestration.objects"
        ).fetchone()[0]
        if added and current + sum(len(content) for _, content in added) > storage_limit:
            raise OrchestrationError("orchestration_storage_budget_exceeded")
        for item in added:
            connection.execute("INSERT INTO healthlab_orchestration.objects VALUES(%s,%s)", item)
        if existing is None:
            connection.execute(
                "UPDATE healthlab_orchestration.streams SET supervision_sha256=%s WHERE stream_id=%s",
                (pointer_ref, stream),
            )
    return {"pointer_sha256": pointer_ref, "objects": len(verified), "objects_added": len(added)}


def _read_file(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise OrchestrationError("incident_packet_file_limit")
        data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise OrchestrationError("incident_packet_file_limit")
        return data


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pointer", type=Path, required=True)
    parser.add_argument("--objects", type=Path, required=True)
    parser.add_argument("--pointer-sha256", required=True)
    parser.add_argument("--stream", required=True)
    parser.add_argument("--storage-limit-bytes", type=int, required=True)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not STREAM.fullmatch(args.stream) or args.storage_limit_bytes <= 0:
            raise OrchestrationError("incident_import_invalid_config")
        pointer = _read_file(args.pointer)
        if hashlib.sha256(pointer).hexdigest() != args.pointer_sha256:
            raise OrchestrationError("incident_packet_pointer_pin_mismatch")
        objects = incident_objects(pointer, lambda ref: _read_file(args.objects / ref))
        if args.execute:
            import psycopg

            with psycopg.connect(
                os.environ["HEALTHLAB_ORCHESTRATION_DATABASE_URL"], autocommit=True
            ) as connection:
                result = import_incidents(
                    connection,
                    args.stream,
                    pointer,
                    objects,
                    storage_limit=args.storage_limit_bytes,
                )
            result["status"] = "imported"
        else:
            result = {
                "status": "validated_only",
                "pointer_sha256": args.pointer_sha256,
                "objects": len(objects),
            }
    except Exception as exc:
        # File/driver errors can contain private paths or a connection string.
        logger.error("Incident import stopped type=%s", type(exc).__name__)
        code = str(exc) if isinstance(exc, OrchestrationError) else "incident_import_failed"
        print(json.dumps({"status": "blocked", "error_code": code}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
