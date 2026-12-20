"""Prepare and validate weekly classification independently of review assignment."""

from typing import Any

from healthlab.common import decode_model_json
from healthlab.data.orchestration_journal import OrchestrationError
from healthlab.data.weekly_context import article_context, canonical, digest, validate_eligibility
from healthlab.editorial.contracts import WEEKLY_VERSION, canonical_proposal, resolve_reference_ids
from healthlab.editorial.prompts import messages
from healthlab.provider import Completion


def classification_plan(context: dict, records: list[dict], limits: dict) -> list[dict]:
    validate_eligibility(context, context["dataset_id"], records)
    selected = set(context["document_ids"])
    plan = []
    for row in sorted(records, key=lambda r: r["document_id"]):
        if row["document_id"] not in selected:
            continue
        # Membership and cumulative history stay local. Only this article needs attribution.
        window = {
            **context["cycle"]["reporting_window"],
            "weekly_context": {
                "cycle": context["cycle"],
                "article": article_context(context, row),
            },
        }
        prompt, model = messages("classify", row, window, None, None, version=WEEKLY_VERSION)
        schema = model.model_json_schema()
        bound = len(canonical([prompt, schema])) + limits["output"] + 512
        if not row["body"] or bound > limits["request_tokens"]:
            raise OrchestrationError("orchestration_request_token_bound")
        plan.append(
            {"row": row, "window": window, "prompt": prompt, "schema": schema, "bound": bound}
        )
    if len(plan) != len(selected) or len(plan) > limits["calls"]:
        raise OrchestrationError("orchestration_plan_budget_shortfall")
    return plan


def proposal(entry: dict, completion: Completion) -> dict[str, Any]:
    if completion.finish_reason != "stop":
        raise OrchestrationError("classification_incomplete")
    return canonical_proposal(
        resolve_reference_ids(
            decode_model_json(completion.content), entry["row"], version=WEEKLY_VERSION
        ),
        entry["row"],
        entry["window"],
        version=WEEKLY_VERSION,
    )


def classification_pins(request: dict, prepared: str, plan: list[dict]) -> dict:
    return {
        **{k: v for k, v in request.items() if k != "reviewers"},
        "classification_input": prepared,
        "classification_prompts": digest([[p["prompt"], p["schema"]] for p in plan]),
    }


def replay_classification(
    request: dict, prepared: str, plan: list[dict], data: dict, receipts: dict[str, bytes]
) -> dict[str, dict]:
    """Revalidate a completed batch without a provider or assignment side effects.

    The caller supplies completed journal receipts keyed by attempt ID. Additional
    receipts from subsequent editorial phases are ignored.
    """
    pins = classification_pins(request, prepared, plan)
    if data.get("pins") != pins or data.get("state") != "classified_unassigned":
        raise OrchestrationError("classification_snapshot_mismatch")
    provider = pins["main_provider"]
    results = {}
    for entry in plan:
        doc = entry["row"]["document_id"]
        attempt = digest(["classify", provider, entry["prompt"], entry["schema"]])
        if attempt not in receipts or doc in results:
            raise OrchestrationError("classification_receipt_missing")
        completion = Completion(**decode_model_json(receipts[attempt].decode()))
        if completion.actual_model != provider["model"]:
            raise OrchestrationError("orchestration_provider_mismatch")
        results[doc] = proposal(entry, completion)
    if {doc: digest(result) for doc, result in results.items()} != data.get("classification"):
        raise OrchestrationError("classification_result_mismatch")
    return results
