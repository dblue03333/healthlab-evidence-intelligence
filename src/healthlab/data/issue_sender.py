"""Deliver an approved weekly issue once from the private Stage 3 image.

Use python -m healthlab.data.issue_sender --worker-root /opt/healthlab/worker
with --round-id ROUND --stream MAIN --stream FALLBACK, or
--issue-id ISSUE --stream STREAM, followed by status, export, or
send --send --expected-version SHA256. Export returns private preview metadata.
Review the issue body and disclosures in the authenticated editor.

Use the weekly job and editor's pinned image and direct journal target, with
HEALTHLAB_EDITORIAL_DB_HOST/NAME/USER and a Secret Manager binding for
HEALTHLAB_ORCHESTRATION_DATABASE_URL. Pin HEALTHLAB_OWNER_EDITOR_EMAIL to the
owner's editor alias and HEALTHLAB_OWNER_EMAIL to the sole HEALTHLAB_EMAIL_TO.
Set HEALTHLAB_GMAIL_USER to the Gmail sender. Only send reads the injected
HEALTHLAB_GMAIL_APP_PASSWORD. Use owner-only execution with platform retries
disabled. Reconcile pending or unknown receipts by checking status and the
owner mailbox.
"""

import argparse
import hashlib
import json
import logging
import os
import re
import smtplib
from collections.abc import Callable, Mapping
from copy import deepcopy
from datetime import datetime
from email.errors import MessageError
from email.headerregistry import Address
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Never

from healthlab.common import JsonObject, configure_logging
from healthlab.data.editor_host import (
    ROUND,
    RoundError,
    SealedRound,
    _connection_factory,
    sealed_round,
    validate_streams,
)
from healthlab.data.orchestration import package_manifest
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.orchestration_store import DurableRunStore
from healthlab.data.weekly_context import DIGEST, validate_eligibility
from healthlab.editorial import issue, runs
from healthlab.editorial.mail import deliver, mailbox
from healthlab.editorial.review_bridge import ISSUER
from healthlab.models import IngestionError
from healthlab.store import json_bytes

logger = logging.getLogger(__name__)
ISSUE_ID = re.compile(r"[a-f0-9]{32}")
BLOCKING = ("accepted", "pending", "unknown")
DELIVERY_CODES = {
    "accepted": (0, "delivery_accepted"),
    "pending": (6, "delivery_pending"),
    "unknown": (6, "delivery_unknown"),
    "failed": (4, "delivery_failed"),
}
JOURNAL_CODES = {
    "orchestration_busy": (5, "sender_busy"),
    "orchestration_reconciliation_required": (5, "journal_reconciliation_required"),
    "orchestration_operation_missing": (3, "round_not_ready"),
    "orchestration_configuration_conflict": (3, "binding_mismatch"),
}


class SenderError(ValueError):
    def __init__(self, code: str, exit_code: int = 3) -> None:
        super().__init__(code)
        self.exit_code = exit_code


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        raise SenderError("invalid_arguments", 2)


def _arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--worker-root", type=Path, required=True)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("--round-id")
    selector.add_argument("--issue-id")
    parser.add_argument("--stream", action="append", required=True)
    parser.add_argument("mode", choices=("status", "export", "send"))
    parser.add_argument("--send", action="store_true")
    parser.add_argument("--expected-version")
    args = parser.parse_args(argv)
    try:
        args.stream = tuple(args.stream)
        if args.round_id is not None:
            validate_streams(args.stream, 2)
            if not ROUND.fullmatch(args.round_id):
                raise ValueError
        else:
            validate_streams(args.stream, 1)
            if not ISSUE_ID.fullmatch(args.issue_id):
                raise ValueError
        if args.mode == "send":
            if not args.send or not DIGEST.fullmatch(args.expected_version or ""):
                raise ValueError
        elif args.send or args.expected_version is not None:
            raise ValueError
    except ValueError as exc:
        raise SenderError("invalid_arguments", 2) from exc
    return args


def _literal_mailbox(value: str) -> str:
    mailbox(value)
    if (
        not re.fullmatch(r"[!-~]+", value)
        or any(char in value for char in '()[]:\\"')
        or Address(addr_spec=value).addr_spec != value
    ):
        raise ValueError
    return value


def _address(value: str, code: str) -> str:
    try:
        return _literal_mailbox(value)
    except (ValueError, MessageError) as exc:
        raise SenderError(code, 2) from exc


def _addresses(environ: Mapping[str, str]) -> tuple[str, str]:
    recipient = _address(environ.get("HEALTHLAB_EMAIL_TO", ""), "recipient_denied")
    owner = _address(environ.get("HEALTHLAB_OWNER_EMAIL", ""), "recipient_denied")
    if recipient != owner:
        raise SenderError("recipient_denied", 2)
    sender = _address(environ.get("HEALTHLAB_GMAIL_USER", ""), "sender_denied")
    if sender.rsplit("@", 1)[1].lower() != "gmail.com":
        raise SenderError("sender_denied", 2)
    return sender, recipient


def _resolve(connection: Any, args: argparse.Namespace, package: str) -> SealedRound:
    binding = sealed_round(
        connection, args.stream, package, selected_round=args.round_id, issue_id=args.issue_id
    )
    try:
        if (
            not ISSUE_ID.fullmatch(binding.issue_id)
            or (args.issue_id is not None and args.issue_id != binding.issue_id)
            or not all(
                DIGEST.fullmatch(binding.gateway[key])
                for key in ("prepared_id", "policy_sha256", "pipeline_fingerprint", "seal_sha256")
            )
        ):
            raise ValueError
        validate_eligibility(binding.gateway["weekly_context"], binding.dataset_id)
    except (ValueError, KeyError, TypeError) as exc:
        raise SenderError("binding_mismatch") from exc
    return binding


def _native_issue(store: DurableRunStore, binding: SealedRound) -> JsonObject:
    try:
        manifest, _, _ = issue.load_issue(store, binding.issue_id)
        run, _ = runs.load(store, manifest["editorial_run_id"])
        if (
            manifest["kind"] not in {"draft", issue.NO_RELEASE}
            or manifest["status"] != "completed"
            or manifest["editorial_run_id"] != store.journal.data["native_run_id"]
            or not DIGEST.fullmatch(manifest["issue_sha256"])
            or manifest["stage"] not in {"draft_ready", "sent"}
            or manifest["editorial_version"] != runs.WEEKLY_VERSION
            or run["version"] != runs.WEEKLY_VERSION
            or manifest["question"] != run["question"]
            or manifest["prepared_id"] != run["prepared_id"]
            or run["prepared_id"] != binding.gateway["prepared_id"]
            or manifest["dataset_id"] != binding.dataset_id
            or run["dataset_id"] != binding.dataset_id
            or run["question"]["weekly_context"] != binding.gateway["weekly_context"]
            or run["runtime_sha256"] != binding.gateway["pipeline_fingerprint"]
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, IngestionError) as exc:
        raise SenderError("binding_mismatch") from exc
    return manifest


def _owner_approval(
    store: DurableRunStore, manifest: JsonObject, binding: SealedRound, owner: str
) -> None:
    if not manifest.get("approval_sha256"):
        raise SenderError("approval_missing")
    try:
        event: JsonObject = issue.approval(store, manifest)
    except (ValueError, KeyError, TypeError, IngestionError) as exc:
        raise SenderError("approval_stale") from exc
    try:
        _literal_mailbox(owner)
    except (ValueError, MessageError) as exc:
        raise SenderError("approval_owner_mismatch") from exc
    gateway = event.get("gateway")
    if (
        event.get("identity") != "gateway_verified_editor"
        or event.get("reviewer") != owner
        or not isinstance(gateway, dict)
        or gateway.get("actor") != owner
        or gateway.get("issuer") != ISSUER
        or any(gateway.get(key) != value for key, value in binding.gateway.items())
    ):
        raise SenderError("approval_owner_mismatch")


def _receipt_time(value: str) -> None:
    if datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError


def _read_ledger(journal: Journal, manifest: JsonObject) -> JsonObject:
    if "delivery_ledger_sha256" not in manifest:
        if manifest.get("stage") == "sent":
            raise SenderError("ledger_invalid")
        return {}
    try:
        ref = manifest["delivery_ledger_sha256"]
        if not DIGEST.fullmatch(ref):
            raise ValueError
        raw = journal.read(ref)
        ledger = json.loads(raw)
        if not isinstance(ledger, dict) or not ledger or json_bytes(ledger) != raw:
            raise ValueError
        for key, entry in ledger.items():
            if not DIGEST.fullmatch(key) or entry["key"] != key:
                raise ValueError
            state = entry["status"]
            fields = {"key", "recipient", "status", "started_at"}
            if state in {"accepted", "failed", "unknown"}:
                fields.add("finished_at")
                _receipt_time(entry["finished_at"])
            elif state != "pending":
                raise ValueError
            if set(entry) != fields:
                raise ValueError
            _literal_mailbox(entry["recipient"])
            _receipt_time(entry["started_at"])
        if manifest.get("stage") == "sent" and not any(
            entry["status"] == "accepted" for entry in ledger.values()
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError, MessageError) as exc:
        # Includes a missing or corrupt journal object and malformed stored receipts.
        raise SenderError("ledger_invalid") from exc
    return ledger


class _JournalLedger:
    def __init__(self, store: DurableRunStore, manifest: JsonObject, ledger: JsonObject) -> None:
        self.store, self.manifest, self.ledger = store, manifest, ledger
        self.write_started = False

    def read(self) -> JsonObject:
        return self.ledger

    def write(self, ledger: JsonObject) -> None:
        from psycopg.pq import TransactionStatus

        self.write_started = True
        connection = self.store.journal.connection
        # A savepoint could acknowledge pending before the surrounding transaction commits.
        if connection.info.transaction_status != TransactionStatus.IDLE:
            raise SenderError("delivery_commit_uncertain", 6)
        with self.store.batch():
            if connection.execute("SHOW synchronous_commit").fetchone()[0] == "off":
                connection.execute("SET LOCAL synchronous_commit = on")
            ref = self.store.put(json_bytes(ledger))
            self.manifest["delivery_ledger_sha256"] = ref
            if any(entry["status"] == "accepted" for entry in ledger.values()):
                self.manifest["stage"] = "sent"
            self.store.save(self.manifest)


def _delivery_status(manifest: JsonObject, ledger: JsonObject) -> JsonObject:
    if not ledger:
        return {"delivery_state": "none"}
    receipt = min(
        ledger.values(),
        key=lambda entry: (
            (*BLOCKING, "failed").index(entry["status"]),
            entry["key"],
        ),
    )
    return {
        "delivery_state": receipt["status"],
        "ledger_sha256": manifest["delivery_ledger_sha256"],
        "message_key": receipt["key"],
    }


def _operate(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    binding: SealedRound,
    backend: _JournalLedger,
    workspace: Path,
    smtp_factory: Callable[[], smtplib.SMTP] | None,
) -> tuple[int, JsonObject]:
    manifest = backend.manifest
    prior = _delivery_status(manifest, backend.read())
    version = manifest["issue_sha256"]
    result = {
        "issue_id": binding.issue_id,
        "round_id": binding.gateway["round_id"],
        "stream": binding.stream,
        "version": version,
        "stage": manifest["stage"],
        **prior,
    }
    state = prior["delivery_state"]
    try:
        _owner_approval(
            backend.store, manifest, binding, environ.get("HEALTHLAB_OWNER_EDITOR_EMAIL", "")
        )
    except SenderError as exc:
        # A receipt remains authoritative across changes to approval or addressing.
        if args.mode != "status" and not (args.mode == "send" and state in BLOCKING):
            raise
        result.update(approval_valid=False, approval_code=str(exc))
    else:
        result["approval_valid"] = True
    if args.mode == "status":
        return 0, {"status": "status", **result}
    if args.mode == "send" and state in BLOCKING:
        code, status = DELIVERY_CODES[state]
        if state == "accepted":
            code, status = 3, "delivery_already_accepted"
        return code, {"status": status, **result}
    if args.mode == "send" and args.expected_version != version:
        raise SenderError("version_conflict")
    sender, recipient = _addresses(environ)
    message, key = issue.prepare_email(backend.store, binding.issue_id, sender, recipient)
    if args.mode == "export":
        path = workspace / "preview.eml"
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as preview:
            preview.write(message.as_bytes())
        return 0, {
            **result,
            "status": "exported",
            "recipient": recipient,
            "subject_sha256": hashlib.sha256(str(message["Subject"]).encode("utf-8")).hexdigest(),
            "message_key": key,
            **({"prior_message_key": prior["message_key"]} if "message_key" in prior else {}),
        }

    password = environ.get("HEALTHLAB_GMAIL_APP_PASSWORD", "")
    if not password.strip():
        raise SenderError("configuration_required", 2)
    _, outcomes = deliver(backend, [(message, key)], sender, password, smtp_factory)
    state = outcomes[0]["status"]
    code, status = DELIVERY_CODES[state]
    return code, {
        **result,
        "status": status,
        "stage": manifest["stage"],
        "delivery_state": state,
        "message_key": key,
        "ledger_sha256": manifest["delivery_ledger_sha256"],
    }


def run(
    args: argparse.Namespace,
    environ: Mapping[str, str],
    connect: Callable[[], Any],
    package: str,
    *,
    smtp_factory: Callable[[], smtplib.SMTP] | None = None,
) -> tuple[int, JsonObject]:
    backend = None
    try:
        with connect() as connection:
            binding = _resolve(connection, args, package)
            journal = Journal(connection, binding.stream, binding.operation)
            with journal.claim(binding.pins, existing_only=True):
                current = _resolve(connection, args, package)
                if current != binding:
                    raise SenderError("binding_mismatch")
                try:
                    stores = journal.data["stores"]
                    snapshot = stores["native"]["runs"][binding.issue_id]
                    source_snapshot = deepcopy(stores["source"])
                except (KeyError, TypeError) as exc:
                    raise SenderError("binding_mismatch") from exc
                ledger = _read_ledger(journal, snapshot)
                with TemporaryDirectory(prefix="healthlab-issue-") as work:
                    workspace = Path(work)
                    source = DurableRunStore(workspace / "source", journal, "source")
                    # Rehydration may fill stream supervision references for the cache.
                    # Delivery commits must preserve the journal's original source snapshot.
                    stores["source"] = source_snapshot
                    native = DurableRunStore(workspace / "native", journal, "native", source.root)
                    manifest = _native_issue(native, binding)
                    backend = _JournalLedger(native, manifest, ledger)
                    return _operate(args, environ, binding, backend, workspace, smtp_factory)
    except Exception as exc:
        # Database, SMTP and cleanup errors can include credentials, reply text or paths.
        if backend is not None and backend.write_started:
            code, status = 6, "delivery_commit_uncertain"
        elif isinstance(exc, SenderError):
            code, status = exc.exit_code, str(exc)
        elif isinstance(exc, RoundError):
            code, status = 3, str(exc)
        elif isinstance(exc, OrchestrationError):
            code, status = JOURNAL_CODES.get(str(exc), (5, "sender_unavailable"))
        else:
            code, status = 5, "sender_unavailable"
        logger.error("%s", status)
        return code, {"status": status}


def main(argv: list[str] | None = None) -> int:
    try:
        args = _arguments(argv)
        configure_logging()
        logging.getLogger("psycopg").disabled = True
        try:
            connect = _connection_factory(os.environ)
        except KeyError as exc:
            raise SenderError("configuration_required", 2) from exc
        except ValueError as exc:
            raise SenderError("database_target_denied", 2) from exc
        package = package_manifest(args.worker_root)["sha256"]
        code, result = run(args, os.environ, connect, package)
    except SenderError as exc:
        logger.error("%s", exc)
        code, result = exc.exit_code, {"status": str(exc)}
    except Exception:
        # Startup errors may carry environment values or private paths.
        logger.error("sender_unavailable")
        code, result = 5, {"status": "sender_unavailable"}
    print(json.dumps(result))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
