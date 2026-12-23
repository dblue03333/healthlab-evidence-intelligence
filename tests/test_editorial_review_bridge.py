"""Internal bridge uses native issue gates and never contacts a live service."""

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event

import pytest

from healthlab.common import JsonObject
from healthlab.editorial import issue as native
from healthlab.editorial.review_bridge import ISSUER, EditorialBridge
from healthlab.editorial.runs import load
from healthlab.store import RunStore
from tests.test_editorial_issue import SENDER, create

pytestmark = pytest.mark.usefixtures("review_runtime")
SECRET = b"synthetic-offline-bridge-secret-32bytes"
NOW = 1796000000
ROUND = "10000000-0000-0000-0000-000000000001"
OTHER_ROUND = "10000000-0000-0000-0000-000000000002"


def setup(tmp_path, monkeypatch):
    store, issue = create(tmp_path, monkeypatch)
    bridge, command = bridge_for_issue(store, issue)
    return store, issue, bridge, command


def bridge_for_issue(store: RunStore, issue: JsonObject) -> tuple[EditorialBridge, JsonObject]:
    run, _ = load(store, issue["editorial_run_id"])
    bridge = EditorialBridge(
        store,
        secret=SECRET,
        audience="synthetic-audience",
        bindings={ROUND: issue["run_id"]},
        enabled=True,
        now=lambda: NOW,
    )
    command = {
        "schema_version": "healthlab-editor-bridge-1",
        "action": "preview",
        "actor": "editor@example.test",
        "issuer": ISSUER,
        "audience": "synthetic-audience",
        "issue_id": issue["run_id"],
        "dataset_id": issue["dataset_id"],
        "round_id": ROUND,
        "seal_sha256": "e" * 64,
        "policy_version": "review-policy-1",
        "policy_sha256": "a" * 64,
        "pipeline_fingerprint": run["runtime_sha256"],
        "payload": {},
    }
    return bridge, command


def call(bridge, command, *, timestamp=str(NOW), signature=None):
    raw = json.dumps(command, ensure_ascii=False).encode()
    signature = (
        signature or hmac.new(SECRET, timestamp.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
    )
    return bridge.handle(raw, timestamp, signature)


def approval_command(command: JsonObject, version: str) -> JsonObject:
    return {
        **command,
        "action": "approve",
        "payload": {"expected_version": version, "rationale": "Checked source evidence."},
    }


def test_signature_and_timestamp_reject_before_store_reads(tmp_path, monkeypatch):
    store, _, bridge, command = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(store, "load", lambda *a: pytest.fail("Unauthenticated store read"))
    assert call(bridge, command, signature="bad")[0] == 403
    assert call(bridge, command, timestamp=str(NOW - 61))[0] == 403
    bridge.enabled = False
    assert call(bridge, command)[0] == 503


@pytest.mark.parametrize(
    "field,value",
    [
        ("issuer", "https://untrusted.example.test"),
        ("actor", "Spoof@example.test"),
        ("audience", "wrong-audience"),
        ("issue_id", "../../elsewhere"),
        ("round_id", "other-round"),
    ],
)
def test_closed_gateway_identity_and_explicit_mapping(tmp_path, monkeypatch, field, value):
    _, _, bridge, command = setup(tmp_path, monkeypatch)
    command[field] = value
    assert call(bridge, command)[0] == 403


def test_signed_approval_replays_saved_response_after_recall_changes(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    approve = approval_command(command, issue["issue_sha256"])
    first_time = "2026-12-01T00:00:00Z"
    monkeypatch.setattr(native, "utc_now", lambda: first_time)
    status, first = call(bridge, approve)
    assert status == 200
    assert first["approval"]["created_at"] == first_time
    assert first["recall_flags"] == []
    manifest_path = store.root / "runs" / issue["run_id"] / "manifest.json"
    manifest_bytes = manifest_path.read_bytes()
    manifest = store.load(issue["run_id"])
    assert manifest["approval_history"] == [manifest["approval_sha256"]]
    assert json.loads(store.read(manifest["approval_response_sha256"])) == first
    objects = set((store.root / "objects").iterdir())

    monkeypatch.setattr(native, "utc_now", lambda: "2026-12-01T00:00:30Z")
    flags = [{"document_id": "synthetic-recall"}]
    monkeypatch.setattr(native, "recall_summary", lambda *_: {"flags": flags})
    assert call(bridge, command)[1]["recall_flags"] == flags
    status, retry = call(bridge, approve, timestamp=str(NOW + 30))
    assert (status, retry) == (200, first)
    assert json.dumps(retry, ensure_ascii=False) == json.dumps(first, ensure_ascii=False)
    assert manifest_path.read_bytes() == manifest_bytes
    assert set((store.root / "objects").iterdir()) == objects


def test_conflicting_authorized_approval_preserves_first_decision(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    bridge.bindings[OTHER_ROUND] = issue["run_id"]
    approve = approval_command(command, issue["issue_sha256"])
    status, first = call(bridge, approve)
    assert status == 200
    competing = {
        **approve,
        "actor": "another@example.test",
        "round_id": OTHER_ROUND,
        "seal_sha256": "f" * 64,
        "payload": {**approve["payload"], "rationale": "Different rationale."},
    }
    assert call(bridge, competing) == (200, first)
    assert call(bridge, competing, timestamp=str(NOW - 61)) == (403, {"status": "bridge_forbidden"})
    assert call(bridge, {**competing, "round_id": "unbound"}) == (
        403,
        {"status": "bridge_forbidden"},
    )
    manifest = store.load(issue["run_id"])
    assert manifest["approval_history"] == [manifest["approval_sha256"]]
    event = native.approval(store, manifest)
    assert event == first["approval"]
    assert event["reviewer"] == approve["actor"]
    assert event["rationale"] == approve["payload"]["rationale"]
    assert event["gateway"]["round_id"] == ROUND
    assert event["gateway"]["seal_sha256"] == approve["seal_sha256"]


def test_concurrent_signed_approval_reports_busy_then_replays_winner(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    approve = approval_command(command, issue["issue_sha256"])
    competing = EditorialBridge(
        RunStore(store.root),
        secret=SECRET,
        audience=command["audience"],
        bindings=bridge.bindings,
        enabled=True,
        now=lambda: NOW,
    )
    entered, release = Event(), Event()
    original = native._recall_outcomes

    def pause_in_lock(
        store: RunStore, issue: JsonObject, by_id: JsonObject | None
    ) -> JsonObject | None:
        entered.set()
        assert release.wait(timeout=10), "Approval was not released"
        return original(store, issue, by_id)

    monkeypatch.setattr(native, "_recall_outcomes", pause_in_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        winner = executor.submit(call, bridge, approve)
        try:
            assert entered.wait(timeout=10), "Approval did not enter the lock"
            assert call(competing, approve) == (503, {"status": "approval_busy"})
            assert not store.load(issue["run_id"]).get("approval_history")
        finally:
            release.set()
        result = winner.result(timeout=10)
    assert result[0] == 200
    assert call(competing, approve) == result
    manifest = store.load(issue["run_id"])
    assert manifest["approval_history"] == [manifest["approval_sha256"]]
    assert native.approval(store, manifest) == result[1]["approval"]


def test_signed_approval_reuses_a_cli_approval_without_migrating_it(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    manifest = native.approve(
        store, issue["run_id"], expected_version=issue["issue_sha256"], reviewer="R", rationale="ok"
    )
    assert "approval_response_sha256" not in manifest
    monkeypatch.setattr(store, "put", lambda *_: pytest.fail("Retry wrote an object"))
    monkeypatch.setattr(store, "save", lambda *_: pytest.fail("Retry wrote the manifest"))
    status, result = call(bridge, approval_command(command, issue["issue_sha256"]))
    assert status == 200
    assert result["approval"] == native.approval(store, manifest)
    assert store.load(issue["run_id"]) == manifest


@pytest.mark.parametrize("damage", ["missing", "hash_mismatch", "wrong_body"])
def test_referenced_approval_response_must_be_intact(tmp_path, monkeypatch, damage):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    approve = approval_command(command, issue["issue_sha256"])
    assert call(bridge, approve)[0] == 200
    manifest = store.load(issue["run_id"])
    if damage == "hash_mismatch":
        (store.root / "objects" / manifest["approval_response_sha256"]).write_bytes(b"{}")
    else:
        manifest["approval_response_sha256"] = "0" * 64 if damage == "missing" else store.put(b"{}")
        store.save(manifest)
    monkeypatch.setattr(store, "put", lambda *_: pytest.fail("Invalid response wrote an object"))
    monkeypatch.setattr(
        store, "save", lambda *_: pytest.fail("Invalid response wrote the manifest")
    )
    assert call(bridge, approve) == (422, {"status": "invalid_issue"})
    assert store.load(issue["run_id"]) == manifest


def test_approval_response_write_failure_leaves_issue_unapproved(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    approve = approval_command(command, issue["issue_sha256"])
    before = store.load(issue["run_id"])
    put = store.put

    def fail_response_write(body: bytes) -> str:
        if "approval" in json.loads(body):
            raise OSError("Synthetic response write failure")
        return put(body)

    with monkeypatch.context() as patch:
        patch.setattr(store, "put", fail_response_write)
        assert call(bridge, approve) == (503, {"status": "editorial_bridge_unavailable"})
    assert store.load(issue["run_id"]) == before
    assert call(bridge, approve)[0] == 200
    manifest = store.load(issue["run_id"])
    assert manifest["approval_history"] == [manifest["approval_sha256"]]


def test_preview_approve_cli_export_and_revise_invalidation(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    status, preview = call(bridge, command)
    assert status == 200 and preview["approval"] is None
    assert preview["evidence"] and preview["content"]["sections"]
    command.update(
        action="approve",
        payload={
            "expected_version": issue["issue_sha256"],
            "rationale": "Checked source evidence.",
        },
    )
    status, approved = call(bridge, command)
    assert status == 200
    event = approved["approval"]
    assert event["reviewer"] == "editor@example.test"
    assert event["identity"] == "gateway_verified_editor"
    assert event["gateway"]["seal_sha256"] == command["seal_sha256"]
    approve_original = command.copy()
    original_manifest = store.load(issue["run_id"])
    assert original_manifest["approval_response_sha256"]
    # Existing CLI path recognizes this same native approval; no send is invoked.
    assert len(native.export_email(store, issue["run_id"], SENDER, ["recipient@example.test"])) == 1
    content = preview["content"]
    content["title"] = "Tiêu đề đã chỉnh"
    command.update(
        action="revise",
        payload={
            "expected_version": issue["issue_sha256"],
            "content": content,
        },
    )
    status, revised = call(bridge, command)
    assert status == 200 and revised["approval"] is None
    assert revised["expected_version"] != issue["issue_sha256"]
    assert call(bridge, command)[0] == 409
    revised_manifest = store.load(issue["run_id"])
    assert "approval_sha256" not in revised_manifest
    assert "approval_response_sha256" not in revised_manifest
    assert call(bridge, approve_original) == (409, {"status": "revision_conflict"})
    with pytest.raises(ValueError, match="no human approval"):
        native.export_email(store, issue["run_id"], SENDER, ["recipient@example.test"])
    assert (
        native.approval(
            store,
            {
                **store.load(issue["run_id"]),
                "issue_sha256": issue["issue_sha256"],
                "approval_sha256": store.load(issue["run_id"])["approval_history"][0],
            },
        )["identity"]
        == "gateway_verified_editor"
    )
    approve_revision = approval_command(command, revised["expected_version"])
    status, first_revision_approval = call(bridge, approve_revision)
    assert status == 200
    assert call(bridge, approve_revision) == (200, first_revision_approval)
    assert first_revision_approval["approval"]["issue_sha256"] == revised["expected_version"]
    final_manifest = store.load(issue["run_id"])
    assert final_manifest["approval_history"] == [
        original_manifest["approval_sha256"],
        final_manifest["approval_sha256"],
    ]
    assert len(set(final_manifest["approval_history"])) == 2


def test_native_evidence_gate_is_reused_and_failure_text_is_not_exposed(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    _, preview = call(bridge, command)
    before = store.load(issue["run_id"])
    content = preview["content"]
    content["sections"][0]["facts"][0]["evidence_ids"] = ["E999"]
    command.update(
        action="revise", payload={"expected_version": issue["issue_sha256"], "content": content}
    )
    assert call(bridge, command) == (422, {"status": "evidence_outside_issue"})
    assert store.load(issue["run_id"])["issue_sha256"] == before["issue_sha256"]
    command.update(
        action="promote",
        payload={"expected_version": issue["issue_sha256"], "document_id": "not-in-run"},
    )
    assert call(bridge, command) == (422, {"status": "article_not_in_run"})


def test_owner_refusals_have_codes_and_change_nothing(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    _, preview = call(bridge, command)
    before = store.load(issue["run_id"])
    version = issue["issue_sha256"]
    blank = {**preview["content"], "title": ""}
    command.update(action="revise", payload={"expected_version": version, "content": blank})
    assert call(bridge, command) == (422, {"status": "issue_fields_invalid"})
    in_issue = preview["evidence"][0]["document_id"]
    command.update(action="promote", payload={"expected_version": version, "document_id": in_issue})
    assert call(bridge, command) == (422, {"status": "article_already_in_issue"})
    monkeypatch.setattr(native, "_time_dated", lambda _: True)
    monkeypatch.setattr(native, "time_word_findings", lambda _: [("title", "hôm nay")])
    assert call(bridge, approval_command(command, version)) == (
        422,
        {"status": "relative_time_words"},
    )
    assert store.load(issue["run_id"]) == before


def test_no_send_actor_override_store_path_or_cross_dataset_action(tmp_path, monkeypatch):
    _, issue, bridge, command = setup(tmp_path, monkeypatch)
    command.update(action="email", payload={"expected_version": issue["issue_sha256"]})
    assert call(bridge, command)[0] == 422
    command.update(
        action="approve",
        payload={
            "expected_version": issue["issue_sha256"],
            "rationale": "ok",
            "reviewer": "forged@example.test",
        },
    )
    assert call(bridge, command)[0] == 422
    command["store"] = "/untrusted/path"
    assert call(bridge, command)[0] == 422
    command.pop("store")
    command.update(action="preview", payload={}, dataset_id="f" * 64)
    assert call(bridge, command) == (409, {"status": "issue_mismatch"})


def test_promote_reuses_native_source_bound_facts_and_records_gateway_actor(tmp_path, monkeypatch):
    from healthlab.editorial import runs
    from tests.test_editorial_side_news import HELD, issue_with_near_miss

    _, _, _, command = setup(tmp_path / "old", monkeypatch)
    monkeypatch.setattr(runs, "VERSION", "gold-editorial-19")
    store, issue, provider = issue_with_near_miss(tmp_path / "new", monkeypatch)
    run, _ = load(store, issue["editorial_run_id"])
    bridge = EditorialBridge(
        store,
        secret=SECRET,
        audience="synthetic-audience",
        bindings={ROUND: issue["run_id"]},
        enabled=True,
        now=lambda: NOW,
    )
    command.update(
        issue_id=issue["run_id"],
        dataset_id=issue["dataset_id"],
        pipeline_fingerprint=run["runtime_sha256"],
        action="promote",
        payload={"expected_version": issue["issue_sha256"], "document_id": HELD},
    )
    calls = provider.calls
    assert call(bridge, approval_command(command, issue["issue_sha256"]))[0] == 200
    approved = store.load(issue["run_id"])
    assert approved["approval_response_sha256"]
    status, result = call(bridge, command)
    assert status == 200 and result["content"]["side_news"]
    assert provider.calls == calls
    promoted = store.load(issue["run_id"])
    assert "approval_sha256" not in promoted
    assert "approval_response_sha256" not in promoted
    assert promoted["approval_history"] == [approved["approval_sha256"]]
    revision = promoted["revisions"][-1]
    assert revision["gateway"]["actor"] == "editor@example.test"
    assert revision["gateway"]["seal_sha256"] == command["seal_sha256"]
    assert call(bridge, command)[0] == 409


def test_recall_promotion_clears_both_active_approval_pointers(tmp_path, monkeypatch):
    from healthlab.editorial import recall, runs
    from tests.test_editorial import scope_assessment
    from tests.test_editorial_recall import MENTION, OFF, finished_issue, second_model

    monkeypatch.setattr(runs, "VERSION", "gold-editorial-19")
    store, run_id, issue = finished_issue(tmp_path, monkeypatch)
    recall.check(store, run_id, second_model(scope_assessment(**MENTION), scope_assessment()))
    issue_id, version = issue["run_id"], issue["issue_sha256"]
    bridge, command = bridge_for_issue(store, issue)
    assert call(bridge, approval_command(command, version))[0] == 200
    approved = store.load(issue_id)
    assert approved["approval_response_sha256"]
    promoted = native.promote(
        store,
        issue_id,
        OFF,
        expected_version=version,
        text="Theo bài đăng ngày 11/10/2026, một chương trình hỗ trợ người trên 65 tuổi tại nhà.",
        status="operational",
    )
    assert promoted["issue_sha256"] != version
    assert "approval_sha256" not in promoted
    assert "approval_response_sha256" not in promoted
    assert promoted["approval_history"] == [approved["approval_sha256"]]


def test_native_conflict_after_preflight_is_a_stable_409(tmp_path, monkeypatch):
    _, issue, bridge, command = setup(tmp_path, monkeypatch)

    def stale(*args, **kwargs):
        raise native.IssueVersionConflict("Stale issue version; synthetic secret text")

    monkeypatch.setattr(native, "_approve", stale)
    command.update(
        action="approve",
        payload={
            "expected_version": issue["issue_sha256"],
            "rationale": "checked",
        },
    )
    assert call(bridge, command) == (409, {"status": "revision_conflict"})


def test_private_wsgi_boundary_checks_path_method_size_and_signed_request(tmp_path, monkeypatch):
    _, _, bridge, command = setup(tmp_path, monkeypatch)
    raw = json.dumps(command, ensure_ascii=False).encode()
    stamp = str(NOW)
    signature = hmac.new(SECRET, stamp.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
    recorded = []

    def respond(status, headers):
        recorded.append((status, dict(headers)))

    env = {
        "PATH_INFO": "/command",
        "REQUEST_METHOD": "POST",
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": BytesIO(raw),
        "HTTP_X_HEALTHLAB_TIME": stamp,
        "HTTP_X_HEALTHLAB_SIGNATURE": signature,
    }
    content = b"".join(bridge(env, respond))
    assert recorded[-1][0] == "200 OK"
    assert json.loads(content)["issue_id"] == command["issue_id"]
    assert recorded[-1][1]["Cache-Control"] == "private, no-store"
    bridge({**env, "REQUEST_METHOD": "GET"}, respond)
    assert recorded[-1][0].startswith("405")
    bridge({**env, "CONTENT_LENGTH": "999999"}, respond)
    assert recorded[-1][0].startswith("413")
