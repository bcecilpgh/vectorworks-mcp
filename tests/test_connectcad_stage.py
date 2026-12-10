import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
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


@pytest.fixture
def legacy_stage(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    with store._connection(write=True) as db:
        row = db.execute("SELECT payload FROM stages WHERE stage_id=?", (stage["stage_id"],)).fetchone()
        payload = json.loads(row["payload"])
        payload.pop("preparation_receipt_version")
        payload.pop("prepared_job_id")
        payload.pop("signal", None)
        db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(payload), stage["stage_id"]))
    return store, store.get(stage["stage_id"])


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


@pytest.mark.parametrize(("raw_fields", "receipt_kind", "expected"), [
    ({"ok": False}, None, "never_ran"),
    ({"ok": False, "value": None}, None, "never_ran"),
    ({"ok": True}, None, "unresolved"),
    ({"ok": False, "value": {}}, None, "unresolved"),
    ({"ok": False}, "owned", "unresolved"),
    ({"ok": False}, "terminal", "unresolved"),
])
def test_never_ran_requires_consistent_bridge_evidence(tmp_path, document, raw_fields, receipt_kind, expected):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    hooks = store.publication_hooks(stage)
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    raw = root / "results" / f"{job_id}.json"
    raw.parent.mkdir()
    stages.write_evidence(raw, {"id": job_id, "never_ran": True, **raw_fields})
    if receipt_kind:
        receipt = store.evidence_path(stage["stage_id"], stage["operation_id"], receipt_kind)
        stages.write_evidence(receipt, stages.evidence_identity(stage))

    assert store.observe(stage).state == expected


@pytest.mark.parametrize("negative", ["cancelled", "raw"])
@pytest.mark.parametrize("claim", ["empty", "malformed", "dangling_symlink"])
def test_execution_claim_conflicts_with_negative_evidence(tmp_path, document, negative, claim):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    hooks = store.publication_hooks(stage)
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    path = (store.root / "jobs" / f"{job_id}.cancelled" if negative == "cancelled"
            else store.root / "results" / f"{job_id}.json")
    path.parent.mkdir(exist_ok=True)
    stages.write_evidence(path, {"id": job_id, "ok": False, "never_ran": True})
    executing = store.evidence_path(stage["stage_id"], stage["operation_id"], "executing")
    if claim == "dangling_symlink":
        executing.symlink_to(executing.parent / "absent-claim")
    else:
        executing.write_text("" if claim == "empty" else "{")

    assert store.observe(stage).state == "unresolved"


@pytest.mark.parametrize("completed", ["terminal", "quiescent"])
def test_execution_claim_allows_completed_evidence(tmp_path, document, completed):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    hooks = store.publication_hooks(stage)
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    store.evidence_path(stage["stage_id"], stage["operation_id"], "executing").touch()
    if completed == "terminal":
        stages.write_evidence(store.evidence_path(stage["stage_id"], stage["operation_id"], "terminal"),
                              {**stages.evidence_identity(stage), "outcome": {"status": "not_staged"}})
    else:
        path = store.root / "results" / f"{job_id}.json"
        path.parent.mkdir()
        stages.write_evidence(path, {"id": job_id, "ok": False})
    assert store.observe(stage).state == completed


@pytest.mark.parametrize("publish_after", [1, 2])
def test_concurrent_receipt_publication_preserves_terminal_outcome_and_ownership(
        tmp_path, document, monkeypatch, publish_after):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    identity = stages.evidence_identity(stage)
    owned_path = store.evidence_path(stage["stage_id"], stage["operation_id"], "owned")
    terminal_path = store.evidence_path(stage["stage_id"], stage["operation_id"], "terminal")
    raw_path = root / "results" / f"{job_id}.json"
    raw_path.parent.mkdir()
    owned = {**identity, "worksheet_uuid": "ws-a", "worksheet_name": "Temp"}
    outcome = {"status": "ready", "worksheet_uuid": "ws-a"}
    read_evidence = stages._read_evidence
    receipt_reads = 0

    def read_during_publication(path):
        nonlocal receipt_reads
        value = read_evidence(path)
        if path in (owned_path, terminal_path, raw_path):
            receipt_reads += 1
            if receipt_reads == publish_after:
                stages.write_evidence(owned_path, owned)
                stages.write_evidence(terminal_path, {**identity, "outcome": outcome})
                stages.write_evidence(raw_path, {"id": job_id, "ok": True, "value": outcome})
        return value

    monkeypatch.setattr(stages, "_read_evidence", read_during_publication)
    evidence = store.observe(stage)
    if evidence.state == "pending":
        evidence = store.observe(stage)
    assert evidence == stages.JobEvidence("terminal", owned, outcome)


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
    bridge = Bridge(root, trigger=lambda: None)
    bridge.jobs.mkdir()
    own_marker = protected_job_marker(root, job_id)
    prepared = bridge.jobs / f"{job_id}.tmp"
    other_job_id = "00000000000000000002-1-000000"
    other_marker = protected_job_marker(root, other_job_id)
    other_prepared = bridge.jobs / f"{other_job_id}.tmp"
    with store.operation_lock(stage["operation_id"]):
        hooks["before_prepare"](job_id)
        prepared.write_text(json.dumps({"id": job_id}))
        other_prepared.write_text(json.dumps({"id": other_job_id}))
        stages.write_evidence(other_marker, stages.evidence_identity({
            **stage, "job_id": other_job_id, "operation_id": uuid4().hex,
        }))
        assert store.withdraw_abandoned(bridge, stage).state == "pending"
        assert own_marker.is_file()

    assert store.withdraw_abandoned(bridge, store.get(stage["stage_id"])).state == "never_ran"
    assert stages.StageStore(root).get(stage["stage_id"])["phase"] == "not_staged"
    assert stages.StageStore(root).reserve_stage(document, pair(2), intent())["created"]
    with pytest.raises(stages.StageConflict):
        hooks["before_publish"](job_id)
    assert not own_marker.exists()
    assert prepared.is_file()  # Retiring the marker leaves actual cleanup to housekeeping.
    assert other_marker.is_file()
    assert bridge.housekeep(now=prepared.stat().st_mtime + 7200) == 1
    assert not prepared.exists()
    assert other_prepared.is_file()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
@pytest.mark.parametrize("prepare_current", [True, False])
def test_corrupt_foreign_marker_does_not_block_unbound_recovery(tmp_path, document, prepare_current):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    foreign_path = tmp_path / "Other.vwx"
    foreign_path.touch()
    foreign_document = {"path": str(foreign_path.resolve()), "name": foreign_path.name}
    foreign = store.reserve_stage(foreign_document, pair(2), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    foreign_job_id = "00000000000000000002-1-000000"
    with store.operation_lock(stage["operation_id"]):
        hooks = store.publication_hooks(stage)
        if prepare_current:
            hooks["before_prepare"](job_id)
    with store.operation_lock(foreign["operation_id"]):
        store.publication_hooks(foreign)["before_prepare"](foreign_job_id)
    marker = protected_job_marker(root, foreign_job_id)
    marker.write_text("{")

    reopened = stages.StageStore(root)
    bridge = Bridge(root, trigger=lambda: None)
    assert reopened.withdraw_abandoned(bridge, reopened.get(stage["stage_id"])).state == "never_ran"
    assert reopened.active(document["path"]) is None
    assert not protected_job_marker(root, job_id).exists()
    prepared_foreign = reopened.get(foreign["stage_id"])
    assert reopened.withdraw_abandoned(bridge, prepared_foreign).state == "unresolved"
    assert reopened.active(foreign_document["path"]) == prepared_foreign
    assert marker.read_text() == "{"


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
@pytest.mark.parametrize("artifact", ["jobs/{job}.json", "jobs/{job}.running", "jobs/{job}.cancelled",
                                      "results/{job}.json", "results/{job}.json.tmp"])
def test_legacy_unbound_contradiction_preserves_all_matching_markers_and_reservation(
        legacy_stage, document, artifact):
    store, stage = legacy_stage
    root = store.root
    job_id = "00000000000000000001-1-000000"
    other_job = "00000000000000000002-1-000000"
    sensitive = root / artifact.format(job=job_id)
    sensitive.parent.mkdir(parents=True)

    with store.operation_lock(stage["operation_id"]):
        store.prepare_evidence(stage["stage_id"])
        for job in (other_job, job_id):
            stages.write_evidence(protected_job_marker(root, job), stages.evidence_identity({**stage, "job_id": job}))
        sensitive.write_text(json.dumps({"id": job_id}))
    bridge = Bridge(root, trigger=lambda: None)
    evidence = store.withdraw_abandoned(bridge, stage)

    assert evidence.state == "unresolved"
    assert store.active(document["path"]) == stage
    assert protected_job_marker(root, job_id).is_file()
    assert protected_job_marker(root, other_job).is_file()
    assert sensitive.is_file()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
@pytest.mark.parametrize("failure", ["receipt", "marker", "unlink"])
def test_unbound_marker_io_failure_keeps_reservation_until_retry(tmp_path, document, monkeypatch, failure):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    marker = protected_job_marker(root, job_id)
    prepared = store.evidence_path(stage["stage_id"], stage["operation_id"], "prepared")
    method = "unlink" if failure == "unlink" else "read_text"
    failed_path = prepared if failure == "receipt" else marker
    file_operation = getattr(Path, method)

    def fail(path, *args, **kwargs):
        if path == failed_path:
            raise OSError("injected protection marker I/O failure")
        return file_operation(path, *args, **kwargs)

    with store.operation_lock(stage["operation_id"]):
        store.publication_hooks(stage)["before_prepare"](job_id)
        stage = store.get(stage["stage_id"])
        with monkeypatch.context() as failing:
            failing.setattr(Path, method, fail)
            assert store.revoke_unbound(stage) is None
    assert store.active(document["path"]) == stage
    assert marker.is_file()
    bridge = Bridge(root, trigger=lambda: None)
    assert store.withdraw_abandoned(bridge, stage).state == "never_ran"
    assert store.active(document["path"]) is None
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_legacy_unbound_preparation_marker_is_recoverable(legacy_stage, document):
    store, stage = legacy_stage
    bridge = Bridge(store.root, trigger=lambda: None)
    job_id = "00000000000000000001-1-000000"
    marker = protected_job_marker(store.root, job_id)
    with store.operation_lock(stage["operation_id"]):
        store.prepare_evidence(stage["stage_id"])
        stages.write_evidence(marker, stages.evidence_identity({**stage, "job_id": job_id}))

    assert store.withdraw_abandoned(bridge, stage).state == "never_ran"
    assert store.active(document["path"]) is None
    assert not marker.exists()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
@pytest.mark.parametrize("stop_before", ["receipt", "marker"])
def test_preparation_crash_can_recover_before_any_queue_artifact(tmp_path, document, monkeypatch, stop_before):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    marker = protected_job_marker(root, job_id)
    prepared = store.evidence_path(stage["stage_id"], stage["operation_id"], "prepared")
    expected = {**stages.evidence_identity({**stage, "job_id": job_id}), "revision": stage["revision"] + 1}
    synced = []
    sync_directory = stages.sync_directory
    write_evidence = stages.write_evidence

    def record_sync(path):
        sync_directory(path)
        synced.append(path)

    def interrupt(path, value):
        pinned = stages.StageStore(root).get(stage["stage_id"])
        assert pinned["prepared_job_id"] == job_id
        assert pinned["revision"] == expected["revision"]
        if path == prepared and stop_before == "receipt":
            assert not marker.exists()
            raise SystemExit("Simulated stop before scoped preparation receipt")
        if path == marker:
            assert json.loads(prepared.read_text()) == expected
            assert prepared.parent in synced and store.directory in synced
            raise SystemExit("Simulated stop before shared marker publication")
        write_evidence(path, value)

    with store.operation_lock(stage["operation_id"]):
        hooks = store.publication_hooks(stage)
        monkeypatch.setattr(stages, "sync_directory", record_sync)
        monkeypatch.setattr(stages, "write_evidence", interrupt)
        with pytest.raises(SystemExit):
            hooks["before_prepare"](job_id)

    assert not marker.exists()
    assert prepared.exists() is (stop_before == "marker")
    snapshot = store.get(stage["stage_id"])
    assert store.withdraw_abandoned(Bridge(root, trigger=lambda: None), snapshot).state == "never_ran"
    assert store.active(document["path"]) is None


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
@pytest.mark.parametrize("marker_present", [True, False])
def test_indexed_operation_keeps_reservation_when_job_left_preparation(tmp_path, document, marker_present):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    marker = protected_job_marker(root, job_id)
    result = root / "results" / f"{job_id}.json"
    result.parent.mkdir()
    with store.operation_lock(stage["operation_id"]):
        store.publication_hooks(stage)["before_prepare"](job_id)
        if not marker_present:
            marker.unlink()
        result.write_text(json.dumps({"id": job_id}))

    stage = store.get(stage["stage_id"])
    assert store.withdraw_abandoned(Bridge(root, trigger=lambda: None), stage).state == "unresolved"
    assert store.active(document["path"]) == stage
    assert marker.exists() is marker_present
    assert result.is_file()


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_unbound_marker_retirement_precedes_cas_and_crash_leaves_stage_recoverable(
        tmp_path, document, monkeypatch):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    marker = protected_job_marker(root, job_id)
    bridge = Bridge(root, trigger=lambda: None)
    bridge.jobs.mkdir()
    prepared = bridge.jobs / f"{job_id}.tmp"
    synced = []
    sync_directory = stages.sync_directory

    def track_sync(path):
        synced.append(path)
        sync_directory(path)

    def interrupt(_stage_id, _expected, _patch):
        assert not marker.exists()
        assert marker.parent in synced
        assert prepared.is_file()
        raise SystemExit("Simulated stop before database transition")

    with store.operation_lock(stage["operation_id"]):
        store.publication_hooks(stage)["before_prepare"](job_id)
        stage = store.get(stage["stage_id"])
        prepared.write_text(json.dumps({"id": job_id}))
        with monkeypatch.context() as failing:
            failing.setattr(stages, "sync_directory", track_sync)
            failing.setattr(store, "transition", interrupt)
            with pytest.raises(SystemExit):
                store.revoke_unbound(stage)
    assert store.active(document["path"]) == stage
    assert prepared.is_file()
    assert stages.StageStore(root).withdraw_abandoned(bridge, stage).state == "never_ran"
    assert store.active(document["path"]) is None
    assert bridge.housekeep(now=prepared.stat().st_mtime + 7200) == 1


@pytest.mark.skipif(os.name != "posix", reason="worksheet operation locks are POSIX")
def test_stale_unbound_revoke_never_touches_recoverable_preparation_marker(tmp_path, document):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    with store.operation_lock(stage["operation_id"]):
        store.publication_hooks(stage)["before_prepare"](job_id)
        stage = store.get(stage["stage_id"])
        replacement = store.transition(stage["stage_id"], stages.generation(stage), {})
        with pytest.raises(stages.StageConflict):
            store.revoke_unbound(stage)

    assert store.active(document["path"]) == replacement
    assert protected_job_marker(root, job_id).is_file()


def test_publication_requires_exact_marker_before_binding(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    with pytest.raises(stages.StageConflict):
        hooks["before_publish"]("00000000000000000001-1-000000")
    assert store.get(stage["stage_id"])["job_id"] is None


def test_new_publication_requires_scoped_preparation_before_binding(tmp_path, document):
    store = stages.StageStore(tmp_path / "bridge")
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    job_id = "00000000000000000001-1-000000"
    hooks = store.publication_hooks(stage)
    stages.write_evidence(protected_job_marker(store.root, job_id), stages.evidence_identity({
        **stage, "job_id": job_id,
    }))

    with pytest.raises(stages.StageEvidenceConflict, match="preparation receipt"):
        hooks["before_publish"](job_id)
    assert store.get(stage["stage_id"])["job_id"] is None


def test_legacy_publication_can_bind_using_its_existing_exact_marker(legacy_stage):
    store, stage = legacy_stage
    job_id = "00000000000000000001-1-000000"
    hooks = store.publication_hooks(stage)
    identity = stages.evidence_identity({**stage, "job_id": job_id})
    stages.write_evidence(protected_job_marker(store.root, job_id), identity)

    hooks["before_publish"](job_id)

    bound = store.get(stage["stage_id"])
    assert bound["job_id"] == job_id
    intent_path = store.evidence_path(stage["stage_id"], stage["operation_id"], "intent")
    assert json.loads(intent_path.read_text()) == {**identity, "revision": bound["revision"]}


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
        store.settle(stage, {"phase": "not_staged"}, expected_evidence=store.observe(stage))
    assert marker.is_file()
    cancelled = root / "jobs" / f"{job_id}.cancelled"
    cancelled.parent.mkdir()
    cancelled.write_text(json.dumps({"id": job_id}))
    result = store.settle(stage, {"phase": "not_staged"}, expected_evidence=store.observe(stage))
    assert result["last_mutation"] == "never_ran"
    assert not marker.exists()
    assert result["job_id"] is None and result["operation_id"] is None


@pytest.mark.parametrize("receipt_first", [True, False])
def test_settlement_rechecks_the_evidence_used_for_its_patch(tmp_path, document, receipt_first):
    root = tmp_path / "bridge"
    store = stages.StageStore(root)
    stage = store.reserve_stage(document, pair(), intent())["stage"]
    hooks = store.publication_hooks(stage)
    job_id = "00000000000000000001-1-000000"
    hooks["before_prepare"](job_id)
    hooks["before_publish"](job_id)
    stage = store.get(stage["stage_id"])
    identity = stages.evidence_identity(stage)
    outcome = {"status": "ready", "worksheet_uuid": "ws-a"}
    terminal_path = store.evidence_path(stage["stage_id"], stage["operation_id"], "terminal")
    raw_path = root / "results" / f"{job_id}.json"
    raw_path.parent.mkdir()
    receipts = [(terminal_path, {**identity, "outcome": outcome}),
                (raw_path, {"id": job_id, "ok": True, "value": outcome})]
    first, second = receipts if receipt_first else receipts[::-1]
    stages.write_evidence(*first)
    initial = store.observe(stage)
    assert initial.state == ("terminal" if receipt_first else "quiescent")
    stages.write_evidence(*second)
    assert store.observe(stage).state == "terminal"

    marker = protected_job_marker(root, job_id)
    if receipt_first:
        result = store.settle(stage, {"phase": "ready"}, expected_evidence=initial)
        assert result["phase"] == "ready"
        assert not marker.exists()
    else:
        with pytest.raises(stages.StageEvidenceConflict):
            store.settle(stage, {"phase": "unresolved"}, expected_evidence=initial)
        assert store.get(stage["stage_id"]) == stage
        assert marker.is_file()


def test_stage_signal_admits_explicit_line():
    assert stages.stage_signal({"signal": "LINE"}) == "LINE"


@pytest.mark.parametrize("signal", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_reservation_rejects_invalid_signal_before_insert(tmp_path, document, signal):
    store = stages.StageStore(tmp_path / "bridge")
    with pytest.raises(stages.StageError, match="signal"):
        store.reserve_stage(document, pair(), dict(intent(), signal=signal))
    assert store.active(document["path"]) is None


@pytest.mark.parametrize("signal", ["???", "HDMI", "LINE"])
def test_signal_is_explicit_durable_and_immutable(tmp_path, document, signal):
    store = stages.StageStore(tmp_path / "bridge")
    row = store.reserve_stage(document, pair(), dict(intent(), signal=signal))["stage"]
    assert row["signal"] == signal
    reopened = stages.StageStore(store.root)
    assert reopened.get(row["stage_id"]) == row
    assert reopened.reserve_stage(document, pair(), dict(intent(), signal=signal)) == {
        "created": False, "stage": row,
    }
    for other in ("???", "HDMI", "LINE"):
        if other != signal:
            with pytest.raises(stages.StageBusy, match="signal"):
                reopened.reserve_stage(document, pair(), dict(intent(), signal=other))
            assert reopened.get(row["stage_id"]) == row
    for value in ("???", "HDMI", "LINE", None, "SDI"):
        with pytest.raises(stages.StageError, match="identity"):
            reopened.transition(row["stage_id"], stages.generation(row), {"signal": value})
        assert reopened.get(row["stage_id"]) == row


def test_new_default_is_explicit_but_legacy_transition_preserves_absence(legacy_stage, document):
    store, row = legacy_stage
    assert "signal" not in row
    with pytest.raises(stages.StageError, match="identity"):
        store.transition(row["stage_id"], stages.generation(row), {"signal": "???"})
    assert store.get(row["stage_id"]) == row
    assert store.reserve_stage(document, row["pair"], intent())["stage"] == row
    for other in ("HDMI", "LINE"):
        with pytest.raises(stages.StageBusy, match="signal"):
            store.reserve_stage(document, row["pair"], dict(intent(), signal=other))
        assert store.get(row["stage_id"]) == row
    updated = store.transition(row["stage_id"], stages.generation(row), {"phase": "ready"})
    assert "signal" not in updated
    store.transition(updated["stage_id"], stages.generation(updated), {"phase": "cleaned"})
    assert store.reserve_stage(document, pair(), intent())["stage"]["signal"] == "???"


@pytest.mark.parametrize("signal", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_malformed_stored_signal_fails_read(tmp_path, document, signal):
    store = stages.StageStore(tmp_path / "bridge")
    row = store.reserve_stage(document, pair(), intent())["stage"]
    with store._connection(write=True) as db:
        row["signal"] = signal
        db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(row), row["stage_id"]))
    with pytest.raises(stages.StageError, match="signal"):
        store.get(row["stage_id"])
    with pytest.raises(stages.StageError, match="signal"):
        store.active(document["path"])
