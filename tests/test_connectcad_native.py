import ast
import json
import os
import runpy
import sqlite3
import stat
import sys
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
import vwmcp_bridge as embedded_bridge

from vwmcp import calls, vwlib
from vwmcp.connectcad_native import picker_evidence, prepare_picker_script
from vwmcp.connectcad_stage import StageBusy, StageError, StageStore, generation


pytestmark = pytest.mark.skipif(os.name != "posix", reason="the native launcher uses POSIX locks")


@pytest.fixture(params=["???", "HDMI", "LINE", None], ids=["explicit-unknown", "hdmi", "line", "legacy"])
def prepared(tmp_path, request):
    drawing = tmp_path / "Schematic.vwx"
    drawing.touch()
    store = StageStore(tmp_path / "bridge's home")
    pair = {"source": {"device_uuid": "source-id", "socket_uuid": "out-id"},
            "destination": {"device_uuid": "destination-id", "socket_uuid": "in-id"}}
    stage = store.reserve_stage({"name": drawing.name, "path": str(drawing.resolve())}, pair, {
        "stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage",
        "signal": request.param or "???",
        "layer": "Design Layer-1", "circuit_number": "MCP-002",
        "layer_uuid": str(uuid4()),
        "worksheet_name": "MCP Circuit Worksheet", "worksheet_uuid": "worksheet-id",
        "source": dict(pair["source"], device="Source", socket="Out"),
        "destination": dict(pair["destination"], device="Destination", socket="In"),
        "staging_census": {}, "authorization_census": {},
    })["stage"]
    if request.param is None:
        with store._connection(write=True) as db:
            stage.pop("signal")
            db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(stage), stage["stage_id"]))
        stage = store.get(stage["stage_id"])
    launch = uuid4().hex
    with store.operation_lock(launch):
        staged = store.transition(stage["stage_id"], generation(stage), {
            "phase": "authorizing", "operation_id": launch, "attempt_id": str(uuid4()),
        })
        script, invoked = prepare_picker_script(store, staged["stage_id"], launch, staged["revision"] + 1)
    return store, staged, script, invoked


def _authorize(store, staged):
    with store.operation_lock(staged["operation_id"]):
        return store.transition(staged["stage_id"], generation(staged), {
            "phase": "authorized", "launch_revision": staged["revision"] + 1,
        })


def _terminal(invoked):
    return invoked.with_name(invoked.name.replace(".picker-invoked.", ".picker-terminal."))


@pytest.fixture
def api(monkeypatch, prepared):
    _store, stage, _script, _invoked = prepared
    api = Mock()
    monkeypatch.setitem(sys.modules, "vs", api)
    monkeypatch.setattr(sys, "platform", "darwin")
    api.GetVersionEx.return_value = (31, 7, 0, 1, 879357)
    api.GetPref.return_value = False
    api.GetFName.return_value = stage["document"]["name"]
    api.GetFPathName.return_value = stage["document"]["path"]
    api.ActLayer.return_value = "layer"
    api.GetLName.return_value = stage["layer"]
    api.GetObjectVariableInt.return_value = 1
    api.FLayer.return_value = None

    handles = {"source-id": "source", "destination-id": "destination", "in-id": "in",
               "out-id": "out", "worksheet-id": "worksheet", stage["layer_uuid"]: "layer"}
    api.GetObjectByUuid.side_effect = handles.get
    api.GetObjectUuid.side_effect = {handle: uuid for uuid, handle in handles.items()}.get
    api.GetParent.return_value = api.GetLayer.return_value = "layer"
    api.GetCustomObjectProfileGroup.side_effect = {"source": "source-group",
                                                    "destination": "destination-group"}.__getitem__
    api.FInGroup.side_effect = {"source-group": "out", "destination-group": "in"}.__getitem__
    api.NextObj.return_value = None
    api.GetParametricRecord.side_effect = {"source": "device-record", "destination": "device-record",
                                           "in": "socket-record", "out": "socket-record"}.__getitem__
    api.GetName.side_effect = {"device-record": "Device", "socket-record": "Socket",
                               "worksheet": stage["worksheet_name"]}.__getitem__
    api.GetTypeN.side_effect = lambda h: 18 if h == "worksheet" else 86

    fields = {"source": {"name": "Source", "type": "VideoDA"},
              "destination": {"name": "Destination", "type": "VideoDA"},
              "in": {"name": "In", "type": "IN", "signal": stage.get("signal", "???")},
              "out": {"name": "Out", "type": "OUT", "signal": stage.get("signal", "???")}}
    api.GetRField.side_effect = lambda h, _record, field: fields[h].get(field, "")

    def visit(callback, criteria):
        assert criteria == "((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)"
        callback("source")
        callback("destination")

    api.ForEachObject.side_effect = visit
    api.GetObject.return_value = "worksheet"
    api.GetWSRowColumnCount.return_value = (4, 22)
    api.IsWSDatabaseRow.return_value = False
    cells = vwlib._connectcad_worksheet_cells(stage)
    api.GetWSCellFormula.side_effect = lambda _handle, row, column: cells[row - 1][column - 1]
    api.GetWSCellString.side_effect = api.GetWSCellFormula.side_effect
    return api


def test_script_is_private_self_contained_and_inert_before_authorization(prepared, api):
    store, staged, script, invoked = prepared
    source = script.read_text()
    ast.parse(source, feature_version=(3, 9))
    assert stat.S_IMODE(script.stat().st_mode) == 0o600
    assert stat.S_IMODE(script.parent.stat().st_mode) == 0o700
    assert script.parent == invoked.parent == store.directory / staged["stage_id"]
    assert staged["attempt_id"] not in source
    with pytest.raises(StageError):
        prepare_picker_script(store, staged["stage_id"], staged["operation_id"], staged["revision"] + 1)
    assert script.read_text() == source

    runpy.run_path(str(script))
    api.GetFName.assert_not_called()
    api.DoMenuTextByName.assert_not_called()
    assert not invoked.exists()
    assert not _terminal(invoked).exists()


@pytest.mark.parametrize("mode", ["checked_proxy", "unchecked_job", "tracked_job", "nested_run_path"])
def test_authorized_script_is_inert_in_bridge_context(prepared, api, monkeypatch, mode):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    if mode == "checked_proxy":
        proxy = embedded_bridge.CheckedVS(api, {"types": {}, "safety": {}}, allow_dialogs=True)
        monkeypatch.setitem(sys.modules, "vs", proxy)
        runpy.run_path(str(script))
    else:
        source = script.read_text()
        if mode == "tracked_job":
            source = calls.VWLIB_SOURCE + "\nresult = exec_tracked(" + repr(source) + ", track=False)"
        elif mode == "nested_run_path":
            source = "import runpy\nrunpy.run_path(" + repr(str(script)) + ")"
        result = {}
        job = {"code": source, "check": False, "allow_dialogs": True}
        embedded_bridge._run_job(job, result, StringIO(), api)
        assert result["ok"]
        if mode == "tracked_job":
            assert result["value"]["error"] is None
    assert picker_evidence(store, stage) == "unlaunched"
    assert not invoked.exists()
    assert not _terminal(invoked).exists()
    api.DoMenuTextByName.assert_not_called()


@pytest.mark.parametrize("drift", ["path", "layer", "same name layer", "endpoint", "signal", "worksheet", "worksheet signal", "census"])
def test_live_preflight_refuses_context_drift_without_invoking(prepared, api, tmp_path, drift):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    if drift == "path":
        other = tmp_path / "other" / stage["document"]["name"]
        other.parent.mkdir()
        other.touch()
        api.GetFPathName.return_value = str(other)
    elif drift == "layer":
        api.GetLName.return_value = "Other Layer"
    elif drift == "same name layer":
        layer = "replacement"
        uuid = str(uuid4())
        find = api.GetObjectUuid.side_effect
        api.ActLayer.return_value = api.GetParent.return_value = api.GetLayer.return_value = layer
        api.GetObjectUuid.side_effect = lambda h: uuid if h == layer else find(h)
    elif drift == "endpoint":
        find = api.GetObjectUuid.side_effect
        api.GetObjectUuid.side_effect = lambda h: "replacement-id" if h == "source" else find(h)
    elif drift == "signal":
        read = api.GetRField.side_effect
        api.GetRField.side_effect = lambda h, record, field: (
            "SDI" if h == "out" and field == "signal" else read(h, record, field)
        )
    elif drift == "worksheet":
        api.GetWSRowColumnCount.return_value = (4, 23)
    elif drift == "worksheet signal":
        cell = api.GetWSCellString.side_effect
        api.GetWSCellString.side_effect = lambda h, row, column: (
            "SDI" if (row, column) == (4, 3) else cell(h, row, column)
        )
    else:
        api.FLayer.return_value = "referenced"
        api.IsLayerReferenced.return_value = (True, "external.vwx")

    runpy.run_path(str(script))
    api.DoMenuTextByName.assert_not_called()
    assert not invoked.exists()
    terminal = _terminal(invoked)
    assert stat.S_IMODE(terminal.stat().st_mode) == 0o600
    assert json.loads(terminal.read_text())["state"] == "refused"
    assert picker_evidence(store, stage) == "refused"
    api.reset_mock()
    runpy.run_path(str(script))
    api.GetFName.assert_not_called()
    api.DoMenuTextByName.assert_not_called()


@pytest.mark.parametrize("patch", [
    {"phase": "ready", "operation_id": None},
    {"picker_outcome": "cancelled_before_submit"},
    {"phase": "authorized"},
])
def test_revoked_or_stale_script_cannot_launch(prepared, api, patch):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    with store.operation_lock(stage["operation_id"]):
        store.transition(stage["stage_id"], generation(stage), patch)

    runpy.run_path(str(script))
    api.GetFName.assert_not_called()
    api.DoMenuTextByName.assert_not_called()
    assert not invoked.exists()
    assert not _terminal(invoked).exists()


@pytest.mark.parametrize("changed", ["operation_id", "launch_revision", "picker_outcome", "file_key"])
def test_native_requires_exact_authorized_row_beyond_phase_and_revision(prepared, api, changed):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    file_key = stage["document"]["path"]
    if changed == "file_key":
        file_key += ".old"
    else:
        stage[changed] = {"operation_id": uuid4().hex, "launch_revision": stage["revision"] + 1,
                          "picker_outcome": "cancelled_before_submit"}[changed]
    with sqlite3.connect(store.database) as db:
        db.execute("UPDATE stages SET file_key=?, payload=? WHERE stage_id=?",
                   (file_key, json.dumps(stage), stage["stage_id"]))

    runpy.run_path(str(script))
    api.GetFName.assert_not_called()
    api.DoMenuTextByName.assert_not_called()
    assert not invoked.exists()
    assert not _terminal(invoked).exists()


def test_invocation_holds_shared_lock_and_commits_return_without_replay(prepared, api):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    assert picker_evidence(store, stage) == "unlaunched"
    entered, release = Event(), Event()

    def menu(_command, _chunk):
        entered.set()
        assert release.wait(timeout=5)

    api.DoMenuTextByName.side_effect = menu
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(runpy.run_path, str(script))
        try:
            assert entered.wait(timeout=5)
            assert picker_evidence(store, stage) == "invoking"
            assert stat.S_IMODE(invoked.stat().st_mode) == 0o600
            claim = json.loads(invoked.read_text())
            assert claim == {"version": 1, "stage_id": stage["stage_id"],
                             "launch_id": stage["operation_id"], "revision": stage["revision"],
                             "pid": os.getpid(), "state": "invoking", "document": stage["document"],
                             "layer": stage["layer"], "layer_uuid": stage["layer_uuid"],
                             "worksheet_name": stage["worksheet_name"],
                             "worksheet_uuid": stage["worksheet_uuid"],
                             **({"signal": stage["signal"]} if "signal" in stage else {})}
            assert not _terminal(invoked).exists()
            with pytest.raises(StageBusy), store.operation_lock(stage["operation_id"]):
                pytest.fail("verification entered while the picker was running")
            with sqlite3.connect(store.database, timeout=0) as db:
                db.execute("BEGIN IMMEDIATE")
            runpy.run_path(str(script))
            api.DoMenuTextByName.assert_called_once_with("Make Connections from List", 0)
        finally:
            release.set()
        job.result(timeout=5)

    with StageStore(store.root).operation_lock(stage["operation_id"]):
        assert picker_evidence(StageStore(store.root), stage) == "returned"
    assert json.loads(_terminal(invoked).read_text()) == dict(claim, state="returned")
    assert stage["attempt_id"] not in invoked.read_text() + _terminal(invoked).read_text()
    runpy.run_path(str(script))
    api.DoMenuTextByName.assert_called_once_with("Make Connections from List", 0)


def test_missing_return_never_replays_and_only_missing_pid_is_orphaned(prepared, api, monkeypatch):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    api.DoMenuTextByName.side_effect = RuntimeError("native call failed")
    runpy.run_path(str(script))
    assert not _terminal(invoked).exists()
    assert picker_evidence(store, stage) == "invoking"

    probe = Mock(side_effect=PermissionError)
    monkeypatch.setattr(os, "kill", probe)
    assert picker_evidence(store, stage) == "invoking"
    probe.side_effect = ProcessLookupError
    with store.operation_lock(stage["operation_id"]):
        assert picker_evidence(store, stage) == "orphaned"
    probe.assert_called_with(os.getpid(), 0)
    runpy.run_path(str(script))
    api.DoMenuTextByName.assert_called_once_with("Make Connections from List", 0)


@pytest.mark.parametrize("change", ["unreadable", "wrong_pid", "wrong_revision", "wrong_worksheet",
                                    "missing_claim", "refused_and_invoked", "public_claim", "wrong_signal",
                                    "missing_signal", "invalid_signal"])
def test_malformed_or_contradictory_ledger_fails_closed(prepared, api, change):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    runpy.run_path(str(script))
    assert picker_evidence(store, stage) == "returned"
    terminal = _terminal(invoked)
    receipt = json.loads(terminal.read_text())
    if change == "unreadable":
        terminal.write_text("{")
    elif change == "wrong_pid":
        terminal.write_text(json.dumps(dict(receipt, pid=receipt["pid"] + 1)))
    elif change == "wrong_revision":
        terminal.write_text(json.dumps(dict(receipt, revision=float(receipt["revision"]))))
    elif change == "wrong_worksheet":
        terminal.write_text(json.dumps(dict(receipt, worksheet_uuid="changed")))
    elif change == "wrong_signal":
        terminal.write_text(json.dumps(dict(receipt, signal="???" if stage.get("signal") == "HDMI" else "HDMI")))
    elif change == "invalid_signal":
        terminal.write_text(json.dumps(dict(receipt, signal=None)))
    elif change == "missing_signal":
        if "signal" in receipt:
            receipt.pop("signal")
        else:
            receipt["signal"] = "???"
        terminal.write_text(json.dumps(receipt))
    elif change == "missing_claim":
        invoked.unlink()
    elif change == "refused_and_invoked":
        terminal.write_text(json.dumps(dict(receipt, state="refused")))
    else:
        invoked.chmod(0o644)
    assert picker_evidence(store, stage) == "unresolved"
    runpy.run_path(str(script))
    api.DoMenuTextByName.assert_called_once_with("Make Connections from List", 0)


@pytest.mark.parametrize("prepared", ["???"], indirect=True)
@pytest.mark.parametrize("signal", ["???", "HDMI", "LINE"])
def test_native_identity_carries_only_explicit_valid_signal(prepared, signal):
    from vwmcp.connectcad_native_job import _picker_identity
    _store, staged, _script, _invoked = prepared
    stage = dict(staged, launch_revision=staged["revision"] + 1, signal=signal)
    identity = _picker_identity(stage)
    assert identity["signal"] == signal
    stage.pop("signal")
    legacy = _picker_identity(stage)
    assert "signal" not in legacy
    assert identity == dict(legacy, signal=signal)
    for malformed in ("LAN", "line", None, "", 123, ["LINE"], "SDI"):
        with pytest.raises(ValueError, match="signal"):
            _picker_identity(dict(stage, signal=malformed))


@pytest.mark.parametrize("signal", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_native_malformed_persisted_signal_cannot_launch_or_create_claim(prepared, api, signal):
    store, staged, script, invoked = prepared
    stage = _authorize(store, staged)
    with sqlite3.connect(store.database) as db:
        stage["signal"] = signal
        db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(stage), stage["stage_id"]))
    runpy.run_path(str(script))
    api.DoMenuTextByName.assert_not_called()
    api.GetFName.assert_not_called()
    assert not invoked.exists()
    assert not _terminal(invoked).exists()
    assert picker_evidence(store, stage) == "unresolved"
