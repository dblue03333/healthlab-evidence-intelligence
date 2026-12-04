"""Internal bridge uses native issue gates and never contacts a live service."""

import hashlib
import hmac
import json
from io import BytesIO

import pytest

from healthlab.editorial import issue as native
from healthlab.editorial.review_bridge import ISSUER, EditorialBridge
from healthlab.editorial.runs import load
from tests.test_editorial_issue import SENDER, create

pytestmark = pytest.mark.usefixtures("review_runtime")
SECRET = b"synthetic-offline-bridge-secret-32bytes"
NOW = 1796000000
ROUND = "10000000-0000-0000-0000-000000000001"


def setup(tmp_path, monkeypatch):
    store, issue = create(tmp_path, monkeypatch)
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
    return store, issue, bridge, command


def call(bridge, command, *, timestamp=str(NOW), signature=None):
    raw = json.dumps(command, ensure_ascii=False).encode()
    signature = (
        signature or hmac.new(SECRET, timestamp.encode() + b"\n" + raw, hashlib.sha256).hexdigest()
    )
    return bridge.handle(raw, timestamp, signature)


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


def test_native_evidence_gate_is_reused_and_failure_text_is_not_exposed(tmp_path, monkeypatch):
    store, issue, bridge, command = setup(tmp_path, monkeypatch)
    _, preview = call(bridge, command)
    before = store.load(issue["run_id"])
    content = preview["content"]
    content["sections"][0]["facts"][0]["evidence_ids"] = ["E999"]
    command.update(
        action="revise", payload={"expected_version": issue["issue_sha256"], "content": content}
    )
    assert call(bridge, command) == (422, {"status": "invalid_issue"})
    assert store.load(issue["run_id"])["issue_sha256"] == before["issue_sha256"]
    command.update(
        action="promote",
        payload={"expected_version": issue["issue_sha256"], "document_id": "not-in-run"},
    )
    assert call(bridge, command) == (422, {"status": "invalid_issue"})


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
    status, result = call(bridge, command)
    assert status == 200 and result["content"]["side_news"]
    assert provider.calls == calls
    revision = store.load(issue["run_id"])["revisions"][-1]
    assert revision["gateway"]["actor"] == "editor@example.test"
    assert revision["gateway"]["seal_sha256"] == command["seal_sha256"]
    assert call(bridge, command)[0] == 409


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
