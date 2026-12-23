"""Explicit Friday coordinator. Importing this module performs no external action."""

import hashlib
import importlib.util
import json
import logging
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from healthlab import editorial as ed
from healthlab.data.datasets import read_dataset
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.orchestration_provider import FPT_PRICE_ID, FPT_RATES, BudgetedProvider
from healthlab.data.orchestration_store import DurableRunStore
from healthlab.data.supervision import supervised_records
from healthlab.data.weekly_context import canonical, cycle, digest, eligibility, withheld
from healthlab.editorial import issue, recall, runs
from healthlab.models import IngestionError
from healthlab.provider import Provider
from healthlab.store import RunStore

logger = logging.getLogger(__name__)
VERSION = "healthlab-weekly-orchestration-1"
PROJECTION = "healthlab-native-review-projection-1"
FPT_COST_CEILING = 1_000_000  # Micro-USD. The owner sets each week's lower limit.
# Only these fixed codes from the admin adapter may reach the operator.
ADMIN_CODES = frozenset(
    {
        "invalid_roster",
        "policy_mismatch",
        "policy_not_active",
        "stream_mismatch",
        "mapping_mismatch",
        "weekly_history_unavailable",
        "weekly_history_mismatch",
        "weekly_history_conflict",
        "weekly_membership_mismatch",
    }
)


def round_id(operation: str) -> str:
    from uuid import UUID

    return str(UUID(digest([VERSION, operation])[:32], version=4))


def package_manifest(worker: Path) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[1]
    files = {
        "pipeline/" + str(f.relative_to(root)): hashlib.sha256(f.read_bytes()).hexdigest()
        for f in sorted(root.rglob("*"))
        if f.is_file() and f.suffix in {".py", ".sql"}
    }
    for rel in ("pyproject.toml", "uv.lock"):
        files["pipeline/" + rel] = hashlib.sha256((root.parents[1] / rel).read_bytes()).hexdigest()
    for rel in (
        "cloud/prepare_review.py",
        "scripts/weekly-admin.mjs",
        "package.json",
        "package-lock.json",
    ):
        files["worker/" + rel] = hashlib.sha256((worker / rel).read_bytes()).hexdigest()
    for f in sorted((worker / "worker").rglob("*.ts")):
        files["worker/" + str(f.relative_to(worker))] = hashlib.sha256(f.read_bytes()).hexdigest()
    return {
        "schema_version": VERSION,
        "projection": PROJECTION,
        "files": files,
        "sha256": digest(files),
    }


def validate_request(value: dict[str, Any], now: datetime) -> dict[str, Any]:
    keys = {
        "stream",
        "cutoff",
        "opens_at",
        "due_at",
        "reviewers",
        "seed",
        "sample_size",
        "policy",
        "main_provider",
        "recall_provider",
        "limits",
        "package_sha256",
        "source_config_sha256",
        "pricing",
    }
    if set(value) != keys:
        raise OrchestrationError("orchestration_request_invalid")
    try:
        current = cycle(now, value["stream"], datetime.fromisoformat(value["cutoff"]))
        dates = [datetime.fromisoformat(value[k]) for k in ("opens_at", "due_at")]
        limits = value["limits"]
        if any(d.tzinfo is None for d in dates) or not dates[0] < dates[1]:
            raise ValueError("deadline")
        if (
            set(limits)
            != {
                "calls",
                "tokens",
                "cost",
                "request_tokens",
                "request_cost",
                "seconds",
                "workers",
                "storage_bytes",
            }
            or any(type(v) is not int or v <= 0 for v in limits.values())
            or limits["workers"] != 1
            or limits["calls"] > 500
        ):
            raise ValueError("limits")
        if not (
            isinstance(value["seed"], str)
            and 16 <= len(value["seed"]) <= 200
            and type(value["sample_size"]) is int
            and 5 <= value["sample_size"] <= 15
        ):
            raise ValueError("sampling")
        reviewers = value["reviewers"]
        if (
            not isinstance(reviewers, list)
            or not 2 <= len(reviewers) <= 20
            or any(
                not isinstance(r, str) or r != r.strip().lower() or r.count("@") != 1
                for r in reviewers
            )
            or len(set(reviewers)) != len(reviewers)
        ):
            raise ValueError("roster")
        for key in ("package_sha256", "source_config_sha256"):
            if len(value[key]) != 64 or any(c not in "0123456789abcdef" for c in value[key]):
                raise ValueError("fingerprint")
        if set(value["policy"]) != {"policy_version", "sha256", "definition"}:
            raise ValueError("policy")
        if (
            not value["policy"]["definition"]
            or digest(value["policy"]["definition"]) != value["policy"]["sha256"]
        ):
            raise ValueError("policy_digest")
        pricing = value["pricing"]
        if (
            set(pricing) != {"id", "cost_units_per_million_tokens", "accounting_contract"}
            or not isinstance(pricing["id"], str)
            or not pricing["id"]
            or type(pricing["cost_units_per_million_tokens"]) is not int
            or pricing["cost_units_per_million_tokens"] <= 0
            or pricing["accounting_contract"] != "utf8-envelope-bound-1"
            or limits["request_cost"] * 1_000_000
            < limits["request_tokens"] * pricing["cost_units_per_million_tokens"]
        ):
            raise ValueError("pricing")
        for key in ("main_provider", "recall_provider"):
            if not value[key].get("model") or not value[key].get("max_tokens"):
                raise ValueError("provider")
            if pricing["id"] == FPT_PRICE_ID and (
                value[key].get("provider") != "fpt"
                or value[key]["model"] not in FPT_RATES
                or max(FPT_RATES[value[key]["model"]]) > pricing["cost_units_per_million_tokens"]
                or limits["cost"] > FPT_COST_CEILING
            ):
                raise ValueError("pricing")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise OrchestrationError("orchestration_request_invalid") from exc
    return {**json.loads(canonical(value)), "cutoff": current["cutoff"]}


class NodeAdmin:
    """No public route; credentials travel only over private stdin, never argv/logs."""

    def __init__(self, worker: Path, dsn: str) -> None:
        self.worker, self.dsn = worker, dsn

    def __call__(self, action: str, payload: dict[str, Any], journal: Journal) -> Any:
        journal.fence()
        result = subprocess.run(
            ["node", "--experimental-strip-types", str(self.worker / "scripts/weekly-admin.mjs")],
            input=canonical(
                {
                    "action": action,
                    "payload": payload,
                    "dsn": self.dsn,
                    "owner": {"stream": journal.stream, "epoch": journal.epoch, "pid": journal.pid},
                }
            ),
            capture_output=True,
            timeout=30,
            check=False,
        )
        try:
            response = json.loads(result.stdout)
            if result.returncode or response.get("error"):
                code = response.get("error")
                raise OrchestrationError(
                    "orchestration_admin_" + (code if code in ADMIN_CODES else "failed")
                )
            return response["result"]
        except OrchestrationError:
            raise
        except (ValueError, KeyError) as exc:
            raise OrchestrationError("orchestration_admin_failed") from exc


def prepare_module(worker: Path) -> Any:
    spec = importlib.util.spec_from_file_location(
        "healthlab_pinned_prepare", worker / "cloud/prepare_review.py"
    )
    if spec is None or spec.loader is None:
        raise OrchestrationError("orchestration_preparer_unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Coordinator:
    def __init__(
        self,
        journal: Journal,
        worker: Path,
        admin: Callable[..., Any],
        collect: Callable[..., tuple[RunStore, dict]],
        publish: Callable[[dict[str, bytes]], None],
        provider: Callable[[str], Provider],
        *,
        checkpoint: Callable[[str], None] = lambda _: None,
    ) -> None:
        self.j, self.worker, self.admin = journal, worker, admin
        self.collect, self.publish, self.provider, self.checkpoint = (
            collect,
            publish,
            provider,
            checkpoint,
        )

    def mark(self, state: str) -> None:
        self.j.fence()
        self.j.data["state"] = state
        if state in {"complete", "no_new_items"}:
            self.j.data.pop("last_error", None)
        self.j.save()
        self.checkpoint(state)

    def run(self, request: dict[str, Any], workspace: Path, *, now: datetime) -> dict[str, Any]:
        pins = validate_request(request, now)
        if package_manifest(self.worker)["sha256"] != pins["package_sha256"]:
            raise OrchestrationError("orchestration_package_mismatch")
        with self.j.claim(pins):
            try:
                return self._run_owned(pins, workspace, now)
            except Exception as exc:
                try:
                    self.j.fence()
                except Exception:
                    # Lost backend ownership cannot persist or diagnose through
                    # the old connection; no third-party error text is exposed.
                    raise OrchestrationError("orchestration_owner_lost") from None
                self.j.reload()  # Do not publish in-memory references from a rolled-back batch.
                code = (
                    str(exc)
                    if isinstance(exc, OrchestrationError)
                    else "orchestration_" + exc.code
                    if isinstance(exc, IngestionError)
                    else "orchestration_failed"
                )
                if any(r[1] == "started" for r in self.j.attempts()):
                    code = "orchestration_reconciliation_required"
                self.j.data["last_error"] = code
                self.j.data["state"] = (
                    "reconciliation_required"
                    if code.endswith("reconciliation_required")
                    else "blocked"
                )
                self.j.save()
                raise OrchestrationError(code) from None

    def _run_owned(self, pins: dict[str, Any], workspace: Path, now: datetime) -> dict[str, Any]:
        j, data = self.j, self.j.data
        # The allowance is per invocation, so a run resumed after a repair is not already
        # expired. Call, token and money caps and due_at still bound the whole operation.
        data["expires_at"] = time.time() + pins["limits"]["seconds"]
        j.save()
        self.checkpoint("claimed")
        # Unknown attempts are never replayed even if native's own retry would allow it.
        if any(r[1] == "started" for r in j.attempts()):
            raise OrchestrationError("orchestration_reconciliation_required")
        if data["state"] in {"complete", "no_new_items"}:
            # Recovery verifies durable dependencies before claiming success.
            source, native = self.materialize(workspace)
            read_dataset(source, data["collection"]["dataset_id"])
            for ref in data["artifacts"]:
                j.read(ref)
            if data.get("issue_id"):
                issue.load_issue(native, data["issue_id"])
            if not self.admin("lookup", {"operation_id": j.operation}, j):
                raise OrchestrationError("orchestration_decision_missing")
            self.admin("admit", data["admission_request"], j)
            if data.get("issue_id"):
                self.admin(
                    "map",
                    {
                        "round_id": self.round_id(),
                        "issue_id": data["issue_id"],
                        "dataset_id": data["collection"]["dataset_id"],
                    },
                    j,
                )
            return self.status()
        self.admin("preflight", {"policy": pins["policy"], "reviewers": pins["reviewers"]}, j)
        if "admission_request" in data and "decision" not in data:
            existing = self.admin("lookup", {"operation_id": j.operation}, j)
            if existing:
                data["decision"] = self.admin("admit", data["admission_request"], j)
                j.save()
        if "decision" not in data and datetime.fromisoformat(pins["due_at"]) <= now:
            raise OrchestrationError("orchestration_deadline_expired")
        if "decision" not in data and time.time() > data["expires_at"]:
            raise OrchestrationError("orchestration_duration_exceeded")
        source, native = self.materialize(workspace)
        if "collection" not in data:
            captured, result = self.collect(pins)
            if result["status"] != "ready":
                raise OrchestrationError("orchestration_collection_not_ready")
            with source.batch():
                source.capture(captured)
                data["collection"] = result
                data["state"] = "collected_verified"
            self.checkpoint("collected_verified")
        dataset = data["collection"]["dataset_id"]
        try:
            records = supervised_records(source, dataset)
        finally:
            # Newly observed blocking incidents must survive discarded cache too.
            source.persist_supervision()
        if "context" not in data:
            history = self.admin("history", {}, j)
            data["context"] = eligibility(
                cycle(now, pins["stream"], datetime.fromisoformat(pins["cutoff"])),
                history["history"],
                history["history_sha256"],
                dataset,
                records,
            )
            data["withheld"] = withheld(data["context"], records)
            if data["withheld"]:
                logger.warning("Weekly run withheld %d articles", len(data["withheld"]))
            self.mark("history_bound")
        w = data["context"]
        prep = prepare_module(self.worker)

        class Objects:
            def __init__(self) -> None:
                self.checked: set[str] = set()

            def read(self, ref: str) -> bytes:
                self.checked.add(ref)
                return source.read(ref)

            def put(self, content: bytes) -> str:
                raise OrchestrationError("orchestration_source_write_forbidden")

        from healthlab.signal.storage import CollectionStorage

        prepared, artifacts, index = prep.build_artifacts(
            CollectionStorage(Objects(), prep.NoState()),
            dataset,
            None,
            prep.contract_digest(),
            weekly_context=w,
        )
        if data.get("prepared_id", prepared) != prepared:
            raise OrchestrationError("orchestration_prepared_mismatch")
        if "prepared_id" not in data:
            with j.connection.transaction():
                data["prepared_id"] = prepared
                for content in artifacts.values():
                    j.put(content)
                data["artifacts"] = list(artifacts)
                data["state"] = "prepared_built"
                j.save()
            self.checkpoint("prepared_built")
        if w["document_ids"]:
            self.editorial(source, native, w, prepared)
        if "admission_request" not in data:
            projection = self.project(native, index)
            self.admin("validate", {"candidates": projection, "policy": pins["policy"]}, j)
            j.fence()
            self.publish(artifacts)
            self.mark("artifacts_published")
            data["admission_request"] = {
                "operation_id": j.operation,
                "context": w,
                "round": {
                    "round_id": self.round_id(),
                    "title": "HealthLab · " + w["cycle"]["capture_window"]["maxdate"],
                    "dataset_id": dataset,
                    "prepared_id": prepared,
                    "policy_version": pins["policy"]["policy_version"],
                    "policy_sha256": pins["policy"]["sha256"],
                    "pipeline_fingerprint": runs.fingerprint(),
                    "opens_at": pins["opens_at"],
                    "due_at": pins["due_at"],
                },
                "candidates": projection,
                "seed": pins["seed"],
                "reviewers": pins["reviewers"],
                "sample_size": pins["sample_size"],
            }
            data["admission_request_sha256"] = digest(data["admission_request"])
            self.mark("handoff_ready")
        if digest(data["admission_request"]) != data["admission_request_sha256"]:
            raise OrchestrationError("orchestration_request_corrupt")
        if "decision" not in data:
            data["decision"] = self.admin("admit", data["admission_request"], j)
            self.checkpoint("admission_acknowledgement")
            self.mark("admitted")
        if data["decision"]["status"] == "admitted":
            self.admin(
                "map",
                {"round_id": self.round_id(), "issue_id": data["issue_id"], "dataset_id": dataset},
                j,
            )
        self.mark("complete" if w["document_ids"] else "no_new_items")
        return self.status()

    def materialize(self, workspace: Path) -> tuple[DurableRunStore, DurableRunStore]:
        marker = workspace / "healthlab-cache.json"
        identity = {"schema_version": VERSION, "operation_id": self.j.operation}
        if workspace.exists() and any(workspace.iterdir()):
            if not marker.is_file() or json.loads(marker.read_bytes()) != identity:
                raise OrchestrationError("orchestration_cache_not_owned")
        workspace.mkdir(parents=True, exist_ok=True)
        marker.write_bytes(canonical(identity))
        for name in ("source", "native"):
            path = workspace / name
            if path.is_symlink():
                raise OrchestrationError("orchestration_cache_not_owned")
            if path.exists():
                shutil.rmtree(path)
        source = DurableRunStore(workspace / "source", self.j, "source")
        native = DurableRunStore(workspace / "native", self.j, "native", source.root)
        return source, native

    def round_id(self) -> str:
        return round_id(self.j.operation)

    def editorial(
        self, source: DurableRunStore, native: DurableRunStore, w: dict, prepared: str
    ) -> None:
        data, pins = self.j.data, self.j.data["pins"]
        n = len(w["document_ids"])
        limits = pins["limits"]
        worst = 3 * n + 1
        # Journal.reserve enforces the money ceiling per call against settled actual usage.
        if (
            worst > limits["calls"]
            or limits["request_tokens"] > limits["tokens"]
            or limits["request_cost"] > limits["cost"]
            or 2 * n + 1 > 500
        ):
            raise OrchestrationError("orchestration_plan_budget_shortfall")
        if data.get("editorial_complete"):
            issue.load_issue(native, data["issue_id"])
            return
        model = self.provider("main")
        recall_model = self.provider("recall")
        if (
            model.identity() != pins["main_provider"]
            or recall_model.identity() != pins["recall_provider"]
        ):
            raise OrchestrationError("orchestration_provider_mismatch")
        native.begin("prepare")
        if "native_run_id" not in data:
            with native.batch():
                run = ed.prepare(
                    source,
                    native,
                    w["dataset_id"],
                    model,
                    call_budget=limits["calls"],
                    weekly_context=w,
                    prepared_id=prepared,
                )
                data["native_run_id"] = run["run_id"]
                data["state"] = "native_prepared"
            self.checkpoint("native_prepared")
        run_id = data["native_run_id"]
        # A cached model receipt permits a started native job to validate that same
        # receipt again. A missing receipt means the provider was never dispatched.
        # A failed job without an answer is safe to prepare again: unknown dispatches were
        # refused above. An answer that failed validation needs an explicit recovery.
        replaced = {
            r["content_sha256"] for r in data.get("recoveries", []) if "content_sha256" in r
        }
        for job in runs.jobs(native, native.load(run_id)):
            if job["status"] == "failed":
                if "content_sha256" in job and job["content_sha256"] not in replaced:
                    raise OrchestrationError("orchestration_native_failed")
                for key in (
                    "error_code",
                    "diagnostic",
                    "content_sha256",
                    "actual_model",
                    "finish_reason",
                    "usage",
                ):
                    job.pop(key, None)
            elif job["status"] != "started":
                continue
            job["status"] = "prepared"
            native.save(job)
        for role in ("classify", "scope"):
            native.begin(role)
            if role == "scope":
                with native.batch():
                    ed.plan_scope(native, run_id)
            ed.run_calls(
                native,
                run_id,
                BudgetedProvider(self.j, model, role, self.checkpoint),
                role=role,
                workers=1,
                max_calls=limits["calls"],
            )
            self.require_completed(native, role)
            self.checkpoint(role + "_complete")
        native.begin("recall")
        if recall_id := native.load(run_id).get("recall_check_id"):
            record = native.load(recall_id)
            for document_id, result in list(record["results"].items()):
                if result["status"] == "failed" and (
                    "content_sha256" not in result or result["content_sha256"] in replaced
                ):
                    del record["results"][document_id]
                    record["calls"] -= 1
            native.save(record)
        record = recall.check(
            native,
            run_id,
            BudgetedProvider(self.j, recall_model, "recall", self.checkpoint),
            max_calls=limits["calls"],
        )
        if record["status"] != "completed":
            raise OrchestrationError(
                self.stable_code(record["results"].values(), "orchestration_recall_incomplete")
            )
        self.checkpoint("recall_complete")
        native.begin("draft")
        with native.batch():
            ed.plan_draft(native, run_id)
        ed.run_calls(
            native,
            run_id,
            BudgetedProvider(self.j, model, "draft", self.checkpoint),
            role="draft",
            workers=1,
            max_calls=limits["calls"],
        )
        self.require_completed(native, None)
        native.begin("issue")
        with native.batch():
            made = issue.create_issue(native, source, run_id)
            data["issue_id"], data["editorial_complete"] = made["run_id"], True
            data["state"] = "editorial_complete"
        self.checkpoint("editorial_complete")

    def require_completed(self, native: DurableRunStore, role: str | None) -> None:
        found = [
            job
            for job in runs.jobs(native, native.load(self.j.data["native_run_id"]))
            if role in (None, job["role"])
        ]
        if any(job["status"] != "completed" for job in found):
            raise OrchestrationError(self.stable_code(found, "orchestration_native_failed"))

    @staticmethod
    def stable_code(results: Iterable[dict[str, Any]], default: str) -> str:
        """Prefer the journal's own reason, such as an exhausted budget, over a generic one."""
        codes = (str(r.get("error_code") or "") for r in results if r["status"] == "failed")
        return next((code for code in codes if code.startswith("orchestration_")), default)

    def project(self, native: DurableRunStore, index: dict) -> list[dict]:
        if not index["articles"]:
            return []
        packet = ed.evidence_packet(native, self.j.data["native_run_id"])
        by_id = {a["document_id"]: a for a in packet["articles"]}
        if set(by_id) != {a["document_id"] for a in index["articles"]}:
            raise OrchestrationError("orchestration_projection_incomplete")
        recalled = recall.summary(native, self.j.data["native_run_id"])
        flags = {a["document_id"] for a in recalled["flags"]} if recalled else set()
        written: set[str] = set()
        evidence = {e["evidence_id"]: e["document_id"] for e in packet["draft_evidence"]}
        for job in runs.jobs(native, native.load(self.j.data["native_run_id"])):
            if job["role"] == "draft" and job["status"] == "completed":
                draft = json.loads(native.read(job["result_sha256"]))
                for section in draft["sections"]:
                    for fact in section["facts"]:
                        written.update(evidence[eid] for eid in fact["evidence_ids"])
        result = []
        for row in index["articles"]:
            a = by_id[row["document_id"]]

            def layer(
                name: str, decision: str | None, reasons: list[str] | None = None, summary: str = ""
            ) -> dict:
                return {
                    "layer_id": name,
                    "status": "completed" if decision is not None else "not_run",
                    "decision": decision,
                    "reason_codes": reasons or [],
                    "summary": summary if decision is not None else "",
                }

            eligible = a["eligible_for_unapproved_draft"]
            from healthlab.editorial.review_policy import topic_gate

            gate = topic_gate(a["proposal"], native.load(self.j.data["native_run_id"])["question"])
            date_reasons = [
                r
                for r in gate["reasons"]
                if r in {"current_development_missing", "supported_in_window_development_missing"}
            ]
            classification_reasons = [
                r
                for r in gate["reasons"]
                if r in {"primary_not_newsletter_candidate", "topic_not_relevant"}
            ]
            candidacy = (
                "Được phân loại là ứng viên bản tin."
                if a["proposal"]["newsletter_candidate"]
                else "Không được phân loại là ứng viên bản tin."
            )
            layers = [
                layer(
                    "classification",
                    a["proposal"]["relevance"],
                    classification_reasons,
                    candidacy + " " + a["proposal"]["rationale"],
                ),
                layer("scope_assessment", (a["scope_assessment"] or {}).get("verdict")),
                layer("ai_review", None),
                layer(
                    "scope_gate",
                    ("eligible" if a["scope_gate"]["eligible"] else "held")
                    if a["scope_gate"]
                    else None,
                    (a["scope_gate"] or {}).get("reasons", []),
                ),
                layer("date_gate", "held" if date_reasons else "eligible", date_reasons),
                layer(
                    "context_gate",
                    "schema_and_literal_validated" if a["proposal"]["facts"] else None,
                ),
                layer(
                    "recall",
                    None
                    if eligible
                    else "possibly_missed"
                    if row["document_id"] in flags
                    else "not_flagged",
                ),
                layer("writer", "included_in_draft" if row["document_id"] in written else None),
            ]
            body = json.loads(self.j.read(row["body_sha256"]))["body"]
            result.append(
                {
                    "document_id": row["document_id"],
                    "title": row["title"],
                    "source": row["source"],
                    "content_sha256": hashlib.sha256(body.encode()).hexdigest(),
                    "body_sha256": row["body_sha256"],
                    "content_length": len(body),
                    "selected": eligible,
                    "ai": {"schema_version": "healthlab-review-ai-1", "layers": layers},
                }
            )
        return result

    def status(self) -> dict[str, Any]:
        data = self.j.data
        attempts = self.j.attempts()
        return {
            "schema_version": VERSION,
            "operation_id": self.j.operation,
            "status": data["state"],
            "dataset_id": data.get("collection", {}).get("dataset_id"),
            "prepared_id": data.get("prepared_id"),
            "round_id": self.round_id()
            if data.get("decision", {}).get("status") == "admitted"
            else None,
            "issue_id": data.get("issue_id"),
            "model_attempts": len(attempts),
            "unknown_attempts": sum(r[1] != "completed" for r in attempts),
            "recovered_attempts": len(data.get("recoveries", [])),
            "withheld_articles": data.get("withheld", []),
            "reserved_tokens": sum(r[3] for r in attempts),
            "reserved_cost_units": sum(r[4] for r in attempts),
        }
