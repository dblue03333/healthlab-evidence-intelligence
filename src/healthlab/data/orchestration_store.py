"""Recoverable native RunStore over the private journal, with disposable disk cache."""

import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from healthlab.data.orchestration_incidents import incident_objects
from healthlab.data.orchestration_journal import Journal, OrchestrationError
from healthlab.data.weekly_context import digest
from healthlab.models import MANIFEST_VERSION, PARSER_VERSION
from healthlab.store import RunStore


class DurableRunStore(RunStore):
    def __init__(self, root: Path, journal: Journal, name: str, source: Path | None = None) -> None:
        super().__init__(root)
        self.journal, self.name, self.source = journal, name, source
        self.phase = "initialize"
        self.ordinal = 0
        self.batching = False
        journal.data["stores"].setdefault(name, {"runs": {}, "objects": [], "files": {}})
        self.snapshot = journal.data["stores"][name]
        if name == "source" and not self.snapshot["files"]:
            ref = journal.connection.execute(
                "SELECT supervision_sha256 FROM healthlab_orchestration.streams WHERE stream_id=%s",
                (journal.stream,),
            ).fetchone()[0]
            if ref:
                self.snapshot["files"]["supervision/current.json"] = ref
        if name == "source" and (ref := self.snapshot["files"].get("supervision/current.json")):
            incident_refs = incident_objects(journal.read(ref), journal.read)
            self.snapshot["objects"] = list(
                dict.fromkeys([*self.snapshot["objects"], *incident_refs])
            )
        for content in journal.read_many(self.snapshot["objects"]).values():
            super().put(content)
        for run_id, run in self.snapshot["runs"].items():
            self._local(run)
            if run_id != run["run_id"]:
                raise OrchestrationError("orchestration_snapshot_invalid")
            (self.root / "runs" / run["run_id"]).mkdir(exist_ok=True)
            super().save(self._local(run))
        for rel, ref in self.snapshot["files"].items():
            if rel != "supervision/current.json":
                raise OrchestrationError("orchestration_snapshot_invalid")
            f = self.root / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(journal.read(ref))

    def _local(self, run: dict[str, Any]) -> dict[str, Any]:
        if (
            not re.fullmatch(r"[a-f0-9]{32}", str(run.get("run_id", "")))
            or run.get("manifest_version") != MANIFEST_VERSION
            or not isinstance(run.get("question"), dict)
            or not isinstance(run.get("requests"), list)
        ):
            raise OrchestrationError("orchestration_snapshot_invalid")
        result = json.loads(json.dumps(run))
        if result.get("source_store") == "orchestration://source":
            if self.source is None:
                raise OrchestrationError("orchestration_source_unavailable")
            result["source_store"] = str(self.source.resolve())
        return result

    def begin(self, phase: str) -> None:
        self.phase, self.ordinal = phase, 0

    @contextmanager
    def batch(self) -> Any:
        # Planning/capture has no external side effect. Publish its complete
        # manifest set atomically, not one full journal rewrite per object/job.
        with self.journal.connection.transaction():
            self.journal.fence()
            self.batching = True
            try:
                yield
                self.journal.save()
            finally:
                self.batching = False

    def new(self, mode: str, question: dict) -> dict:
        self.ordinal += 1
        run_id = digest([self.journal.operation, self.name, self.phase, self.ordinal, mode])[:32]
        (self.root / "runs" / run_id).mkdir(exist_ok=True)
        # Deterministic initialization may be replayed only before its stage checkpoint.
        run = {
            "manifest_version": MANIFEST_VERSION,
            "parser_version": PARSER_VERSION,
            "run_id": run_id,
            "mode": mode,
            "created_at": self.journal.data["pins"]["cutoff"],
            "status": "running",
            "question": question,
            "stage": "created",
            "requests": [],
            "documents": [],
            "errors": [],
            "warnings": [],
        }
        self.save(run)
        return run

    def put(self, content: bytes) -> str:
        with self.journal.connection.transaction():
            ref = self.journal.put(content)
            if ref not in self.snapshot["objects"]:
                self.snapshot["objects"].append(ref)
                if not self.batching:
                    self.journal.save()
        return super().put(content)

    def save(self, run: dict) -> None:
        saved = json.loads(json.dumps(run))
        if self.source and "source_store" in saved:
            if saved["source_store"] != str(self.source.resolve()):
                raise OrchestrationError("orchestration_source_mismatch")
            saved["source_store"] = "orchestration://source"
        if not re.fullmatch(r"[a-f0-9]{32}", saved["run_id"]):
            raise OrchestrationError("orchestration_snapshot_invalid")
        self.snapshot["runs"][saved["run_id"]] = saved
        if not self.batching:
            self.journal.save()
        super().save(run)

    def capture(self, source: RunStore) -> None:
        for path in sorted((source.root / "objects").iterdir()):
            self.put(source.read(path.name))
        for path in (source.root / "runs").glob("*/manifest.json"):
            run = json.loads(path.read_bytes())
            self._local(run)
            (self.root / "runs" / run["run_id"]).mkdir(exist_ok=True)
            self.save(run)
        pointer = source.root / "supervision/current.json"
        if pointer.exists():
            ref = self.journal.put(pointer.read_bytes())
            previous = self.snapshot["files"].get("supervision/current.json")
            if previous is not None and previous != ref:
                raise OrchestrationError("orchestration_supervision_checkpoint_conflict")
            self.snapshot["files"]["supervision/current.json"] = ref
            local = self.root / "supervision/current.json"
            local.parent.mkdir(parents=True, exist_ok=True)
            local.write_bytes(pointer.read_bytes())
        self.journal.save()

    def persist_supervision(self) -> None:
        pointer = self.root / "supervision/current.json"
        if pointer.exists():
            ref = self.journal.put(pointer.read_bytes())
            self.snapshot["files"]["supervision/current.json"] = ref
            with self.journal.connection.transaction():
                self.journal.fence()
                self.journal.connection.execute(
                    "UPDATE healthlab_orchestration.streams SET supervision_sha256=%s WHERE stream_id=%s",
                    (ref, self.journal.stream),
                )
                self.journal.save()

    def load(self, run_id: str) -> dict:
        if run_id not in self.snapshot["runs"]:
            raise OrchestrationError("orchestration_native_run_missing")
        return self._local(self.snapshot["runs"][run_id])
