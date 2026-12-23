"""Signed internal editor commands. No listener, environment loading or cloud client.

The Worker authenticates Access and roster roles and seals review rounds. This
adapter trusts only its configured Worker signer and explicit round-to-issue map.
A future deployment must supply a private service binding; no public API is
provisioned here. Test callers use synthetic stores and a synthetic shared secret.
"""

import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from typing import Any

from healthlab.common import JsonObject
from healthlab.editorial import issue as native
from healthlab.editorial.runs import load
from healthlab.models import IngestionError
from healthlab.store import RunStore

logger = logging.getLogger(__name__)
ISSUER = "https://rapid-thunder-38ca.cloudflareaccess.com"
MAX_BODY = 128 * 1024


class BridgeError(ValueError):
    def __init__(self, code: str, status: int = 422) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _closed(value: Any, required: set[str], optional: set[str] | None = None) -> JsonObject:
    if not isinstance(value, dict) or not required <= value.keys() <= required | (
        optional or set()
    ):
        raise BridgeError("invalid_request")
    return value


def verify_envelope(
    raw: bytes, timestamp: str, signature: str, *, secret: bytes, now: Callable[[], float]
) -> None:
    """Verify the exact received bytes before decoding or dispatch."""
    if len(raw) > MAX_BODY:
        raise BridgeError("invalid_request", 413)
    if not re.fullmatch(r"[0-9]{1,12}", timestamp) or abs(now() - int(timestamp)) > 60:
        raise BridgeError("bridge_forbidden", 403)
    expected = hmac.new(secret, timestamp.encode() + b"\n" + raw, hashlib.sha256)
    if not hmac.compare_digest(expected.hexdigest(), signature):
        raise BridgeError("bridge_forbidden", 403)


def validate_command(
    command: Any, *, audience: str, bindings: Mapping[str, str] | None
) -> JsonObject:
    """Check the signed envelope, using bindings when round authority is available."""
    command = _closed(
        command,
        {
            "schema_version",
            "action",
            "actor",
            "issuer",
            "audience",
            "issue_id",
            "dataset_id",
            "round_id",
            "seal_sha256",
            "policy_version",
            "policy_sha256",
            "pipeline_fingerprint",
            "payload",
        },
        {"weekly_context", "prepared_id"},
    )
    if (
        command["schema_version"] not in {"healthlab-editor-bridge-1", "healthlab-editor-bridge-2"}
        or command["issuer"] != ISSUER
        or command["audience"] != audience
        or not isinstance(command["actor"], str)
        or not re.fullmatch(r"[^\s@]+@[^\s@]+", command["actor"])
        or command["actor"] != command["actor"].strip().lower()
        or not isinstance(command["issue_id"], str)
        or not re.fullmatch(r"[a-f0-9]{32}", command["issue_id"])
        or not isinstance(command["round_id"], str)
        or (bindings is not None and bindings.get(command["round_id"]) != command["issue_id"])
    ):
        raise BridgeError("bridge_forbidden", 403)
    for key in ("dataset_id", "seal_sha256", "policy_sha256", "pipeline_fingerprint"):
        if not isinstance(command[key], str) or not re.fullmatch(r"[a-f0-9]{64}", command[key]):
            raise BridgeError("invalid_request")
    if not isinstance(command["policy_version"], str) or not re.fullmatch(
        r"review-policy-[1-9][0-9]*", command["policy_version"]
    ):
        raise BridgeError("invalid_request")
    return command


class EditorialBridge:
    def __init__(
        self,
        store: RunStore,
        *,
        secret: bytes,
        audience: str,
        bindings: Mapping[str, str],
        enabled: bool = False,
        now: Callable[[], float] = time.time,
    ) -> None:
        if len(secret) < 32 or not audience:
            raise ValueError("Bridge configuration required")
        self.store = store
        self.secret = secret
        self.audience = audience
        self.bindings = dict(bindings)
        self.enabled = enabled
        self.now = now

    def __call__(
        self, environ: Mapping[str, Any], start_response: Callable[..., Any]
    ) -> list[bytes]:
        """WSGI adapter for a private host; construction alone starts no listener."""
        if environ.get("PATH_INFO") != "/command":
            status, result = 404, {"status": "route_missing"}
        elif environ.get("REQUEST_METHOD") != "POST":
            status, result = 405, {"status": "method_not_allowed"}
        else:
            try:
                length = int(environ.get("CONTENT_LENGTH", "0"))
            except (ValueError, TypeError):
                length = -1
            if not 0 < length <= MAX_BODY:
                status, result = 413, {"status": "invalid_request"}
            else:
                raw = environ["wsgi.input"].read(length)
                if len(raw) != length:
                    status, result = 422, {"status": "invalid_request"}
                else:
                    status, result = self.handle(
                        raw,
                        environ.get("HTTP_X_HEALTHLAB_TIME", ""),
                        environ.get("HTTP_X_HEALTHLAB_SIGNATURE", ""),
                    )
        data = json.dumps(result, ensure_ascii=False).encode("utf-8")
        phrases = {
            200: "OK",
            403: "Forbidden",
            404: "Not Found",
            405: "Method Not Allowed",
            409: "Conflict",
            413: "Content Too Large",
            422: "Unprocessable Content",
            503: "Service Unavailable",
        }
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Cache-Control", "private, no-store"),
            ("Content-Length", str(len(data))),
        ]
        if status == 405:
            headers.append(("Allow", "POST"))
        start_response(f"{status} {phrases[status]}", headers)
        return [data]

    def handle(self, raw: bytes, timestamp: str, signature: str) -> tuple[int, JsonObject]:
        """Verify before reading stores. Return stable codes, never exception messages."""
        try:
            if not self.enabled:
                raise BridgeError("editorial_bridge_disabled", 503)
            verify_envelope(raw, timestamp, signature, secret=self.secret, now=self.now)
            command = validate_command(
                json.loads(raw), audience=self.audience, bindings=self.bindings
            )
            return 200, self._execute(command)
        except native.IssueVersionConflict:
            return 409, {"status": "revision_conflict"}
        except BridgeError as exc:
            return exc.status, {"status": exc.code}
        except native.IssueRuleError as exc:
            return 422, {"status": exc.code}
        except (ValueError, KeyError, TypeError, IngestionError):
            # Native validators may embed source passages in messages. Expose none.
            return 422, {"status": "invalid_issue"}
        except Exception as exc:
            # Filesystem/provider failures are uncertain outcomes; never retry writes here.
            logger.error("editorial_bridge_failure type=%s", type(exc).__name__)
            return 503, {"status": "editorial_bridge_unavailable"}

    def _execute(self, command: JsonObject) -> JsonObject:
        issue_id = command["issue_id"]
        issue, content, by_id = native.load_issue(self.store, issue_id)
        run, _ = load(self.store, issue["editorial_run_id"])
        if (
            issue["dataset_id"] != command["dataset_id"]
            or run["runtime_sha256"] != command["pipeline_fingerprint"]
        ):
            raise BridgeError("issue_mismatch", 409)
        weekly = run["question"].get("weekly_context")
        if weekly is not None:
            if (
                command["schema_version"] != "healthlab-editor-bridge-2"
                or command.get("weekly_context") != weekly
                or command.get("prepared_id") != run.get("prepared_id")
            ):
                raise BridgeError("weekly_issue_mismatch", 409)
        elif (
            command["schema_version"] != "healthlab-editor-bridge-1"
            or "weekly_context" in command
            or "prepared_id" in command
        ):
            raise BridgeError("weekly_issue_mismatch", 409)
        gateway = {
            k: command[k]
            for k in (
                "issuer",
                "audience",
                "round_id",
                "seal_sha256",
                "policy_version",
                "policy_sha256",
                "pipeline_fingerprint",
                "actor",
            )
        }
        if weekly is not None:
            gateway.update(weekly_context=weekly, prepared_id=command["prepared_id"])
        action = command["action"]
        payload = command["payload"]
        if action == "preview":
            _closed(payload, set())
        else:
            fields = {
                "revise": ({"content"}, set()),
                "promote": ({"document_id"}, {"fact_indexes", "text", "status"}),
                "approve": ({"rationale"}, set()),
            }
            if action not in fields:
                raise BridgeError("invalid_request")
            required, optional = fields[action]
            _closed(payload, required | {"expected_version"}, optional)
            if payload["expected_version"] != issue["issue_sha256"]:
                raise BridgeError("revision_conflict", 409)
            if action == "revise":
                native.revise(
                    self.store,
                    issue_id,
                    payload["content"],
                    expected_version=payload["expected_version"],
                    gateway=gateway,
                )
            elif action == "promote":
                native.promote(
                    self.store,
                    issue_id,
                    payload["document_id"],
                    expected_version=payload["expected_version"],
                    fact_indexes=payload.get("fact_indexes"),
                    text=payload.get("text"),
                    status=payload.get("status"),
                    gateway=gateway,
                )
            else:
                if (
                    not isinstance(payload["rationale"], str)
                    or not 1 <= len(payload["rationale"].strip()) <= 1600
                ):
                    raise BridgeError("invalid_request")
                try:
                    _, response = native._approve(
                        self.store,
                        issue_id,
                        expected_version=payload["expected_version"],
                        reviewer=command["actor"],
                        rationale=payload["rationale"],
                        gateway=gateway,
                        project_response=self._project_issue,
                    )
                except IngestionError as exc:
                    if exc.code == "pilot_busy":
                        raise BridgeError("approval_busy", 503) from exc
                    raise
                assert response is not None
                return response
            issue, content, by_id = native.load_issue(self.store, issue_id)
        event = native.approval(self.store, issue) if issue.get("approval_sha256") else None
        return self._project_issue(issue, content, by_id, event)

    def _project_issue(
        self,
        issue: JsonObject,
        content: native.IssueDraft | JsonObject,
        by_id: JsonObject | None,
        event: JsonObject | None,
    ) -> JsonObject:
        # JSON projection only. Browser renders text, never native preview HTML.
        return {
            "issue_id": issue["run_id"],
            "dataset_id": issue["dataset_id"],
            "expected_version": issue["issue_sha256"],
            "kind": issue["kind"],
            "content": content if isinstance(content, dict) else content.model_dump(),
            "evidence": list((by_id or {}).values()),
            "near_misses": native._near_misses(
                native.evidence_packet(self.store, issue["editorial_run_id"])
            ),
            "recall_flags": (
                native.recall_summary(self.store, issue["editorial_run_id"]) or {}
            ).get("flags", []),
            "approval": event,
        }
