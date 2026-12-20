"""Unassigned classification can be prepared before any accounts exist."""

import json
from pathlib import Path

import pytest

from healthlab.data.orchestration_journal import OrchestrationError
from scripts.weekly_classify import classification_pins, classification_plan
from tests.test_weekly_stage2 import synthetic_source


def test_unassigned_plan(tmp_path: Path) -> None:
    _, _, rows, context = synthetic_source(tmp_path / "source")
    for row in rows:
        row.setdefault("selection_date", row["publication_date"])
        row.setdefault("selection_date_basis", "publication")
    limits = {"calls": 500, "request_tokens": 65536, "output": 8192}
    plan = classification_plan(context, rows, limits)
    assert [p["row"]["document_id"] for p in plan] == context["document_ids"]
    for p in plan:
        content = json.loads(p["prompt"][-1]["content"])
        assert "history" not in content["weekly_context"]
        assert content["weekly_context"]["cycle"] == context["cycle"]
        assert content["article"]["passages"]
    pins = classification_pins({"limits": limits}, "a" * 64, plan)
    assert "reviewers" not in pins
    assert pins == classification_pins(
        {"limits": limits, "reviewers": ["new", "other"]},
        "a" * 64,
        classification_plan(context, rows[::-1], limits),
    )
    assert pins != classification_pins({"limits": limits}, "b" * 64, plan)
    with pytest.raises(OrchestrationError, match="request_token_bound"):
        classification_plan(context, rows, limits | {"request_tokens": 8192})


def test_replay_after_roster_change_no_provider(tmp_path: Path) -> None:
    from dataclasses import asdict

    from healthlab.data.weekly_context import canonical, digest
    from healthlab.provider import Completion
    from scripts.weekly_classify import proposal, replay_classification
    from tests.test_weekly_stage2 import classifier

    _, _, rows, context = synthetic_source(tmp_path / "source")
    for row in rows:
        row.setdefault("selection_date", row["publication_date"])
        row.setdefault("selection_date_basis", "publication")
    plan = classification_plan(
        context, rows, {"calls": 500, "request_tokens": 65536, "output": 8192}
    )
    model = {"model": "fake-test"}
    request = {"main_provider": model}
    answer = Completion(json.dumps(classifier()), "fake-test", "stop", {})
    receipts = {
        digest(["classify", model, p["prompt"], p["schema"]]): canonical(asdict(answer))
        for p in plan
    }
    data = {
        "state": "classified_unassigned",
        "pins": classification_pins(request, "a" * 64, plan),
        "classification": {p["row"]["document_id"]: digest(proposal(p, answer)) for p in plan},
    }
    request["reviewers"] = ["new", "other"]
    restored = replay_classification(request, "a" * 64, plan, data, receipts)
    assert sorted(restored) == context["document_ids"]
    with pytest.raises(OrchestrationError, match="snapshot_mismatch"):
        replay_classification(request, "b" * 64, plan, data, receipts)
    with pytest.raises(OrchestrationError, match="receipt_missing"):
        replay_classification(request, "a" * 64, plan, data, {})
    data["classification"] = {}
    with pytest.raises(OrchestrationError, match="result_mismatch"):
        replay_classification(request, "a" * 64, plan, data, receipts)
