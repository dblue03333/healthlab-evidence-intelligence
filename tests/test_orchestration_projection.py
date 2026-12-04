"""Real native decisions must retain their hold reason in a validated reveal DTO."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from healthlab import editorial as ed
from healthlab.data.orchestration import Coordinator
from healthlab.editorial import recall
from healthlab.provider import Completion, FakeProvider
from healthlab.signal.storage import CollectionStorage
from healthlab.store import RunStore
from tests.test_weekly_stage2 import classifier, prepare_module, scope, synthetic_source


@pytest.mark.parametrize("irrelevant", [False, True])
def test_native_hold_reason_survives_validated_projection(tmp_path, irrelevant):
    source, dataset, rows, context = synthetic_source(tmp_path / "source")
    prep = prepare_module()

    class Objects:
        checked = set()

        def read(self, ref):
            self.checked.add(ref)
            return source.read(ref)

        def put(self, _):
            raise AssertionError("source_mutation")

    prepared, artifacts, index = prep.build_artifacts(
        CollectionStorage(Objects(), prep.NoState()),
        dataset,
        None,
        prep.contract_digest(),
        weekly_context=context,
    )
    proposal = classifier("background")
    if irrelevant:
        proposal.update(
            relevance="irrelevant",
            topics=[],
            facts=[],
            relevance_passage_id="P1",
            rationale="Nguồn được mô hình giữ ngoài nhóm ứng viên.",
        )
    count = len(context["document_ids"])
    values = [proposal for _ in range(count)] + (
        [] if irrelevant else [scope() for _ in range(count)]
    )
    model = FakeProvider(
        [Completion(json.dumps(v, ensure_ascii=False), "fake-test", "stop", {}) for v in values]
    )
    store = RunStore(tmp_path / "native")
    run = ed.prepare(
        source, store, dataset, model, call_budget=10, weekly_context=context, prepared_id=prepared
    )
    ed.run_calls(store, run["run_id"], model, workers=1)
    assert all(job["status"] == "completed" for job in ed.jobs(store, store.load(run["run_id"])))
    ed.plan_scope(store, run["run_id"])
    ed.run_calls(store, run["run_id"], model, role="scope", workers=1)
    secondary = FakeProvider(
        [Completion(json.dumps(scope()), "fake-test", "stop", {}) for _ in range(count)]
    )
    recall.check(store, run["run_id"], secondary)
    packet = ed.evidence_packet(store, run["run_id"])
    assert all(
        not a["eligible_for_unapproved_draft"]
        and "primary_not_newsletter_candidate" in a["review_gate"]["reasons"]
        for a in packet["articles"]
    )

    class Journal:
        data = {"native_run_id": run["run_id"]}

        def read(self, ref):
            return artifacts[ref]

    def unused(*_args):
        raise AssertionError("unexpected_projection_side_effect")

    worker = Path(
        os.environ.get(
            "HEALTHLAB_TEST_REVIEW_WORKER_ROOT", str(Path(__file__).resolve().parents[2] / "worker")
        )
    )
    actual = Coordinator(Journal(), worker, unused, unused, unused, unused).project(store, index)
    for candidate in actual:
        assert candidate["selected"] is False
        layers = {layer["layer_id"]: layer for layer in candidate["ai"]["layers"]}
        assert "primary_not_newsletter_candidate" in layers["classification"]["reason_codes"]
        assert proposal["rationale"] in layers["classification"]["summary"]
        if irrelevant:
            assert "topic_not_relevant" in layers["classification"]["reason_codes"]
            assert layers["scope_assessment"]["status"] == "not_run"
            assert layers["context_gate"]["status"] == "not_run"
        else:
            assert layers["scope_gate"]["decision"] == "eligible"
            assert layers["date_gate"]["decision"] == "eligible"
        assert layers["ai_review"]["status"] == "not_run"

    code = """import {pathToFileURL} from 'node:url';import {readFile} from 'node:fs/promises';
globalThis.fetch=()=>{throw new Error('unexpected_outbound');};
const root=process.argv[1],{compilePolicy}=await import(pathToFileURL(root+'/worker/policy.ts'));
const {validateAi}=await import(pathToFileURL(root+'/worker/review/service.ts'));
const definition=JSON.parse(await readFile(root+'/policies/review-policy-1.json'));
const entry=JSON.parse(await readFile(root+'/policies/manifest.json')).policies[0];
const policy=await compilePolicy(definition,{policy_version:entry.policy_version,sha256:entry.sha256});
let data='';for await(const chunk of process.stdin)data+=chunk;
const candidates=JSON.parse(data);for(const c of candidates)validateAi(c.ai,policy);
process.stdout.write(JSON.stringify({validated:candidates.length}));"""
    result = subprocess.run(
        ["node", "--experimental-strip-types", "--input-type=module", "-e", code, str(worker)],
        input=json.dumps(actual).encode(),
        capture_output=True,
        timeout=30,
        check=True,
    )
    assert json.loads(result.stdout)["validated"] == count
