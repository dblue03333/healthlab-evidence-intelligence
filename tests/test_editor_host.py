"""Offline checks for the signed weekly editor listener and dual-stream lookup."""

import hmac
import io
import json
import socket
import sys
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from healthlab.common import JsonObject
from healthlab.data import editor_host
from healthlab.data.orchestration import round_id
from healthlab.data.weekly_context import cycle, digest, eligibility
from healthlab.editorial.review_bridge import ISSUER, MAX_BODY

STREAMS = ("synthetic-main", "synthetic-fallback")
PACKAGE = "a" * 64
SECRET = b"synthetic-host-hmac-only-for-offline-testing"
AUDIENCE = "synthetic-access-audience"
STAMP = "1796407200"
DSN = (
    "postgresql://editor:synthetic%40password@db.example.test:5432/weekly"
    "?sslmode=require&channel_binding=require"
)


def fixture_round(stream: str = STREAMS[0]) -> tuple[JsonObject, list[Any]]:
    cutoff = datetime.fromisoformat("2026-12-04T17:00:00+07:00")
    weekly_cycle = cycle(cutoff, stream, cutoff)
    history = {
        "schema_version": "healthlab-weekly-history-1",
        "stream_id": stream,
        "revision": 0,
        "admissions": [],
    }
    dataset, prepared, runtime, seal = (letter * 64 for letter in "bcde")
    context = eligibility(weekly_cycle, history, digest(history), dataset, [])
    operation = weekly_cycle["cycle_id"]
    policy = {"synthetic_policy": True}
    version = "review-policy-1"
    pins = {
        "package_sha256": PACKAGE,
        "stream": stream,
        "cutoff": weekly_cycle["cutoff"],
        "policy": {"policy_version": version, "sha256": digest(policy), "definition": policy},
    }
    issue = "f" * 32
    data = {
        "pins": pins,
        "state": "complete",
        "issue_id": issue,
        "collection": {"dataset_id": dataset},
        "prepared_id": prepared,
        "context": context,
    }
    command = {
        "schema_version": "healthlab-editor-bridge-2",
        "action": "preview",
        "actor": "editor@example.test",
        "issuer": ISSUER,
        "audience": AUDIENCE,
        "issue_id": issue,
        "dataset_id": dataset,
        "round_id": round_id(operation),
        "seal_sha256": seal,
        "policy_version": version,
        "policy_sha256": digest(policy),
        "pipeline_fingerprint": runtime,
        "payload": {},
        "weekly_context": context,
        "prepared_id": prepared,
    }
    return command, [
        stream,
        operation,
        digest(pins),
        data,
        issue,
        dataset,
        prepared,
        version,
        digest(policy),
        runtime,
        seal,
        context,
    ]


def encoded(command: JsonObject) -> bytes:
    return (" " + json.dumps(command, ensure_ascii=False, indent=2) + "\n").encode()


def environ_for(raw: bytes, stamp: str = STAMP) -> dict[str, Any]:
    return {
        "PATH_INFO": "/command",
        "QUERY_STRING": "",
        "REQUEST_METHOD": "POST",
        "CONTENT_TYPE": "application/json; charset=utf-8",
        "CONTENT_LENGTH": str(len(raw)),
        "HTTP_X_HEALTHLAB_TIME": stamp,
        "HTTP_X_HEALTHLAB_SIGNATURE": hmac.digest(
            SECRET, stamp.encode() + b"\n" + raw, "sha256"
        ).hex(),
        "wsgi.input": io.BytesIO(raw),
    }


def make_app(connect: Callable[[], Any]):
    return editor_host.application(
        connect,
        secret=SECRET,
        audience=AUDIENCE,
        streams=STREAMS,
        package_sha256=PACKAGE,
        now=lambda: float(STAMP),
    )


def send(app, environ: dict[str, Any]) -> tuple[int, JsonObject]:
    start = Mock()
    body = b"".join(app(environ, start))
    start.assert_called_once()
    status, headers = start.call_args.args
    assert dict(headers)["Cache-Control"] == "private, no-store"
    return int(status.split()[0]), json.loads(body)


@pytest.mark.parametrize("stream", STREAMS)
def test_resolves_each_stream_with_one_parameterized_query_and_forwards_exact_bytes(
    stream: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    command, row = fixture_round(stream)
    command.update(action="approve", payload={"rationale": "Synthetic lý do"})
    raw = encoded(command)
    connection = Mock()
    connection.execute.return_value.fetchall.return_value = [row]
    events = []

    @contextmanager
    def connect():
        events.append("open")
        yield connection
        events.append("close")

    def inner(env, start):
        events.append("dispatch")
        assert env["wsgi.input"].read() == raw
        assert env["HTTP_X_HEALTHLAB_SIGNATURE"] == environ_for(raw)["HTTP_X_HEALTHLAB_SIGNATURE"]
        return editor_host._reply(start, editor_host.HTTPStatus.OK, "synthetic_ready")

    factory = Mock(return_value=inner)
    monkeypatch.setattr(editor_host, "bridge_application", factory)
    assert send(make_app(connect), environ_for(raw)) == (200, {"status": "synthetic_ready"})
    connection.execute.assert_called_once_with(
        editor_host.RESOLVE, (command["round_id"], list(STREAMS))
    )
    sql = " ".join(editor_host.RESOLVE.split())
    assert "m.round_id=%s::uuid" in sql
    assert "o.stream_id=ANY(%s::text[])" in sql
    assert "o.data->>'state'='complete' LIMIT 2" in sql
    assert all(
        name in sql for name in ("review_round_issues", "review_rounds", "review_round_seals")
    )
    factory.assert_called_once_with(connect, row[3]["pins"], secret=SECRET, audience=AUDIENCE)
    assert events == ["open", "close", "dispatch"]


@pytest.mark.parametrize(
    "defect",
    [
        "no_rows",
        "two_rows",
        "valid_and_mismatched",
        "unconfigured_stream",
        "package",
        "pins_digest",
        "seal",
        "issue",
        "dataset",
        "prepared",
        "policy",
        "policy_definition",
        "runtime",
        "context",
        "stored_context",
        "operation",
        "state",
        "execute",
        "cleanup",
    ],
)
def test_lookup_rejects_uncertain_and_unaligned_rounds(
    defect: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    command, row = fixture_round()
    rows = [row]
    if defect == "no_rows":
        rows = []
    elif defect in {"two_rows", "valid_and_mismatched"}:
        rows += [row if defect == "two_rows" else fixture_round(STREAMS[1])[1]]
    elif defect == "unconfigured_stream":
        command, other = fixture_round("unconfigured")
        rows = [other]
    elif defect in {"seal", "issue", "dataset", "prepared", "policy", "runtime", "context"}:
        index = {
            "seal": 10,
            "issue": 4,
            "dataset": 5,
            "prepared": 6,
            "policy": 8,
            "runtime": 9,
            "context": 11,
        }
        row[index[defect]] = "0" * 64
    elif defect in {"package", "policy_definition"}:
        pins = row[3]["pins"]
        if defect == "package":
            pins["package_sha256"] = "0" * 64
        else:
            pins["policy"]["definition"] = {"different": True}
        row[2] = digest(pins)
    elif defect == "pins_digest":
        row[2] = "0" * 64
    elif defect == "operation":
        row[1] += "-wrong"
    elif defect == "state":
        row[3]["state"] = "failed"
    elif defect == "stored_context":
        row[3]["context"] = {"wrong": True}

    sentinel = "SYNTHETIC_PRIVATE_DB_ERROR"
    connection = Mock()
    connection.execute.return_value.fetchall.return_value = rows
    if defect == "execute":
        connection.execute.side_effect = RuntimeError(sentinel)

    @contextmanager
    def connect():
        yield connection
        if defect == "cleanup":
            raise RuntimeError(sentinel)

    inner = Mock()
    monkeypatch.setattr(editor_host, "bridge_application", inner)
    assert send(make_app(connect), environ_for(encoded(command))) == (
        503,
        {"status": "editorial_bridge_unavailable"},
    )
    inner.assert_not_called()
    assert "editor_transport_failure type=" in caplog.text
    assert sentinel not in caplog.text


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("bad_signature", 403),
        ("absent_signature", 403),
        ("stale_signature", 403),
        ("bad_signature_and_json", 403),
        ("wrong_issuer", 403),
        ("wrong_audience", 403),
        ("bad_json", 422),
        ("bad_shape", 422),
        ("bad_round", 422),
        ("v1", 422),
        ("short_read", 422),
        ("empty", 413),
        ("oversized", 413),
        ("transfer_encoding", 413),
        ("query", 404),
        ("raw_path", 404),
        ("method", 405),
        ("content_type", 422),
    ],
)
def test_rejects_before_database(change: str, expected: int) -> None:
    command, _ = fixture_round()
    changes = {
        "wrong_issuer": ("issuer", "wrong"),
        "wrong_audience": ("audience", "wrong"),
        "bad_shape": ("weekly_context", []),
        "bad_round": ("round_id", "invalid"),
        "v1": ("schema_version", "healthlab-editor-bridge-1"),
    }
    if change in changes:
        key, value = changes[change]
        command[key] = value
    raw = encoded(command)
    if change in {"bad_json", "bad_signature_and_json"}:
        raw = b"{synthetic invalid"
    if change == "empty":
        raw = b""
    if change == "oversized":
        raw = b" " * (MAX_BODY + 1)

    stamp = str(int(STAMP) - 61) if change == "stale_signature" else STAMP
    env = environ_for(raw, stamp)
    if change in {"bad_signature", "bad_signature_and_json"}:
        env["HTTP_X_HEALTHLAB_SIGNATURE"] = "0" * 64
    if change == "absent_signature":
        del env["HTTP_X_HEALTHLAB_SIGNATURE"]
    overrides = {
        "short_read": ("CONTENT_LENGTH", str(len(raw) + 1)),
        "transfer_encoding": ("HTTP_TRANSFER_ENCODING", "chunked"),
        "query": ("QUERY_STRING", "synthetic=1"),
        "raw_path": ("REQUEST_URI", "/command?"),
        "method": ("REQUEST_METHOD", "GET"),
        "content_type": ("CONTENT_TYPE", "text/plain"),
    }
    if change in overrides:
        key, value = overrides[change]
        env[key] = value
    connect = Mock()
    status, result = send(make_app(connect), env)
    assert status == expected and set(result) == {"status"}
    connect.assert_not_called()


def db_env(dsn: str = DSN, host: str = "db.example.test") -> dict[str, str]:
    return {
        "HEALTHLAB_ORCHESTRATION_DATABASE_URL": dsn,
        "HEALTHLAB_EDITORIAL_DB_HOST": host,
        "HEALTHLAB_EDITORIAL_DB_NAME": "weekly",
        "HEALTHLAB_EDITORIAL_DB_USER": "editor",
    }


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("postgresql:", "https:"),
        ("db.example.test", "other.example.test"),
        ("db.example.test", "db.example.test,other.example.test"),
        ("db.example.test", "db%2eexample.test"),
        (":5432/", ":6432/"),
        ("/weekly", "/other"),
        ("//editor:", "//other:"),
        ("sslmode=require", "sslmode=disable"),
        ("channel_binding=require", "channel_binding=disable"),
        ("sslmode=require", "sslmode=require&sslmode=require"),
        ("sslmode=require", "sslmode=require&hostaddr=127.0.0.1"),
        ("sslmode=require", "sslmode=require&options=synthetic"),
        ("binding=require", "binding=require#fragment"),
    ],
)
def test_database_url_rejects_overrides(old: str, new: str) -> None:
    with pytest.raises(ValueError, match="editor_database_target_denied"):
        editor_host._connection_factory(db_env(DSN.replace(old, new)))


def test_database_url_requires_direct_host() -> None:
    host = "db-pooler.example.test"
    with pytest.raises(ValueError, match="editor_database_target_denied"):
        editor_host._connection_factory(db_env(DSN.replace("db.example.test", host), host))


def test_database_connection_enforces_tls_and_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = Mock()
    connect = Mock(return_value=connection)
    monkeypatch.setitem(sys.modules, "psycopg", SimpleNamespace(connect=connect))
    factory = editor_host._connection_factory(db_env())
    connect.assert_not_called()
    connection.pgconn.ssl_in_use = True
    assert factory() is connection
    connect.assert_called_once_with(
        host="db.example.test",
        hostaddr="",
        port=5432,
        dbname="weekly",
        user="editor",
        password="synthetic@password",
        autocommit=True,
        sslmode="verify-full",
        sslrootcert="/etc/ssl/certs/ca-certificates.crt",
        channel_binding="require",
        gssencmode="disable",
        connect_timeout=3,
        options="-c statement_timeout=5000 -c lock_timeout=2000",
    )
    connection.pgconn.ssl_in_use = False
    with pytest.raises(ValueError, match="editor_database_tls_required"):
        factory()
    connection.close.assert_called_once()


def test_real_driver_reaches_the_network_without_a_service_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An empty libpq service name made every connection fail before the network."""
    psycopg = pytest.importorskip("psycopg")
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("PGSERVICE", "PGSERVICEFILE"):
        monkeypatch.delenv(name, raising=False)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    connect = psycopg.connect
    monkeypatch.setattr(
        psycopg, "connect", lambda **kw: connect(**{**kw, "host": "127.0.0.1", "port": port})
    )
    with pytest.raises(psycopg.OperationalError, match="(?i)connection refused"):
        editor_host._connection_factory(db_env())()


def test_validation_only_opens_no_database_or_listener(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(editor_host, "package_manifest", lambda _path: {"sha256": PACKAGE})
    monkeypatch.setattr(editor_host, "os", Mock(environ={}))
    connect = Mock(side_effect=AssertionError("unexpected database access"))
    listen = Mock(side_effect=AssertionError("unexpected listener"))
    monkeypatch.setattr(editor_host, "_connection_factory", connect)
    monkeypatch.setattr(editor_host, "make_server", listen)
    assert editor_host.main(["--worker-root", "/synthetic/worker"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "status": "validated_only",
        "package_sha256": PACKAGE,
    }
    connect.assert_not_called()
    listen.assert_not_called()


def test_serve_uses_quiet_synchronous_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(editor_host, "package_manifest", lambda _path: {"sha256": PACKAGE})
    runtime_env = {
        **db_env(),
        "HEALTHLAB_EDITORIAL_BRIDGE_SECRET": SECRET.decode(),
        "HEALTHLAB_EDITORIAL_AUDIENCE": AUDIENCE,
        "PORT": "8081",
    }
    monkeypatch.setattr(editor_host, "os", Mock(environ=runtime_env))
    monkeypatch.setattr(editor_host, "configure_logging", Mock())
    monkeypatch.setattr(editor_host.logging.getLogger("psycopg"), "disabled", False)
    connect = Mock()
    monkeypatch.setattr(editor_host, "_connection_factory", Mock(return_value=connect))
    server = Mock()

    @contextmanager
    def listener(*args):
        yield server

    listen = Mock(side_effect=listener)
    monkeypatch.setattr(editor_host, "make_server", listen)
    assert (
        editor_host.main(
            [
                "--worker-root",
                "/synthetic/worker",
                "--stream",
                STREAMS[0],
                "--stream",
                STREAMS[1],
                "--serve",
            ]
        )
        == 0
    )
    host, port, app, server_class, handler = listen.call_args.args
    assert (host, port, server_class, handler) == (
        "0.0.0.0",
        8081,
        editor_host.QuietServer,
        editor_host.QuietHandler,
    )
    assert send(app, environ_for(b"{}", "")) == (403, {"status": "bridge_forbidden"})
    server.serve_forever.assert_called_once_with()
    connect.assert_not_called()


@pytest.mark.parametrize(
    "streams", [(), ("main",), ("main", "main"), ("main", "bad:stream"), ("a", "b", "c")]
)
def test_serve_requires_two_distinct_valid_streams(
    streams: tuple[str, ...], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(editor_host, "package_manifest", lambda _path: {"sha256": PACKAGE})
    connect = Mock()
    monkeypatch.setattr(editor_host, "_connection_factory", connect)
    args = ["--worker-root", "/synthetic/worker", "--serve"]
    for stream in streams:
        args.extend(["--stream", stream])
    assert editor_host.main(args) == 1
    assert json.loads(capsys.readouterr().out) == {"status": "editor_start_blocked"}
    connect.assert_not_called()


def test_quiet_http_parser_strips_request_data() -> None:
    # Exercise the handler with in-memory streams and no bound endpoint.
    connection = Mock(spec=socket.socket)
    incoming = io.BytesIO(b"GET /SYNTHETIC_PRIVATE_PATH HTTP/SYNTHETIC_PRIVATE_VERSION\r\n\r\n")
    outgoing = io.BytesIO()
    connection.makefile.side_effect = [incoming, outgoing]
    handler = editor_host.QuietHandler.__new__(editor_host.QuietHandler)
    handler.request = handler.connection = connection
    handler.client_address = ("SYNTHETIC_PRIVATE_ADDRESS", 1)
    handler.rfile = incoming
    handler.wfile = outgoing
    handler.handle()
    response = outgoing.getvalue()
    assert response and b"SYNTHETIC_PRIVATE" not in response
