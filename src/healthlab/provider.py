"""Small provider interface; no silent retry or fallback between models."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

import httpx

from healthlab.common import JsonObject, utc_now
from healthlab.config import FPTSettings
from healthlab.models import IngestionError

Audit = Callable[[JsonObject, bytes | None], None]

# The provider certainly did not process these requests, so they may be sent again.
UNPROCESSED_CODES = frozenset({"provider_not_sent", "provider_auth", "provider_quota_or_rate"})


def stops_batch(code: str) -> bool:
    """Whether every later call in the same batch would fail for the same reason."""
    return (
        code in UNPROCESSED_CODES
        or code == "provider_envelope"
        or code.startswith("orchestration_")
    )


def json_schema_format(schema: JsonObject) -> JsonObject:
    if schema.get("type") != "object" or schema.get("additionalProperties") is not False:
        raise ValueError("Structured output requires a closed object schema")
    return {
        "type": "json_schema",
        "json_schema": {"name": "healthlab_signal", "strict": True, "schema": schema},
    }


def schema_digest(schema: JsonObject) -> str:
    return hashlib.sha256(
        json.dumps(schema, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8")
    ).hexdigest()


@dataclass
class Completion:
    content: str
    actual_model: str
    finish_reason: str
    usage: dict


class Provider(Protocol):
    def identity(self) -> JsonObject: ...
    def complete(self, messages: list[JsonObject], audit: Audit) -> Completion: ...
    def complete_json(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion: ...
    def complete_json_object(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion: ...


class FPTProvider:
    def __init__(
        self,
        settings: FPTSettings,
        client: httpx.Client | None = None,
        *,
        cache_only=False,
        lazy=False,
    ) -> None:
        if not cache_only and not lazy:
            settings.validate_online()
        self.settings = settings
        self.cache_only = cache_only
        self.client = (
            None
            if cache_only
            else (client if lazy else (client or httpx.Client(timeout=settings.timeout)))
        )
        self.owns_client = client is None and not cache_only

    def identity(self) -> JsonObject:
        return {
            "provider": "fpt",
            "adapter_version": "fpt-chat-2",
            "base_url": self.settings.base_url.rstrip("/"),
            "model": self.settings.model,
            "temperature": 0.0,
            "max_tokens": self.settings.max_tokens,
            "request_options": self.request_options(),
        }

    def request_options(self) -> JsonObject:
        if self.settings.thinking_mode == "provider_default":
            return {}
        return {"thinking": {"type": self.settings.thinking_mode}}

    def close(self) -> None:
        if self.owns_client and self.client is not None:
            self.client.close()

    def complete(self, messages: list[JsonObject], audit: Audit) -> Completion:
        return self._complete(messages, audit)

    def complete_json(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion:
        """Request strict schema output explicitly; never retry as unconstrained text."""
        return self._complete(messages, audit, response_format=json_schema_format(schema))

    def complete_json_object(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion:
        """Request JSON syntax; the supplied schema remains a locally validated contract."""
        json_schema_format(schema)
        return self._complete(
            messages, audit, response_format={"type": "json_object"}, contract=schema
        )

    def _complete(
        self,
        messages: list[JsonObject],
        audit: Audit,
        *,
        response_format: JsonObject | None = None,
        contract: JsonObject | None = None,
    ) -> Completion:
        if self.cache_only:
            raise IngestionError(
                "cache_miss", "No valid cached extraction; cache-only mode does not call FPT"
            )
        self.settings.validate_online()
        if self.client is None:
            self.client = httpx.Client(timeout=self.settings.timeout)
        key = self.settings.api_key.get_secret_value()
        event: JsonObject = {
            "provider": "fpt",
            "request_options": self.request_options(),
            "started_at": utc_now(),
            "http_status": None,
            "error_code": None,
            "body_redacted": False,
        }
        payload: JsonObject = {
            "model": self.settings.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": self.settings.max_tokens,
            **self.request_options(),
        }
        if response_format is not None:
            payload["response_format"] = response_format
            event.update(
                response_format=response_format["type"],
                response_schema_sha256=schema_digest(
                    contract if contract is not None else response_format["json_schema"]["schema"]
                ),
            )
        try:
            response = self.client.post(
                self.settings.base_url.rstrip("/") + "/chat/completions",
                headers={"Authorization": f"Bearer {key}"},
                json=payload,
            )
        except (KeyboardInterrupt, SystemExit):
            event.update(error_code="provider_interrupted", finished_at=utc_now())
            audit(event, None)
            raise
        except httpx.TransportError as exc:
            code = (
                "provider_not_sent"  # No connection was made, so no request left this process.
                if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                else "provider_timeout"
                if isinstance(exc, httpx.TimeoutException)
                else "provider_transport"
            )
            event.update(error_code=code, finished_at=utc_now())
            audit(event, None)
            raise IngestionError(code, "FPT request did not complete") from None
        raw = response.content
        for secret in {key.encode(), json.dumps(key)[1:-1].encode()}:
            if secret and secret in raw:
                raw = raw.replace(secret, b"[REDACTED_API_KEY]")
                event["body_redacted"] = True
        event.update(http_status=response.status_code, finished_at=utc_now())
        audit(event, raw)  # Persist before decoding, including HTTP failures.
        if response.status_code != 200:
            code = {401: "provider_auth", 403: "provider_auth", 429: "provider_quota_or_rate"}.get(
                response.status_code, "provider_http"
            )
            raise IngestionError(
                code, f"FPT HTTP status {response.status_code}; no automatic fallback"
            )
        try:
            body = json.loads(raw)
            if body.get("error"):
                raise ValueError("API error")
            choice = body["choices"][0]
            content, model, finish = (
                choice["message"]["content"],
                body["model"],
                choice["finish_reason"],
            )
            usage = body.get("usage") or {}
            # Reasoning models can exhaust their budget before producing text.
            # Preserve finish_reason/usage so callers report truncation, not a
            # malformed envelope with apparently unknown token consumption.
            if content is None and finish == "length":
                content = ""
            if (
                not isinstance(content, str)
                or (not content and finish != "length")
                or not all(isinstance(v, str) and v for v in (model, finish))
                or not isinstance(usage, dict)
            ):
                raise ValueError("invalid envelope")
            return Completion(content, model, finish, usage)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError):
            raise IngestionError("provider_envelope", "FPT response envelope is invalid") from None


class FakeProvider:
    """Explicit deterministic test provider. Never an online fallback."""

    def __init__(self, completions: list[Completion | Exception]) -> None:
        self.completions = iter(completions)
        self.calls = 0

    def identity(self) -> JsonObject:
        return {
            "provider": "fake",
            "adapter_version": "fake-1",
            "model": "fake-test",
            "temperature": 0.0,
            "max_tokens": 4096,
        }

    def complete(self, messages: list[JsonObject], audit: Audit) -> Completion:
        self.calls += 1
        result = next(self.completions)
        if isinstance(result, Exception):
            raise result
        audit(
            {
                "provider": "fake",
                "started_at": utc_now(),
                "finished_at": utc_now(),
                "http_status": None,
                "error_code": None,
            },
            result.content.encode(),
        )
        return result

    def complete_json(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion:
        self.response_schemas = getattr(self, "response_schemas", []) + [schema]
        return self.complete(messages, audit)

    def complete_json_object(
        self, messages: list[JsonObject], audit: Audit, *, schema: JsonObject
    ) -> Completion:
        return self.complete_json(messages, audit, schema=schema)
