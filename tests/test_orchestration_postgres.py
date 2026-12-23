"""Synthetic native end-to-end acceptance against the owning Node PG16 fixture."""

import copy
import hashlib
import hmac
import io
import json
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from healthlab.data.orchestration import Coordinator, NodeAdmin, package_manifest, validate_request
from healthlab.data.orchestration_bridge import bridge_application
from healthlab.data.orchestration_incidents import import_incidents, incident_objects
from healthlab.data.orchestration_journal import Journal, OrchestrationError, backup, restore
from healthlab.data.orchestration_store import DurableRunStore
from healthlab.data.weekly_context import canonical, digest
from healthlab.editorial import runs
from healthlab.provider import Completion, FakeProvider
from tests.test_weekly_stage2 import classifier, draft, scope, synthetic_source

NOW = datetime.fromisoformat("2026-12-11T17:00:00+07:00")


def test_incident_import_is_atomic_and_restores_full_history(tmp_path):
    dsn = os.environ.get("HEALTHLAB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires owned orchestration.postgres.mjs fixture")
    import psycopg

    objects = {}

    def put(value):
        content = canonical(value)
        ref = hashlib.sha256(content).hexdigest()
        objects[ref] = content
        return ref

    previous = None
    for n in range(6):
        assessment = put({"schema_version": "healthlab-supervision-1", "findings": [], "n": n})
        previous = put(
            {
                "schema_version": "healthlab-incidents-1",
                "incidents": {},
                "events": [],
                "observations": [],
                "latest_assessment_sha256": assessment,
                "previous_state_sha256": previous,
            }
        )
    pointer = canonical({"schema_version": "healthlab-incidents-1", "state_sha256": previous})
    stream = "synthetic-incidents-" + uuid4().hex
    limit = 10 * 1024 * 1024
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(OrchestrationError, match="storage_budget_exceeded"):
            import_incidents(conn, stream, pointer, objects, storage_limit=1)
        assert not conn.execute(
            "SELECT 1 FROM healthlab_orchestration.streams WHERE stream_id=%s", (stream,)
        ).fetchone()
        first = import_incidents(conn, stream, pointer, objects, storage_limit=limit)
        assert first["objects_added"] == len(objects) + 1
        assert (
            import_incidents(conn, stream, pointer, objects, storage_limit=limit)["objects_added"]
            == 0
        )
        assert not conn.execute(
            "SELECT 1 FROM healthlab_orchestration.operations WHERE stream_id=%s", (stream,)
        ).fetchone()

    with psycopg.connect(dsn, autocommit=True) as resumed:
        journal = Journal(resumed, stream, "next-week")
        with journal.claim({"cutoff": NOW.isoformat(), "limits": {"storage_bytes": limit}}):
            reopened = DurableRunStore(tmp_path / "source", journal, "source")
            installed = (reopened.root / "supervision/current.json").read_bytes()
            assert installed == pointer
            assert incident_objects(installed, reopened.read) == objects
            with psycopg.connect(dsn, autocommit=True) as rival:
                with pytest.raises(OrchestrationError, match="orchestration_busy"):
                    import_incidents(rival, stream, pointer, objects, storage_limit=limit)


@pytest.fixture
def context(tmp_path):
    dsn = os.environ.get("HEALTHLAB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires owned orchestration.postgres.mjs fixture")
    import psycopg

    worker = Path(os.environ["HEALTHLAB_TEST_REVIEW_WORKER_ROOT"])
    policy = json.loads((worker / "policies/review-policy-1.json").read_bytes())
    policy_entry = json.loads((worker / "policies/manifest.json").read_bytes())["policies"][0]
    connection = psycopg.connect(dsn, autocommit=True)
    stream = "synthetic-" + uuid4().hex
    connection.execute("SELECT healthlab_review.bootstrap_weekly(%s,'{}'::uuid[])", (stream,))
    source, dataset, records, _ = synthetic_source(tmp_path / "capture")
    request = {
        "stream": stream,
        "cutoff": NOW.isoformat(),
        "opens_at": NOW.isoformat(),
        "due_at": "2026-12-13T18:00:00+07:00",
        "reviewers": ["one@example.test", "two@example.test"],
        "seed": "synthetic-stage3-seed",
        "sample_size": 10,
        "policy": {
            "definition": policy,
            "policy_version": policy_entry["policy_version"],
            "sha256": policy_entry["sha256"],
        },
        "main_provider": FakeProvider([]).identity(),
        "recall_provider": FakeProvider([]).identity(),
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
        "package_sha256": package_manifest(worker)["sha256"],
        "source_config_sha256": "a" * 64,
        "pricing": {
            "id": "synthetic-price-1",
            "cost_units_per_million_tokens": 1,
            "accounting_contract": "utf8-envelope-bound-1",
        },
    }
    main_values = [
        classifier("background" if "freshC" in r["url"] else "new_development")
        for r in sorted(records, key=lambda r: r["document_id"])
    ]
    first = next(
        r for r in sorted(records, key=lambda r: r["document_id"]) if "freshC" not in r["url"]
    )
    text = (
        "Bổ sung từ kỳ trước. Theo bài đăng ngày "
        + first["publication_date"]
        + ": chương trình hỗ trợ người trên 65 tuổi tự sinh hoạt tại nhà."
    )
    main = FakeProvider(
        [
            Completion(json.dumps(v, ensure_ascii=False), "fake-test", "stop", {"total_tokens": 10})
            for v in main_values + [scope() for _ in records] + [draft(text)]
        ]
    )
    second = FakeProvider(
        [
            Completion(
                json.dumps(scope(), ensure_ascii=False), "fake-test", "stop", {"total_tokens": 10}
            )
        ]
    )
    operation = "weekly-v2:" + stream + ":2026-12-11"
    calls = {"collect": 0, "publish": 0, "factory": 0}
    published = {}

    def collect(pins):
        calls["collect"] += 1
        return source, {
            "status": "ready",
            "dataset_id": dataset,
            "collection_id": next((source.root / "runs").iterdir()).name,
        }

    def publish(objects):
        calls["publish"] += 1
        for ref, content in objects.items():
            assert hashlib.sha256(content).hexdigest() == ref
            assert published.get(ref, content) == content
            published[ref] = content

    def factory(role):
        calls["factory"] += 1
        return main if role == "main" else second

    def coordinator(hook=lambda _: None, conn=connection):
        return Coordinator(
            Journal(conn, stream, operation),
            worker,
            NodeAdmin(worker, dsn),
            collect,
            publish,
            factory,
            checkpoint=hook,
        )

    value = {
        "request": request,
        "coordinator": coordinator,
        "connection": connection,
        "dsn": dsn,
        "worker": worker,
        "stream": stream,
        "operation": operation,
        "source": source,
        "dataset": dataset,
        "records": records,
        "main": main,
        "recall": second,
        "calls": calls,
        "published": published,
        "cache": tmp_path / "cache",
    }
    yield value
    connection.close()


def test_complete_native_round_replay_and_private_bridge(context):
    c = context
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and result["model_attempts"] == 8
    assert c["main"].calls == 7 and c["recall"].calls == 1
    rows = (
        c["connection"]
        .execute(
            "SELECT i.document_id,i.ai_bucket,ai.result FROM healthlab_review.review_items i JOIN healthlab_review.review_ai_results ai USING(item_id) WHERE round_id=%s",
            (result["round_id"],),
        )
        .fetchall()
    )
    assert len(rows) == 3 and sum(r[1] == "selected" for r in rows) == 2
    assert all(
        next(layer for layer in r[2]["layers"] if layer["layer_id"] == "ai_review")["status"]
        == "not_run"
        for r in rows
    )
    scope_held = [r for r in rows if r[1] == "random_rejected"][0]
    assert (
        next(layer for layer in scope_held[2]["layers"] if layer["layer_id"] == "date_gate")[
            "decision"
        ]
        == "eligible"
    )
    shutil.rmtree(c["cache"])
    again = c["coordinator"]().run(
        c["request"], c["cache"], now=datetime.fromisoformat("2026-12-20T17:00:00+07:00")
    )
    assert result == again and c["main"].calls == 7 and c["calls"]["collect"] == 1
    import psycopg

    app = bridge_application(
        lambda: psycopg.connect(c["dsn"], autocommit=True),
        c["request"],
        secret=b"S" * 32,
        audience="synthetic-audience",
    )
    j = c["coordinator"]().j
    with j.claim(c["request"]):
        w = j.data["context"]
    command = {
        "schema_version": "healthlab-editor-bridge-2",
        "action": "preview",
        "actor": "editor@example.test",
        "issuer": "https://rapid-thunder-38ca.cloudflareaccess.com",
        "audience": "synthetic-audience",
        "issue_id": result["issue_id"],
        "dataset_id": result["dataset_id"],
        "round_id": result["round_id"],
        "seal_sha256": "a" * 64,
        "policy_version": c["request"]["policy"]["policy_version"],
        "policy_sha256": c["request"]["policy"]["sha256"],
        "pipeline_fingerprint": runs.fingerprint(),
        "weekly_context": w,
        "prepared_id": result["prepared_id"],
        "payload": {},
    }
    raw = canonical(command)
    stamp = str(int(time.time()))
    signature = hmac.new(b"S" * 32, stamp.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
    statuses = []
    reply = b"".join(
        app(
            {
                "PATH_INFO": "/command",
                "REQUEST_METHOD": "POST",
                "CONTENT_LENGTH": str(len(raw)),
                "wsgi.input": io.BytesIO(raw),
                "HTTP_X_HEALTHLAB_TIME": stamp,
                "HTTP_X_HEALTHLAB_SIGNATURE": signature,
            },
            lambda s, h: statuses.append(s),
        )
    )
    assert statuses == ["200 OK"] and b"issue" in reply
    assert c["main"].calls == 7
    version = json.loads(reply)["expected_version"]

    def signed(action, payload):
        command["action"], command["payload"] = action, payload
        content = canonical(command)
        stamp = str(int(time.time()))
        signature = hmac.new(
            b"S" * 32, stamp.encode() + b"\n" + content, hashlib.sha256
        ).hexdigest()
        statuses = []
        response = b"".join(
            app(
                {
                    "PATH_INFO": "/command",
                    "REQUEST_METHOD": "POST",
                    "CONTENT_LENGTH": str(len(content)),
                    "wsgi.input": io.BytesIO(content),
                    "HTTP_X_HEALTHLAB_TIME": stamp,
                    "HTTP_X_HEALTHLAB_SIGNATURE": signature,
                },
                lambda status, headers: statuses.append(status),
            )
        )
        return statuses[0], json.loads(response)

    approved_status, approved = signed(
        "approve",
        {"expected_version": version, "rationale": "Synthetic owner fixture approval only."},
    )
    assert (
        approved_status == "200 OK"
        and approved["approval"]["identity"] == "gateway_verified_editor"
    )
    # Each invocation builds a new host/cache/connection. Approval must be durable.
    assert signed("preview", {})[1]["approval"]["issue_sha256"] == version
    content = copy.deepcopy(approved["content"])
    content["title"] += " — cập nhật tổng hợp"
    revised_status, revised = signed("revise", {"expected_version": version, "content": content})
    assert (
        revised_status == "200 OK"
        and revised["expected_version"] != version
        and revised["approval"] is None
    )
    assert (
        signed("approve", {"expected_version": version, "rationale": "Stale synthetic version"})[0]
        == "409 Conflict"
    )
    assert c["main"].calls == 7


@pytest.mark.parametrize(
    "phase",
    [
        "collected_verified",
        "history_bound",
        "prepared_built",
        "native_prepared",
        "classify_complete",
        "scope_complete",
        "recall_complete",
        "editorial_complete",
        "artifacts_published",
        "handoff_ready",
        "admission_acknowledgement",
        "admitted",
    ],
)
def test_destroyed_cache_checkpoint_resume(context, phase):
    c = context

    class Crash(BaseException):
        pass

    def hook(state):
        if state == phase:
            raise Crash()

    with pytest.raises(Crash):
        c["coordinator"](hook).run(c["request"], c["cache"], now=NOW)
    shutil.rmtree(c["cache"])
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and c["main"].calls == 7 and c["recall"].calls == 1
    assert (
        c["connection"]
        .execute(
            "SELECT count(*) FROM healthlab_review.review_rounds WHERE round_id=%s",
            (result["round_id"],),
        )
        .fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("key", ["seed", "sample_size", "due_at", "main_provider", "limits"])
def test_changed_resume_configuration_refused(context, key):
    c = context
    c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    changed = copy.deepcopy(c["request"])
    if key == "seed":
        changed[key] += "-changed"
    elif key == "sample_size":
        changed[key] = 11
    elif key == "due_at":
        changed[key] = "2026-12-14T18:00:00+07:00"
    elif key == "main_provider":
        changed[key]["model"] = "different"
    else:
        changed[key]["calls"] = 41
    with pytest.raises(OrchestrationError, match="configuration_conflict"):
        c["coordinator"]().run(changed, c["cache"], now=NOW)
    assert c["main"].calls == 7


def test_unknown_dispatch_is_durable_and_never_retried(context):
    c = context
    c["main"].completions = iter([RuntimeError("SYNTHETIC_SENSITIVE_DO_NOT_LOG")])
    with pytest.raises(OrchestrationError, match="reconciliation_required"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    shutil.rmtree(c["cache"])
    with pytest.raises(OrchestrationError, match="reconciliation_required"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls == 1
    row = (
        c["connection"]
        .execute(
            "SELECT data->>'last_error' FROM healthlab_orchestration.operations WHERE stream_id=%s",
            (c["stream"],),
        )
        .fetchone()
    )
    assert row[0] == "orchestration_reconciliation_required"


def test_no_fresh_bypasses_provider_and_persists_decision(context):
    c = context
    from tests.test_weekly_stage2 import history

    h = history([r["document_id"] for r in c["records"]])
    h["stream_id"] = c["stream"]
    c["connection"].execute(
        "UPDATE healthlab_review.review_weekly_streams SET history=%s::jsonb,history_sha256=%s WHERE stream_id=%s",
        (json.dumps(h), digest(h), c["stream"]),
    )
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert (
        result["status"] == "no_new_items"
        and result["model_attempts"] == 0
        and result["round_id"] is None
    )
    assert c["calls"]["factory"] == 0 and result["issue_id"] is None
    assert c["coordinator"]().run(c["request"], c["cache"], now=NOW) == result


def test_all_rejected_still_opens_sample_and_no_release_issue(context):
    c = context
    c["main"].completions = iter(
        [
            Completion(json.dumps(v), "fake-test", "stop", {})
            for v in [classifier("background") for _ in c["records"]]
            + [scope() for _ in c["records"]]
        ]
    )
    c["recall"].completions = iter(
        [Completion(json.dumps(scope()), "fake-test", "stop", {}) for _ in c["records"]]
    )
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and result["model_attempts"] == 9
    assert (
        c["connection"]
        .execute(
            "SELECT count(*) FROM healthlab_review.review_items WHERE round_id=%s AND ai_bucket='selected'",
            (result["round_id"],),
        )
        .fetchone()[0]
        == 0
    )
    j = c["coordinator"]().j
    with j.claim(c["request"]):
        native = DurableRunStore(c["cache"] / "native", j, "native", c["cache"] / "source")
        assert native.load(result["issue_id"])["kind"] == "no_release"


def test_short_budget_dispatches_nothing(context):
    c = context
    c["request"]["limits"]["calls"] = 2
    with pytest.raises(OrchestrationError, match="plan_budget_shortfall"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls == 0 and c["calls"]["factory"] == 0


def test_attempt_settlement_persists_charge_and_receipt(context: dict) -> None:
    journal = context["coordinator"]().j
    pins = context["request"]
    limits = pins["limits"]
    limits.update(cost=7, request_cost=5, tokens=600_000, request_tokens=500_000)
    result = {"usage": {"total_tokens": 100_000}}

    with journal.claim(pins):
        assert journal.reserve("first", limits) is None
        with pytest.raises(OrchestrationError, match="^orchestration_settlement_invalid$"):
            journal.complete_attempt("first", result, charged_tokens=100_000, charged_cost=6)
        assert journal.attempts() == [("first", "started", None, 500_000, 5)]

        journal.complete_attempt("first", result, charged_tokens=100_000, charged_cost=2)

    with journal.claim(pins):
        receipt = journal.reserve("first", limits)
        assert receipt is not None and journal.read(receipt) == canonical(result)
        assert journal.attempts() == [("first", "completed", receipt, 100_000, 2)]
        assert journal.reserve("second", limits) is None


def test_open_supervision_incident_blocks_before_model(context):
    c = context
    from healthlab.data.datasets import read_dataset
    from healthlab.data.incidents import record_assessment

    _, _, silver, gold = read_dataset(c["source"], c["dataset"])
    record_assessment(
        c["source"],
        {
            "window": gold.window.model_dump(mode="json"),
            "source_ids": [silver.sources[0].source_id],
            "findings": [
                {
                    "source_id": silver.sources[0].source_id,
                    "code": "synthetic_unresolved",
                    "entity": "fixture",
                    "severity": "review",
                }
            ],
        },
    )
    with pytest.raises(OrchestrationError):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls == 0 and c["calls"]["factory"] == 0


def test_source_corruption_cannot_become_empty_success(context):
    c = context
    # A valid captured root is present first; remove one referenced content object.
    _, _, silver, _ = __import__("healthlab.data.datasets", fromlist=["read_dataset"]).read_dataset(
        c["source"], c["dataset"]
    )
    ref = silver.records[0].raw_sha256
    (c["source"].root / "objects" / ref).unlink()
    with pytest.raises(OrchestrationError):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls == 0


def test_real_lock_fence_unknown_and_backup_roundtrip(context):
    c = context
    import psycopg

    j = Journal(c["connection"], c["stream"], c["operation"])
    other = psycopg.connect(c["dsn"], autocommit=True)
    try:
        with j.claim(c["request"]):
            with pytest.raises(OrchestrationError, match="busy"):
                with Journal(other, c["stream"], c["operation"]).claim(c["request"]):
                    pass
            with pytest.raises(OrchestrationError, match="busy"):
                with Journal(other, c["stream"], c["operation"].replace("12-11", "12-18")).claim(
                    c["request"]
                ):
                    pass
            epoch, pid = j.epoch, j.pid
        with Journal(other, c["stream"], c["operation"]).claim(c["request"]):
            with pytest.raises(psycopg.Error, match="orchestration_owner_lost"):
                c["connection"].execute(
                    "SELECT healthlab_orchestration.assert_owner(%s,%s,%s)",
                    (c["stream"], epoch, pid),
                )
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
        blob = backup(c["connection"])
        assert json.loads(blob)["payload"]["schema_version"] == "healthlab-orchestration-backup-1"
        # Explicit empty schema target in the same OWNED fixture, inside a rolled-back
        # transaction. Full fresh-container review+native recovery is tested in Node.
        with c["connection"].transaction(force_rollback=True):
            c["connection"].execute("DROP SCHEMA healthlab_orchestration CASCADE")
            restore(c["connection"], blob)
            assert (
                c["connection"]
                .execute("SELECT count(*) FROM healthlab_orchestration.attempts")
                .fetchone()[0]
                > 0
            )
        invalid = json.loads(blob)
        invalid["sha256"] = "0" * 64
        with pytest.raises(OrchestrationError, match="backup_invalid"):
            restore(c["connection"], canonical(invalid))
    finally:
        other.close()


@pytest.mark.parametrize(
    "change",
    [
        lambda r: r.update(cutoff="2026-12-12T17:00:00+07:00"),
        lambda r: r["limits"].update(workers=2),
        lambda r: r.update(sample_size=0),
        lambda r: r.update(reviewers=["one@example.test"]),
        lambda r: r.update(extra=True),
    ],
)
def test_invalid_request_before_actions(context, change):
    c = context
    r = copy.deepcopy(c["request"])
    change(r)
    with pytest.raises(OrchestrationError, match="request_invalid"):
        validate_request(r, NOW)
    assert c["calls"]["collect"] == 0 and c["main"].calls == 0


@pytest.mark.parametrize("outcome", ["accepted", "crash", "rollback"])
def test_owner_sender_checkpoints_against_owned_postgres(context, tmp_path, monkeypatch, outcome):
    from contextlib import contextmanager
    from unittest.mock import Mock

    import psycopg

    from healthlab.data import editor_host, issue_sender
    from tests.test_editor_host import (
        AUDIENCE,
        SECRET,
        encoded,
        environ_for,
        send,
    )
    from tests.test_issue_sender import GMAIL, OWNER, Crash

    c = context
    owner = "editor@example.test"
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    connection = c["connection"]
    connection.execute(
        "INSERT INTO healthlab_review.review_users VALUES(%s,'editor',true) ON CONFLICT DO NOTHING",
        (owner,),
    )
    seal = digest({})
    connection.execute(
        "INSERT INTO healthlab_review.review_round_seals (round_id,actor_email,snapshot,snapshot_sha256,at) "
        "VALUES(%s,%s,'{}'::jsonb,%s,clock_timestamp())",
        (result["round_id"], owner, seal),
    )
    j = c["coordinator"]().j
    with j.claim(c["request"]):
        weekly = j.data["context"]
    env = {
        "HEALTHLAB_OWNER_EDITOR_EMAIL": owner,
        "HEALTHLAB_OWNER_EMAIL": OWNER,
        "HEALTHLAB_EMAIL_TO": OWNER,
        "HEALTHLAB_GMAIL_USER": GMAIL,
        "HEALTHLAB_GMAIL_APP_PASSWORD": "synthetic-only",
    }

    @contextmanager
    def connect():
        with psycopg.connect(
            c["dsn"], autocommit=True, options="-c synchronous_commit=local"
        ) as db:
            yield db
            assert db.execute("SHOW synchronous_commit").fetchone() == ("local",)

    fallback = "synthetic-fallback"
    package = c["request"]["package_sha256"]
    app = editor_host.application(
        connect,
        secret=SECRET,
        audience=AUDIENCE,
        streams=(c["stream"], fallback),
        package_sha256=package,
    )
    command = {
        "schema_version": "healthlab-editor-bridge-2",
        "action": "preview",
        "actor": owner,
        "issuer": "https://rapid-thunder-38ca.cloudflareaccess.com",
        "audience": AUDIENCE,
        "issue_id": result["issue_id"],
        "dataset_id": result["dataset_id"],
        "round_id": result["round_id"],
        "seal_sha256": seal,
        "policy_version": c["request"]["policy"]["policy_version"],
        "policy_sha256": c["request"]["policy"]["sha256"],
        "pipeline_fingerprint": runs.fingerprint(),
        "weekly_context": weekly,
        "prepared_id": result["prepared_id"],
        "payload": {},
    }

    def signed(**changes):
        # The delegated bridge checks the real clock, so sign with the current time.
        return send(app, environ_for(encoded({**command, **changes}), str(int(time.time()))))

    status, preview = signed()
    assert status == 200
    version = preview["expected_version"]
    assert (
        signed(
            action="approve",
            payload={"expected_version": version, "rationale": "Synthetic review owner approval."},
        )[0]
        == 200
    )
    shutil.rmtree(c["cache"])

    root = ["--worker-root", str(c["worker"])]
    select = [
        *root,
        "--round-id",
        result["round_id"],
        "--stream",
        c["stream"],
        "--stream",
        fallback,
    ]
    exact = [*root, "--issue-id", result["issue_id"], "--stream", c["stream"]]
    send_args = issue_sender._arguments([*select, "send", "--send", "--expected-version", version])
    status_args = issue_sender._arguments([*exact, "status"])
    export_args = issue_sender._arguments([*exact, "export"])
    paths = []
    real_temporary = issue_sender.TemporaryDirectory

    @contextmanager
    def temporary(**options):
        with real_temporary(dir=tmp_path, **options) as path:
            paths.append(Path(path))
            yield path

    monkeypatch.setattr(issue_sender, "TemporaryDirectory", temporary)

    def snapshot(db):
        return db.execute(
            "SELECT data FROM healthlab_orchestration.operations WHERE stream_id=%s AND operation_id=%s",
            (c["stream"], c["operation"]),
        ).fetchone()[0]

    def receipt(db):
        data = snapshot(db)
        manifest = data["stores"]["native"]["runs"][result["issue_id"]]
        sha = manifest["delivery_ledger_sha256"]
        raw = Journal(db, c["stream"], c["operation"]).read(sha)
        [entry] = json.loads(raw).values()
        return manifest["stage"], entry["status"], sha

    def invoke(args, factory):
        return issue_sender.run(args, env, connect, package, smtp_factory=factory)

    before = snapshot(connection)
    denied = Mock(side_effect=AssertionError("unexpected SMTP"))
    assert invoke(status_args, denied)[1]["delivery_state"] == "none"
    assert invoke(export_args, denied)[1]["recipient"] == OWNER
    assert snapshot(connection) == before
    assert all(not path.exists() for path in paths)

    smtp = Mock()
    smtp.send_message.return_value = {}
    pending = {}
    observer = connection

    def smtp_factory():
        pending["receipt"] = receipt(observer)
        assert pending["receipt"][:2] == ("draft_ready", "pending")
        pending["backup"] = backup(observer)
        assert invoke(send_args, denied) == (5, {"status": "sender_busy"})
        assert signed() == (409, {"status": "editor_busy"})
        other_op = c["operation"].replace("12-11", "12-18")
        with pytest.raises(OrchestrationError, match="orchestration_busy"):
            with Journal(observer, c["stream"], other_op).claim(c["request"]):
                pytest.fail("A distinct weekly operation took the sender's stream lock")
        if outcome == "crash":
            raise Crash
        return smtp

    original_save = DurableRunStore.save
    captured = {}

    def save(store, manifest):
        if manifest.get("stage") == "sent":
            captured["owner"] = store.journal.epoch, store.journal.pid
            assert store.journal.connection.execute("SHOW synchronous_commit").fetchone() == (
                "local",
            )
            if outcome == "rollback":
                # The immutable receipt object has already been inserted in this transaction.
                raise OSError("synthetic final write rollback")
        return original_save(store, manifest)

    monkeypatch.setattr(DurableRunStore, "save", save)
    if outcome == "crash":
        with pytest.raises(Crash):
            invoke(send_args, smtp_factory)
    else:
        code, output = invoke(send_args, smtp_factory)
        expected = (
            (0, "delivery_accepted") if outcome == "accepted" else (6, "delivery_commit_uncertain")
        )
        assert (code, output["status"]) == expected
        assert smtp.send_message.call_args.kwargs == {"from_addr": GMAIL, "to_addrs": [OWNER]}
    final = receipt(observer)
    assert final[:2] == (
        ("sent", "accepted") if outcome == "accepted" else ("draft_ready", "pending")
    )
    assert all(not path.exists() for path in paths)
    assert invoke(status_args, denied)[1]["ledger_sha256"] == final[2]
    assert invoke(send_args, denied)[1]["status"] == (
        "delivery_already_accepted" if outcome == "accepted" else "delivery_pending"
    )
    denied.assert_not_called()
    if outcome != "crash":
        stale = Journal(observer, c["stream"], c["operation"])
        stale.epoch, stale.pid = captured["owner"]
        stale.data = before
        with connect() as rival, Journal(rival, c["stream"], c["operation"]).claim(c["request"]):
            with pytest.raises(psycopg.Error, match="orchestration_owner_lost"):
                stale.save()
        assert receipt(observer) == final

    for blob, expected in ((pending["backup"], pending["receipt"]), (backup(observer), final)):
        # Restore to an empty schema inside a rolled-back transaction on the disposable fixture.
        with observer.transaction(force_rollback=True):
            observer.execute("DROP SCHEMA healthlab_orchestration CASCADE")
            restore(observer, blob)
            assert receipt(observer) == expected


def test_sender_existing_only_claim_never_creates_operation(context):
    c = context
    j = c["coordinator"]().j
    with pytest.raises(OrchestrationError, match="orchestration_operation_missing"):
        with j.claim(c["request"], existing_only=True):
            pytest.fail("A missing operation was claimed")
    assert (
        not c["connection"]
        .execute("SELECT 1 FROM healthlab_orchestration.streams WHERE stream_id=%s", (c["stream"],))
        .fetchone()
    )
    with j.claim(c["request"]):
        assert j.data["state"] == "claimed"


@pytest.mark.parametrize("winner", ["main", "fallback"])
def test_weekly_route_survives_overlap_crash_and_restart(winner: str) -> None:
    dsn = os.environ.get("HEALTHLAB_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires owned orchestration.postgres.mjs fixture")
    import psycopg

    suffix = uuid4().hex
    first = winner + suffix
    second = ("fallback" if winner == "main" else "main") + suffix
    pins = {"cutoff": "2026-12-18T17:00:00+07:00"}
    op = f"weekly-v2:{first}:2026-12-18"
    with psycopg.connect(dsn, autocommit=True) as rival:
        other = Journal(rival, second, f"weekly-v2:{second}:2026-12-18", alternate=first)
        with psycopg.connect(dsn, autocommit=True) as conn:
            with Journal(conn, first, op, alternate=second).claim(pins):
                with pytest.raises(OrchestrationError, match="route_conflict"), other.claim(pins):
                    pytest.fail("duplicate dispatch")
                conn.close()
        with psycopg.connect(dsn, autocommit=True) as restart:
            with Journal(restart, first, op, alternate=second).claim(pins) as resumed:
                assert resumed.data["state"] == "claimed"
                resumed.data["state"] = "complete"
                resumed.save()
        with pytest.raises(OrchestrationError, match="route_conflict"), other.claim(pins):
            pytest.fail("late duplicate dispatch")


def test_late_scheduler_cannot_dispatch_after_main(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, context: dict
) -> None:
    from healthlab.data import weekly_schedule
    from healthlab.data.weekly_context import cycle

    request = context["request"]
    streams = {"main": request["stream"], "fallback": "fallback-" + uuid4().hex}
    template = {
        **request,
        "streams": streams,
        "opens_after_minutes": 0,
        "due_after_minutes": 1440,
        "fallback_after_minutes": 120,
        "source_config_sha256": dict.fromkeys(streams.values(), "a" * 64),
    }
    registry = Path("config/signal_sources.json")
    monkeypatch.setattr(weekly_schedule, "storage_from_config", lambda _: None)
    monkeypatch.setattr(weekly_schedule.weekly, "find_friday_collection", lambda *a, **kw: None)
    dispatched = []

    def runtime(argv: list[str]) -> int:
        pins = json.loads(Path(argv[1]).read_bytes())
        stream = pins["stream"]
        if dispatched and stream == streams["main"]:
            print(
                json.dumps({"status": "waiting", "error_code": "orchestration_collection_missing"})
            )
            return 3
        operation = cycle(NOW, stream)["cycle_id"]
        journal = Journal(
            context["connection"],
            stream,
            operation,
            alternate=argv[argv.index("--alternate-stream") + 1],
        )
        with journal.claim(pins):
            dispatched.append(stream)
            journal.data["state"] = "complete"
            journal.save()
        print(json.dumps({"status": "complete"}))
        return 0

    def tick() -> int:
        return weekly_schedule.run_schedule(
            template,
            now=NOW.replace(hour=20),
            worker_root=tmp_path,
            storage_config=tmp_path,
            registries=dict.fromkeys(streams, registry),
            execute=True,
            runtime=runtime,
        )[1]

    assert tick() == 0
    with pytest.raises(OrchestrationError, match="route_conflict"):
        tick()
    assert dispatched == [streams["main"]]


def _recover(c, *extra, monkeypatch, capsys):
    """Run the operator command exactly as an operator does."""
    from healthlab.data import orchestration_recovery

    monkeypatch.setenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", c["dsn"])
    capsys.readouterr()
    code = orchestration_recovery.main(
        ["--stream", c["stream"], "--operation", c["operation"], *extra]
    )
    return code, json.loads(capsys.readouterr().out)


def test_operator_releases_an_unknown_call_and_the_week_completes(context, monkeypatch, capsys):
    c = context
    good = list(c["main"].completions)
    c["main"].completions = iter([RuntimeError("SYNTHETIC_SENSITIVE_DO_NOT_LOG"), *good])
    with pytest.raises(OrchestrationError, match="reconciliation_required"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    code, seen = _recover(c, monkeypatch=monkeypatch, capsys=capsys)
    assert code == 0 and seen["status"] == "validated_only"
    (found,) = seen["candidates"]
    assert found["kind"] == "unknown"
    # Looking changes nothing: the week is still blocked.
    with pytest.raises(OrchestrationError, match="reconciliation_required"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    chosen = ("--attempt", found["attempt_id"], "--actor", "synthetic", "--reason", "timeout")
    assert _recover(c, *chosen, "--execute", monkeypatch=monkeypatch, capsys=capsys)[1][
        "status"
    ] == ("recovered")
    repeated = _recover(c, *chosen, "--execute", monkeypatch=monkeypatch, capsys=capsys)
    assert repeated == (
        1,
        {"status": "blocked", "error_code": "orchestration_recovery_invalid"},
    )
    shutil.rmtree(c["cache"])
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and result["recovered_attempts"] == 1
    # The uncertain call stays in the ledger at its full reservation.
    assert result["model_attempts"] == 9 and result["unknown_attempts"] == 0
    assert result["reserved_tokens"] >= c["request"]["limits"]["request_tokens"]


@pytest.mark.parametrize("role", ["classify", "recall"])
def test_operator_retires_an_invalid_answer_without_paying_twice_for_the_rest(
    context, role, monkeypatch, capsys
):
    c = context
    provider = c["main"] if role == "classify" else c["recall"]
    good = list(provider.completions)
    bad = Completion('{"synthetic": "wrong shape"}', "fake-test", "stop", {"total_tokens": 10})
    provider.completions = iter([bad, *good[1:3], good[0], *good[3:]])
    with pytest.raises(OrchestrationError):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    before = c["main"].calls + c["recall"].calls
    # Without the operator, the same answer is never bought again.
    with pytest.raises(OrchestrationError):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls + c["recall"].calls == before
    (found,) = _recover(c, monkeypatch=monkeypatch, capsys=capsys)[1]["candidates"]
    assert (found["kind"], found["role"]) == ("invalid_answer", role)
    code, _ = _recover(
        c,
        *("--attempt", found["attempt_id"], "--actor", "synthetic", "--reason", "bad shape"),
        "--execute",
        monkeypatch=monkeypatch,
        capsys=capsys,
    )
    assert code == 0
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and result["model_attempts"] == 9
    assert c["main"].calls + c["recall"].calls == 9


def test_a_request_the_provider_refused_is_sent_again_by_the_next_run(context):
    from healthlab.models import IngestionError

    c = context
    good = list(c["main"].completions)
    c["main"].completions = iter([IngestionError("provider_auth", "synthetic"), *good])
    with pytest.raises(OrchestrationError, match="orchestration_provider_auth"):
        c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert c["main"].calls == 1
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and result["recovered_attempts"] == 1
    assert c["main"].calls == 8


def test_one_unusable_article_does_not_stop_the_week(context, monkeypatch):
    from healthlab.data import weekly_context

    c = context
    lost = next(r["document_id"] for r in c["records"] if "freshC" in r["url"])
    monkeypatch.setattr(
        weekly_context,
        "withheld_reason",
        lambda record: "body_too_long" if record["document_id"] == lost else None,
    )
    good = list(c["main"].completions)
    position = sorted(r["document_id"] for r in c["records"]).index(lost)
    # Two classifications and two scope reviews remain, then the draft.
    c["main"].completions = iter([*good[:position], *good[position + 1 : 5], good[6]])
    result = c["coordinator"]().run(c["request"], c["cache"], now=NOW)
    assert result["status"] == "complete" and c["main"].calls == 5 and c["recall"].calls == 0
    (left_out,) = result["withheld_articles"]
    assert (left_out["document_id"], left_out["reason"]) == (lost, "body_too_long")
    shown = (
        c["connection"]
        .execute(
            "SELECT document_id FROM healthlab_review.review_items WHERE round_id=%s",
            (result["round_id"],),
        )
        .fetchall()
    )
    assert len(shown) == 2 and (lost,) not in shown


def test_many_objects_are_read_in_one_verified_query(context):
    c = context
    journal = c["coordinator"]().j
    with journal.claim(c["request"]):
        values = [f"object {n}".encode() for n in range(50)]
        refs = [journal.put(v) for v in values]
        assert journal.read_many([*refs, refs[0]]) == dict(zip(refs, values, strict=True))
        with pytest.raises(OrchestrationError):
            journal.read_many([*refs, "f" * 64])


def test_weekly_watch_reads_the_real_schema_and_changes_nothing(context, monkeypatch, capsys):
    from healthlab.data import weekly_watch

    c, stream = context["connection"], context["stream"]
    dead = "synthetic-" + uuid4().hex
    other = f"weekly-v2:{dead}:2026-12-04"
    streams = [stream, "never-ran"]
    later = datetime.fromisoformat("2026-12-12T12:00:00+07:00")

    def found(now=later, names=streams):
        rows = weekly_watch.problems(
            weekly_watch.read(c, names, now), names, now, grace_hours=19, due_hours=48
        )
        mine = {stream, dead, round_id}
        return [
            p
            for p in rows
            if p.get("stream", stream) in mine and p.get("round_id", round_id) in mine
        ]

    round_id = None
    assert [p["code"] for p in found()] == ["weekly_run_missing"]
    result = context["coordinator"]().run(context["request"], context["cache"], now=NOW)
    assert result["status"] == "complete"
    round_id = c.execute(
        "SELECT i.round_id::text FROM healthlab_review.review_round_issues i "
        "JOIN healthlab_orchestration.operations o ON o.data->>'issue_id'=i.issue_id "
        "WHERE o.stream_id=%s",
        (stream,),
    ).fetchone()[0]
    assert found(datetime.fromisoformat("2026-12-11T17:59:00+07:00")) == []
    soon = found()
    assert [p["code"] for p in soon] == ["review_due_soon"]
    assert soon[0]["missing"] > 0
    assert soon[0]["due_at"] == "2026-12-13T18:00+07:00"
    late = datetime.fromisoformat("2026-12-13T18:00:00+07:00")
    assert [p["code"] for p in found(late)] == ["review_overdue"]

    import psycopg

    # A live process holds the stream lock. A crashed one leaves the call and no lock.
    with psycopg.connect(context["dsn"], autocommit=True) as worker:
        journal = Journal(worker, dead, other)
        limits = context["request"]["limits"]
        with journal.claim({"cutoff": "2026-12-04T17:00:00+07:00", "limits": limits}):
            with worker.transaction():
                journal.fence()
                assert journal.reserve("f" * 64, limits) is None
            assert "ai_call_unknown" not in [p["code"] for p in found()]
        unknown = [p for p in found() if p["code"] == "ai_call_unknown"]
        assert unknown == [
            {"code": "ai_call_unknown", "stream": dead, "operation_id": other, "attempts": 1}
        ]

    before = backup(c)
    monkeypatch.setenv("HEALTHLAB_ORCHESTRATION_DATABASE_URL", context["dsn"])
    assert weekly_watch.main(["--stream", stream]) == 1
    printed = capsys.readouterr()
    report = json.loads(printed.out)
    assert report["status"] == "attention"
    assert "@example.test" not in printed.out + printed.err
    assert backup(c) == before
