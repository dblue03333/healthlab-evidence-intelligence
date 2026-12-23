"""Synthetic acceptance for distinct capture, event meaning and cumulative membership."""

import copy
import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from healthlab import editorial as ed
from healthlab.data.datasets import build_dataset, gold_records
from healthlab.data.weekly_context import (
    article_context,
    cycle,
    digest,
    eligibility,
    validate_eligibility,
)
from healthlab.editorial import issue as issue_mod
from healthlab.editorial import runs
from healthlab.editorial.contracts import WEEKLY_VERSION, validate_weekly_claims
from healthlab.editorial.review_policy import current_basis, fact_time_basis
from healthlab.models import IngestionError
from healthlab.provider import Completion, FakeProvider
from healthlab.signal.collection import collect
from healthlab.signal.contracts import Registry
from healthlab.signal.source_http import FetchPolicy
from healthlab.signal.storage import CollectionStorage
from healthlab.store import RunStore
from tests.test_signal_discovery import HOST, card, source

NOW = datetime.fromisoformat("2026-12-11T17:00:00+07:00")
BODY = "Chương trình hỗ trợ người trên 65 tuổi tự sinh hoạt tại nhà. Nhóm phụ trách hướng dẫn vận động và chăm sóc tại cộng đồng."


def history(ids=()):
    admissions = (
        []
        if not ids
        else [
            {
                "operation_id": "legacy:10000000-0000-0000-0000-000000000001",
                "round_id": "10000000-0000-0000-0000-000000000001",
                "cycle_id": "weekly-v1:2026-11-29",
                "dataset_id": "a" * 64,
                "prepared_id": "b" * 64,
                "document_ids": sorted(ids),
            }
        ]
    )
    return {
        "schema_version": "healthlab-weekly-history-1",
        "stream_id": "synthetic-weekly",
        "revision": len(admissions),
        "admissions": admissions,
    }


def context(records, dataset_id="d" * 64, consumed=(), now=NOW):
    h = history(consumed)
    return eligibility(cycle(now, "synthetic-weekly"), h, digest(h), dataset_id, records)


@pytest.mark.parametrize(
    ("instant", "end", "start"),
    [
        ("2026-12-04T16:59:59+07:00", "2026-11-27", "2026-11-14"),
        ("2026-12-04T17:00:00+07:00", "2026-12-04", "2026-11-21"),
        ("2026-12-04T17:00:01+07:00", "2026-12-04", "2026-11-21"),
        ("2026-12-04T09:59:59+00:00", "2026-11-27", "2026-11-14"),
        ("2026-12-04T10:00:00+00:00", "2026-12-04", "2026-11-21"),
        ("2027-01-01T17:00:00+07:00", "2027-01-01", "2026-12-19"),
    ],
)
def test_cutoff_boundaries(instant, end, start):
    result = cycle(datetime.fromisoformat(instant), "synthetic-weekly")
    assert result["capture_window"] == {"mindate": start, "maxdate": end, "inclusive": True}


def test_explicit_old_retry_future_and_naive_refusal():
    cutoff = datetime.fromisoformat("2026-12-04T17:00:00+07:00")
    assert cycle(NOW, "synthetic-weekly", cutoff) == cycle(cutoff, "synthetic-weekly")
    for now, explicit in [
        (cutoff.replace(hour=16), cutoff),
        (NOW.replace(tzinfo=None), None),
        (NOW, cutoff.replace(tzinfo=None)),
        (NOW, cutoff.replace(hour=16)),
    ]:
        with pytest.raises(ValueError):
            cycle(now, "synthetic-weekly", explicit)


def test_cumulative_changed_hcmc_selection_is_date_valid_and_retains_capture_history():
    records = [
        {
            "document_id": "A",
            "publication_date": "2026-12-04",
            "selection_date": "2026-12-12",
            "selection_date_basis": "article_modified",
            "body": "changed synthetic body",
        },
        {
            "document_id": "freshB",
            "publication_date": "2026-12-12",
            "selection_date": "2026-12-12",
            "body": "fresh synthetic body",
        },
    ]
    third = datetime.fromisoformat("2026-12-18T17:00:00+07:00")
    before = copy.deepcopy(records)
    first = history(["A"])
    first["admissions"][0].update(
        operation_id="weekly-v2:synthetic-weekly:2026-12-04",
        cycle_id="weekly-v2:synthetic-weekly:2026-12-04",
    )
    second = copy.deepcopy(first)
    second["admissions"].append(
        {
            **first["admissions"][0],
            "operation_id": "weekly-v2:synthetic-weekly:2026-12-11",
            "round_id": "10000000-0000-0000-0000-000000000002",
            "cycle_id": "weekly-v2:synthetic-weekly:2026-12-11",
            "document_ids": ["C"],
        }
    )
    second["revision"] = 2
    result = eligibility(
        cycle(third, "synthetic-weekly"), second, digest(second), "d" * 64, records
    )
    assert result["document_ids"] == ["freshB"] and records == before
    # Wrong latest-only history sees C from 11 December but loses A from 4 December.
    latest_only = {**second, "revision": 1, "admissions": second["admissions"][-1:]}
    broken = eligibility(result["cycle"], latest_only, digest(latest_only), "d" * 64, records)
    assert broken["document_ids"] == ["A", "freshB"]
    for mutate in [
        lambda w: w["history"].update(revision=99),
        lambda w: w.update(dataset_id="b" * 64),
        lambda w: w["cycle"].update(stream_id="other"),
    ]:
        bad = copy.deepcopy(result)
        mutate(bad)
        with pytest.raises(ValueError):
            validate_eligibility(bad, "d" * 64, records)


def test_supplement_keeps_nominal_event_meaning_and_missing_publication_hold():
    w = context([{"document_id": "late", "publication_date": "2026-12-04"}])
    window = {**w["cycle"]["reporting_window"], "weekly_context": w}
    for event, literal, publication, basis, current in [
        (None, False, "2026-12-04", "publication_date", True),
        ("2026-12-01", True, "2026-12-04", "event_date_before_window", False),
        ("2026-12-20", True, "2026-12-04", "event_date_after_window", True),
        ("2026-12-07", False, "2026-12-04", None, False),
        (None, False, None, None, False),
    ]:
        assert fact_time_basis(event, literal, publication, window) == basis
        assert current_basis(basis, publication, window) == current
    assert article_context(w, {"publication_date": "2026-12-04", "selection_date": "2026-12-10"})[
        "supplement"
    ]
    assert article_context(w, {"selection_date": "2026-12-10"})["publication_date"] is None


def synthetic_source(tmp_path):
    store = RunStore(tmp_path)

    def respond(request):
        text = (
            card("oldA", "2026-12-01") + card("lateB", "2026-12-04") + card("freshC", "2026-12-09")
            if request.url.path == "/news"
            else (
                '<meta property="article:published_time" content="'
                + (
                    "2026-12-01"
                    if "oldA" in request.url.path
                    else "2026-12-09"
                    if "freshC" in request.url.path
                    else "2026-12-04"
                )
                + '"><h1>Chăm sóc người cao tuổi</h1><main><p>'
                + BODY
                + "</p></main>"
            )
        )
        return httpx.Response(200, text=text, headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        run = collect(
            store,
            Registry(schema_version="signal-registry-3", sources=[source()]),
            mindate=NOW.date().replace(month=11, day=28),
            maxdate=NOW.date(),
            rss_client=client,
            fetch_policy=FetchPolicy(max_attempts=1, request_interval=0),
            remember_candidates=True,
        )
    result = build_dataset(store, run["run_id"])
    assert result["status"] == "ready"
    records = gold_records(store, result["dataset_id"])
    old = next(r["document_id"] for r in records if "oldA" in r["url"])
    w = context(records, result["dataset_id"], [old])
    return store, result["dataset_id"], records, w


def prepare_module():
    root = Path(
        os.environ.get(
            "HEALTHLAB_TEST_REVIEW_WORKER_ROOT", str(Path(__file__).resolve().parents[2] / "worker")
        )
    )
    path = root / "cloud/prepare_review.py"
    if not path.is_file():
        pytest.skip(
            "Set HEALTHLAB_TEST_REVIEW_WORKER_ROOT for paired-repository preparation integration"
        )
    spec = importlib.util.spec_from_file_location("weekly_prepare_review", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_real_source_closure_preparation_and_corruption(tmp_path):
    source_store, dataset, records, w = synthetic_source(tmp_path / "source")
    prep = prepare_module()

    class Objects:
        checked = set()

        def read(self, ref):
            self.checked.add(ref)
            return source_store.read(ref)

    storage = CollectionStorage(Objects(), prep.NoState())
    index_id, objects, index = prep.build_artifacts(
        storage, dataset, None, "e" * 64, weekly_context=w
    )
    assert index["schema_version"] == "healthlab-review-index-2"
    assert [r["document_id"] for r in index["articles"]] == w["document_ids"]
    assert (
        next(a for a in index["articles"] if "lateB" in a["url"])["weekly_article"]["attribution"]
        == "Theo bài đăng ngày 2026-12-04"
    )
    assert prep.digest(objects[index_id]) == index_id
    # A corrupt frozen source closure cannot create a prepared artifact.
    ref = source_store.root / "objects" / json.loads(source_store.read(dataset))["silver_sha256"]
    ref.write_bytes(b"synthetic corruption")
    with pytest.raises(IngestionError):
        prep.build_artifacts(storage, dataset, None, "e" * 64, weekly_context=w)


def classifier(kind="new_development"):
    return {
        "relevance": "relevant",
        "topics": ["longevity"],
        "jurisdiction": "vietnam",
        "content_kind": kind,
        "source_role": "original",
        "summary": "Hỗ trợ người cao tuổi.",
        "rationale": "Nguồn nêu hỗ trợ sinh hoạt tại nhà.",
        "relevance_passage_id": "P1",
        "facts": [
            {
                "statement": "Chương trình hỗ trợ người trên 65 tuổi tự sinh hoạt tại nhà.",
                "passage_id": "P1",
                "supporting_passage_ids": [],
                "date_link": None,
                "context": {"actor": None, "document": None, "population": None, "status": None},
                "reported_status": "operational",
            }
        ],
        "uncertainties": [],
    }


def scope():
    return {
        "scope_version": "healthy-ageing-scope-1",
        "verdict": "substantive",
        "passage_ids": ["P1"],
        "ageing_context": "Hỗ trợ người trên65 tuổi tự sinh hoạt.",
        "substantive_detail": "Hỗ trợ chức năng tại nhà.",
        "requires_outside_knowledge": False,
        "rationale": "Nguồn mô tả hỗ trợ sinh hoạt.",
    }


def draft(text):
    return {
        "title": "Chăm sóc người cao tuổi",
        "sections": [
            {
                "title": "Hỗ trợ tại nhà",
                "facts": [{"text": text, "evidence_ids": ["E1"]}],
                "interpretation": "Cần theo dõi.",
                "uncertainty": "Chưa có đánh giá hiệu quả.",
            }
        ],
    }


def provider(values):
    return FakeProvider(
        [Completion(json.dumps(v, ensure_ascii=False), "fake-test", "stop", {}) for v in values]
    )


def test_native_prepare_classify_packet_recall_promote_writer_issue_and_approval(
    tmp_path, monkeypatch
):
    from healthlab.editorial import recall

    source_store, dataset, records, w, prepared_id = shared_source(tmp_path / "source")
    # Keep the test's data readiness explicit; inference/date/packet/approval gates are real.
    monkeypatch.setattr(runs, "supervised_records", lambda *_: copy.deepcopy(records))
    fresh = sorted(
        (r for r in records if r["document_id"] in w["document_ids"]),
        key=lambda r: r["document_id"],
    )
    text = "Bổ sung từ kỳ trước. Theo bài đăng ngày 2026-12-04: chương trình hỗ trợ người cao tuổi tự sinh hoạt tại nhà."
    values = [
        classifier("background" if "freshC" in r["url"] else "new_development") for r in fresh
    ]
    model = provider(values + [scope() for _ in fresh] + [draft(text)])
    store = RunStore(tmp_path / "editorial")
    run = ed.prepare(
        source_store,
        store,
        dataset,
        model,
        call_budget=10,
        weekly_context=w,
        prepared_id=prepared_id,
    )
    assert run["version"] == WEEKLY_VERSION
    assert sorted(runs.load(store, run["run_id"])[1]) == w["document_ids"]
    assert run["question"]["mindate"] == "2026-12-05"
    ed.run_calls(store, run["run_id"], model, workers=1)
    ed.plan_scope(store, run["run_id"])
    ed.run_calls(store, run["run_id"], model, role="scope", workers=1)
    packet = ed.evidence_packet(store, run["run_id"])
    assert len(packet["draft_evidence"]) == 1
    evidence = packet["draft_evidence"][0]
    assert (
        evidence["time_basis"] == "publication_date"
        and evidence["publication_date"] == "2026-12-04"
    )
    assert evidence["weekly_article"]["supplement"]
    validate_weekly_claims(draft(text), packet["draft_evidence"])
    with pytest.raises(ValueError, match="supplement_attribution"):
        validate_weekly_claims(draft("Chương trình được triển khai."), packet["draft_evidence"])
    ed.plan_draft(store, run["run_id"])
    ed.run_calls(store, run["run_id"], model, role="draft", workers=1)
    for job in ed.jobs(store, store.load(run["run_id"])):
        assert job["status"] == "completed"
        prompt = json.loads(store.read(job["prompt_sha256"]))
        sent = json.loads(prompt[1]["content"])
        # The full history is in the run record. The model gets the cycle only, once.
        assert sent["weekly_context"] == {"cycle": w["cycle"]}
        assert "weekly_context" not in sent["reporting_window"]
        assert run["question"]["weekly_context"] == w
    recall_model = provider([scope()])
    record = recall.check(store, run["run_id"], recall_model)
    held = next(r for r in fresh if "freshC" in r["url"])["document_id"]
    assert record["targets"] == [held] and record["version"] == "recall-check-2"
    assert recall_model.calls == 1
    created = issue_mod.create_issue(store, source_store, run["run_id"])
    assert (
        "Bổ sung từ kỳ trước"
        in (store.root / "runs" / created["run_id"] / "newsletter.html").read_text()
    )
    updated = issue_mod.promote(
        store,
        created["run_id"],
        held,
        text="Theo bài đăng ngày 2026-12-09, nguồn mô tả hỗ trợ sinh hoạt tại nhà.",
        status="operational",
        expected_version=created["issue_sha256"],
    )
    old = next(r["document_id"] for r in records if "oldA" in r["url"])
    with pytest.raises(ValueError):
        issue_mod.promote(store, created["run_id"], old, expected_version=updated["issue_sha256"])
    approved = issue_mod.approve(
        store,
        created["run_id"],
        expected_version=updated["issue_sha256"],
        reviewer="synthetic-editor",
        rationale="Checked synthetic source.",
    )
    assert approved["approval_sha256"] and model.calls == 5
    # Exact-version approval/revision guard survives the weekly semantics.
    with pytest.raises(ValueError):
        issue_mod.approve(
            store,
            created["run_id"],
            expected_version="0" * 64,
            reviewer="synthetic-editor",
            rationale="stale",
        )
    from healthlab.editorial.review_bridge import ISSUER, EditorialBridge
    from tests.test_editorial_review_bridge import NOW as BRIDGE_NOW
    from tests.test_editorial_review_bridge import ROUND, SECRET, call

    bridge = EditorialBridge(
        store,
        secret=SECRET,
        audience="synthetic-audience",
        bindings={ROUND: created["run_id"]},
        enabled=True,
        now=lambda: BRIDGE_NOW,
    )
    command = {
        "schema_version": "healthlab-editor-bridge-2",
        "action": "preview",
        "actor": "editor@example.test",
        "issuer": ISSUER,
        "audience": "synthetic-audience",
        "issue_id": created["run_id"],
        "dataset_id": dataset,
        "round_id": ROUND,
        "seal_sha256": "a" * 64,
        "policy_version": "review-policy-1",
        "policy_sha256": "b" * 64,
        "pipeline_fingerprint": run["runtime_sha256"],
        "weekly_context": w,
        "prepared_id": prepared_id,
        "payload": {},
    }
    assert call(bridge, command)[0] == 200
    for mutate in [
        lambda c: c["weekly_context"]["cycle"].update(stream_id="other"),
        lambda c: c["weekly_context"].update(history_sha256="0" * 64),
        lambda c: c["weekly_context"].update(document_ids=[]),
        lambda c: c.update(prepared_id="0" * 64),
        lambda c: c.update(schema_version="healthlab-editor-bridge-1"),
    ]:
        wrong = copy.deepcopy(command)
        mutate(wrong)
        wrong.update(
            action="approve",
            payload={"expected_version": updated["issue_sha256"], "rationale": "wrong context"},
        )
        assert call(bridge, wrong) == (409, {"status": "weekly_issue_mismatch"})
        assert store.load(created["run_id"])["approval_sha256"] == approved["approval_sha256"]
    status, preview = call(bridge, command)
    bad_content = copy.deepcopy(preview["content"])
    bad_content["sections"][0]["facts"][0]["text"] = (
        "Theo bài đăng ngày 2026-12-04, hỗ trợ sinh hoạt tại nhà."
    )
    with pytest.raises(ValueError, match="weekly_supplement_attribution"):
        issue_mod.revise(
            store, created["run_id"], bad_content, expected_version=updated["issue_sha256"]
        )
    good_content = copy.deepcopy(preview["content"])
    good_content["title"] = "Bản đã rà soát nguồn"
    revised = issue_mod.revise(
        store, created["run_id"], good_content, expected_version=updated["issue_sha256"]
    )
    assert not revised.get("approval_sha256")
    bad = copy.deepcopy(run)
    bad["version"] = "gold-editorial-19"
    store.save(bad)
    with pytest.raises(ValueError, match="weekly_editorial_version"):
        runs.load(store, bad["run_id"])
    store.save(run)
    archived = copy.deepcopy(run)
    archived["runtime_sha256"] = "0" * 64
    store.save(archived)
    assert runs.load(store, run["run_id"])[0]["version"] == WEEKLY_VERSION
    with pytest.raises(ValueError, match="archived run is read-only"):
        runs.load(store, run["run_id"], for_inference=True)


def test_no_new_items_creates_no_native_jobs_or_model_calls(tmp_path, monkeypatch):
    source_store, dataset, records, w = synthetic_source(tmp_path / "source")
    h = history([r["document_id"] for r in records])
    w = eligibility(w["cycle"], h, digest(h), dataset, records)
    monkeypatch.setattr(runs, "supervised_records", lambda *_: copy.deepcopy(records))
    model = provider([])
    store = RunStore(tmp_path / "editorial")
    result = ed.prepare(source_store, store, dataset, model, weekly_context=w, prepared_id="e" * 64)
    assert result["status"] == "no_new_items" and model.calls == 0
    assert list((store.root / "runs").iterdir()) == []


@pytest.mark.parametrize(
    ("date_text", "status", "expected_basis", "expected_current"),
    [
        ("ngày 01/12/2026", "operational", "event_date_before_window", False),
        ("dự kiến ngày 20/12/2026", "proposed", "event_date_after_window", True),
    ],
)
def test_native_canonical_event_gate_keeps_old_events_and_future_plan_status(
    date_text, status, expected_basis, expected_current
):
    from healthlab.editorial.contracts import (
        canonical_proposal,
        passage_inputs,
        resolve_reference_ids,
    )
    from healthlab.editorial.review_policy import topic_gate

    article = {
        "document_id": "dated",
        "source_id": "synthetic",
        "url": HOST + "/article/dated",
        "title": "Hỗ trợ sinh hoạt tại nhà",
        "body": BODY + " Chương trình " + date_text + ".",
        "publication_date": "2026-12-04",
        "selection_date": "2026-12-04",
        "selection_date_basis": "publication",
        "snapshot_id": "a" * 64,
        "raw_sha256": "b" * 64,
    }
    w = context([article])
    window = {**w["cycle"]["reporting_window"], "weekly_context": w}
    _, dates = passage_inputs(article, version=WEEKLY_VERSION)
    value = classifier()
    value["facts"][0]["passage_id"] = dates[0]["passage_id"]
    value["facts"][0]["statement"] = "Chương trình " + date_text + "."
    value["facts"][0]["date_link"] = {
        "kind": "same_passage",
        "candidate_id": dates[0]["candidate_id"],
    }
    value["facts"][0]["reported_status"] = status
    p = canonical_proposal(
        resolve_reference_ids(value, article, version=WEEKLY_VERSION),
        article,
        window,
        version=WEEKLY_VERSION,
    )
    gate = topic_gate(p, window)
    assert gate["facts"][0]["time_basis"] == expected_basis
    assert gate["facts"][0]["current"] is expected_current
    assert p["resolved_facts"][0]["reported_status"] == status
    with pytest.raises(ValueError, match="weekly_editorial_version"):
        canonical_proposal(
            resolve_reference_ids(value, article, version="gold-editorial-19"),
            article,
            window,
            version="gold-editorial-19",
        )
    with pytest.raises(ValueError, match="weekly_editorial_version"):
        canonical_proposal(
            resolve_reference_ids(value, article, version=WEEKLY_VERSION),
            article,
            w["cycle"]["reporting_window"],
            version=WEEKLY_VERSION,
        )


def shared_source(path):
    import base64

    fixture = Path(__file__).with_name("weekly-contract.json")
    value = json.loads(fixture.read_bytes())
    store = RunStore(path)
    for ref, encoded in value["source_objects"].items():
        assert store.put(base64.b64decode(encoded)) == ref
    return (
        store,
        value["dataset_id"],
        gold_records(store, value["dataset_id"]),
        value["weekly_context"],
        value["prepared_id"],
    )


@pytest.mark.parametrize("missing_publication", [False, True])
def test_default_classifier_fact_promotion_keeps_late_supplement_attribution_and_holds(
    tmp_path, monkeypatch, missing_publication
):
    source_store, dataset, records, w, prepared_id = shared_source(tmp_path / "source")
    # Native-input negative control: no original publication may be supplied by an
    # update/selection date. Readiness is stubbed; native date/promotion gates are real.
    if missing_publication:
        for record in records:
            if "lateB" in record["url"]:
                # Keep a valid displayed/update selection date so this negative
                # control reaches promotion rather than failing eligibility first.
                record["selection_date"] = record["publication_date"]
                record["selection_date_basis"] = "article_modified"
                record["publication_date"] = None
    monkeypatch.setattr(runs, "supervised_records", lambda *_: copy.deepcopy(records))
    fresh = sorted(
        (r for r in records if r["document_id"] in w["document_ids"]),
        key=lambda r: r["document_id"],
    )
    responses = [
        classifier("background" if "lateB" in r["url"] else "new_development") for r in fresh
    ]
    model = provider(
        responses
        + [scope() for _ in fresh]
        + [draft("Theo bài đăng ngày 2026-12-09, chương trình hỗ trợ sinh hoạt tại nhà.")]
    )
    store = RunStore(tmp_path / "editorial")
    run = ed.prepare(
        source_store,
        store,
        dataset,
        model,
        call_budget=10,
        weekly_context=w,
        prepared_id=prepared_id,
    )
    ed.run_calls(store, run["run_id"], model, workers=1)
    ed.plan_scope(store, run["run_id"])
    ed.run_calls(store, run["run_id"], model, role="scope", workers=1)
    packet = ed.evidence_packet(store, run["run_id"])
    assert (
        len(packet["draft_evidence"]) == 1
        and packet["draft_evidence"][0]["publication_date"] == "2026-12-09"
    )
    late = next(r["document_id"] for r in fresh if "lateB" in r["url"])
    held = next(a for a in packet["articles"] if a["document_id"] == late)
    assert not held["eligible_for_unapproved_draft"] and held["proposal"]["resolved_facts"]
    ed.plan_draft(store, run["run_id"])
    ed.run_calls(store, run["run_id"], model, role="draft", workers=1)
    created = issue_mod.create_issue(store, source_store, run["run_id"])
    approved = issue_mod.approve(
        store,
        created["run_id"],
        expected_version=created["issue_sha256"],
        reviewer="synthetic-editor",
        rationale="Checked original source.",
    )
    with pytest.raises(issue_mod.IssueVersionConflict):
        issue_mod.promote(store, created["run_id"], late, expected_version="0" * 64)
    before = store.load(created["run_id"])
    if missing_publication:
        with pytest.raises(ValueError, match="weekly_supplement_publication_required"):
            issue_mod.promote(
                store, created["run_id"], late, expected_version=created["issue_sha256"]
            )
        assert store.load(created["run_id"]) == before
        assert store.load(created["run_id"])["approval_sha256"] == approved["approval_sha256"]
    else:
        promoted = issue_mod.promote(
            store, created["run_id"], late, expected_version=created["issue_sha256"]
        )
        assert promoted["issue_sha256"] != created["issue_sha256"] and not promoted.get(
            "approval_sha256"
        )
        _, content, evidence = issue_mod.load_issue(store, promoted["run_id"])
        side = content.side_news[0]
        assert side.text.startswith("Bổ sung từ kỳ trước. Theo bài đăng ngày 2026-12-04: ")
        assert side.text.endswith(held["proposal"]["resolved_facts"][0]["statement"])
        assert side.reported_status == held["proposal"]["resolved_facts"][0]["reported_status"]
        cited = evidence[side.evidence_ids[0]]
        assert (
            cited["publication_date"] == "2026-12-04" and cited["time_basis"] == "publication_date"
        )
        assert cited["weekly_article"]["supplement"]
        with pytest.raises(issue_mod.IssueVersionConflict):
            issue_mod.approve(
                store,
                promoted["run_id"],
                expected_version=created["issue_sha256"],
                reviewer="synthetic-editor",
                rationale="Stale approval.",
            )
        reapproved = issue_mod.approve(
            store,
            promoted["run_id"],
            expected_version=promoted["issue_sha256"],
            reviewer="synthetic-editor",
            rationale="Checked supplemental source and original date.",
        )
        assert reapproved["approval_sha256"]
        markup = (store.root / "runs" / promoted["run_id"] / "newsletter.html").read_text()
        assert "Bổ sung từ kỳ trước" in markup and "Theo bài đăng ngày 2026-12-04" in markup
    assert model.calls == 5
