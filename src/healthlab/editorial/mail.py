"""Gmail delivery with a durable ledger: each prepared message is sent at most once."""

import json
import re
import smtplib
import ssl
from collections.abc import Callable
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from typing import Protocol

from healthlab.common import JsonObject, utc_now, write_text_atomic


def mailbox(value: str) -> str:
    if not re.fullmatch(r"[^\s<>@,;]+@[^\s<>@,;]+\.[^\s<>@,;]+", value):
        raise ValueError("Expected a plain email address without display name or whitespace")
    return value


def smtp_gmail() -> smtplib.SMTP_SSL:
    return smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30, context=ssl.create_default_context())


class DeliveryLedger(Protocol):
    def read(self) -> JsonObject: ...

    def write(self, ledger: JsonObject) -> None: ...


class _FileLedger:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> JsonObject:
        return json.loads(self.path.read_bytes()) if self.path.exists() else {}

    def write(self, ledger: JsonObject) -> None:
        write_text_atomic(self.path, json.dumps(ledger, ensure_ascii=False, indent=2))


def deliver(
    ledger_path: Path | DeliveryLedger,
    prepared: list[tuple[MIMEMultipart, str]],
    sender: str,
    app_password: str,
    smtp_factory: Callable[[], smtplib.SMTP] | None = None,
) -> tuple[JsonObject, list[JsonObject]]:
    """Send prepared (message, key) pairs once each; the ledger survives every outcome.

    Accepted, pending and unknown keys are never resent; a pending entry is written before
    connecting, so an interrupted send stays visible for reconciliation.
    """
    smtp_factory = smtp_factory or smtp_gmail
    backend = _FileLedger(ledger_path) if isinstance(ledger_path, Path) else ledger_path
    ledger = backend.read()
    outcomes = []
    for message, key in prepared:
        previous = ledger.get(key)
        if previous and previous["status"] in {"accepted", "pending", "unknown"}:
            outcomes.append({"key": key, "status": previous["status"], "skipped": True})
            continue
        entry = {
            "key": key,
            "recipient": message["To"],
            "status": "pending",
            "started_at": utc_now(),
        }
        ledger[key] = entry
        backend.write(ledger)
        submitting = False
        connection = None
        try:
            connection = smtp_factory()
            connection.login(sender, app_password.replace(" ", ""))
            submitting = True
            refused = connection.send_message(message, from_addr=sender, to_addrs=[message["To"]])
            entry["status"] = "failed" if refused else "accepted"
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError):
            entry["status"] = "failed"
        except (smtplib.SMTPException, OSError):
            entry["status"] = "unknown" if submitting else "failed"
        finally:
            if connection:
                try:
                    connection.close()
                except (smtplib.SMTPException, OSError):
                    pass
        entry["finished_at"] = utc_now()
        # If this write fails, pending is durable and further sends are blocked.
        backend.write(ledger)
        outcomes.append({"key": key, "status": entry["status"]})
        if entry["status"] != "accepted":
            break  # Stop after auth/transport trouble, retaining unsent recipients.
    return ledger, outcomes
