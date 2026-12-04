"""Shared conservative reservations and durable model receipts, including recall."""

import json
import time
from collections.abc import Callable
from dataclasses import asdict
from typing import Any

from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.weekly_context import canonical, digest
from healthlab.provider import Audit, Completion, Provider


class BudgetedProvider:
    def __init__(
        self,
        journal: Journal,
        provider: Provider,
        role: str,
        checkpoint: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.journal, self.provider, self.role = journal, provider, role
        self.checkpoint = checkpoint

    def identity(self) -> dict[str, Any]:
        return self.provider.identity()

    def complete_json(self, messages: list[dict], audit: Audit, *, schema: dict) -> Completion:
        j = self.journal
        limits = j.data["pins"]["limits"]
        if time.time() > j.data["expires_at"]:
            raise OrchestrationError("orchestration_duration_exceeded")
        # Conservative byte-based input bound includes schema/envelope allowance.
        # A future live provider must separately approve this accounting contract.
        output = self.identity().get("max_tokens", 0)
        if (
            not isinstance(output, int)
            or output <= 0
            or len(canonical([messages, schema])) + output + 512 > limits["request_tokens"]
        ):
            raise OrchestrationError("orchestration_request_token_bound")
        attempt = digest([self.role, self.identity(), messages, schema])
        old = j.reserve(attempt, limits)
        if old:
            return Completion(**json.loads(j.read(old)))
        # Any exception or process loss after reservation leaves a charged unknown.
        # It deliberately blocks every subsequent automatic provider dispatch.
        completion = self.provider.complete_json(messages, audit, schema=schema)
        usage = completion.usage
        tokens = usage.get("total_tokens")
        if tokens is not None and (
            type(tokens) is not int or tokens < 0 or tokens > limits["request_tokens"]
        ):
            raise OrchestrationError("orchestration_provider_token_violation")
        if tokens is None:
            charged_tokens = limits["request_tokens"]
            charged_cost = limits["request_cost"]
        else:
            pricing = j.data["pins"]["pricing"]
            charged_tokens = max(1, tokens)
            cost_numerator = charged_tokens * pricing["cost_units_per_million_tokens"]
            charged_cost = min(limits["request_cost"], max(1, -(-cost_numerator // 1_000_000)))
        j.complete_attempt(
            attempt, asdict(completion), charged_tokens=charged_tokens, charged_cost=charged_cost
        )
        self.checkpoint(self.role + "_receipt")
        return completion

    def complete(self, messages: list[dict], audit: Audit) -> Completion:
        raise OrchestrationError("orchestration_closed_schema_required")

    def complete_json_object(
        self, messages: list[dict], audit: Audit, *, schema: dict
    ) -> Completion:
        raise OrchestrationError("orchestration_closed_schema_required")
