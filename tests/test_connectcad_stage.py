import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from vwmcp import connectcad_stage as stages
from vwmcp.client import Bridge, BridgeTimeout, protected_job_marker


@pytest.fixture
def document(tmp_path):
    path = tmp_path / "Schematic.vwx"
    path.touch()
    return {"path": str(path.resolve()), "name": path.name}


def intent():
    return {"stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage"}


def pair(number=1):
    return {"source_device_uuid": f"device-{number}", "source_socket_uuid": f"out-{number}",
            "destination_device_uuid": "destination", "destination_socket_uuid": "in"}


def test_status_on_an_unused_home_does_not_create_state(tmp_path):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    assert store.get(uuid4().hex) is None
    assert not root.exists()


@pytest.mark.parametrize("same_pair", [True, False])
def test_competing_reservations_create_one_stage(tmp_path, document, same_pair):
    root = tmp_path / "bridge"
    ready = threading.Barrier(2)

    def reserve(selected):
        store = stages.StageStore(root)
        ready.wait(timeout=5)
        try:
            return store.reserve_stage(document, selected, intent())
        except stages.StageBusy:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(reserve, pair())
        b = pool.submit(reserve, pair(1 if same_pair else 2))
        outcomes = [a.result(timeout=10), b.result(timeout=10)]

    created, = [value for value in outcomes if value and value["created"]]
    stage_id = created["stage"]["stage_id"]
    assert stages.StageStore(root).get(stage_id) == created["stage"]
    if same_pair:
        assert all(value["stage"]["stage_id"] == stage_id for value in outcomes)
    else:
        assert outcomes.count(None) == 1


def test_transition_checks_revision_and_expected_absence(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    initial = store.reserve_stage(document, pair(), intent())["stage"]
    stage_id = initial["stage_id"]
    expected = stages.generation(initial)
    ready = store.transition(stage_id, expected, {"phase": "ready", "operation_id": None})
    assert ready["revision"] == initial["revision"] + 1
    with pytest.raises(stages.StageConflict):
        store.transition(stage_id, expected, {"phase": "invalid"})
    wrong = {**stages.generation(ready), "operation_id": uuid4().hex}
    with pytest.raises(stages.StageConflict):
        store.transition(stage_id, wrong, {"phase": "invalid"})
    assert store.get(stage_id) == ready


def test_attempt_token_cannot_be_reused_after_cleanup(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    first = store.reserve_stage(document, pair(), intent())["stage"]
    attempt_id = str(uuid4())
    first = store.transition(first["stage_id"], stages.generation(first),
                             {"phase": "authorizing", "attempt_id": attempt_id.upper()})
    assert first["attempt_id"] == attempt_id
    store.transition(first["stage_id"], stages.generation(first),
                     {"phase": "cleaned", "attempt_id": None})
    second = store.reserve_stage(document, pair(), intent())["stage"]
    with pytest.raises(stages.StageConflict):
        store.transition(second["stage_id"], stages.generation(second),
                         {"phase": "authorizing", "attempt_id": attempt_id})
    assert second["stage_id"] != first["stage_id"]
    assert store.get(second["stage_id"]) == second


def test_only_one_cleanup_or_authorization_can_reserve_revision(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    first = store.reserve_stage(document, pair(), intent())["stage"]
    ready = store.transition(first["stage_id"], stages.generation(first),
                             {"phase": "ready", "operation_id": None})
    expected = stages.generation(ready)
    barrier = threading.Barrier(2)

    def transition(patch):
        other = stages.StageStore(root)
        barrier.wait(timeout=5)
        try:
            return other.transition(ready["stage_id"], expected, patch)
        except stages.StageConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(transition, {"phase": "cleaning", "operation_id": uuid4().hex})
        b = pool.submit(transition, {"phase": "authorizing", "operation_id": uuid4().hex,
                                      "attempt_id": str(uuid4())})
        results = [a.result(timeout=10), b.result(timeout=10)]
    winner, = [state for state in results if state]
    assert results.count(None) == 1
    assert store.get(ready["stage_id"]) == winner


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_publication_binds_exact_job_and_preserves_stage_after_restart(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    bridge = Bridge(root, trigger=lambda: None, claim_timeout=0.01, poll_interval=0.001)
    hooks = store.publication_hooks(stage)
    with store.operation_lock(stage["operation_id"]):
        with pytest.raises(BridgeTimeout) as error:
            bridge.run("23", **hooks, retain_result=True)
        assert error.value.never_ran
    reopened = stages.StageStore(root)
    saved = reopened.get(stage["stage_id"])
    assert saved["job_id"]
    assert protected_job_marker(root, saved["job_id"]).is_file()
    assert reopened.observe(saved).state == "never_ran"


def test_retained_owned_and_terminal_receipts_survive_missing_raw_result(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    identity = stages.evidence_identity(stage)
    owned = {**identity, "worksheet_uuid": "ws-a", "worksheet_name": "Temp"}
    stages.write_evidence(store.evidence_path(stage["stage_id"], stage["operation_id"], "owned"), owned)
    terminal_path = store.evidence_path(stage["stage_id"], stage["operation_id"], "terminal")
    terminal = {**identity, "outcome": {"status": "ready", "worksheet_uuid": "ws-a"}}
    stages.write_evidence(terminal_path, terminal)
    assert store.observe(stage) == stages.JobEvidence("terminal", owned, terminal["outcome"])
    stages.write_evidence(terminal_path, {**terminal, "operation_id": uuid4().hex})
    assert store.observe(stage).state == "unresolved"
    terminal_path.write_text("{")
    assert store.observe(stage).state == "unresolved"


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_abandoned_bound_prepared_job_can_be_withdrawn_but_live_owner_cannot(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    bridge = Bridge(root, trigger=lambda: None)
    bridge.jobs.mkdir(parents=True)
    prepared = bridge.jobs / f"{job_id}.tmp"
    with store.operation_lock(stage["operation_id"]):
        hooks["before_prepare"](job_id)
        prepared.write_text(json.dumps({"id": job_id}))
        hooks["before_publish"](job_id)
        saved = store.get(stage["stage_id"])
        assert store.withdraw_abandoned(bridge, saved).state == "pending"
        assert prepared.is_file()
    assert store.withdraw_abandoned(bridge, saved).state == "never_ran"
    assert not prepared.exists()
    assert (bridge.jobs / f"{job_id}.cancelled").is_file()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_abandoned_unbound_stage_releases_slot_and_revokes_old_callback(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    hooks["before_prepare"](job_id)
    bridge = Bridge(root, trigger=lambda: None)
    assert store.withdraw_abandoned(bridge, stage).state == "never_ran"
    assert stages.StageStore(root).get(stage["stage_id"])["phase"] == "not_staged"
    assert stages.StageStore(root).reserve_stage(document, pair(2), intent())["created"]
    with pytest.raises(stages.StageConflict):
        hooks["before_publish"](job_id)


def test_publication_requires_exact_marker_before_binding(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    with pytest.raises(stages.StageConflict):
        hooks["before_publish"]("00000000000000000001-1-000000")
    assert store.get(stage["stage_id"])["job_id"] is None


def test_only_settled_operation_releases_job_protection(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    marker = protected_job_marker(root, job_id)
    with pytest.raises(stages.StageConflict):
        store.settle(stage, {"phase": "not_staged"})
    assert marker.is_file()
    cancelled = root / "jobs" / f"{job_id}.cancelled"
    cancelled.parent.mkdir()
    cancelled.write_text(json.dumps({"id": job_id}))
    result = store.settle(stage, {"phase": "not_staged"})
    assert result["last_mutation"] == "never_ran"
    assert not marker.exists()
    assert result["job_id"] is None and result["operation_id"] is None
