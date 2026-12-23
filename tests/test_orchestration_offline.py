"""No database or provider is needed to validate the explicit runtime/build boundary."""

import hashlib
import json
import os
import socket
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

from healthlab.common import JsonObject
from healthlab.data import orchestration, orchestration_runtime
from healthlab.data.orchestration import Coordinator, package_manifest
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.orchestration_provider import BudgetedProvider
from healthlab.data.orchestration_runtime import main
from healthlab.data.weekly_context import cycle, digest
from healthlab.models import IngestionError
from healthlab.provider import Completion, FakeProvider
from healthlab.signal.contracts import Registry
from healthlab.signal.storage import CollectionStorage
from scripts.stage3_context import create_context
from tests.test_data_weekly import stored_weekly_storage
from tests.test_weekly_stage2 import NOW


@pytest.fixture
def roots():
    root = Path(__file__).resolve().parents[1]
    worker = Path(os.environ.get("HEALTHLAB_TEST_REVIEW_WORKER_ROOT", str(root.parent / "worker")))
    if not (worker / "scripts/weekly-admin.mjs").is_file():
        pytest.skip("Set paired Worker root for Stage3 offline runtime/build tests")
    return root, worker


def write_validation_request(
    tmp_path: Path, registry: Path, storage: Path, package_sha256: str, policy: JsonObject
) -> Path:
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
            "sha256": digest(policy),
            "definition": policy,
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
        "package_sha256": package_sha256,
        "source_config_sha256": digest(
            [
                hashlib.sha256(registry.read_bytes()).hexdigest(),
                hashlib.sha256(storage.read_bytes()).hexdigest(),
            ]
        ),
    }
    path = tmp_path / "request.json"
    path.write_text(json.dumps(request))
    return path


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
    path = write_validation_request(
        tmp_path,
        registry,
        storage,
        package_manifest(worker)["sha256"],
        json.loads((worker / "policies/review-policy-1.json").read_bytes()),
    )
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


@pytest.mark.parametrize(
    ("collection_status", "dataset_status", "execute", "expected_code", "expected"),
    [
        (
            None,
            None,
            False,
            3,
            {"status": "waiting", "error_code": "orchestration_collection_missing"},
        ),
        (
            None,
            None,
            True,
            3,
            {"status": "waiting", "error_code": "orchestration_collection_missing"},
        ),
        (
            "completed",
            None,
            False,
            3,
            {"status": "waiting", "error_code": "orchestration_collection_not_ready"},
        ),
        (
            "completed",
            "partial",
            False,
            3,
            {"status": "waiting", "error_code": "orchestration_collection_not_ready"},
        ),
        ("completed", "ready", False, 0, {"status": "validated_only", "package_sha256": "a" * 64}),
    ],
)
def test_reuse_only_checks_stored_dataset_before_coordinator_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    collection_status: str | None,
    dataset_status: str | None,
    execute: bool,
    expected_code: int,
    expected: JsonObject,
) -> None:
    import psycopg

    config = Path(__file__).resolve().parents[1] / "config"
    registry = config / "signal_sources.json"
    storage = config / "signal_storage_cloud.example.json"
    package_sha256 = "a" * 64
    path = write_validation_request(
        tmp_path, registry, storage, package_sha256, {"synthetic": True}
    )
    request = json.loads(path.read_bytes())
    stored = stored_weekly_storage(
        tmp_path / "stored",
        Registry.model_validate_json(registry.read_bytes()),
        cycle(NOW, request["stream"], datetime.fromisoformat(request["cutoff"])),
        collection_status=collection_status,
        dataset_status=dataset_status,
    )

    def fake_storage(config_path: Path) -> CollectionStorage:
        assert config_path == storage
        return stored

    def forbid_connect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Reuse-only probe attempted to open a coordinator connection")

    monkeypatch.setattr(
        orchestration_runtime, "package_manifest", lambda _: {"sha256": package_sha256}
    )
    monkeypatch.setattr(orchestration_runtime, "storage_from_config", fake_storage)
    monkeypatch.setattr(psycopg, "connect", forbid_connect)
    monkeypatch.setenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", "synthetic-never-connected")
    args = [
        "--request",
        str(path),
        "--worker-root",
        str(tmp_path),
        "--registry",
        str(registry),
        "--storage-config",
        str(storage),
        "--reuse-only",
    ]
    if execute:
        args.append("--execute")
    assert main(args) == expected_code
    assert json.loads(capsys.readouterr().out) == expected


def test_code_only_build_context_and_no_overwrite(roots, tmp_path):
    root, worker = roots
    output = tmp_path / "context"
    result = create_context(root, worker, output, {})
    assert result["status"] == "context_only_no_image_built" and len(result["unresolved"]) == 2
    assert "python/healthlab/data/orchestration_schema.sql" in result["files"]
    host_digest = result["files"]["python/healthlab/data/editor_host.py"]
    manifest = package_manifest(worker)
    assert manifest["files"]["pipeline/data/editor_host.py"] == host_digest
    assert manifest["sha256"] == digest(manifest["files"])
    assert "worker/scripts/weekly-admin.mjs" in result["files"]
    assert "pipeline/uv.lock" in result["files"]
    assert "pipeline/config/signal_sources.json" in result["files"]
    assert "pipeline/config/signal_sources_cloud.json" in result["files"]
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


@pytest.fixture
def budget_journal(monkeypatch: pytest.MonkeyPatch) -> Journal:
    # Stub persistence while exercising both real Journal budget methods.
    rows: dict[str, tuple[str, str, str | None, int, int]] = {}
    cursor = Mock()
    cursor.fetchall.side_effect = lambda: list(rows.values())

    def execute(query: str, params: tuple) -> Mock | None:
        if query.startswith("SELECT attempt_id"):
            return cursor
        if query.startswith("INSERT INTO healthlab_orchestration.attempts"):
            _, _, attempt, tokens, cost = params
            rows[attempt] = (attempt, "started", None, tokens, cost)
        elif query.startswith("UPDATE healthlab_orchestration.attempts"):
            ref, tokens, cost, _, _, attempt = params
            assert rows[attempt][1] == "started"
            rows[attempt] = (attempt, "completed", ref, tokens, cost)
        else:
            pytest.fail(f"Unexpected journal query: {query}")
        return None

    connection = Mock()
    connection.transaction.side_effect = nullcontext
    connection.execute.side_effect = execute
    journal = Journal(connection, "synthetic", "weekly")
    monkeypatch.setattr(journal, "fence", Mock())
    monkeypatch.setattr(journal, "put", Mock(return_value="receipt"))
    monkeypatch.setattr(journal, "save", Mock())
    journal.data = {
        "expires_at": time.time() + 3600,
        "pins": {
            "limits": {
                "calls": 10,
                "tokens": 5_000_000,
                "cost": 10,
                "request_tokens": 500_000,
                "request_cost": 5,
            },
            "pricing": {"cost_units_per_million_tokens": 10},
        },
    }
    return journal


@pytest.mark.parametrize(
    ("usage", "charge"),
    [
        pytest.param({"total_tokens": 100_001}, (100_001, 2), id="round-up"),
        pytest.param({"total_tokens": 0}, (1, 1), id="minimum-charge"),
        pytest.param({}, (500_000, 5), id="missing-usage"),
    ],
)
def test_attempt_settlement(budget_journal: Journal, usage: dict, charge: tuple[int, int]) -> None:
    provider = FakeProvider([Completion("{}", "fake-test", "stop", usage)])
    model = BudgetedProvider(budget_journal, provider, "main")

    def audit(_info: JsonObject, _content: bytes | None) -> None:
        assert [row[1:] for row in budget_journal.attempts()] == [("started", None, 500_000, 5)]

    model.complete_json([], audit, schema={"type": "object", "additionalProperties": False})
    assert [row[1:] for row in budget_journal.attempts()] == [("completed", "receipt", *charge)]


def test_cost_ceiling_uses_settled_charges(budget_journal: Journal) -> None:
    provider = FakeProvider(
        [
            Completion("{}", "fake-test", "stop", {"total_tokens": tokens})
            for tokens in (100_001, 100_001, 10, 500_000)
        ]
    )
    model = BudgetedProvider(budget_journal, provider, "main")
    schema = {"type": "object", "additionalProperties": False}

    # A cost of 10 fits only two worst-case reservations. Three cheap calls leave
    # exactly enough for one more reservation, which then consumes the balance.
    for index in range(4):
        model.complete_json(
            [{"role": "user", "content": str(index)}], lambda *_: None, schema=schema
        )
    assert [row[4] for row in budget_journal.attempts()] == [2, 2, 1, 5]
    with pytest.raises(OrchestrationError, match="^orchestration_budget_exceeded$"):
        model.complete_json(
            [{"role": "user", "content": "blocked"}], lambda *_: None, schema=schema
        )
    assert provider.calls == 4
    assert len(budget_journal.attempts()) == 4


@pytest.mark.parametrize(("tokens", "cost"), [(500_001, 5), (500_000, 6), (0, 5), (500_000, 0)])
def test_invalid_settlement_preserves_reservation(
    budget_journal: Journal, tokens: int, cost: int
) -> None:
    budget_journal.reserve("attempt", budget_journal.data["pins"]["limits"])
    with pytest.raises(OrchestrationError, match="^orchestration_settlement_invalid$"):
        budget_journal.complete_attempt("attempt", {}, charged_tokens=tokens, charged_cost=cost)
    assert budget_journal.attempts() == [("attempt", "started", None, 500_000, 5)]


@pytest.mark.parametrize(
    ("limits", "allowed"),
    [
        pytest.param({"tokens": 500_000, "cost": 5}, True, id="one-reservation-fits"),
        pytest.param({"calls": 9}, False, id="too-few-calls"),
        pytest.param({"cost": 4}, False, id="cost-below-one-reservation"),
        pytest.param({"tokens": 499_999}, False, id="tokens-below-one-reservation"),
    ],
)
def test_editorial_budget_preflight(
    budget_journal: Journal,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    limits: dict[str, int],
    allowed: bool,
) -> None:
    budget_journal.data["pins"]["limits"].update(limits)
    budget_journal.data.update(editorial_complete=True, issue_id="synthetic-issue")
    coordinator = Coordinator(budget_journal, tmp_path, Mock(), Mock(), Mock(), Mock())
    source, native, load_issue = Mock(), Mock(), Mock()
    monkeypatch.setattr(orchestration.issue, "load_issue", load_issue)
    weekly = {"document_ids": ["a", "b", "c"]}

    if allowed:
        coordinator.editorial(source, native, weekly, "synthetic-prepared")
        load_issue.assert_called_once_with(native, "synthetic-issue")
    else:
        with pytest.raises(OrchestrationError, match="^orchestration_plan_budget_shortfall$"):
            coordinator.editorial(source, native, weekly, "synthetic-prepared")
        load_issue.assert_not_called()


@pytest.mark.parametrize(
    ("name", "usage", "expected"),
    [
        ("DeepSeek-V4.1-Flash", (1000, 100, 1100), 400),
        ("GLM-5.3-Flash", (1000, 100, 1100), 80),
        ("GLM-5.3-Flash", (1, 1, 2), 1),
        ("GLM-5.3-Flash", (None, None, 2), 78644),
        ("GLM-5.3-Flash", (1000, 1, 1000), None),
        ("GLM-5.3-Flash", (True, 1, 2), None),
        ("GLM-5.3-Flash", (100, 16385, 16485), None),
    ],
)
def test_fpt_split_settlement(
    budget_journal: Journal, name: str, usage: tuple, expected: int | None
) -> None:
    from healthlab.data.orchestration_provider import FPT_PRICE_ID

    pins = budget_journal.data["pins"]
    pins["pricing"] = {"id": FPT_PRICE_ID, "cost_units_per_million_tokens": 1200000}
    pins["limits"].update(cost=500000, request_tokens=65536, request_cost=78644)
    counts = dict(zip(("prompt_tokens", "completion_tokens", "total_tokens"), usage, strict=True))
    provider = Mock()
    provider.identity.return_value = {"model": name, "max_tokens": 16384}
    provider.complete_json.return_value = Completion("{}", name, "stop", counts)
    model = BudgetedProvider(budget_journal, provider, "recall")
    if expected is None:
        with pytest.raises(OrchestrationError, match="token_violation"):
            model.complete_json([], lambda *_: None, schema={})
        with pytest.raises(OrchestrationError, match="reconciliation_required"):
            model.complete_json([], lambda *_: None, schema={})
        assert budget_journal.attempts()[0][1:] == ("started", None, 65536, 78644)
    else:
        model.complete_json([], lambda *_: None, schema={})
        assert budget_journal.attempts()[0][4] == expected
    provider.complete_json.assert_called_once()


def test_fpt_split_pins_enforce_reservation_and_cap(tmp_path: Path) -> None:
    from datetime import datetime

    from healthlab.data.orchestration_provider import FPT_PRICE_ID

    path = write_validation_request(tmp_path, Path(__file__), Path(__file__), "a" * 64, {"v": 1})
    pins = json.loads(path.read_bytes())
    now = datetime.fromisoformat(pins["cutoff"])
    pins["pricing"].update(id=FPT_PRICE_ID, cost_units_per_million_tokens=1_200_000)
    pins["limits"].update(cost=1_000_000, request_tokens=65_536, request_cost=78_644)
    pins["main_provider"].update(provider="fpt", model="DeepSeek-V4.1-Flash")
    pins["recall_provider"].update(provider="fpt", model="GLM-5.3-Flash")
    assert orchestration.validate_request(pins, now) == pins
    for section, key, value in (
        ("limits", "cost", 1_000_001),
        ("limits", "request_cost", 78_643),
        ("pricing", "cost_units_per_million_tokens", 1_199_999),
        ("main_provider", "model", "unpriced"),
        ("recall_provider", "provider", "unknown"),
    ):
        invalid = {**pins, section: {**pins[section], key: value}}
        with pytest.raises(OrchestrationError, match="request_invalid"):
            orchestration.validate_request(invalid, now)


SCHEMA: JsonObject = {"type": "object", "additionalProperties": False}


@pytest.mark.parametrize("code", ["provider_not_sent", "provider_quota_or_rate"])
def test_unprocessed_request_is_resent_under_one_reservation(
    budget_journal: Journal, code: str
) -> None:
    provider = FakeProvider(
        [
            IngestionError(code, "synthetic"),
            Completion("{}", "fake-test", "stop", {"total_tokens": 10}),
        ]
    )
    waits: list[float] = []
    model = BudgetedProvider(budget_journal, provider, "main", sleep=waits.append)
    model.complete_json([], lambda *_: None, schema=SCHEMA)
    assert waits == [5] and provider.calls == 2
    assert [r[1] for r in budget_journal.attempts()] == ["completed"]
    assert "recoveries" not in budget_journal.data


@pytest.mark.parametrize(
    ("code", "tries"),
    [("provider_not_sent", 3), ("provider_quota_or_rate", 3), ("provider_auth", 1)],
)
def test_unprocessed_request_never_blocks_the_next_run(
    budget_journal: Journal, code: str, tries: int
) -> None:
    provider = FakeProvider(
        [IngestionError(code, "synthetic")] * tries
        + [Completion("{}", "fake-test", "stop", {"total_tokens": 10})]
    )
    model = BudgetedProvider(budget_journal, provider, "main", sleep=lambda _: None)
    with pytest.raises(OrchestrationError, match=f"^orchestration_{code}$"):
        model.complete_json([], lambda *_: None, schema=SCHEMA)
    assert provider.calls == tries
    assert [r[1:] for r in budget_journal.attempts()] == [("completed", "receipt", 1, 1)]
    # The same request gets a new attempt. The old one stays for the audit.
    model.complete_json([], lambda *_: None, schema=SCHEMA)
    assert len(budget_journal.attempts()) == 2
    assert [r["kind"] for r in budget_journal.data["recoveries"]] == ["not_sent"]


@pytest.mark.parametrize(
    "code", ["provider_timeout", "provider_transport", "provider_http", "provider_envelope"]
)
def test_unknown_result_is_never_resent_automatically(budget_journal: Journal, code: str) -> None:
    provider = FakeProvider([IngestionError(code, "synthetic")])
    model = BudgetedProvider(budget_journal, provider, "main", sleep=lambda _: None)
    with pytest.raises(IngestionError):
        model.complete_json([], lambda *_: None, schema=SCHEMA)
    with pytest.raises(OrchestrationError, match="reconciliation_required"):
        model.complete_json([], lambda *_: None, schema=SCHEMA)
    assert provider.calls == 1
    assert budget_journal.attempts()[0][1:] == ("started", None, 500_000, 5)


def test_operator_recovery_keeps_the_full_charge_and_cannot_repeat(
    budget_journal: Journal,
) -> None:
    provider = FakeProvider(
        [
            IngestionError("provider_timeout", "synthetic"),
            Completion("{}", "fake-test", "stop", {"total_tokens": 10}),
        ]
    )
    model = BudgetedProvider(budget_journal, provider, "main", sleep=lambda _: None)
    with pytest.raises(IngestionError):
        model.complete_json([], lambda *_: None, schema=SCHEMA)
    attempt = budget_journal.attempts()[0][0]
    retire = {"reason": "synthetic check", "actor": "operator"}
    with pytest.raises(OrchestrationError, match="recovery_invalid"):
        budget_journal.supersede(attempt, kind="invalid_answer", **retire)
    budget_journal.supersede(attempt, kind="unknown", **retire)
    with pytest.raises(OrchestrationError, match="recovery_invalid"):
        budget_journal.supersede(attempt, kind="unknown", **retire)
    model.complete_json([], lambda *_: None, schema=SCHEMA)
    charges = {r[0]: r[3:] for r in budget_journal.attempts()}
    assert charges[attempt] == (500_000, 5) and len(charges) == 2


def test_unexpected_model_is_settled_in_full_and_stays_blocked(budget_journal: Journal) -> None:
    from healthlab.data.orchestration_provider import FPT_PRICE_ID

    pins = budget_journal.data["pins"]
    pins["pricing"] = {"id": FPT_PRICE_ID, "cost_units_per_million_tokens": 1_200_000}
    pins["limits"].update(cost=500_000, request_tokens=65_536, request_cost=78_644)
    receipt = {"content": "{}", "actual_model": "other", "finish_reason": "stop", "usage": {}}
    provider = Mock()
    provider.identity.return_value = {"model": "GLM-5.3-Flash", "max_tokens": 16_384}
    provider.complete_json.return_value = Completion(**receipt)
    budget_journal.read = Mock(return_value=json.dumps(receipt).encode())
    model = BudgetedProvider(budget_journal, provider, "recall")
    for _ in range(2):
        with pytest.raises(OrchestrationError, match="^orchestration_provider_model_mismatch$"):
            model.complete_json([], lambda *_: None, schema={})
    provider.complete_json.assert_called_once()
    assert budget_journal.attempts()[0][1:] == ("completed", "receipt", 65_536, 78_644)


def test_connection_failure_is_known_as_not_sent() -> None:
    import httpx

    from healthlab.config import FPTSettings
    from healthlab.provider import FPTProvider, stops_batch

    assert stops_batch("orchestration_budget_exceeded") and stops_batch("provider_not_sent")
    assert not stops_batch("ValueError") and not stops_batch("provider_timeout")
    for error, code in (
        (httpx.ConnectError("x"), "provider_not_sent"),
        (httpx.ConnectTimeout("x"), "provider_not_sent"),
        (httpx.ReadTimeout("x"), "provider_timeout"),
        (httpx.ReadError("x"), "provider_transport"),
    ):

        def fail(_request: httpx.Request, error: Exception = error) -> httpx.Response:
            raise error

        with httpx.Client(transport=httpx.MockTransport(fail)) as client:
            provider = FPTProvider(
                FPTSettings(_env_file=None, api_key="fixture-secret"), client=client
            )
            with pytest.raises(IngestionError) as caught:
                provider.complete_json(
                    [{"role": "user", "content": "x"}], lambda *_: None, schema=SCHEMA
                )
        assert caught.value.code == code


def test_one_unusable_article_is_withheld_and_visible() -> None:
    from healthlab.data.weekly_context import eligibility, withheld
    from healthlab.editorial.contracts import MAX_BODY_CHARS

    window = cycle(NOW, "synthetic-weekly")
    day = window["capture_window"]["maxdate"]
    records = [
        {"document_id": name, "source_id": "s", "publication_date": day, "body": body}
        for name, body in (
            ("empty", ""),
            ("long", "x" * (MAX_BODY_CHARS + 1)),
            ("missing", None),
            ("ok", "x" * MAX_BODY_CHARS),
        )
    ]
    history: JsonObject = {
        "schema_version": "healthlab-weekly-history-1",
        "stream_id": "synthetic-weekly",
        "revision": 0,
        "admissions": [],
    }
    value = eligibility(window, history, digest(history), "d" * 64, records)
    assert value["document_ids"] == ["ok"]
    assert [(r["document_id"], r["reason"]) for r in withheld(value, records)] == [
        ("empty", "body_missing"),
        ("long", "body_too_long"),
        ("missing", "body_missing"),
    ]


def test_admin_error_exposes_only_known_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = orchestration.NodeAdmin(tmp_path, "postgresql://synthetic-never-connected/db")
    for error, code in (
        ("invalid_roster", "orchestration_admin_invalid_roster"),
        ("private text", "orchestration_admin_failed"),
    ):
        monkeypatch.setattr(
            orchestration.subprocess,
            "run",
            lambda *_a, error=error, **_k: Mock(returncode=1, stdout=json.dumps({"error": error})),
        )
        with pytest.raises(OrchestrationError, match=f"^{code}$"):
            admin("preflight", {}, Mock(stream="s", epoch=1, pid=1))


@pytest.mark.parametrize("role", ["classify", "scope", "review"])
def test_longest_allowed_article_fits_the_recommended_request_limit(role: str) -> None:
    """One article must never stop the week because its request is too large to reserve."""
    from healthlab.data.weekly_context import canonical
    from healthlab.editorial.contracts import MAX_BODY_CHARS, WEEKLY_VERSION
    from healthlab.editorial.prompts import messages
    from tests.test_editorial import WINDOW, proposal, row

    # A date in every sentence is the worst case: each one adds a date candidate.
    sentence = "Ngày 10/10/2026, Bộ Y tế đề xuất mở rộng phục hồi chức năng cho người cao tuổi. "
    article = row((sentence * MAX_BODY_CHARS)[:MAX_BODY_CHARS])
    prompt, schema = messages(
        role, article, WINDOW, proposal() if role == "review" else None, version=WEEKLY_VERSION
    )
    size = len(canonical([prompt, schema.model_json_schema()])) + 16_384 + 512
    assert size <= 131_072
