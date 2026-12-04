"""Fresh-process synthetic driver. Used only by the owning local PG16 harness."""

import hashlib
import json
import os
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from healthlab.data.datasets import build_dataset
from healthlab.data.orchestration import Coordinator, NodeAdmin, package_manifest
from healthlab.data.orchestration_journal import Journal, OrchestrationError, backup, restore
from healthlab.data.weekly_context import canonical
from healthlab.provider import Completion, FakeProvider
from healthlab.signal.collection import collect
from healthlab.signal.contracts import Registry
from healthlab.signal.source_http import FetchPolicy
from healthlab.store import RunStore
from tests.test_signal_discovery import card, source
from tests.test_weekly_stage2 import BODY, classifier, draft, scope


class SyntheticModel(FakeProvider):
    def __init__(self, kill: bool = False) -> None:
        super().__init__([])
        self.kill = kill

    def complete_json(self, messages, audit, *, schema):
        self.calls += 1
        if self.kill:
            os._exit(24)  # Exact child process only; native/ledger intent already durable.
        payload = json.loads(messages[1]["content"])
        if "sections" in schema["properties"]:
            evidence = payload["evidence"][0]
            prefix = "Bổ sung từ kỳ trước. " if evidence["weekly_article"]["supplement"] else ""
            value = draft(
                prefix
                + "Theo bài đăng ngày "
                + evidence["publication_date"]
                + ": chương trình hỗ trợ người trên 65 tuổi tự sinh hoạt tại nhà."
            )
        elif "scope_version" in schema["properties"]:
            value = scope()
        else:
            value = classifier(
                "background" if "freshC" in payload["article"]["url"] else "new_development"
            )
        completion = Completion(
            json.dumps(value, ensure_ascii=False), "fake-test", "stop", {"total_tokens": 10}
        )
        audit({"provider": "fake", "http_status": 200}, completion.content.encode())
        return completion


def fixture(directory: Path, worker: Path, stream: str, end: str) -> Path:
    date = datetime.fromisoformat(end + "T17:00:00+07:00")
    root = directory / "capture"
    store = RunStore(root)
    dates = {"oldA": "2026-12-01", "lateB": "2026-12-04", "freshC": "2026-12-09"}
    if end == "2026-12-18":
        dates.update(oldA="2026-12-16", freshD="2026-12-15")

    def respond(request):
        if request.url.path == "/news":
            text = "".join(card(name, day) for name, day in dates.items())
        else:
            name = request.url.path.rsplit("/", 1)[-1]
            text = (
                '<meta property="article:published_time" content="'
                + dates[name]
                + '"><h1>Chăm sóc người cao tuổi</h1><main><p>'
                + BODY
                + "</p></main>"
            )
        return httpx.Response(200, text=text, headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        run = collect(
            store,
            Registry(schema_version="signal-registry-3", sources=[source()]),
            mindate=(date - timedelta(days=13)).date(),
            maxdate=date.date(),
            rss_client=client,
            fetch_policy=FetchPolicy(max_attempts=1, request_interval=0),
        )
    result = build_dataset(store, run["run_id"])
    assert result["status"] == "ready"
    entry = json.loads((worker / "policies/manifest.json").read_bytes())["policies"][0]
    request = {
        "stream": stream,
        "cutoff": date.isoformat(),
        "opens_at": date.isoformat(),
        "due_at": (date + timedelta(days=2, hours=1)).isoformat(),
        "reviewers": ["one@example.test", "two@example.test"],
        "seed": "synthetic-stage3-seed",
        "sample_size": 10,
        "policy": {
            "policy_version": entry["policy_version"],
            "sha256": entry["sha256"],
            "definition": json.loads((worker / "policies/review-policy-1.json").read_bytes()),
        },
        "main_provider": SyntheticModel().identity(),
        "recall_provider": SyntheticModel().identity(),
        "limits": {
            "calls": 40,
            "tokens": 40_000_000,
            "cost": 40,
            "request_tokens": 1_000_000,
            "request_cost": 1,
            "seconds": 3600,
            "workers": 1,
            "storage_bytes": 1_000_000_000,
        },
        "pricing": {
            "id": "synthetic-price-1",
            "cost_units_per_million_tokens": 1,
            "accounting_contract": "utf8-envelope-bound-1",
        },
        "package_sha256": package_manifest(worker)["sha256"],
        "source_config_sha256": "a" * 64,
    }
    path = directory / "fixture.json"
    path.write_bytes(
        canonical(
            {"request": request, "source": str(root), "result": result, "worker": str(worker)}
        )
    )
    return path


def main():
    import psycopg

    command = json.loads(input())
    worker = Path(os.environ["HEALTHLAB_TEST_REVIEW_WORKER_ROOT"])
    if command["action"] == "fixture":
        path = fixture(
            Path(command["directory"]), worker, command["stream"], command.get("end", "2026-12-11")
        )
        print(json.dumps({"config": str(path)}))
        return
    dsn = os.environ["HEALTHLAB_TEST_POSTGRES_DSN"]
    assert urlsplit(dsn).hostname == "127.0.0.1"
    with psycopg.connect(dsn, autocommit=True) as connection:
        if command["action"] == "backup":
            Path(command["path"]).write_bytes(backup(connection))
            print('{"status":"backed_up"}')
            return
        if command["action"] == "restore":
            restore(connection, Path(command["path"]).read_bytes())
            print('{"status":"restored"}')
            return
        config = json.loads(Path(command["config"]).read_bytes())
        pins = config["request"]
        operation = "weekly-v2:" + pins["stream"] + ":" + pins["cutoff"][:10]
        journal = Journal(connection, pins["stream"], operation)
        counts = {"collect": 0, "model": 0}

        def capture(request):
            counts["collect"] += 1
            return RunStore(Path(config["source"])), config["result"]

        def publish(objects):
            for ref, content in objects.items():
                assert hashlib.sha256(content).hexdigest() == ref
            # The production publisher is create-only GCS; this synthetic adapter
            # checks exactly the durable object bytes used by the fixture reader.
            for ref, content in objects.items():
                assert journal.read(ref) == content

        models = []

        def provider(role):
            model = SyntheticModel(command.get("kill_provider", False))
            models.append(model)
            return model

        def checkpoint(state):
            if state == command.get("pause_phase"):
                signal = Path(command["signal"])
                signal.write_text("ready")
                until = time.monotonic() + 10
                while not Path(command["release"]).exists() and time.monotonic() < until:
                    time.sleep(0.02)
            if state == command.get("kill_phase"):
                os._exit(23)

        coordinator = Coordinator(
            journal,
            worker,
            NodeAdmin(worker, dsn),
            capture,
            publish,
            provider,
            checkpoint=checkpoint,
        )
        try:
            result = coordinator.run(
                pins, Path(command["cache"]), now=datetime.fromisoformat(pins["cutoff"])
            )
            counts["model"] = sum(model.calls for model in models)
            print(json.dumps({"result": result, "new_calls": counts}))
        except OrchestrationError as exc:
            print(json.dumps({"status": "blocked", "error_code": str(exc)}))
            raise SystemExit(1) from None


if __name__ == "__main__":
    main()
