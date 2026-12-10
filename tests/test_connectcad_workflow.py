import json
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from inspect import signature
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, get_type_hints
from uuid import UUID, uuid4

import pytest

from vwmcp import calls, connectcad_workflow as workflow
from vwmcp.client import Bridge, protected_job_marker
from vwmcp.connectcad_stage import StageStore, evidence_identity, generation, write_evidence


@pytest.fixture
def rig(tmp_path, monkeypatch):
    drawing = tmp_path / "Schematic.vwx"
    drawing.touch()
    target = {"path": str(drawing), "name": drawing.name}
    store = StageStore(tmp_path / "bridge")
    bridge = Bridge(store.root, trigger=lambda: pytest.fail("Unexpected native trigger"))
    pair = {end: {"device_uuid": str(uuid4()), "socket_uuid": str(uuid4())}
            for end in ("source", "destination")}
    layer = "Design Layer-1"
    socket_name = {"source": "OUT 1", "destination": "IN"}
    endpoints = {end: dict(value, device=end.title(), socket=socket_name[end]) for end, value in pair.items()}
    census = {"other-circuit": {"layer": "Other Layer", "fields": {"Number": "C-1"}}}
    # A hex letter in time_low keeps case-variant spellings distinct; version and variant stay v4.
    worksheet_uuid = "a" + str(uuid4())[1:]
    token = UUID(worksheet_uuid)
    assert token.version == 4 and str(token) == worksheet_uuid
    calls_made = []
    fixture = SimpleNamespace(
        target=target, store=store, bridge=bridge, pair=pair, census=census, calls=calls_made,
        picker="unlaunched", fault=None, circuit=None, mutate_hook=None, read_hook=None,
        layer_uuid=str(uuid4()), mutation_layer_uuid=None, outcome_hook=None, payloads=[],
    )

    def call_result(used_bridge, name, **job):
        assert used_bridge is bridge
        operation = job["operation"]
        assert "attempt_id" not in job["stage"]
        assert job["target_document"] == target
        assert job["document"] == {"name": drawing.name}
        calls_made.append(operation)
        fixture.payloads.append((operation, dict(job["stage"])))
        result = {"document": target, "layer": layer, "layer_uuid": fixture.layer_uuid}
        if name == "connectcad_workflow_read":
            if fixture.read_hook is not None:
                fixture.read_hook(operation)
            if fixture.fault is not None:
                return {"value": fixture.fault}
            if operation == "inspect_pair":
                result.update(endpoints)
            elif operation == "authorize":
                result.update(authorization_census=census)
            elif operation == "verify":
                result.update(circuit_uuid=fixture.circuit)
            elif operation == "inspect_sheet":
                result.update(worksheet_state="owned", worksheet_uuid=worksheet_uuid)
            return {"ok": True, "value": result}

        assert name == "connectcad_circuit_job"
        job_id = f"{len(calls_made):020d}-1-000000"
        job["before_prepare"](job_id)
        job["before_publish"](job_id)
        stage = store.get(job["stage"]["stage_id"])
        identity = evidence_identity(stage)
        result.update(worksheet_uuid=worksheet_uuid, worksheet_name=stage["worksheet_name"])
        if "signal" in stage:
            result["signal"] = stage["signal"]
        if fixture.mutation_layer_uuid is not None:
            result["layer_uuid"] = fixture.mutation_layer_uuid
        if operation == "stage":
            result.update(status="ready", staging_census=census)
            owned = dict(identity, worksheet_uuid=worksheet_uuid,
                         worksheet_name=stage["temporary_worksheet_name"],
                         worksheet_final_name=stage["worksheet_name"])
            write_evidence(store.evidence_path(stage["stage_id"], stage["operation_id"], "owned"), owned)
        else:
            result.update(status="cleaned")
        if fixture.mutate_hook is not None:
            fixture.mutate_hook(stage)
        if fixture.outcome_hook is not None:
            fixture.outcome_hook(result)
        write_evidence(store.evidence_path(stage["stage_id"], stage["operation_id"], "terminal"),
                       dict(identity, outcome=result))
        return {"ok": True, "value": result}

    def fake_prepare(_store, stage, op, revision):
        paths = tuple(store.directory / stage / f"{op}.{extension}" for extension in ("py", "receipt"))
        assert store.get(stage)["revision"] + 1 == revision
        return paths

    def stage(signal="???"):
        return workflow.stage_circuit(bridge, StageStore(store.root), str(drawing), pair, signal)

    def action(stage_id, verb, token=None, outcome="unobserved"):
        return workflow.circuit_stage_action(bridge, StageStore(store.root), stage_id, verb, token, outcome)

    monkeypatch.setattr(calls, "call_result", call_result)
    monkeypatch.setitem(sys.modules, "vwmcp.connectcad_native", SimpleNamespace(
        prepare_picker_script=fake_prepare, picker_evidence=lambda _store, _stage: fixture.picker,
    ))
    fixture.stage = stage
    fixture.action = action
    return fixture


def test_stage_rejects_relative_path_before_bridge_or_reservation(rig):
    with pytest.raises(workflow.StageError, match="full path"):
        workflow.stage_circuit(rig.bridge, rig.store, "Schematic.vwx", rig.pair)
    assert rig.calls == []
    assert not rig.store.root.exists()


@pytest.mark.parametrize("damage", ["deleted", "substituted"])
def test_damaged_preparation_receipt_cannot_release_the_drawing(rig, monkeypatch, damage):
    run = calls.call_result
    job_id = "00000000000000000999-1-000000"
    prepared_job = rig.bridge.jobs / f"{job_id}.tmp"

    def interrupt_before_binding(bridge, name, **job):
        if name != "connectcad_circuit_job":
            return run(bridge, name, **job)
        job["before_prepare"](job_id)
        prepared_job.parent.mkdir(exist_ok=True)
        write_evidence(prepared_job, {"id": job_id})
        info = job["stage"]
        receipt = rig.store.evidence_path(info["stage_id"], info["operation_id"], "prepared")
        if damage == "deleted":
            receipt.unlink()
        else:
            wrong_job = "00000000000000000998-1-000000"
            write_evidence(receipt, {**json.loads(receipt.read_text()), "job_id": wrong_job})
        job["before_publish"](job_id)
        pytest.fail("Binding accepted a damaged preparation receipt")

    monkeypatch.setattr(calls, "call_result", interrupt_before_binding)
    result = rig.stage()
    assert result["status"] == "unresolved"
    blocked = rig.store.get(result["stage_id"])
    assert blocked["job_id"] is None
    assert blocked["prepared_job_id"] == job_id
    assert rig.store.active(rig.target["path"]) == blocked
    assert prepared_job.is_file()
    assert protected_job_marker(rig.store.root, job_id).is_file()
    assert rig.action(blocked["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.store.active(rig.target["path"]) == blocked


def test_queued_revision_matches_bound_intent_for_staging_and_cleanup(rig, monkeypatch):
    run = calls.call_result
    publications = []

    def inspect_revision(bridge, name, **job):
        result = run(bridge, name, **job)
        if name != "connectcad_circuit_job":
            return result
        info = job["stage"]
        bound = rig.store.get(info["stage_id"])
        intent = json.loads(Path(job["receipt_path"]).read_text())
        prepared = rig.store.evidence_path(info["stage_id"], info["operation_id"], "prepared")
        preparation = json.loads(prepared.read_text())
        assert info["revision"] == preparation["revision"]
        assert info["revision"] + 1 == intent["revision"] == bound["revision"]
        assert preparation["job_id"] == intent["job_id"] == bound["prepared_job_id"] == bound["job_id"]
        publications.append((job["operation"], bound["job_id"], prepared))
        return result

    monkeypatch.setattr(calls, "call_result", inspect_revision)
    staged = rig.stage()
    assert staged["status"] == "ready"
    assert rig.action(staged["stage_id"], "cleanup")["status"] == "cleaned"
    assert [verb for verb, _, _ in publications] == ["stage", "cleanup"]
    assert publications[0][1] != publications[1][1]
    assert all(receipt.is_file() for _, _, receipt in publications)


def test_stage_rejects_same_named_layer_change_between_admission_reads(rig):
    def switch_layer(operation):
        if operation == "identify":
            rig.layer_uuid = str(uuid4())

    rig.read_hook = switch_layer
    result = rig.stage()
    assert result["status"] == "invalid_request"
    assert "different design layer identity" in result["error"]
    assert rig.calls == ["identify", "inspect_pair"]
    assert rig.store.active(rig.target["path"]) is None


@pytest.mark.parametrize("action", ["stage", "cleanup"])
def test_mutation_success_requires_result_from_the_pinned_layer(rig, action):
    if action == "cleanup":
        ready = rig.stage()
        assert ready["status"] == "ready"
    rig.mutation_layer_uuid = str(uuid4())
    result = rig.stage() if action == "stage" else rig.action(ready["stage_id"], "cleanup")
    assert result["status"] == "unresolved"
    assert "pinned drawing and layer" in result["error"]
    assert rig.store.active(rig.target["path"])["worksheet_uuid"] == result["worksheet_uuid"]


def test_legacy_stage_remains_inspectable_and_unbound_recovery_is_local(rig):
    staged = rig.store.reserve_stage(rig.target, rig.pair, {
        "stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage", "layer": "Design Layer-1",
    })["stage"]
    identifier = staged["stage_id"]
    assert rig.action(identifier, "status")["status"] == "pending_result"
    assert rig.action(identifier, "cleanup")["status"] == "not_staged"
    assert rig.calls == []


def test_legacy_owned_stage_cannot_be_mutated_without_a_layer_pin(rig):
    staged = rig.store.reserve_stage(rig.target, rig.pair, {
        "stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage", "layer": "Design Layer-1",
    })["stage"]
    identifier = staged["stage_id"]
    rig.store.transition(identifier, generation(staged), {
        "phase": "ready", "operation_id": None, "verb": None, "worksheet_uuid": str(uuid4()),
    })
    assert rig.action(identifier, "status")["status"] == "ready"
    for action in ("authorize", "cleanup"):
        result = rig.action(identifier, action, str(uuid4()) if action == "authorize" else None)
        assert result["status"] == "unresolved"
        assert "lacks a pinned design layer identity" in result["error"]
    assert rig.calls == []


@pytest.fixture
def historical_receipt(rig):
    def publish(verb, status, **overrides):
        worksheet_uuid = str(uuid4())
        staged = rig.store.reserve_stage(rig.target, rig.pair, {
            "stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage",
            "layer": "Design Layer-1", "worksheet_name": "Historical Worksheet",
            "temporary_worksheet_name": "Historical Temporary Worksheet",
        })["stage"]
        with rig.store._connection(write=True) as db:
            historical = dict(staged)
            historical.pop("signal")
            db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(historical), staged["stage_id"]))
        staged = rig.store.get(staged["stage_id"])
        job_id = "00000000000000000099-1-000000"
        if verb == "cleanup":
            staged = rig.store.transition(staged["stage_id"], generation(staged), {
                "phase": "cleaning", "verb": "cleanup", "operation_id": uuid4().hex,
                "previous_phase": "ready", "worksheet_uuid": worksheet_uuid,
            })
        hooks = rig.store.publication_hooks(staged)
        hooks["before_prepare"](job_id)
        hooks["before_publish"](job_id)
        bound = rig.store.get(staged["stage_id"])
        identity = evidence_identity(bound)
        if verb == "stage":
            write_evidence(rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "owned"), dict(
                identity, worksheet_uuid=worksheet_uuid, worksheet_name=bound["temporary_worksheet_name"],
                worksheet_final_name=bound["worksheet_name"],
            ))
        name_field = "temporary_worksheet_name" if verb == "stage" and status == "cleaned" else "worksheet_name"
        outcome = dict({
            "status": status, "document": rig.target, "stage_id": bound["stage_id"], "layer": bound["layer"],
            "worksheet_uuid": worksheet_uuid, "worksheet_name": bound[name_field],
        }, **overrides)
        if status == "ready":
            outcome["staging_census"] = rig.census
        path = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "terminal")
        write_evidence(path, dict(identity, outcome=outcome))
        return bound

    return publish


@pytest.mark.parametrize("verb", ["stage", "cleanup"])
def test_completed_historical_cleanup_releases_drawing_without_a_bridge_job(rig, historical_receipt, verb):
    bound = historical_receipt(verb, "cleaned")
    identifier = bound["stage_id"]
    assert rig.action(identifier, "status")["status"] == "pending_result"
    assert rig.action(identifier, "cleanup")["status"] == "cleaned"
    assert rig.calls == []
    assert rig.store.get(identifier)["job_id"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.store.active(rig.target["path"]) is None
    new = rig.stage()
    assert new["status"] == "ready"
    assert new["stage_id"] != identifier


@pytest.mark.parametrize(("field", "wrong_value"), [
    ("document", {"name": "Wrong.vwx", "path": "/Wrong.vwx"}),
    ("layer", "Different Layer"), ("worksheet_uuid", "different-uuid"), ("worksheet_name", "Other Sheet"),
    ("layer_uuid", "655fc602-9a28-4ba3-9019-0a272ce73bd1"), ("stage_id", "different-stage-id"),
])
def test_historical_cleanup_only_settles_exact_evidence(rig, historical_receipt, field, wrong_value):
    bound = historical_receipt("cleanup", "cleaned", **{field: wrong_value})
    result = rig.action(bound["stage_id"], "cleanup")
    assert result["status"] == "unresolved"
    assert "historical worksheet result" in result["error"]
    assert rig.calls == []
    assert rig.store.active(rig.target["path"]) == bound
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()


def test_historical_ready_receipt_records_ownership_but_blocks_new_operations(rig, historical_receipt):
    bound = historical_receipt("stage", "ready")
    identifier = bound["stage_id"]
    result = rig.action(identifier, "authorize", str(uuid4()))
    assert result["status"] == "unresolved"
    assert "pinned design layer" in result["error"]
    assert rig.store.get(identifier)["phase"] == "ready"
    assert rig.store.get(identifier)["job_id"] is None
    assert rig.store.get(identifier)["worksheet_uuid"] == result["worksheet_uuid"]
    assert rig.action(identifier, "cleanup")["status"] == "unresolved"
    assert rig.calls == []


@pytest.mark.parametrize("recovery", [False, True])
def test_settlement_reread_conflict_preserves_evidence_and_reports_unresolved(
    rig, historical_receipt, monkeypatch, recovery,
):
    bound = historical_receipt("cleanup", "cleaned") if recovery else None
    real_observe = StageStore.observe
    observations = []

    def contradict_after_observe(store, stage):
        result = real_observe(store, stage)
        observations.append(stage)
        if len(observations) == (2 if recovery else 1):
            assert result.state == "terminal"
            raw = store.root / "results" / (stage["job_id"] + ".json")
            raw.parent.mkdir(exist_ok=True)
            write_evidence(raw, {"id": stage["job_id"], "ok": True, "value": {"status": "not_staged"}})
        return result

    monkeypatch.setattr(StageStore, "observe", contradict_after_observe)
    result = rig.action(bound["stage_id"], "cleanup") if recovery else rig.stage()
    assert result["status"] == "unresolved"
    assert "evidence changed before settlement" in result["error"]
    current = rig.store.active(rig.target["path"])
    assert current == observations[0]
    assert protected_job_marker(rig.store.root, current["job_id"]).exists()
    assert real_observe(rig.store, current).state == "unresolved"


@pytest.mark.parametrize("negative", ["cancelled", "raw"])
@pytest.mark.parametrize("timing", ["existing", "before_settlement"])
def test_negative_reconciliation_retains_binding_when_execution_claim_exists(
        rig, historical_receipt, monkeypatch, negative, timing):
    bound = historical_receipt("stage", "ready")
    for kind in ("owned", "terminal"):
        rig.store.evidence_path(bound["stage_id"], bound["operation_id"], kind).unlink()
    path = (rig.bridge.jobs / (bound["job_id"] + ".cancelled") if negative == "cancelled"
            else rig.store.root / "results" / (bound["job_id"] + ".json"))
    path.parent.mkdir(exist_ok=True)
    write_evidence(path, {"id": bound["job_id"], "ok": False, "never_ran": True})
    queued = rig.bridge.jobs / (bound["job_id"] + ".running")
    queued.parent.mkdir(exist_ok=True)
    queued.write_text("retained running job")
    executing = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "executing")
    real_observe = StageStore.observe
    observations = []

    def claim_after_observation(store, stage):
        evidence = real_observe(store, stage)
        observations.append(evidence)
        if len(observations) == 2:
            assert evidence.state == "never_ran"
            executing.touch()
        return evidence

    if timing == "existing":
        executing.touch()
    else:
        monkeypatch.setattr(StageStore, "observe", claim_after_observation)
    result = rig.action(bound["stage_id"], "cleanup")
    assert result["status"] == "unresolved"
    assert "evidence" in result["error"]
    assert rig.store.get(bound["stage_id"]) == bound
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert path.exists() and queued.read_text() == "retained running job"
    assert executing.read_bytes() == b""
    assert real_observe(rig.store, bound).state == "unresolved"
    assert rig.calls == []


_DAMAGED_OWNERSHIP = {
    "missing": None,
    "invalid_names": {"worksheet_final_name": "Different worksheet"},
    "conflicting_uuid": {"worksheet_uuid": "4f9b7e1c-1c2d-4e5f-8a9b-0c1d2e3f4a5b"},
    "malformed_uuid": {"worksheet_uuid": "not-a-uuid"},
    "non_string_uuid": {"worksheet_uuid": 12345},
    "nil_uuid": {"worksheet_uuid": "00000000-0000-0000-0000-000000000000"},
}
# Spellings of the receipt's own UUID that uuid.UUID() still parses; native GetObjectUuid is canonical.
_NONCANONICAL_SPELLINGS = {
    "trailing_brace": lambda value: value + "}",
    "leading_brace": lambda value: "{" + value,
    "braced": lambda value: "{" + value + "}",
    "urn": lambda value: "urn:uuid:" + value,
    "uuid_prefix": lambda value: "uuid:" + value,
    "hyphenless": lambda value: value.replace("-", ""),
    "extra_hyphen": lambda value: value[:8] + "-" + value[8:],
    "uppercase": str.upper,
    "padded": lambda value: " " + value[1:],
    "newline": lambda value: value[:-1] + "\n",
    "underscore": lambda value: value[:9] + "_" + value[10:],
    "plus_sign": lambda value: "+" + value[1:],
    "hex_prefix": lambda value: "0x" + value[2:],
    "unicode_digit": lambda value: value[:-1] + "\u0663",
}
_DAMAGED_OWNERSHIP.update({"spelling-" + name: name for name in _NONCANONICAL_SPELLINGS})


def _damage_ownership(store, stage, damage, saved):
    path = store.evidence_path(stage["stage_id"], stage["operation_id"], "owned")
    saved.update(stage=stage, path=path, receipt=json.loads(path.read_text()))
    damaged = _DAMAGED_OWNERSHIP[damage]
    if isinstance(damaged, str):
        exact = saved["receipt"]["worksheet_uuid"]
        spelling = _NONCANONICAL_SPELLINGS[damaged](exact)
        # Known positive: the parser accepts the damaged spelling, so only a spelling check rejects it.
        assert spelling != exact and UUID(spelling).int
        damaged = {"worksheet_uuid": spelling}
    if damaged is None:
        path.unlink()
    else:
        write_evidence(path, {**saved["receipt"], **damaged})


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("damage", ["missing", "invalid_names", "conflicting_uuid", "malformed_uuid",
                                    "non_string_uuid", "nil_uuid"])
def test_ready_reconciliation_retries_after_exact_ownership_is_restored(
        rig, historical_receipt, legacy, damage):
    saved = {}

    def damage_ownership(stage):
        _damage_ownership(rig.store, stage, damage, saved)

    if legacy:
        bound = historical_receipt("stage", "ready")
        damage_ownership(bound)
        result = rig.action(bound["stage_id"], "cleanup")
    else:
        rig.mutate_hook = damage_ownership
        result = rig.stage("HDMI")
        bound = saved["stage"]
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound

    write_evidence(saved["path"], saved["receipt"])
    calls_before = list(rig.calls)
    response = rig.action(bound["stage_id"], "authorize")
    assert response["status"] == ("unresolved" if legacy else "invalid_request")
    ready = rig.store.get(bound["stage_id"])
    assert ready["phase"] == "ready"
    assert ready["worksheet_uuid"] == saved["receipt"]["worksheet_uuid"]
    assert ready["operation_id"] is None and ready["job_id"] is None and ready["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.calls == calls_before
    rig.mutate_hook = None
    cleaned = rig.action(bound["stage_id"], "cleanup")
    assert cleaned["status"] == ("unresolved" if legacy else "cleaned")
    if legacy:
        assert "pinned design layer" in cleaned["error"]
        assert "signal" not in ready
        assert rig.calls == calls_before
    else:
        assert cleaned["worksheet_uuid"] == ready["worksheet_uuid"]
        assert cleaned["signal"] == "HDMI"
        assert rig.store.active(rig.target["path"]) is None


@pytest.mark.parametrize(("outcome", "damage"), [
    *((outcome, damage) for outcome in ("cleaned", "unresolved")
      for damage in ("missing", "invalid_names", "conflicting_uuid", "malformed_uuid")),
    # A quiescent result has no outcome; only exact ownership evidence may settle it.
    *(("quiescent", damage) for damage in ("missing", "invalid_names", "malformed_uuid", "non_string_uuid")),
    *(("quiescent", "spelling-" + name) for name in _NONCANONICAL_SPELLINGS),
])
def test_worksheet_claims_retain_binding_until_exact_ownership_is_restored(rig, outcome, damage):
    saved = {}

    def damage_ownership(stage):
        _damage_ownership(rig.store, stage, damage, saved)
        if outcome == "quiescent":
            raw = rig.store.root / "results" / (stage["job_id"] + ".json")
            raw.parent.mkdir(exist_ok=True)
            write_evidence(raw, {"id": stage["job_id"], "ok": False, "error": "Interrupted after ownership"})
            raise calls.VWError("Interrupted after ownership")

    def report(result):
        result.pop("staging_census")
        result.update(status=outcome, error="Simulated worksheet failure")

    rig.mutate_hook = damage_ownership
    rig.outcome_hook = report
    result = rig.stage("HDMI")
    bound = saved["stage"]
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound

    write_evidence(saved["path"], saved["receipt"])
    rig.mutate_hook = rig.outcome_hook = None
    settled = rig.action(bound["stage_id"], "authorize")
    assert rig.calls == calls_before
    current = rig.store.get(bound["stage_id"])
    assert settled["status"] == current["phase"] == ("cleaned" if outcome == "cleaned" else "unresolved")
    assert current["worksheet_uuid"] == saved["receipt"]["worksheet_uuid"]
    assert current["operation_id"] is None and current["job_id"] is None and current["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    if outcome != "cleaned":
        assert current["ownership_operation_id"] == bound["operation_id"]
        assert rig.action(bound["stage_id"], "cleanup")["status"] == "cleaned"
        assert rig.calls[-2:] == ["inspect_sheet", "cleanup"]
    assert rig.store.active(rig.target["path"]) is None


@pytest.mark.parametrize("outcome", ["quiescent", "unresolved"])
def test_unknown_result_without_ownership_keeps_the_drawing_reserved(rig, outcome):
    saved = {}

    def fail_before_ownership(stage):
        rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned").unlink()
        saved["stage"] = stage
        if outcome == "quiescent":
            raw = rig.store.root / "results" / (stage["job_id"] + ".json")
            raw.parent.mkdir(exist_ok=True)
            write_evidence(raw, {"id": stage["job_id"], "ok": False, "error": "Interrupted before ownership"})
            raise calls.VWError("Interrupted before ownership")

    def report(result):
        for key in ("staging_census", "worksheet_uuid", "worksheet_name"):
            result.pop(key)
        result.update(status="unresolved", error="CreateWS failed")

    rig.mutate_hook = fail_before_ownership
    rig.outcome_hook = report
    result = rig.stage()
    bound = saved["stage"]
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    for _ in range(2):
        assert rig.store.get(bound["stage_id"]) == bound
        assert rig.store.active(rig.target["path"]) == bound
        assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
        assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.calls == calls_before


def test_definitive_not_staged_result_without_ownership_releases_the_drawing(rig):
    def fail_before_writing(stage):
        rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned").unlink()

    def report(result):
        for key in ("staging_census", "worksheet_uuid", "worksheet_name"):
            result.pop(key)
        result.update(status="not_staged", error="A reserved worksheet name is unavailable")

    rig.mutate_hook = fail_before_writing
    rig.outcome_hook = report
    result = rig.stage()
    assert result["status"] == "not_staged"
    stage = rig.store.get(result["stage_id"])
    assert stage["operation_id"] is None and stage["job_id"] is None and "worksheet_uuid" not in stage
    assert rig.store.active(rig.target["path"]) is None
    rig.mutate_hook = rig.outcome_hook = None
    assert rig.stage()["status"] == "ready"


@pytest.mark.parametrize("value", [
    "not-a-uuid", 12345, "00000000-0000-0000-0000-000000000000",
    "{4f9b7e1c-1c2d-4e5f-8a9b-0c1d2e3f4a5b}", "4F9B7E1C-1C2D-4E5F-8A9B-0C1D2E3F4A5B",
    "urn:uuid:4f9b7e1c-1c2d-4e5f-8a9b-0c1d2e3f4a5b",
])
def test_agreeing_malformed_worksheet_identity_is_never_settled(rig, value):
    saved = {}

    def damage_ownership(stage):
        path = rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned")
        write_evidence(path, {**json.loads(path.read_text()), "worksheet_uuid": value})
        saved["stage"] = stage

    rig.mutate_hook = damage_ownership
    rig.outcome_hook = lambda result: result.update(worksheet_uuid=value)
    result = rig.stage()
    bound = saved["stage"]
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert "worksheet_uuid" not in bound
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()


@pytest.mark.parametrize(("status", "named"), [
    ("ready", False), ("ready", True), ("cleaned", False), ("cleaned", True), ("unresolved", True),
])
def test_declared_worksheet_claim_needs_agreeing_ownership_despite_lost_context(rig, status, named):
    saved = {}

    def wrong_ownership(stage):
        _damage_ownership(rig.store, stage, "conflicting_uuid", saved)

    def report(result):
        if status != "ready":
            result.pop("staging_census")
        result.update(status=status)
        saved["outcome"] = dict(result)
        # Drop the pinned layer and the worksheet UUID; optionally keep the worksheet name.
        for key in ("layer_uuid", "worksheet_uuid") + (() if named else ("worksheet_name",)):
            result.pop(key)

    rig.mutate_hook = wrong_ownership
    rig.outcome_hook = report
    result = rig.stage("HDMI")
    bound = saved["stage"]
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert "disagree" in result["error"]
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound

    write_evidence(saved["path"], saved["receipt"])
    terminal = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "terminal")
    write_evidence(terminal, dict(evidence_identity(bound), outcome=saved["outcome"]))
    rig.mutate_hook = rig.outcome_hook = None
    rig.action(bound["stage_id"], "authorize")
    assert rig.calls == calls_before
    current = rig.store.get(bound["stage_id"])
    assert current["phase"] == status
    assert current["worksheet_uuid"] == saved["receipt"]["worksheet_uuid"]
    assert current["operation_id"] is None and current["job_id"] is None and current["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    if status != "cleaned":
        cleaned = rig.action(bound["stage_id"], "cleanup")
        assert cleaned["status"] == "cleaned"
        assert cleaned["worksheet_uuid"] == current["worksheet_uuid"]
        assert rig.calls[len(calls_before):] == (["cleanup"] if status == "ready" else ["inspect_sheet", "cleanup"])
    assert rig.store.active(rig.target["path"]) is None


_NOT_STAGED_CLAIMS = {
    "final_name": lambda stage: {"worksheet_name": stage["worksheet_name"]},
    "temporary_name": lambda stage: {"worksheet_name": stage["temporary_worksheet_name"]},
    "none_name": lambda stage: {"worksheet_name": None},
    "empty_name": lambda stage: {"worksheet_name": ""},
    "wrong_name": lambda stage: {"worksheet_name": "Other Sheet"},
    "none_uuid": lambda stage: {"worksheet_uuid": None},
}


@pytest.mark.parametrize("claim", list(_NOT_STAGED_CLAIMS))
def test_not_staged_result_naming_a_worksheet_keeps_the_drawing_reserved(rig, claim):
    saved = {}

    def fail_after_ownership_was_lost(stage):
        rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned").unlink()
        saved["stage"] = stage

    def report(result):
        for key in ("staging_census", "worksheet_uuid", "worksheet_name"):
            result.pop(key)
        result.update(status="not_staged", error="A reserved worksheet name is unavailable")
        saved["outcome"] = dict(result)
        result.update(_NOT_STAGED_CLAIMS[claim](saved["stage"]))

    rig.mutate_hook = fail_after_ownership_was_lost
    rig.outcome_hook = report
    result = rig.stage()
    bound = saved["stage"]
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    for _ in range(2):
        assert rig.store.get(bound["stage_id"]) == bound
        assert rig.store.active(rig.target["path"]) == bound
        assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
        assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    blocked = rig.stage()
    assert blocked["stage_id"] == bound["stage_id"] and blocked["status"] == "pending_result"
    assert rig.calls == calls_before

    terminal = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "terminal")
    write_evidence(terminal, dict(evidence_identity(bound), outcome=saved["outcome"]))
    rig.mutate_hook = rig.outcome_hook = None
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "not_staged"
    released = rig.store.get(bound["stage_id"])
    assert released["operation_id"] is None and released["job_id"] is None and "worksheet_uuid" not in released
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.store.active(rig.target["path"]) is None
    assert rig.calls == calls_before
    assert rig.stage()["status"] == "ready"


def _raw_row(store, stage_id):
    with closing(sqlite3.connect(store.database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT file_key, phase, revision, payload FROM stages WHERE stage_id=?",
                          (stage_id,)).fetchone()


def _genuine_refusal(result, stage, shape):
    """Rebuild a native refusal from before CreateWS, which never names a worksheet."""
    if shape == "early":
        # The exact key set of the native early refusal in _connectcad_sheet_mutation.
        return {"status": "not_staged", "stage_id": stage["stage_id"], "document": result["document"],
                "error": "The active design layer differs from the pinned layer"}
    # _connectcad_stage_sheet refusing after it read the context and the pair.
    refusal = {key: result[key] for key in ("document", "layer", "layer_uuid", "signal")}
    refusal.update(stage_id=stage["stage_id"], circuit_number=stage["circuit_number"],
                   source=stage["source"], destination=stage["destination"],
                   status="not_staged", error="A reserved worksheet name is unavailable")
    return refusal


def _assert_contradiction_held(rig, bound, result, error):
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert bound["phase"] == "staging" and bound["verb"] == "stage" and bound["job_id"]
    assert error in result["error"]
    row = _raw_row(rig.store, bound["stage_id"])
    for _ in range(2):
        assert rig.store.active(rig.target["path"]) == bound
        assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
        assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
        assert _raw_row(rig.store, bound["stage_id"]) == row
    blocked = rig.stage()
    assert blocked["stage_id"] == bound["stage_id"] and blocked["status"] == "pending_result"
    assert _raw_row(rig.store, bound["stage_id"]) == row
    assert rig.calls == calls_before
    return calls_before


def _restore_terminal(rig, bound, outcome):
    terminal = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "terminal")
    write_evidence(terminal, dict(evidence_identity(bound), outcome=outcome))


def _assert_genuine_refusal_releases(rig, bound, refusal, calls_before):
    _restore_terminal(rig, bound, refusal)
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "not_staged"
    released = rig.store.get(bound["stage_id"])
    assert released["phase"] == "not_staged" and "worksheet_uuid" not in released
    assert released["operation_id"] is None and released["job_id"] is None and released["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.store.active(rig.target["path"]) is None
    assert rig.calls == calls_before
    assert rig.stage()["status"] == "ready"


def _assert_restored_ownership_settles(rig, bound, saved, outcome, calls_before):
    """Restore receipt A and a genuine ready or unresolved outcome, then clean up normally."""
    write_evidence(saved["path"], saved["receipt"])
    _restore_terminal(rig, bound, outcome)
    response = rig.action(bound["stage_id"], "authorize")
    assert response["status"] == ("invalid_request" if outcome["status"] == "ready" else "unresolved")
    assert rig.calls == calls_before
    settled = rig.store.get(bound["stage_id"])
    assert settled["phase"] == outcome["status"]
    assert settled["worksheet_uuid"] == saved["receipt"]["worksheet_uuid"]
    assert settled["ownership_operation_id"] == bound["operation_id"]
    assert settled["operation_id"] is None and settled["job_id"] is None and settled["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    cleaned = rig.action(bound["stage_id"], "cleanup")
    assert cleaned["status"] == "cleaned" and cleaned["worksheet_uuid"] == settled["worksheet_uuid"]
    expected = ["cleanup"] if outcome["status"] == "ready" else ["inspect_sheet", "cleanup"]
    assert rig.calls[len(calls_before):] == expected
    assert rig.store.active(rig.target["path"]) is None
    assert rig.stage()["status"] == "ready"


def _keep_or_damage_ownership(rig, stage, ownership, saved):
    if ownership == "exact":
        path = rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned")
        saved.update(stage=stage, path=path, receipt=json.loads(path.read_text()))
    else:
        _damage_ownership(rig.store, stage, ownership, saved)


# Native writes the owned receipt only after CreateWS, when the result can no longer be not_staged.
_NOT_STAGED_OWNERSHIP = ("exact", "conflicting_uuid", "invalid_names", "malformed_uuid",
                         "non_string_uuid", "nil_uuid", "spelling-uppercase")


@pytest.mark.parametrize("recovery", ["early", "stage_sheet", "ready"])
@pytest.mark.parametrize("ownership", _NOT_STAGED_OWNERSHIP)
def test_not_staged_result_beside_an_ownership_receipt_keeps_the_drawing_reserved(rig, ownership, recovery):
    saved = {}

    def report(result):
        saved["ready"] = dict(result)
        saved["refusal"] = _genuine_refusal(result, saved["stage"], "early" if recovery == "ready" else recovery)
        result.clear()
        result.update(saved["refusal"])

    rig.mutate_hook = lambda stage: _keep_or_damage_ownership(rig, stage, ownership, saved)
    rig.outcome_hook = report
    bound_result = rig.stage()
    bound = saved["stage"]
    calls_before = _assert_contradiction_held(rig, bound, bound_result, "ownership receipt")

    rig.mutate_hook = rig.outcome_hook = None
    if recovery == "ready":
        _assert_restored_ownership_settles(rig, bound, saved, saved["ready"], calls_before)
    else:
        saved["path"].unlink()
        _assert_genuine_refusal_releases(rig, bound, saved["refusal"], calls_before)


# Fields _connectcad_stage_sheet publishes only after the owned receipt (and after the worksheet
# UUID), so each is a worksheet claim; key presence counts, whatever the value.
_CREATION_FIELD_VALUES = {
    "worksheet_cells": {"native": [["MCP-0000000000000000"]], "none": None, "empty": []},
    "staging_census": {"native": {"other-circuit": {"layer": "Other Layer", "fields": {"Number": "C-1"}}},
                       "none": None, "empty": {}},
    "cleanup_error": {"native": "The owned worksheet still exists after deletion", "none": None, "empty": ""},
}
_CREATION_FIELD_PARAMS = [
    pytest.param(field, value, id=f"{field}-{kind}")
    for field, values in _CREATION_FIELD_VALUES.items() for kind, value in values.items()
]


@pytest.mark.parametrize("shape", ["early", "stage_sheet"])
@pytest.mark.parametrize(("field", "value"), _CREATION_FIELD_PARAMS)
def test_not_staged_result_carrying_worksheet_creation_fields_keeps_the_drawing_reserved(
        rig, field, value, shape):
    saved = {}

    def lose_ownership(stage):
        rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "owned").unlink()
        saved["stage"] = stage

    def report(result):
        saved["refusal"] = _genuine_refusal(result, saved["stage"], shape)
        result.clear()
        result.update(saved["refusal"], **{field: value})

    rig.mutate_hook = lose_ownership
    rig.outcome_hook = report
    bound_result = rig.stage()
    bound = saved["stage"]
    calls_before = _assert_contradiction_held(rig, bound, bound_result, "disagree")

    rig.mutate_hook = rig.outcome_hook = None
    _assert_genuine_refusal_releases(rig, bound, saved["refusal"], calls_before)


@pytest.mark.parametrize("recovery", ["ready", "unresolved", "not_staged"])
@pytest.mark.parametrize("ownership", ["exact", "conflicting_uuid"])
@pytest.mark.parametrize(("field", "value"), _CREATION_FIELD_PARAMS)
def test_unresolved_result_carrying_a_worksheet_creation_field_needs_agreeing_ownership(
        rig, field, value, ownership, recovery):
    saved = {}

    def report(result):
        saved["ready"] = dict(result)
        # The native unresolved result after a failed removal of the owned worksheet A.
        saved["unresolved"] = {key: item for key, item in result.items() if key != "staging_census"}
        saved["unresolved"].update(status="unresolved", error="The circuit census changed",
                                   cleanup_error="The owned worksheet still exists after deletion")
        saved["refusal"] = _genuine_refusal(result, saved["stage"], "stage_sheet")
        # The claim keeps one post-creation field but drops the worksheet UUID and name.
        for key in ("staging_census", "worksheet_uuid", "worksheet_name"):
            result.pop(key)
        result.update(status="unresolved", error="Interrupted worksheet setup", **{field: value})

    rig.mutate_hook = lambda stage: _keep_or_damage_ownership(rig, stage, ownership, saved)
    rig.outcome_hook = report
    bound_result = rig.stage()
    bound = saved["stage"]
    calls_before = _assert_contradiction_held(rig, bound, bound_result, "disagree")

    rig.mutate_hook = rig.outcome_hook = None
    if recovery == "not_staged":
        saved["path"].unlink()
        _assert_genuine_refusal_releases(rig, bound, saved["refusal"], calls_before)
    else:
        _assert_restored_ownership_settles(rig, bound, saved, saved[recovery], calls_before)


_MISSING = object()
_UNRECOGNIZED_STATUSES = {
    "missing": _MISSING, "null": None, "trailing_space": "ready ", "leading_space": " ready",
    "upper": "READY", "title": "Ready", "empty": "", "unknown": "staged", "number": 1, "zero": 0,
    "true": True, "false": False, "float": 1.5, "list": ["ready"], "empty_list": [],
    "dict": {"status": "ready"}, "empty_dict": {},
}


@pytest.mark.parametrize("status", list(_UNRECOGNIZED_STATUSES))
def test_unrecognized_terminal_status_cannot_consume_ownership(rig, status):
    saved = {}

    def wrong_ownership(stage):
        _damage_ownership(rig.store, stage, "conflicting_uuid", saved)

    def report(result):
        saved["outcome"] = dict(result)
        # Drop every worksheet claim key so only the status check can hold the binding.
        for key in ("worksheet_uuid", "worksheet_name", "staging_census"):
            result.pop(key)
        if _UNRECOGNIZED_STATUSES[status] is _MISSING:
            result.pop("status")
        else:
            result["status"] = _UNRECOGNIZED_STATUSES[status]

    rig.mutate_hook = wrong_ownership
    rig.outcome_hook = report
    result = rig.stage("HDMI")
    bound = saved["stage"]
    calls_before = list(rig.calls)
    assert result["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound
    assert "status" in result["error"]
    assert protected_job_marker(rig.store.root, bound["job_id"]).exists()
    assert rig.action(bound["stage_id"], "cleanup")["status"] == "unresolved"
    assert rig.store.get(bound["stage_id"]) == bound

    write_evidence(saved["path"], saved["receipt"])
    terminal = rig.store.evidence_path(bound["stage_id"], bound["operation_id"], "terminal")
    write_evidence(terminal, dict(evidence_identity(bound), outcome=saved["outcome"]))
    rig.mutate_hook = rig.outcome_hook = None
    rig.action(bound["stage_id"], "authorize")
    assert rig.calls == calls_before
    ready = rig.store.get(bound["stage_id"])
    assert ready["phase"] == "ready"
    assert ready["worksheet_uuid"] == saved["receipt"]["worksheet_uuid"]
    assert ready["operation_id"] is None and ready["job_id"] is None and ready["verb"] is None
    assert not protected_job_marker(rig.store.root, bound["job_id"]).exists()
    cleaned = rig.action(bound["stage_id"], "cleanup")
    assert cleaned["status"] == "cleaned" and cleaned["worksheet_uuid"] == ready["worksheet_uuid"]
    assert rig.calls[len(calls_before):] == ["cleanup"]
    assert rig.store.active(rig.target["path"]) is None


def test_unbound_conflict_surfaces_unresolved_at_publication_and_recovery(rig, monkeypatch):
    original = calls.call_result
    job_id = "00000000000000000099-1-000000"
    queued = rig.bridge.jobs / (job_id + ".json")

    def contradict_before_binding(bridge, name, **job):
        if name != "connectcad_circuit_job":
            return original(bridge, name, **job)
        job["before_prepare"](job_id)
        queued.parent.mkdir()
        write_evidence(queued, {"id": job_id})
        raise OSError("publisher interrupted before binding")

    monkeypatch.setattr(calls, "call_result", contradict_before_binding)
    interrupted = rig.stage()
    assert interrupted["status"] == "unresolved"
    assert "unbound worksheet operation evidence" in interrupted["error"]
    identifier = interrupted["stage_id"]
    unbound = rig.store.get(identifier)
    assert unbound["job_id"] is None and unbound["phase"] == "staging"
    result = rig.action(identifier, "cleanup")
    assert result["status"] == "unresolved"
    assert "evidence could not be reconciled" in result["error"]
    assert rig.store.active(rig.target["path"]) == unbound
    assert queued.exists() and protected_job_marker(rig.store.root, job_id).exists()
    assert rig.calls == ["identify", "inspect_pair"]


def test_explicit_reconciliation_distinguishes_malformed_evidence_from_pending(rig):
    def interrupt_with_corrupt_result(stage):
        path = rig.store.root / "results" / (stage["job_id"] + ".json")
        path.parent.mkdir()
        path.write_text("not a JSON result")
        raise OSError("publisher interrupted")

    rig.mutate_hook = interrupt_with_corrupt_result
    interrupted = rig.stage()
    assert interrupted["status"] == "unresolved"
    identifier = interrupted["stage_id"]
    before = rig.store.get(identifier)
    result = rig.action(identifier, "cleanup")
    assert result["status"] == "unresolved"
    assert "evidence could not be reconciled" in result["error"]
    assert rig.store.get(identifier) == before
    assert rig.calls == ["identify", "inspect_pair", "stage"]


@pytest.mark.parametrize("signal", ["???", "LINE"])
def test_full_workflow_across_store_reopens_and_replay(rig, signal):
    ready = rig.stage(signal)
    assert ready["status"] == "ready"
    assert ready["signal"] == signal
    assert ready["layer_uuid"] == rig.layer_uuid
    stage_id = ready["stage_id"]
    assert rig.store.get(stage_id)["staging_census"] == rig.census
    assert rig.stage(signal) == ready
    assert rig.calls == ["identify", "inspect_pair", "stage"]
    token = str(uuid4())
    authorization = rig.action(stage_id, "authorize", token)
    assert authorization["status"] == "authorized"
    assert authorization["signal"] == signal
    assert authorization["layer_uuid"] == rig.layer_uuid
    assert authorization["attempt_id"] == token
    assert authorization["picker_script"].endswith(".py")
    for view in (rig.action(stage_id, "authorize", token), rig.action(stage_id, "status"), rig.stage(signal)):
        assert view["status"] == "authorized"
        assert view["signal"] == signal
        assert {"attempt_id", "picker_script", "picker_receipt"}.isdisjoint(view)
    assert rig.action(stage_id, "cleanup")["status"] == "authorized"

    rig.picker = "returned"
    rig.circuit = str(uuid4())
    verified = rig.action(stage_id, "verify", token, "submitted")
    assert verified["status"] == "verified"
    assert verified["signal"] == signal
    assert verified["circuit_uuid"] == rig.circuit
    status = rig.action(stage_id, "status")
    assert status["status"] == "verified_receipt"
    assert status["signal"] == signal
    replay = rig.action(stage_id, "verify", token)
    assert replay["status"] == "verified"
    assert replay["signal"] == signal
    assert replay["circuit_uuid"] == verified["circuit_uuid"]
    assert rig.action(stage_id, "verify", token, "cancelled_before_submit")["status"] == "invalid_request"
    rig.fault = {"read_failure": "delta", "error": "The verified circuit is missing"}
    drift = rig.action(stage_id, "verify", token)
    assert drift["status"] == "drift"
    assert drift["signal"] == signal
    rig.fault = None
    cleaned = rig.action(stage_id, "cleanup")
    assert cleaned["status"] == "cleaned"
    assert cleaned["signal"] == signal
    new = rig.stage(signal)
    assert new["stage_id"] != stage_id
    before = len(rig.calls)
    assert rig.action(stage_id, "cleanup")["status"] == "cleaned"
    assert len(rig.calls) == before


@pytest.mark.parametrize(("evidence", "outcome", "expected"), [
    ("unlaunched", "submitted", "invalid_request"),
    ("unlaunched", "cancelled_before_submit", "retry_ready"),
    ("invoking", "cancelled_before_submit", "unresolved"),
    ("unresolved", "submitted", "unresolved"),
    ("refused", "cancelled_before_submit", "retry_ready"),
    ("returned", "submitted", "unresolved"),
    ("returned", "cancelled_before_submit", "retry_ready"),
    ("orphaned", "cancelled_before_submit", "retry_ready"),
])
def test_exact_native_evidence_and_closure_controls_admission(rig, evidence, outcome, expected):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    rig.picker = evidence
    old_calls = len(rig.calls)
    answer = rig.action(stage_id, "verify", token, outcome)
    assert answer["status"] == expected
    if evidence in ("unlaunched", "invoking", "unresolved") and expected != "retry_ready":
        assert len(rig.calls) == old_calls
        assert rig.store.get(stage_id)["picker_outcome"] is None
    if expected == "retry_ready":
        assert rig.store.get(stage_id)["staging_census"] == rig.census
        assert rig.action(stage_id, "authorize", token)["status"] == "stage_busy"
    elif outcome == "submitted" and evidence == "returned":
        assert rig.action(stage_id, "verify", token, "cancelled_before_submit")["status"] == "invalid_request"


def test_orphaned_native_import_reconciles_only_the_exact_attempt(rig):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    rig.picker = "orphaned"
    rig.circuit = str(uuid4())
    assert rig.action(stage_id, "verify", str(uuid4()), "submitted")["status"] == "invalid_request"
    assert rig.action(stage_id, "verify", token)["status"] == "unresolved"
    assert rig.action(stage_id, "verify", token, "submitted")["circuit_uuid"] == rig.circuit


def test_recorded_orphaned_outcome_survives_a_failed_first_read(rig):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    rig.picker = "orphaned"
    rig.fault = {"read_failure": "context", "error": "The active drawing changed"}
    assert rig.action(stage_id, "verify", token, "submitted")["status"] == "unresolved"
    assert rig.store.get(stage_id)["picker_outcome"] == "submitted"

    rig.fault = None
    rig.picker = "invoking"
    rig.circuit = str(uuid4())
    assert rig.action(stage_id, "verify", token)["circuit_uuid"] == rig.circuit


def test_stale_verify_never_withdraws_a_later_cleanup_job(rig):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    rig.picker = "returned"
    rig.circuit = str(uuid4())
    assert rig.action(stage_id, "verify", token, "submitted")["status"] == "verified"
    verified = rig.store.get(stage_id)
    cleaning = rig.store.transition(stage_id, generation(verified), {
        "phase": "cleaning", "operation_id": uuid4().hex, "verb": "cleanup",
        "previous_phase": "verified",
    })
    job_id = "00000000000000000099-1-000000"
    hooks = rig.store.publication_hooks(cleaning)
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    path = rig.bridge.jobs / f"{job_id}.json"
    path.parent.mkdir(exist_ok=True)
    write_evidence(path, {"id": job_id})
    bound = rig.store.get(stage_id)

    assert rig.action(stage_id, "verify", str(uuid4()))["status"] == "pending_result"
    assert rig.store.get(stage_id) == bound
    assert path.is_file()
    assert protected_job_marker(rig.store.root, job_id).is_file()


def test_held_launch_lock_blocks_verification_during_picker(rig):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    stage = rig.store.get(stage_id)
    old_calls = len(rig.calls)
    with rig.store.operation_lock(stage["operation_id"]):
        response = rig.action(stage_id, "verify", token, "cancelled_before_submit")
    assert response["status"] == "pending_result"
    assert len(rig.calls) == old_calls
    assert rig.store.get(stage_id)["picker_outcome"] is None


def test_interrupted_unissued_authorization_recovers_with_its_token(rig):
    stage_id = rig.stage()["stage_id"]
    ready = rig.store.get(stage_id)
    token = str(uuid4())
    rig.store.transition(stage_id, generation(ready), {
        "phase": "authorizing", "operation_id": uuid4().hex, "attempt_id": token,
    })
    assert rig.action(stage_id, "verify", token, "submitted")["status"] == "invalid_request"
    assert rig.action(stage_id, "verify", token, "cancelled_before_submit")["status"] == "retry_ready"
    assert rig.store.get(stage_id)["staging_census"] == rig.census


def test_unowned_error_holds_stage_but_proven_owned_incomplete_can_cleanup(rig):
    def fail_after_ownership(stage):
        raw = rig.store.root / "results" / (stage["job_id"] + ".json")
        raw.parent.mkdir(exist_ok=True)
        write_evidence(raw, {"id": stage["job_id"], "ok": False, "error": "Interrupted after ownership"})
        raise calls.VWError("Interrupted after ownership")

    rig.mutate_hook = fail_after_ownership
    unfinished = rig.stage()
    assert unfinished["status"] == "unresolved"
    assert unfinished["worksheet_uuid"]
    before = len(rig.calls)
    assert rig.action(unfinished["stage_id"], "status")["status"] == "unresolved"
    assert len(rig.calls) == before
    rig.mutate_hook = None
    assert rig.action(unfinished["stage_id"], "cleanup")["status"] == "cleaned"
    assert rig.calls[-2:] == ["inspect_sheet", "cleanup"]


@pytest.mark.parametrize("after_binding", [False, True])
def test_bridge_filesystem_failure_recovers_at_the_publication_boundary(rig, monkeypatch, after_binding):
    run = calls.call_result
    job_id = "00000000000000000099-1-000000"
    job_path = rig.bridge.jobs / f"{job_id}.json"

    def fail_to_publish(bridge, name, **job):
        if name != "connectcad_circuit_job":
            return run(bridge, name, **job)
        if after_binding:
            job["before_prepare"](job_id)
            job["before_publish"](job_id)
            job_path.parent.mkdir(exist_ok=True)
            write_evidence(job_path, {"id": job_id})
        raise OSError("Queue storage failed")

    with monkeypatch.context() as patch:
        patch.setattr(calls, "call_result", fail_to_publish)
        interrupted = rig.stage()
    assert interrupted["error"] == "Queue storage failed"
    if after_binding:
        assert interrupted["status"] == "unresolved"
        assert job_path.is_file()
        assert rig.store.active(rig.target["path"])["job_id"] == job_id
        assert rig.action(interrupted["stage_id"], "cleanup")["status"] == "not_staged"
        assert not job_path.exists()
    else:
        assert interrupted["status"] == "not_staged"
    assert rig.store.active(rig.target["path"]) is None
    assert rig.stage()["status"] == "ready"


def test_verified_readback_survives_cleanup_that_never_ran(rig):
    stage_id = rig.stage()["stage_id"]
    token = str(uuid4())
    rig.action(stage_id, "authorize", token)
    rig.picker = "returned"
    rig.circuit = str(uuid4())
    assert rig.action(stage_id, "verify", token, "submitted")["circuit_uuid"] == rig.circuit

    def never_ran(stage):
        raw = rig.store.root / "results" / (stage["job_id"] + ".json")
        raw.parent.mkdir(exist_ok=True)
        write_evidence(raw, {"id": stage["job_id"], "ok": False, "never_ran": True})
        raise calls.VWError("Cleanup did not run")

    rig.mutate_hook = never_ran
    assert rig.action(stage_id, "cleanup")["status"] == "verified_receipt"
    assert rig.store.get(stage_id)["operation_id"] is None
    assert rig.action(stage_id, "verify", token)["circuit_uuid"] == rig.circuit


def test_duplicate_while_publisher_waits_uses_durable_stage_without_new_jobs(rig):
    entered = threading.Event()
    release = threading.Event()

    def pause(stage):
        entered.set()
        assert release.wait(5)

    rig.mutate_hook = pause
    with ThreadPoolExecutor(max_workers=2) as pool:
        sender = pool.submit(rig.stage)
        assert entered.wait(5)
        try:
            duplicate = pool.submit(rig.stage).result(timeout=3)
            assert duplicate["status"] == "pending_result"
            assert rig.calls == ["identify", "inspect_pair", "stage"]
            assert rig.action(duplicate["stage_id"], "status") == duplicate
        finally:
            release.set()
        assert sender.result(timeout=3)["stage_id"] == duplicate["stage_id"]


def test_stage_circuit_signal_annotation_and_default():
    assert get_type_hints(workflow.stage_circuit)["signal"] == Literal["???", "HDMI", "LINE"]
    assert signature(workflow.stage_circuit).parameters["signal"].default == "???"


@pytest.mark.parametrize("signal", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_requested_signal_rejected_before_bridge_or_store(rig, signal):
    with pytest.raises(workflow.StageError, match="signal"):
        workflow.stage_circuit(rig.bridge, rig.store, rig.target["path"], rig.pair, signal)
    assert rig.calls == []
    assert not rig.store.root.exists()


@pytest.mark.parametrize("signal", ["???", "HDMI", "LINE"])
def test_signal_round_trips_admission_publication_reopen_authorization_and_cleanup(rig, signal):
    response = workflow.stage_circuit(rig.bridge, rig.store, rig.target["path"], rig.pair, signal)
    assert response["status"] == "ready"
    assert response["signal"] == signal
    stage = StageStore(rig.store.root).get(response["stage_id"])
    assert stage["pair"] == rig.pair
    assert stage["signal"] == signal
    before = list(rig.calls)
    assert workflow.stage_circuit(rig.bridge, rig.store, rig.target["path"], rig.pair, signal) == response
    conflict = workflow.stage_circuit(rig.bridge, rig.store, rig.target["path"], rig.pair,
                                      "HDMI" if signal == "???" else "???")
    assert conflict["status"] == "stage_busy"
    assert "signal" in conflict["error"]
    assert rig.calls == before
    assert rig.store.get(stage["stage_id"]) == stage
    authorized = rig.action(stage["stage_id"], "authorize", str(uuid4()))
    assert authorized["status"] == "authorized"
    assert authorized["signal"] == signal
    rig.action(stage["stage_id"], "verify", authorized["attempt_id"], "cancelled_before_submit")
    assert rig.action(stage["stage_id"], "cleanup")["signal"] == signal


@pytest.mark.parametrize("action", ["stage", "cleanup"])
@pytest.mark.parametrize("echo", ["missing", "wrong", "invalid"])
@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_successful_mutation_requires_exact_raw_signal_echo_and_retains_evidence(rig, action, echo, signal):
    if action == "cleanup":
        ready = rig.stage(signal)
        assert ready["status"] == "ready"

    def corrupt(result):
        if echo == "missing":
            result.pop("signal")
        else:
            result["signal"] = "???" if echo == "wrong" else None
    rig.outcome_hook = corrupt
    response = rig.stage(signal) if action == "stage" else rig.action(ready["stage_id"], "cleanup")
    assert response["status"] == "unresolved"
    assert "signal" in response["error"]
    current = rig.store.get(response["stage_id"])
    assert current["signal"] == signal
    assert current["phase"] == ("staging" if action == "stage" else "cleaning")
    assert current["operation_id"] and current["job_id"]
    assert rig.store.observe(current).state == "terminal"
    assert rig.store.evidence_path(current["stage_id"], current["operation_id"], "terminal").exists()


@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_signal_in_every_coordinator_payload_and_unchanged_operation_identity(rig, signal):
    from vwmcp.connectcad_stage import PREPARATION_RECEIPT_VERSION
    def during_mutation(stage):
        assert stage["signal"] == signal
        assert stage["preparation_receipt_version"] == PREPARATION_RECEIPT_VERSION
        identity = evidence_identity(stage)
        assert set(identity) == {"version", "stage_id", "operation_id", "verb", "job_id", "document"}
        prepared = rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "prepared")
        assert json.loads(prepared.read_text()) == dict(identity, revision=stage["revision"] - 1)
        intent = rig.store.evidence_path(stage["stage_id"], stage["operation_id"], "intent")
        assert json.loads(intent.read_text()) == dict(identity, revision=stage["revision"])
    rig.mutate_hook = during_mutation
    ready = rig.stage(signal)
    token = str(uuid4())
    rig.action(ready["stage_id"], "authorize", token)
    rig.action(ready["stage_id"], "verify", token, "cancelled_before_submit")
    assert rig.action(ready["stage_id"], "cleanup")["status"] == "cleaned"
    assert {operation for operation, _payload in rig.payloads} >= {"inspect_pair", "stage", "authorize", "verify", "cleanup"}
    for operation, payload in rig.payloads:
        if operation != "identify":
            assert payload["signal"] == signal
            assert payload["pair"] == rig.pair


def test_legacy_retry_and_unresolved_owned_cleanup_keep_absent_signal(rig):
    ready = rig.stage()
    row = rig.store.get(ready["stage_id"])
    with rig.store._connection(write=True) as db:
        row.pop("signal")
        db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(row), row["stage_id"]))
    legacy = rig.store.get(row["stage_id"])
    retry = rig.stage()
    assert retry["stage_id"] == row["stage_id"]
    assert "signal" not in retry
    for other in ("HDMI", "LINE"):
        conflict = rig.stage(other)
        assert conflict["status"] == "stage_busy"
        assert "signal" in conflict["error"]
        assert "signal" not in conflict
        assert rig.store.get(row["stage_id"]) == legacy
    unresolved = rig.store.transition(row["stage_id"], generation(legacy), {"phase": "unresolved"})
    cleaned = rig.action(row["stage_id"], "cleanup")
    assert cleaned["status"] == "cleaned"
    assert "signal" not in cleaned
    assert "signal" not in rig.store.get(unresolved["stage_id"])
    assert rig.calls[-2:] == ["inspect_sheet", "cleanup"]
    for operation, payload in rig.payloads[-2:]:
        assert "signal" not in payload, operation
    with rig.store._connection() as db:
        payload = db.execute("SELECT payload FROM stages WHERE stage_id=?", (row["stage_id"],)).fetchone()[0]
        assert "signal" not in json.loads(payload)


@pytest.mark.parametrize("verb", ["stage", "cleanup"])
@pytest.mark.parametrize("signal", ["???", None])
def test_legacy_success_echo_cannot_add_signal_field(rig, historical_receipt, verb, signal):
    bound = historical_receipt(verb, "cleaned", signal=signal)
    assert "signal" not in bound
    response = rig.action(bound["stage_id"], "cleanup")
    assert response["status"] == "unresolved"
    assert "signal" in response["error"]
    assert rig.store.get(bound["stage_id"]) == bound
    assert rig.store.observe(bound).state == "terminal"
