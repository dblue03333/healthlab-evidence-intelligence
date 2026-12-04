"""Serve signed weekly editor commands from the same Stage 3 image as the job.

Run python -m healthlab.data.editor_host --worker-root /opt/healthlab/worker to
validate the package fingerprint offline. Override the image entry point with
this command and add --stream MAIN --stream FALLBACK --serve for Cloud Run.
Use the pinned template's two streams, Invoker IAM and concurrency one. See
.env.example for the injected HMAC, Access audience, direct DB target and port.
"""

import argparse
import io
import json
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qsl, unquote, urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from wsgiref.types import StartResponse, WSGIApplication

from healthlab.common import JsonObject, configure_logging
from healthlab.data.orchestration import package_manifest, round_id
from healthlab.data.orchestration_bridge import bridge_application
from healthlab.data.weekly_context import DIGEST, STREAM, digest, validate_eligibility
from healthlab.editorial.review_bridge import (
    MAX_BODY,
    BridgeError,
    validate_command,
    verify_envelope,
)

logger = logging.getLogger(__name__)
ROUND = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*")
WEEKLY = "healthlab-editor-bridge-2"
RESOLVE = """
SELECT o.stream_id,o.operation_id,o.pins_sha256,o.data,
       m.issue_id,m.dataset_id,r.prepared_id,r.policy_version,r.policy_sha256,
       r.pipeline_fingerprint,s.snapshot_sha256,r.weekly_context
FROM healthlab_orchestration.operations o
JOIN healthlab_review.review_round_issues m ON m.issue_id=o.data->>'issue_id'
JOIN healthlab_review.review_rounds r ON r.round_id=m.round_id AND r.dataset_id=m.dataset_id
JOIN healthlab_review.review_round_seals s ON s.round_id=r.round_id
WHERE m.round_id=%s::uuid AND o.stream_id=ANY(%s::text[]) AND o.data->>'state'='complete'
LIMIT 2
"""


def resolve(
    connection: Any, command: JsonObject, streams: tuple[str, ...], package_sha256: str
) -> JsonObject:
    """Resolve one completed and sealed round against the configured stream set."""
    rows = connection.execute(RESOLVE, (command["round_id"], list(streams))).fetchall()
    if len(rows) != 1:
        raise ValueError("editor_round_not_ready")
    (
        stream,
        op,
        pins_sha,
        data,
        issue,
        dataset,
        prepared,
        version,
        policy,
        runtime,
        seal,
        context,
    ) = rows[0]
    pins = cast(JsonObject, data["pins"])
    policy_pin = pins["policy"]
    if (
        command["schema_version"] != WEEKLY
        or digest(pins) != pins_sha
        or pins["package_sha256"] != package_sha256
        or stream not in streams
        or pins["stream"] != stream
        or op != f"weekly-v2:{stream}:{pins['cutoff'][:10]}"
        or round_id(op) != command["round_id"]
        or data["state"] != "complete"
        or data["issue_id"] != issue
        or data["collection"]["dataset_id"] != dataset
        or data["prepared_id"] != prepared
        or command["issue_id"] != issue
        or command["dataset_id"] != dataset
        or command["prepared_id"] != prepared
        or command["policy_version"] != version
        or command["policy_sha256"] != policy
        or command["pipeline_fingerprint"] != runtime
        or command["seal_sha256"] != seal
        or set(policy_pin) != {"policy_version", "sha256", "definition"}
        or policy_pin["policy_version"] != version
        or policy_pin["sha256"] != policy
        or digest(policy_pin["definition"]) != policy
        or command["weekly_context"] != context
        or data["context"] != context
        or context["cycle"]["cycle_id"] != op
        or context["cycle"]["cutoff"] != pins["cutoff"]
    ):
        raise ValueError("editor_round_pin_mismatch")
    return pins


def _reply(start: StartResponse, status: HTTPStatus, code: str) -> list[bytes]:
    body = json.dumps({"status": code}, separators=(",", ":")).encode()
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Cache-Control", "private, no-store"),
        ("Content-Length", str(len(body))),
    ]
    if status == HTTPStatus.METHOD_NOT_ALLOWED:
        headers.append(("Allow", "POST"))
    start(f"{status.value} {status.phrase}", headers)
    return [body]


def _validate_streams(streams: tuple[str, ...]) -> None:
    if len(streams) != 2 or len(set(streams)) != 2 or not all(map(STREAM.fullmatch, streams)):
        raise ValueError("editor_streams_required")


def application(
    connection_factory: Callable[[], Any],
    *,
    secret: bytes,
    audience: str,
    streams: tuple[str, ...],
    package_sha256: str,
    now: Callable[[], float] = time.time,
) -> WSGIApplication:
    """Authenticate before a lookup and delegate once after the lookup connection closes."""
    _validate_streams(streams)
    if len(secret) < 32 or not audience or not DIGEST.fullmatch(package_sha256):
        raise ValueError("editor_configuration_required")

    def app(environ: dict[str, Any], start: StartResponse) -> list[bytes]:
        if (
            environ.get("PATH_INFO") != "/command"
            or environ.get("QUERY_STRING")
            or environ.get("REQUEST_URI", "/command") != "/command"
        ):
            return _reply(start, HTTPStatus.NOT_FOUND, "route_missing")
        if environ.get("REQUEST_METHOD") != "POST":
            return _reply(start, HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")
        if environ.get("CONTENT_TYPE", "").split(";")[0].strip().lower() != "application/json":
            return _reply(start, HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_request")
        raw_length = environ.get("CONTENT_LENGTH", "")
        if not re.fullmatch(r"[0-9]{1,6}", raw_length) or "HTTP_TRANSFER_ENCODING" in environ:
            return _reply(start, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "invalid_request")
        length = int(raw_length)
        if not 0 < length <= MAX_BODY:
            return _reply(start, HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "invalid_request")

        try:
            raw = environ["wsgi.input"].read(length)
            if len(raw) != length:
                raise BridgeError("invalid_request")
            verify_envelope(
                raw,
                environ.get("HTTP_X_HEALTHLAB_TIME", ""),
                environ.get("HTTP_X_HEALTHLAB_SIGNATURE", ""),
                secret=secret,
                now=now,
            )
            command = validate_command(json.loads(raw), audience=audience, bindings=None)
            if (
                command["schema_version"] != WEEKLY
                or not ROUND.fullmatch(command["round_id"])
                or not isinstance(command.get("prepared_id"), str)
                or not DIGEST.fullmatch(command["prepared_id"])
                or command["action"] not in {"preview", "revise", "promote", "approve"}
                or not isinstance(command["payload"], dict)
                or not isinstance(command.get("weekly_context"), dict)
            ):
                raise BridgeError("invalid_request")
            validate_eligibility(command["weekly_context"], command["dataset_id"])
        except BridgeError as exc:
            return _reply(start, HTTPStatus(exc.status), exc.code)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, RecursionError):
            # The input and socket errors may include the signed body or request target.
            return _reply(start, HTTPStatus.UNPROCESSABLE_ENTITY, "invalid_request")

        try:
            with connection_factory() as connection:
                pins = resolve(connection, command, streams, package_sha256)
            inner = bridge_application(connection_factory, pins, secret=secret, audience=audience)
            return inner({**environ, "wsgi.input": io.BytesIO(raw)}, start)
        except Exception as exc:
            # Driver and cleanup errors can contain connection or stored request material.
            logger.error("editor_transport_failure type=%s", type(exc).__name__)
            return _reply(start, HTTPStatus.SERVICE_UNAVAILABLE, "editorial_bridge_unavailable")

    return app


def _database_password(dsn: str, *, host: str, name: str, user: str) -> str:
    if any(char.isspace() or ord(char) < 32 for char in dsn) or "#" in dsn:
        raise ValueError("editor_database_target_denied")
    uri = urlsplit(dsn)
    options = parse_qsl(uri.query, keep_blank_values=True, strict_parsing=True)
    tls_values = {"sslmode": {"require", "verify-full"}, "channel_binding": {"require"}}
    password = unquote(uri.password or "", errors="strict")
    if (
        uri.scheme not in {"postgres", "postgresql"}
        or not DNS_NAME.fullmatch(host)
        or host.split(".")[0].endswith("-pooler")
        or uri.netloc.rpartition("@")[2] not in {host, f"{host}:5432"}
        or uri.netloc.count("@") != 1
        or not user
        or unquote(uri.username or "", errors="strict") != user
        or not name
        or not uri.path.startswith("/")
        or "/" in uri.path[1:]
        or unquote(uri.path[1:], errors="strict") != name
        or not password
        or any("\x00" in value for value in (name, user, password))
        or len(dict(options)) != len(options)
        or any(value not in tls_values.get(key, ()) for key, value in options)
    ):
        raise ValueError("editor_database_target_denied")
    return password


def _connection_factory(environ: Mapping[str, str]) -> Callable[[], Any]:
    host = environ["HEALTHLAB_EDITORIAL_DB_HOST"]
    name = environ["HEALTHLAB_EDITORIAL_DB_NAME"]
    user = environ["HEALTHLAB_EDITORIAL_DB_USER"]
    password = _database_password(
        environ["HEALTHLAB_ORCHESTRATION_DATABASE_URL"], host=host, name=name, user=user
    )

    def connect() -> Any:
        import psycopg

        connection = psycopg.connect(
            host=host,
            hostaddr="",
            port=5432,
            dbname=name,
            user=user,
            password=password,
            service="",
            autocommit=True,
            sslmode="verify-full",
            sslrootcert="/etc/ssl/certs/ca-certificates.crt",
            channel_binding="require",
            gssencmode="disable",
            connect_timeout=3,
            options="-c statement_timeout=5000 -c lock_timeout=2000",
        )
        if not connection.pgconn.ssl_in_use:
            connection.close()
            raise ValueError("editor_database_tls_required")
        return connection

    return connect


class _ErrorSink(io.TextIOBase):
    def write(self, value: str) -> int:
        return len(value)


class QuietHandler(WSGIRequestHandler):
    def get_stderr(self) -> Any:
        # The WSGI fallback renderer writes exception text to this stream.
        return _ErrorSink()

    def get_environ(self) -> dict[str, Any]:
        return {**super().get_environ(), "REQUEST_URI": self.path}

    def log_message(self, format: str, *args: Any) -> None:
        # Access lines can include client addresses and request targets.
        return

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # The HTTP parser can include client-controlled text in its default error.
        super().send_error(code)

    def handle(self) -> None:
        self.connection.settimeout(15)
        super().handle()


class QuietServer(WSGIServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        # Socket failures can include request details and client addresses.
        logger.error("editor_http_failure")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker-root", type=Path, required=True)
    parser.add_argument("--stream", action="append", default=[])
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args(argv)
    try:
        fingerprint = package_manifest(args.worker_root)["sha256"]
        if not args.serve:
            print(json.dumps({"status": "validated_only", "package_sha256": fingerprint}))
            return 0
        streams = tuple(args.stream)
        _validate_streams(streams)
        configure_logging()
        # Driver diagnostics can include connection parameters and exception text.
        logging.getLogger("psycopg").disabled = True
        app = application(
            _connection_factory(os.environ),
            secret=os.environ["HEALTHLAB_EDITORIAL_BRIDGE_SECRET"].encode(),
            audience=os.environ["HEALTHLAB_EDITORIAL_AUDIENCE"],
            streams=streams,
            package_sha256=fingerprint,
        )
        port = int(os.environ.get("PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError("editor_port_invalid")
        with make_server("0.0.0.0", port, app, QuietServer, QuietHandler) as server:
            server.serve_forever()
    except Exception as exc:
        # Start failures can contain file paths and runtime settings.
        logger.error("editor_start_failure type=%s", type(exc).__name__)
        print(json.dumps({"status": "editor_start_blocked"}))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
