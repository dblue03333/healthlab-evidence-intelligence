"""No database or provider is needed to validate the explicit runtime/build boundary."""

import hashlib
import json
import os
import socket
from pathlib import Path

import pytest

from healthlab.data.orchestration import package_manifest
from healthlab.data.orchestration_runtime import main
from healthlab.data.weekly_context import digest
from healthlab.provider import FakeProvider
from scripts.stage3_context import create_context


@pytest.fixture
def roots():
    root = Path(__file__).resolve().parents[1]
    worker = Path(os.environ.get("HEALTHLAB_TEST_REVIEW_WORKER_ROOT", str(root.parent / "worker")))
    if not (worker / "scripts/weekly-admin.mjs").is_file():
        pytest.skip("Set paired Worker root for Stage3 offline runtime/build tests")
    return root, worker


def test_validation_only_reads_no_environment_secret_or_network(
    roots, tmp_path, monkeypatch, capsys
):
    root, worker = roots
    registry = root / "config/signal_sources.json"
    storage = root / "config/signal_storage_cloud.example.json"

    def forbidden(*_args, **_kwargs):
        raise AssertionError("validation_connected")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.delenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", raising=False)
    identity = FakeProvider([]).identity()
    request = {
        "stream": "synthetic-validation",
        "cutoff": "2026-11-27T17:00:00+07:00",
        "opens_at": "2026-11-27T18:00:00+07:00",
        "due_at": "2026-12-06T18:00:00+07:00",
        "reviewers": ["one@example.test", "two@example.test"],
        "seed": "synthetic-stage3-seed",
        "sample_size": 10,
        "policy": {
            "policy_version": "review-policy-1",
            "sha256": digest(json.loads((worker / "policies/review-policy-1.json").read_bytes())),
            "definition": json.loads((worker / "policies/review-policy-1.json").read_bytes()),
        },
        "main_provider": identity,
        "recall_provider": identity,
        "limits": {
            "calls": 40,
            "tokens": 40_000_000,
            "cost": 40,
            "request_tokens": 1_000_000,
            "request_cost": 1,
            "seconds": 3600,
            "workers": 1,
            "storage_bytes": 1_000_000,
        },
        "pricing": {
            "id": "synthetic-price-1",
            "cost_units_per_million_tokens": 1,
            "accounting_contract": "utf8-envelope-bound-1",
        },
        "package_sha256": package_manifest(worker)["sha256"],
        "source_config_sha256": digest(
            [
                hashlib.sha256(registry.read_bytes()).hexdigest(),
                hashlib.sha256(storage.read_bytes()).hexdigest(),
            ]
        ),
    }
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    assert (
        main(
            [
                "--request",
                str(path),
                "--worker-root",
                str(worker),
                "--storage-config",
                str(storage),
                "--registry",
                str(registry),
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "validated_only"


def test_code_only_build_context_and_no_overwrite(roots, tmp_path):
    root, worker = roots
    output = tmp_path / "context"
    result = create_context(root, worker, output, {})
    assert result["status"] == "context_only_no_image_built" and len(result["unresolved"]) == 2
    assert "python/healthlab/data/orchestration_schema.sql" in result["files"]
    assert "worker/scripts/weekly-admin.mjs" in result["files"]
    assert "pipeline/uv.lock" in result["files"]
    assert "pipeline/config/signal_sources.json" in result["files"]
    package = json.loads((output / "worker/package.json").read_bytes())
    lock = json.loads((output / "worker/package-lock.json").read_bytes())
    assert package["dependencies"]["pg"] == lock["packages"][""]["dependencies"]["pg"]
    assert not lock["packages"]["node_modules/pg"].get("dev", False)
    assert not any(
        ".env" in path or "outputs/" in path or "node_modules" in path for path in result["files"]
    )
    for rel, expected in result["files"].items():
        assert hashlib.sha256((output / rel).read_bytes()).hexdigest() == expected
    with pytest.raises(ValueError, match="already_exists"):
        create_context(root, worker, output, {})
    with pytest.raises(ValueError, match="digest_pinned"):
        create_context(root, worker, tmp_path / "invalid", {"node": "node:latest"})


def test_weekly_prompt_bytes_survive_jsonb_map_reordering(tmp_path):
    from healthlab.editorial.contracts import WEEKLY_VERSION
    from healthlab.editorial.prompts import messages
    from tests.test_weekly_stage2 import synthetic_source

    _, _, records, context = synthetic_source(tmp_path / "source")
    records[0].setdefault("selection_date", records[0]["publication_date"])
    records[0].setdefault("selection_date_basis", "publication")
    question = {**context["cycle"]["reporting_window"], "weekly_context": context}
    reordered = json.loads(json.dumps(question, sort_keys=True))
    first, _ = messages("classify", records[0], question, version=WEEKLY_VERSION)
    second, _ = messages("classify", records[0], reordered, version=WEEKLY_VERSION)
    assert first == second
