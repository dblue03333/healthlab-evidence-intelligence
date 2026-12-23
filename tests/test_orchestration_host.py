"""Private host failures must not escape or acknowledge success before cleanup."""

import json
from contextlib import contextmanager

import pytest

from healthlab.data import orchestration_bridge as host

PINS = {"stream": "synthetic-host", "cutoff": "2026-12-11T17:00:00+07:00"}
SENTINEL = "SYNTHETIC_SECRET_NOT_FOR_RESPONSE"


def test_connection_failure_returns_sanitized_json(caplog):
    def connection():
        raise RuntimeError(SENTINEL)

    app = host.bridge_application(connection, PINS, secret=b"S" * 32, audience="synthetic")
    statuses = []
    body = b"".join(app({}, lambda status, headers: statuses.append((status, headers))))
    assert len(statuses) == 1 and statuses[0][0] == "503 Service Unavailable"
    assert json.loads(body) == {"status": "editorial_bridge_unavailable"}
    assert SENTINEL not in body.decode() and SENTINEL not in caplog.text


@pytest.mark.parametrize("failure", ["claim_exit", "connection_exit"])
def test_success_not_acknowledged_until_cleanup(monkeypatch, caplog, failure):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            if failure == "connection_exit":
                raise RuntimeError(SENTINEL)

    class Journal:
        def __init__(self, *_):
            self.data = {"state": "complete", "issue_id": "a" * 32}

        @contextmanager
        def claim(self, *_):
            yield
            if failure == "claim_exit":
                raise RuntimeError(SENTINEL)

    class Native:
        def __init__(self, *_, **__):
            pass

        def __call__(self, environ, start_response):
            start_response("200 OK", [("Content-Type", "application/json")])
            return [b'{"status":"synthetic_success"}']

    monkeypatch.setattr(host, "Journal", Journal)
    monkeypatch.setattr(host, "EditorialBridge", Native)
    app = host.bridge_application(Connection, PINS, secret=b"S" * 32, audience="synthetic")
    statuses = []
    body = b"".join(app({}, lambda status, headers: statuses.append(status)))
    assert statuses == ["503 Service Unavailable"]
    assert json.loads(body) == {"status": "editorial_bridge_unavailable"}
    assert SENTINEL not in caplog.text


@pytest.mark.parametrize("late", [False, True])
def test_only_a_claim_that_never_started_is_reported_as_busy(monkeypatch, late):
    class Journal:
        def __init__(self, *_):
            self.data = {"state": "complete", "issue_id": "a" * 32}

        @contextmanager
        def claim(self, *_):
            if not late:
                raise host.OrchestrationError("orchestration_busy")
            yield
            raise host.OrchestrationError("orchestration_busy")

    class Native:
        def __init__(self, *_, **__):
            pass

        def __call__(self, environ, start_response):
            start_response("200 OK", [])
            return [b"{}"]

    @contextmanager
    def connection():
        yield None

    monkeypatch.setattr(host, "Journal", Journal)
    monkeypatch.setattr(host, "EditorialBridge", Native)
    app = host.bridge_application(connection, PINS, secret=b"S" * 32, audience="synthetic")
    statuses = []
    body = json.loads(b"".join(app({}, lambda status, _: statuses.append(status))))
    if late:
        assert (statuses, body) == (
            ["503 Service Unavailable"],
            {"status": "editorial_bridge_unavailable"},
        )
    else:
        assert (statuses, body) == (["409 Conflict"], {"status": "editor_busy"})
