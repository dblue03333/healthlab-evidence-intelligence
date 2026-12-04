"""Cleanup failure must produce one blocked document and no success acknowledgement."""

import json
from types import SimpleNamespace

import pytest

from healthlab.data import orchestration_runtime as runtime
from healthlab.data.weekly_context import digest


@pytest.mark.parametrize("failure", ["connection_exit", "provider_close", "temporary_exit"])
def test_cleanup_failure_single_json_without_dispatch(tmp_path, monkeypatch, capsys, failure):
    import psycopg

    from healthlab import config, provider

    secret = "SYNTHETIC_CLEANUP_SENTINEL"
    paths = {}
    for name in ("request", "registry", "storage"):
        paths[name] = tmp_path / (name + ".json")
        paths[name].write_text("{}")
    identity = {
        "model": "fake-test",
        "max_tokens": 4096,
        "base_url": "https://synthetic.example.test/v1",
    }
    pins = {
        "package_sha256": "a" * 64,
        "source_config_sha256": digest([__import__("hashlib").sha256(b"{}").hexdigest()] * 2),
        "stream": "synthetic-cleanup",
        "cutoff": "2026-12-11T17:00:00+07:00",
        "main_provider": identity,
        "recall_provider": identity,
    }
    monkeypatch.setattr(runtime, "validate_request", lambda *_: pins)
    monkeypatch.setattr(runtime, "package_manifest", lambda *_: {"sha256": "a" * 64})
    monkeypatch.setenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", "synthetic-never-connected")

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            if failure == "connection_exit":
                raise RuntimeError(secret)

    closed = []

    class Provider:
        def __init__(self, *_args, **_kwargs):
            pass

        def close(self):
            closed.append(self)
            if failure == "provider_close":
                raise RuntimeError(secret)

    class Coordinator:
        def __init__(self, *args):
            self.factory = args[5]

        def run(self, *_args, **_kwargs):
            if failure == "provider_close":
                self.factory("main")
                self.factory("recall")
            return {"status": "complete", "model_attempts": 0}

    monkeypatch.setattr(psycopg, "connect", lambda *_args, **_kwargs: Connection())
    monkeypatch.setattr(config, "FPTSettings", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(provider, "FPTProvider", Provider)
    monkeypatch.setattr(runtime, "Coordinator", Coordinator)
    if failure == "temporary_exit":

        class Temporary:
            def __init__(self, **_kwargs):
                pass

            def __enter__(self):
                return str(tmp_path / "synthetic-cache")

            def __exit__(self, *_args):
                raise RuntimeError(secret)

        monkeypatch.setattr(runtime, "TemporaryDirectory", Temporary)
    code = runtime.main(
        [
            "--request",
            str(paths["request"]),
            "--worker-root",
            str(tmp_path),
            "--registry",
            str(paths["registry"]),
            "--storage-config",
            str(paths["storage"]),
            "--execute",
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    result = json.loads(captured.out)  # Rejects any second document/trailing success.
    assert result["status"] == "blocked" and "complete" not in captured.out
    assert secret not in captured.out and secret not in captured.err
    if failure == "provider_close":
        assert len(closed) == 2
