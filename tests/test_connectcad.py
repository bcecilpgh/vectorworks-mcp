import ast
import json
import os
import subprocess
import sys
from unittest.mock import Mock
from uuid import uuid4

import pytest

import vwmcp_bridge as embedded_bridge
from vwmcp import calls, connectcad_stage, vwlib


LAYER_UUID = "567b387a-0c77-4491-848f-71c58b1c7052"


def test_schematic_delegates_one_read(monkeypatch):
    from vwmcp.tools import connectcad

    result = {"document": "Example.vwx", "devices": [], "circuits": []}
    vw = Mock(return_value=result)
    monkeypatch.setattr(connectcad, "vw", vw)
    assert connectcad.vw_get_connectcad_schematic() is result
    vw.assert_called_once_with("get_connectcad_schematic")
    helper = vw.call_args.args[0]
    tree = ast.parse(calls.VWLIB_SOURCE, feature_version=(3, 9))
    assert helper in {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}


def _registered_tools(off=None):
    env = os.environ.copy()
    env.pop("VWMCP_TOOLS_OFF", None)
    if off is not None:
        env["VWMCP_TOOLS_OFF"] = off
    output = subprocess.check_output(
        [sys.executable, "-c", "import json; from vwmcp.server import mcp; "
         "print(json.dumps([t.name for t in mcp._tool_manager.list_tools()]))"],
        env=env,
        text=True,
    )
    return set(json.loads(output))


def test_connectcad_enabled_by_default():
    assert {"vw_ping", "vw_get_connectcad_schematic"} <= _registered_tools()


def test_connectcad_can_be_hidden():
    names = _registered_tools("connectcad")
    assert "vw_ping" in names
    assert "vw_get_connectcad_schematic" not in names


@pytest.fixture
def worksheet_stage():
    return {
        "layer": "Design Layer-1",
        "layer_uuid": LAYER_UUID,
        "source": {"device": "VDA2", "socket": "OUT 1"},
        "destination": {"device": "VDA1", "socket": "IN"},
        "circuit_number": "MCP-002",
        "worksheet_name": "MCP Circuit Worksheet",
        "worksheet_uuid": "sheet-id",
    }


@pytest.fixture
def captured_worksheet():
    return tuple(tuple(row.split("|")) for row in (
        "Cable|||||Source||||||||Destination||||||||",
        "Number|Cable|Signal|Circuits|Est. Length|Room|Rack|U|Slot|Device Name|"
        "Socket_Name|Adapter|Connector|Room|Rack|U|Slot|Device Name|Socket_Name|"
        "Adapter|Connector|Route",
        "Number|Cable|Signal|Circuits|Est. Length|Src_Room|Src_Rack|Src_RackU|"
        "Src_Slot|Src_Dev_Name|Src_Skt_Name|Src_Adapter|Src_Skt_Conn|Dst_Room|Dst_Rack|"
        "Dst_RackU|Dst_Slot|Dst_Dev_Name|Dst_Skt_Name|Dst_Adapter|Dst_Skt_Conn|Route",
        "MCP-002||???|1||||||VDA2|OUT 1|||||||VDA1|IN|||",
    ))


def test_connectcad_static_worksheet_matches_capture(worksheet_stage, captured_worksheet):
    assert vwlib._connectcad_worksheet_cells(worksheet_stage) == captured_worksheet


def test_embedded_signal_admits_explicit_line(worksheet_stage):
    line_stage = dict(worksheet_stage, signal="LINE")
    assert vwlib._connectcad_signal(line_stage) == "LINE"
    assert vwlib._connectcad_worksheet_cells(line_stage)[3][2] == "LINE"


@pytest.mark.parametrize("name", ["=1+1", "0012", "1E2", " VDA2", "VDA2 ", "VDA\n2"])
def test_connectcad_worksheet_refuses_names_outside_literal_range(worksheet_stage, name):
    worksheet_stage["source"]["device"] = name
    with pytest.raises(ValueError, match="literal"):
        vwlib._connectcad_worksheet_cells(worksheet_stage)


@pytest.fixture
def worksheet_vs(monkeypatch, captured_worksheet):
    api = Mock()
    api.GetObjectByUuid.return_value = "sheet-handle"
    api.GetObject.return_value = "sheet-handle"
    api.GetTypeN.return_value = 18
    api.GetName.return_value = "MCP Circuit Worksheet"
    api.GetObjectUuid.return_value = "sheet-id"
    api.GetWSRowColumnCount.return_value = (4, 22)
    api.IsWSDatabaseRow.return_value = False
    api.GetWSCellFormula.side_effect = lambda _h, row, col: captured_worksheet[row - 1][col - 1]
    api.GetWSCellString.side_effect = api.GetWSCellFormula.side_effect
    monkeypatch.setattr(vwlib, "vs", api, raising=False)
    return api


def test_connectcad_sheet_checks_every_raw_and_displayed_cell(worksheet_stage, worksheet_vs):
    assert vwlib._connectcad_check_worksheet(worksheet_stage) == "sheet-handle"
    expected = [("sheet-handle", row, col) for row in range(1, 5) for col in range(1, 23)]
    assert [call.args for call in worksheet_vs.GetWSCellFormula.call_args_list] == expected
    assert [call.args for call in worksheet_vs.GetWSCellString.call_args_list] == expected


@pytest.mark.parametrize(("probe", "value"), [
    ("GetWSRowColumnCount", (5, 22)),
    ("IsWSDatabaseRow", True),
    ("GetTypeN", 11),
    ("GetName", "Replaced Worksheet"),
    ("GetObject", "other-handle"),
    ("GetObjectUuid", "replacement-id"),
])
def test_connectcad_sheet_refuses_structural_drift(worksheet_stage, worksheet_vs, probe, value):
    getattr(worksheet_vs, probe).return_value = value
    with pytest.raises(ValueError, match="Worksheet"):
        vwlib._connectcad_check_worksheet(worksheet_stage)
    worksheet_vs.DelObject.assert_not_called()


def test_connectcad_sheet_refuses_formula_with_expected_display(worksheet_stage, worksheet_vs):
    original = worksheet_vs.GetWSCellFormula.side_effect
    worksheet_vs.GetWSCellFormula.side_effect = (
        lambda h, row, col: "=1" if (row, col) == (4, 4) else original(h, row, col)
    )
    with pytest.raises(ValueError, match="row 4, column 4"):
        vwlib._connectcad_check_worksheet(worksheet_stage)


@pytest.fixture
def circuit_census():
    original = {"layer": "Design Layer-1", "fields": {
        "Number": "", "Signal": "???", "Cable": "", "Src_Dev_Name": "VDA1",
        "Src_Skt_Name": "OUT 1", "Dst_Dev_Name": "VDA2", "Dst_Skt_Name": "IN",
        "Src_Skt_Circs": "1", "Dst_Skt_Circs": "1", "__Src_ID": "", "__Dst_ID": "",
    }}
    new = {"layer": "Design Layer-1", "fields": {
        **original["fields"], "Number": "MCP-002", "Src_Dev_Name": "VDA2", "Dst_Dev_Name": "VDA1",
    }}
    return {"native-id": original}, {"native-id": original, "worksheet-id": new}


def test_connectcad_accepts_exact_attached_delta_and_replay(worksheet_stage, circuit_census):
    baseline, current = circuit_census
    assert vwlib._connectcad_verify_delta(worksheet_stage, baseline, baseline) is None
    assert vwlib._connectcad_verify_delta(worksheet_stage, baseline, current) == "worksheet-id"
    worksheet_stage["circuit_uuid"] = "worksheet-id"
    assert vwlib._connectcad_verify_delta(worksheet_stage, baseline, current) == "worksheet-id"
    with pytest.raises(ValueError, match="missing"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, baseline)
    replaced = dict(baseline, expected_fields_new_id=current["worksheet-id"])
    with pytest.raises(ValueError, match="replaced"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, replaced)


@pytest.mark.parametrize(("field", "value"), [
    ("Src_Skt_Circs", ""), ("Dst_Skt_Circs", ""),
    ("__Src_ID", "<not connected>"), ("__Dst_ID", "<not connected>"),
    ("Number", "MCP-999"), ("Dst_Skt_Name", "OUT 2"),
])
def test_connectcad_refuses_bad_endpoint_or_attachment(worksheet_stage, circuit_census, field, value):
    baseline, current = circuit_census
    current["worksheet-id"]["fields"][field] = value
    with pytest.raises(ValueError, match="Circuit record"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)


def test_connectcad_refuses_change_to_original_or_other_layer(worksheet_stage, circuit_census):
    baseline, current = circuit_census
    current["other-id"] = {"layer": "Hidden Layer", "fields": current["native-id"]["fields"]}
    with pytest.raises(ValueError, match="one new circuit"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)
    del current["other-id"]
    current["native-id"] = {"layer": "Hidden Layer", "fields": current["native-id"]["fields"]}
    with pytest.raises(ValueError, match="original circuit"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)
    current["native-id"] = dict(baseline["native-id"], fields=dict(baseline["native-id"]["fields"], Cable="changed"))
    with pytest.raises(ValueError, match="original circuit"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)
    current["native-id"] = baseline["native-id"]
    current["worksheet-id"]["layer"] = "Hidden Layer"
    with pytest.raises(ValueError, match="circuit layer"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)


@pytest.fixture
def saved_document(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    drawing = tmp_path / "Schematic.vwx"
    drawing.touch()
    api = Mock()
    api.GetFName.return_value = drawing.name
    api.GetFPathName.return_value = str(tmp_path)
    api.GetVersionEx.return_value = (31, 7, 0, 1, 879357)
    api.GetPref.return_value = False
    api.ActLayer.return_value = "layer-handle"
    api.GetLName.return_value = "Design Layer-1"
    api.GetObjectVariableInt.return_value = 1
    api.GetObjectUuid.return_value = LAYER_UUID
    api.GetObjectByUuid.return_value = "layer-handle"
    monkeypatch.setattr(vwlib, "vs", api, raising=False)
    return api, {"name": drawing.name, "path": str(drawing)}


def test_connectcad_identifies_saved_document_from_directory_path(saved_document):
    api, target = saved_document
    assert vwlib.connectcad_circuit_job("identify", target, {}) == {
        "document": target, "layer": "Design Layer-1", "layer_uuid": LAYER_UUID,
    }
    api.GetPref.assert_called_once_with(6756)
    api.GetObjectByUuid.assert_called_once_with(LAYER_UUID)


@pytest.mark.parametrize(("probe", "value", "message"), [
    ("GetFPathName", "", "saved drawing"),
    ("GetFPathName", "Schematic.vwx", "saved drawing"),
    ("GetFName", "Different.vwx", "drawing name"),
    ("GetVersionEx", (31, 6, 0, 1, 879357), "build"),
    ("GetVersionEx", (31, 7, 0, 1, 879358), "build"),
    ("GetPref", True, "top-level"),
    ("GetPref", None, "top-level"),
    ("GetObjectVariableInt", 2, "design layer"),
    ("GetObjectUuid", "", "layer UUID is unreadable"),
    ("GetObjectUuid", "00000000-0000-0000-0000-000000000000", "layer UUID is unreadable"),
])
def test_connectcad_rejects_context_before_object_reads(saved_document, probe, value, message):
    api, target = saved_document
    getattr(api, probe).return_value = value
    with pytest.raises(ValueError, match=message):
        vwlib.connectcad_circuit_job("identify", target, {})
    api.GetObjectByUuid.assert_not_called()
    api.CreateWS.assert_not_called()


def test_connectcad_rejects_same_title_in_wrong_directory(saved_document, tmp_path):
    api, target = saved_document
    wrong_path = tmp_path / "other" / target["name"]
    wrong_path.parent.mkdir()
    wrong_path.touch()
    api.GetFPathName.return_value = str(wrong_path)
    with pytest.raises(ValueError, match="saved drawing path"):
        vwlib.connectcad_circuit_job("identify", target, {})
    api.CreateWS.assert_not_called()


def test_connectcad_rejects_layer_drift_before_worksheet_lookup(saved_document, worksheet_stage):
    api, target = saved_document
    api.GetLName.return_value = "Another Layer"
    with pytest.raises(ValueError, match="active design layer"):
        vwlib.connectcad_circuit_job("inspect_sheet", target, worksheet_stage)
    api.GetObjectByUuid.assert_not_called()


def test_connectcad_rejects_missing_or_unresolvable_layer_pin(saved_document, worksheet_stage):
    api, target = saved_document
    del worksheet_stage["layer_uuid"]
    with pytest.raises(ValueError, match="lacks a pinned design layer UUID"):
        vwlib.connectcad_circuit_job("inspect_sheet", target, worksheet_stage)
    api.GetObjectByUuid.assert_not_called()
    api.GetObjectByUuid.return_value = "other-layer-handle"
    with pytest.raises(ValueError, match="UUID does not identify the active layer"):
        vwlib.connectcad_circuit_job("identify", target, {})
    api.GetObjectByUuid.assert_called_once_with(LAYER_UUID)


def test_connectcad_census_keeps_hidden_and_grouped_records(monkeypatch):
    api = Mock()
    api.FLayer.return_value = "active"
    api.NextLayer.side_effect = {"active": "hidden", "hidden": None}.__getitem__
    api.IsLayerReferenced.return_value = (False, "")
    api.GetLayer.side_effect = {"one": "active", "two": "hidden", "three": "active"}.__getitem__
    api.GetLName.side_effect = {"active": "Design Layer-1", "hidden": "Hidden"}.__getitem__
    api.GetObjectUuid.side_effect = {"one": "a", "two": "b", "three": "c"}.__getitem__
    api.GetObjectByUuid.side_effect = {"a": "one", "b": "two", "c": "three"}.__getitem__
    api.GetTypeN.side_effect = {"one": 86, "two": 86, "three": 86, "viewport": 122}.__getitem__
    api.GetParametricRecord.return_value = "record"
    api.GetName.return_value = "Circuit"
    api.NumFields.return_value = 2
    api.GetFldName.side_effect = lambda _record, index: ("Number", "Other Field")[index - 1]
    api.GetRField.side_effect = lambda h, _record, field: h + " " + field
    monkeypatch.setattr(vwlib, "vs", api, raising=False)
    objects = ["one", "two", "three"]

    def visit(callback, criteria):
        assert criteria == "((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)"
        for h in objects:
            callback(h)

    api.ForEachObject.side_effect = visit

    assert vwlib._connectcad_census() == {
        "a": {"layer": "Design Layer-1", "fields": {"Number": "one Number", "Other Field": "one Other Field"}},
        "b": {"layer": "Hidden", "fields": {"Number": "two Number", "Other Field": "two Other Field"}},
        "c": {"layer": "Design Layer-1", "fields": {"Number": "three Number", "Other Field": "three Other Field"}},
    }
    objects.append("viewport")
    with pytest.raises(ValueError, match="viewport"):
        vwlib._connectcad_census()
    objects.remove("viewport")
    api.IsLayerReferenced.side_effect = [(False, ""), (True, "/other.vwx")]
    with pytest.raises(ValueError, match="referenced layer"):
        vwlib._connectcad_census()


@pytest.mark.parametrize("uuid", ["", "duplicate"])
def test_connectcad_census_refuses_missing_or_duplicate_uuid(monkeypatch, uuid):
    api = Mock()
    api.FLayer.return_value = None
    api.GetObjectUuid.return_value = uuid
    api.GetObjectByUuid.return_value = "one"
    api.GetTypeN.return_value = 86
    api.GetParametricRecord.return_value = "record"
    api.GetName.return_value = "Circuit"
    api.GetLName.return_value = "Design Layer-1"
    api.NumFields.return_value = 1
    api.GetFldName.return_value = "Number"
    api.GetRField.return_value = "C1"
    monkeypatch.setattr(vwlib, "vs", api, raising=False)
    monkeypatch.setattr(vwlib, "all_objects", lambda _criteria: ["one", "two"])
    with pytest.raises(ValueError, match="circuit UUID"):
        vwlib._connectcad_census()


@pytest.fixture
def live_pair(saved_document, worksheet_stage, monkeypatch):
    api, target = saved_document
    pair = {
        "source": {"device_uuid": "device-2", "socket_uuid": "out-socket"},
        "destination": {"device_uuid": "device-1", "socket_uuid": "in-socket"},
    }
    worksheet_stage["pair"] = pair
    handles = {"device-1": "first", "device-2": "second", "in-socket": "in", "out-socket": "out",
               LAYER_UUID: "layer-handle"}
    names = {"first": "VDA1", "second": "VDA2"}
    profiles = {
        "first": [{"uuid": "in-socket", "name": "IN", "type": "IN", "signal": "???"}],
        "second": [{"uuid": "out-socket", "name": "OUT 1", "type": "OUT", "signal": "???"}],
    }
    api.GetObjectByUuid.side_effect = handles.get
    api.GetObjectUuid.side_effect = {h: uuid for uuid, h in handles.items()}.get
    api.GetParent.return_value = "layer-handle"
    api.GetLayer.return_value = "layer-handle"
    api.GetRField.side_effect = lambda h, _record, field: names[h] if field == "name" else "VideoDA"
    api.GetTypeN.return_value = 86
    api.GetParametricRecord.return_value = "record"
    api.GetName.return_value = "Device"
    def visit(callback, _criteria):
        for h in names:
            callback(h)

    api.ForEachObject.side_effect = visit
    monkeypatch.setattr(vwlib, "_connectcad_sockets", profiles.__getitem__)
    return api, target, names, profiles


def test_connectcad_inspect_pair_resolves_native_profile_and_existing_census(
    worksheet_stage, live_pair, circuit_census, monkeypatch,
):
    _api, target, _names, _profiles = live_pair
    baseline, _current = circuit_census
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: baseline)
    result = vwlib.connectcad_circuit_job("inspect_pair", target, worksheet_stage)
    assert result["source"] == {
        "device_uuid": "device-2", "socket_uuid": "out-socket", "device": "VDA2", "socket": "OUT 1",
    }
    assert result["destination"]["socket_uuid"] == "in-socket"


@pytest.mark.parametrize("change", ["device alias", "socket alias", "profile owner", "direction", "signal", "occupied"])
def test_connectcad_rejects_ambiguous_ineligible_or_occupied_pair(
    change, worksheet_stage, live_pair, circuit_census, monkeypatch,
):
    api, target, names, profiles = live_pair
    baseline, current = circuit_census
    if change == "device alias":
        names["other"] = " vda2 "
        profiles["other"] = []
    elif change == "socket alias":
        profiles["second"].append({"uuid": "other-socket", "name": "out 1"})
    elif change == "profile owner":
        profiles["first"].append(dict(profiles["second"][0]))
    elif change == "direction":
        profiles["second"][0]["type"] = "IO"
    elif change == "signal":
        profiles["second"][0]["signal"] = "SDI"
    elif change == "occupied":
        worksheet_stage["circuit_number"] = "MCP-003"
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: current if change == "occupied" else baseline)
    with pytest.raises(ValueError, match="endpoint"):
        vwlib.connectcad_circuit_job("inspect_pair", target, worksheet_stage)
    api.CreateWS.assert_not_called()


def test_connectcad_verify_rechecks_matching_endpoints_after_import(
    worksheet_stage, live_pair, circuit_census, monkeypatch,
):
    _api, target, names, _profiles = live_pair
    baseline, current = circuit_census
    for end in ("source", "destination"):
        worksheet_stage[end].update(worksheet_stage["pair"][end])
    worksheet_stage["authorization_census"] = baseline
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: current)
    result = vwlib.connectcad_circuit_job("verify", target, worksheet_stage)
    assert result["circuit_uuid"] == "worksheet-id"
    names["second"] = "MovedVDA"
    refused = vwlib.connectcad_workflow_read("verify", target, worksheet_stage)
    assert refused["read_failure"] == "delta"
    assert "endpoint" in refused["error"]

    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: baseline)
    refused = vwlib.connectcad_workflow_read("verify", target, worksheet_stage)
    assert refused["read_failure"] == "drift"


@pytest.mark.parametrize(("plugin", "device_type", "name"), [
    ("Device-External", "Generic", "VDA2"),
    ("Device", "External", "VDA2"),
    ("Device", "Generic", "VDA2 <EXT>"),
    ("", "Generic", "VDA2"),
])
def test_connectcad_refuses_unclassified_lookup_objects_anywhere_in_the_drawing(
    worksheet_stage, live_pair, circuit_census, monkeypatch, plugin, device_type, name,
):
    api, target, _names, _profiles = live_pair
    baseline, _current = circuit_census
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: baseline)

    def visit(callback, criteria):
        for h in ("first", "second"):
            callback(h)
        if criteria == "((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)":
            callback("other")

    api.ForEachObject.side_effect = visit
    api.GetParametricRecord.side_effect = lambda h: h
    api.GetName.side_effect = lambda h: plugin if h == "other" else "Device"
    get_field = api.GetRField.side_effect
    api.GetRField.side_effect = lambda h, rec, field: (
        (name if field == "name" else device_type) if h == "other" else get_field(h, rec, field)
    )
    result = vwlib.connectcad_workflow_read("inspect_pair", target, worksheet_stage)
    assert result["read_failure"] == "context"
    assert "Unclassified" in result["error"]
    api.CreateWS.assert_not_called()


@pytest.fixture
def published_stage(tmp_path, saved_document, worksheet_stage, live_pair):
    _api, target = saved_document
    store = connectcad_stage.StageStore(tmp_path)
    identifiers = {"stage_id": uuid4().hex, "operation_id": uuid4().hex}
    fields = dict(identifiers, verb="stage", layer=worksheet_stage["layer"], layer_uuid=LAYER_UUID,
                  circuit_number=worksheet_stage["circuit_number"],
                  worksheet_name=worksheet_stage["worksheet_name"],
                  temporary_worksheet_name="MCP Temporary Worksheet")
    for end in ("source", "destination"):
        fields[end] = dict(worksheet_stage[end], **worksheet_stage["pair"][end])
    reservation = store.reserve_stage(target, worksheet_stage["pair"], fields)["stage"]
    hooks = store.publication_hooks(reservation)
    job_id = "00000000000000000012-33-000001"
    (tmp_path / "jobs").mkdir()
    hooks["before_prepare"](job_id)
    prepared = store.get(identifiers["stage_id"])
    hooks["before_publish"](job_id)
    intent = store.evidence_path(identifiers["stage_id"], identifiers["operation_id"], "intent")
    running = tmp_path / "jobs" / (job_id + ".running")
    running.write_text(json.dumps({"id": job_id}))
    payload = dict(identifiers, revision=prepared["revision"], signal="???")
    return store, target, payload, intent


def test_connectcad_recognizes_current_bound_intent(published_stage):
    _store, target, payload, intent = published_stage
    actual = vwlib._connectcad_published_intent("stage", target, payload, intent)
    assert actual["operation_id"] == payload["operation_id"]
    assert actual["document"] == target
    assert actual["revision"] == payload["revision"] + 1


@pytest.mark.parametrize("key", ["operation_id", "stage_id", "revision", "document", "verb", "job_id"])
def test_connectcad_rejects_stale_or_mismatched_intent(published_stage, key):
    _store, target, payload, intent = published_stage
    value = json.loads(intent.read_text())
    value[key] = "does not match"
    connectcad_stage.write_evidence(intent, value)
    with pytest.raises(ValueError, match="execution intent"):
        vwlib._connectcad_published_intent("stage", target, payload, intent)


@pytest.mark.parametrize("mode", ["valid", "raw", "no types", "no safety", "missing wrapper", "dialogs"])
def test_connectcad_checks_writers_through_real_bridge_executor(monkeypatch, mode):
    vs = Mock()
    functions = ("CreateWS", "SetWSCellFormula", "SetName", "DelObject")
    signatures = {name: (None, "") for name in functions if name != "SetName" or mode != "missing wrapper"}
    monkeypatch.setattr(embedded_bridge, "load_tables", lambda _vs: {
        "types": {} if mode == "no types" else signatures,
        "safety": {} if mode == "no safety" else {"OtherFunction": "interactive"},
    })
    job = {
        "code": calls.VWLIB_SOURCE + "\n_connectcad_require_checked_writers(" + repr(functions) + ")",
        "check": mode != "raw",
        "allow_dialogs": mode == "dialogs",
    }
    from io import StringIO

    response = {}
    if mode == "valid":
        embedded_bridge._run_job(job, response, StringIO(), vs)
        assert response["ok"]
    else:
        with pytest.raises(ValueError, match="checked"):
            embedded_bridge._run_job(job, response, StringIO(), vs)
    for name in functions:
        getattr(vs, name).assert_not_called()


@pytest.fixture
def staged_writes(worksheet_stage, live_pair, published_stage, circuit_census, monkeypatch):
    api, target, _names, _profiles = live_pair
    store, _target, payload, intent = published_stage
    stage = dict(worksheet_stage, **payload, temporary_worksheet_name="MCP Temporary Worksheet")
    stage.pop("worksheet_uuid")
    for end in ("source", "destination"):
        stage[end] = dict(stage[end], **stage["pair"][end])
    baseline, _current = circuit_census
    drawing_circuits = dict(baseline)
    circuit_handles = {uuid: "circuit-" + uuid for uuid in baseline}
    circuit_uuids = {handle: uuid for uuid, handle in circuit_handles.items()}
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: dict(drawing_circuits))
    monkeypatch.setattr(vwlib, "_connectcad_require_checked_writers", lambda _names: None)
    resource = {"name": None, "cells": {}}
    device_api = api.GetObjectByUuid.side_effect
    device_uuid = api.GetObjectUuid.side_effect
    api.CreateWS.side_effect = lambda name, *_size: resource.update(name=name) or "sheet"
    api.GetName.side_effect = lambda h: resource["name"] if h == "sheet" else "Device"
    api.GetObject.side_effect = lambda name: "sheet" if name == resource["name"] else None
    api.GetObjectByUuid.side_effect = (
        lambda uuid: ("sheet" if resource["name"] else None) if uuid == "sheet-id"
        else circuit_handles.get(uuid) if uuid in baseline else device_api(uuid)
    )
    api.GetObjectUuid.side_effect = (
        lambda h: "sheet-id" if h == "sheet" else circuit_uuids.get(h) or device_uuid(h)
    )
    api.GetTypeN.side_effect = lambda h: 18 if h == "sheet" else 86
    api.GetWSRowColumnCount.return_value = (4, 22)
    api.IsWSDatabaseRow.return_value = False
    api.GetWSCellFormula.side_effect = lambda _h, row, column: resource["cells"].get((row, column), "")
    api.GetWSCellString.side_effect = api.GetWSCellFormula.side_effect
    api.SetWSCellFormula.side_effect = (
        lambda _h, row, col, _bottom, _right, literal: resource["cells"].update({(row, col): literal})
    )
    api.SetName.side_effect = lambda _h, name: resource.update(name=name)
    def delete(handle):
        if handle == "sheet":
            resource.update(name=None)
        else:
            uuid = circuit_uuids.pop(handle)
            circuit_handles.pop(uuid)
            drawing_circuits.pop(uuid)

    api.DelObject.side_effect = delete
    return api, target, stage, intent, store, resource


def test_connectcad_stage_writes_exact_worksheet_and_durable_receipts(staged_writes, captured_worksheet):
    api, target, payload, intent, store, resource = staged_writes
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert response["status"] == "ready"
    assert resource["name"] == payload["worksheet_name"]
    assert response["worksheet_uuid"] == "sheet-id"
    assert response["worksheet_cells"] == [list(row) for row in captured_worksheet]
    stage = store.get(payload["stage_id"])
    observed = store.observe(stage)
    assert observed.state == "terminal"
    assert observed.owned["worksheet_uuid"] == "sheet-id"
    assert observed.owned["worksheet_name"] == payload["temporary_worksheet_name"]
    assert observed.outcome == response
    api.DelObject.assert_not_called()


@pytest.mark.parametrize("phase", [
    "before create", "before rename", "failed readback", "post-rename readback", "failed deletion",
])
def test_connectcad_stage_requires_current_intent_and_exact_cleanup(staged_writes, phase):
    api, target, payload, intent, store, resource = staged_writes
    if phase == "before create":
        intent.unlink()
        with pytest.raises(ValueError, match="execution intent"):
            vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
        assert not api.CreateWS.called
        return
    if phase == "before rename":
        writer = api.SetWSCellFormula.side_effect

        def revoke_after_final_write(h, row, col, bottom, right, literal):
            writer(h, row, col, bottom, right, literal)
            if (row, col) == (4, 19):
                intent.unlink()

        api.SetWSCellFormula.side_effect = revoke_after_final_write
    elif phase == "post-rename readback":
        original = api.GetWSCellFormula.side_effect
        api.GetWSCellFormula.side_effect = (
            lambda h, row, col: "=1" if (row, col) == (4, 4) and resource["name"] == payload["worksheet_name"]
            else original(h, row, col)
        )
    else:
        api.GetWSCellFormula.side_effect = lambda *_args: "wrong text"
        if phase == "failed deletion":
            api.DelObject.side_effect = RuntimeError("delete failed")

    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    if phase == "post-rename readback":
        api.SetName.assert_called_once()
    else:
        api.SetName.assert_not_called()
    cleaned = phase in ("failed readback", "post-rename readback")
    assert result["status"] == ("cleaned" if cleaned else "unresolved")
    if phase == "before rename":
        api.DelObject.assert_not_called()
    if cleaned:
        api.DelObject.assert_called_once_with("sheet")
        assert resource["name"] is None
    observed = store.observe(store.get(payload["stage_id"]))
    assert observed.owned["worksheet_uuid"] == "sheet-id"
    assert observed.outcome == result


@pytest.mark.parametrize("name", ["=1+1", "0012"])
def test_connectcad_stage_refuses_unproven_live_literals_before_writing(staged_writes, name):
    api, target, payload, intent, store, _resource = staged_writes
    live_field = api.GetRField.side_effect
    api.GetRField.side_effect = (
        lambda h, record, field: name if h == "second" and field == "name" else live_field(h, record, field)
    )
    payload["source"] = dict(payload["source"], device=name)
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert response["status"] == "not_staged"
    assert "literal" in response["error"]
    for writer in ("CreateWS", "SetWSCellFormula", "SetName", "DelObject"):
        getattr(api, writer).assert_not_called()
    assert store.observe(store.get(payload["stage_id"])).owned is None


@pytest.mark.parametrize("change", [None, "replacement", "receipt", "intent", "absent stale", "same name layer"])
def test_connectcad_cleanup_deletes_only_exact_owned_worksheet(staged_writes, change, monkeypatch):
    api, target, payload, intent, store, resource = staged_writes
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    bound = store.get(payload["stage_id"])
    operation = uuid4().hex
    cleaning = store.transition(payload["stage_id"], connectcad_stage.generation(bound), {
        "phase": "cleaning", "verb": "cleanup", "operation_id": operation, "job_id": None,
        "prepared_job_id": None,
        "worksheet_uuid": ready["worksheet_uuid"], "ownership_operation_id": payload["operation_id"],
        "ownership_job_id": bound["job_id"],
    })
    hooks = store.publication_hooks(cleaning)
    job_id = "00000000000000000012-33-000002"
    hooks["before_prepare"](job_id)
    prepared_cleanup = store.get(payload["stage_id"])
    hooks["before_publish"](job_id)
    running = store.root / "jobs" / (job_id + ".running")
    running.write_text(json.dumps({"id": job_id}))
    cleaning_intent = store.evidence_path(payload["stage_id"], operation, "intent")
    cleanup = dict(payload, operation_id=operation, revision=prepared_cleanup["revision"],
                   worksheet_uuid=ready["worksheet_uuid"],
                   ownership_operation_id=payload["operation_id"], ownership_job_id=bound["job_id"])
    if change == "replacement":
        find = api.GetObject.side_effect
        api.GetObject.side_effect = lambda name: "replacement" if name == resource["name"] else find(name)
    elif change == "receipt":
        owned = store.evidence_path(payload["stage_id"], payload["operation_id"], "owned")
        receipt = json.loads(owned.read_text())
        receipt["worksheet_uuid"] = "other-id"
        connectcad_stage.write_evidence(owned, receipt)
    elif change == "intent":
        cleaning_intent.unlink()
    elif change == "same name layer":
        active = "different-layer-handle"
        uuid = str(uuid4())
        find = api.GetObjectUuid.side_effect
        api.ActLayer.return_value = active
        api.GetObjectUuid.side_effect = lambda h: uuid if h == active else find(h)
    elif change == "absent stale":
        resource["name"] = None
        confirm = vwlib._connectcad_confirm_owned_receipt

        def confirm_after_advance(*args):
            result = confirm(*args)
            current = store.get(payload["stage_id"])
            store.transition(current["stage_id"], connectcad_stage.generation(current), {"phase": "unresolved"})
            return result

        monkeypatch.setattr(vwlib, "_connectcad_confirm_owned_receipt", confirm_after_advance)

    if change == "intent":
        with pytest.raises(ValueError, match="execution intent"):
            vwlib.connectcad_circuit_job("cleanup", target, cleanup, str(cleaning_intent))
    else:
        response = vwlib.connectcad_circuit_job("cleanup", target, cleanup, str(cleaning_intent))
        assert response["status"] == ("cleaned" if change is None else "unresolved")
        if change == "absent stale":
            assert "generation" in response["error"]
        elif change == "same name layer":
            assert "design layer UUID differs" in response["error"]
        assert store.observe(store.get(payload["stage_id"])).outcome == response
    if change is None:
        api.DelObject.assert_called_once_with("sheet")
        assert resource["name"] is None
    else:
        api.DelObject.assert_not_called()


def test_connectcad_authorization_rechecks_census_before_picker(staged_writes):
    api, target, payload, intent, _store, _resource = staged_writes
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    candidate = dict(payload, worksheet_uuid=ready["worksheet_uuid"], staging_census=ready["staging_census"])
    auth = vwlib.connectcad_circuit_job("authorize", target, candidate)
    assert auth["authorization_census"] == ready["staging_census"]
    candidate["staging_census"] = {}
    with pytest.raises(ValueError, match="census changed"):
        vwlib.connectcad_circuit_job("authorize", target, candidate)
    api.DelObject.assert_not_called()


def test_connectcad_inspects_owned_incomplete_resource_or_exact_absence(staged_writes):
    api, target, payload, intent, store, resource = staged_writes
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    bound = store.get(payload["stage_id"])
    candidate = dict(payload, worksheet_uuid=ready["worksheet_uuid"],
                     ownership_job_id=bound["job_id"], ownership_operation_id=payload["operation_id"])
    api.GetWSRowColumnCount.return_value = (5, 22)
    state = vwlib.connectcad_circuit_job("inspect_sheet", target, candidate, str(intent))
    assert state["worksheet_state"] == "owned"
    assert state["worksheet_name"] == resource["name"]
    resource["name"] = None
    state = vwlib.connectcad_circuit_job("inspect_sheet", target, candidate, str(intent))
    assert state["worksheet_state"] == "absent"
    api.DelObject.assert_not_called()


@pytest.mark.parametrize("before", ["create", "rename"])
def test_connectcad_rejects_database_generation_change(staged_writes, circuit_census, monkeypatch, before):
    api, target, payload, intent, store, _resource = staged_writes
    bound = store.get(payload["stage_id"])
    baseline, _ = circuit_census

    def advance():
        store.transition(bound["stage_id"], connectcad_stage.generation(bound), {"phase": "unresolved"})
        assert intent.is_file()
        assert (store.root / "jobs" / (bound["job_id"] + ".running")).is_file()

    if before == "create":
        def census_after_advance():
            advance()
            return baseline

        monkeypatch.setattr(vwlib, "_connectcad_census", census_after_advance)
    else:
        check_sheet = vwlib._connectcad_check_worksheet

        def sheet_after_advance(stage):
            result = check_sheet(stage)
            advance()
            return result

        monkeypatch.setattr(vwlib, "_connectcad_check_worksheet", sheet_after_advance)
    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert result["status"] == ("not_staged" if before == "create" else "unresolved")
    assert "generation" in result["error"]
    if before == "create":
        api.CreateWS.assert_not_called()
    api.SetName.assert_not_called()
    api.DelObject.assert_not_called()


def test_connectcad_rejects_already_started_job_before_ownership_exists(staged_writes):
    api, target, payload, intent, _store, _resource = staged_writes
    marker = vwlib._connectcad_receipt_path(intent, "executing")
    vwlib._connectcad_claim_execution(marker)
    with pytest.raises(ValueError, match="already started"):
        vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    api.CreateWS.assert_not_called()


def test_connectcad_invalid_context_gets_definitive_prewrite_receipt(staged_writes):
    api, target, payload, intent, store, _resource = staged_writes
    api.GetPref.return_value = True
    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert result["status"] == "not_staged"
    assert "top-level" in result["error"]
    evidence = store.observe(store.get(payload["stage_id"]))
    assert evidence.state == "terminal" and evidence.outcome == result
    api.CreateWS.assert_not_called()


@pytest.mark.parametrize("key", ["circuit_number", "layer_uuid"])
def test_connectcad_refuses_same_generation_payload_different_from_store(staged_writes, key):
    api, target, payload, intent, _store, _resource = staged_writes
    if key == "circuit_number":
        payload["circuit_number"] = "MCP-072"
    else:
        uuid = str(uuid4())
        payload["layer_uuid"] = uuid
        by_handle, by_uuid = api.GetObjectUuid.side_effect, api.GetObjectByUuid.side_effect
        api.GetObjectUuid.side_effect = lambda h: uuid if h == "layer-handle" else by_handle(h)
        api.GetObjectByUuid.side_effect = lambda u: "layer-handle" if u == uuid else by_uuid(u)
    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert result["status"] == "not_staged"
    assert "durable reservation" in result["error"]
    api.CreateWS.assert_not_called()


def test_connectcad_wont_record_ownership_for_a_different_create_handle(staged_writes):
    api, target, payload, intent, store, resource = staged_writes
    actions = ("GetObjectByUuid", "GetName", "GetObjectUuid", "GetTypeN", "GetObject")
    original = {name: getattr(api, name).side_effect for name in actions}
    api.GetObjectByUuid.side_effect = (
        lambda uuid: "other-sheet" if uuid == "sheet-id" and resource["name"] else original["GetObjectByUuid"](uuid)
    )
    api.GetName.side_effect = lambda h: original["GetName"]("sheet" if h == "other-sheet" else h)
    api.GetObjectUuid.side_effect = lambda h: original["GetObjectUuid"]("sheet" if h == "other-sheet" else h)
    api.GetTypeN.side_effect = lambda h: original["GetTypeN"]("sheet" if h == "other-sheet" else h)
    api.GetObject.side_effect = lambda name: "other-sheet" if name == resource["name"] else original["GetObject"](name)
    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert result["status"] == "unresolved"
    assert store.observe(store.get(payload["stage_id"])).owned is None
    api.SetWSCellFormula.assert_not_called()
    api.DelObject.assert_not_called()


def test_connectcad_definitively_refuses_blocked_create_wrapper(staged_writes, monkeypatch):
    api, target, payload, intent, store, _resource = staged_writes
    tables = {"safety": {"CreateWS": "interactive"}, "types": {}}
    checked = embedded_bridge.CheckedVS(api, tables, allow_dialogs=False)
    monkeypatch.setattr(vwlib, "vs", checked)
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert response["status"] == "not_staged"
    assert "opens a dialog" in response["error"]
    assert store.observe(store.get(payload["stage_id"])).outcome == response
    api.CreateWS.assert_not_called()


def _stored_signal(store, stage_id, signal="HDMI", absent=False):
    # Seed actual historical rows; application transitions must never retrofit signal.
    with store._connection(write=True) as db:
        row = db.execute("SELECT payload FROM stages WHERE stage_id=?", (stage_id,)).fetchone()
        payload = json.loads(row["payload"])
        if absent:
            payload.pop("signal", None)
        else:
            payload["signal"] = signal
        db.execute("UPDATE stages SET payload=? WHERE stage_id=?", (json.dumps(payload), stage_id))


def _set_profile_signal(profiles, signal):
    for sockets in profiles.values():
        for socket in sockets:
            socket["signal"] = signal


@pytest.mark.parametrize("wrong", ["first", "second"])
@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_pair_rejects_mismatched_live_signal(worksheet_stage, live_pair, circuit_census, monkeypatch, wrong, signal):
    api, target, _names, profiles = live_pair
    _set_profile_signal(profiles, signal)
    worksheet_stage["signal"] = signal
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: circuit_census[0])
    result = vwlib.connectcad_circuit_job("inspect_pair", target, worksheet_stage)
    assert result["source"]["socket"] == "OUT 1"
    assert result["destination"]["socket"] == "IN"
    profiles[wrong][0]["signal"] = "???"
    with pytest.raises(ValueError, match=f"signal {signal}"):
        vwlib.connectcad_circuit_job("inspect_pair", target, worksheet_stage)
    api.CreateWS.assert_not_called()


def test_hdmi_request_signal_must_match_reservation_before_drawing(staged_writes):
    api, target, payload, intent, store, _resource = staged_writes
    # Both sockets and the durable request remain ???. Only the bound request differs.
    payload["signal"] = "HDMI"
    api.ForEachObject.reset_mock()
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert "durable reservation" in response["error"]
    api.ForEachObject.assert_not_called()
    api.CreateWS.assert_not_called()


@pytest.mark.parametrize("probe", [None, "GetWSCellFormula", "GetWSCellString", "both"])
@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_worksheet_signal_readback_is_independent(worksheet_stage, worksheet_vs, captured_worksheet, probe, signal):
    worksheet_stage["signal"] = signal
    assert vwlib._connectcad_worksheet_cells(worksheet_stage)[3][2] == signal
    # Seed the readback using captured sheet data and the expected signal.
    for name in ("GetWSCellFormula", "GetWSCellString"):
        wrong = probe in (name, "both")
        getattr(worksheet_vs, name).side_effect = (
            lambda _h, row, col, wrong=wrong: ("???" if wrong else signal)
            if (row, col) == (4, 3) else captured_worksheet[row - 1][col - 1]
        )
    if probe is None:
        assert vwlib._connectcad_check_worksheet(worksheet_stage) == "sheet-handle"
    else:
        with pytest.raises(ValueError, match="row 4, column 3"):
            vwlib._connectcad_check_worksheet(worksheet_stage)


@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_hdmi_delta_rejects_wrong_circuit_signal(worksheet_stage, circuit_census, signal):
    worksheet_stage["signal"] = signal
    baseline, current = circuit_census
    with pytest.raises(vwlib.ConnectCADDeltaError, match="Signal"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)
    current["worksheet-id"]["fields"]["Signal"] = signal
    assert vwlib._connectcad_verify_delta(worksheet_stage, baseline, current) == "worksheet-id"
    worksheet_stage["circuit_uuid"] = "worksheet-id"
    assert vwlib._connectcad_verify_delta(worksheet_stage, baseline, current) == "worksheet-id"
    current["worksheet-id"]["fields"]["Signal"] = "???"
    with pytest.raises(vwlib.ConnectCADDeltaError, match="Signal"):
        vwlib._connectcad_verify_delta(worksheet_stage, baseline, current)


@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_stage_authorization_and_live_signal_drift(staged_writes, live_pair, signal):
    api, target, payload, intent, store, resource = staged_writes
    payload["signal"] = signal
    _stored_signal(store, payload["stage_id"], signal)
    _set_profile_signal(live_pair[3], signal)
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert response["status"] == "ready"
    assert response["signal"] == signal
    assert resource["cells"][(4, 3)] == signal
    ready = dict(payload, worksheet_uuid="sheet-id", staging_census=response["staging_census"])
    assert vwlib.connectcad_circuit_job("authorize", target, ready)["authorization_census"] == response["staging_census"]
    live_pair[3]["first"][0]["signal"] = "???"
    with pytest.raises(ValueError, match=f"signal {signal}"):
        vwlib.connectcad_circuit_job("authorize", target, ready)


@pytest.mark.parametrize("absent", [True, False])
def test_bound_staging_requires_exact_signal_presence_before_drawing(staged_writes, absent):
    api, target, payload, intent, store, _resource = staged_writes
    if absent:
        _stored_signal(store, payload["stage_id"], absent=True)
        payload["signal"] = "???"
    else:
        payload.pop("signal", None)
    api.GetFName.reset_mock()
    response = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert "durable reservation" in response["error"]
    api.GetFName.assert_not_called()
    api.CreateWS.assert_not_called()


def _prepare_cleanup(store, payload, ready):
    bound = store.get(payload["stage_id"])
    operation = uuid4().hex
    cleaning = store.transition(bound["stage_id"], connectcad_stage.generation(bound), {
        "phase": "cleaning", "verb": "cleanup", "operation_id": operation,
        "job_id": None, "prepared_job_id": None, "previous_phase": "ready",
        "worksheet_uuid": ready["worksheet_uuid"], "ownership_operation_id": payload["operation_id"],
        "ownership_job_id": bound["job_id"],
    })
    hooks = store.publication_hooks(cleaning)
    job_id = "00000000000000000012-33-000003"
    hooks["before_prepare"](job_id)
    prepared = store.get(bound["stage_id"])
    hooks["before_publish"](job_id)
    (store.root / "jobs" / (job_id + ".running")).write_text(json.dumps({"id": job_id}))
    intent = store.evidence_path(bound["stage_id"], operation, "intent")
    return prepared, intent


@pytest.mark.parametrize("absent", [True, False])
def test_bound_cleanup_requires_exact_signal_presence_before_drawing(staged_writes, absent):
    api, target, payload, intent, store, _resource = staged_writes
    if absent:
        _stored_signal(store, payload["stage_id"], absent=True)
        payload.pop("signal")
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert ready["status"] == "ready"
    cleanup, cleaning_intent = _prepare_cleanup(store, payload, ready)
    if absent:
        cleanup["signal"] = "???"
    else:
        cleanup.pop("signal")
    api.GetFName.reset_mock()
    response = vwlib.connectcad_circuit_job("cleanup", target, cleanup, str(cleaning_intent))
    assert "durable reservation" in response["error"]
    api.GetFName.assert_not_called()
    api.DelObject.assert_not_called()


@pytest.mark.parametrize("signal", [None, "LINE"], ids=["legacy", "line"])
def test_cleanup_ignores_endpoint_signal_drift_and_preserves_census(staged_writes, live_pair, monkeypatch, signal):
    api, target, payload, intent, store, resource = staged_writes
    _stored_signal(store, payload["stage_id"], signal, absent=signal is None)
    if signal is None:
        payload.pop("signal")
    else:
        payload["signal"] = signal
        _set_profile_signal(live_pair[3], signal)
    snapshot = json.loads(json.dumps(vwlib._connectcad_census()))
    assert snapshot and all(api.GetObjectByUuid(uuid) is not None for uuid in snapshot)
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert ready["status"] == "ready"
    if signal is None:
        assert "signal" not in ready
        assert "signal" not in store.observe(store.get(payload["stage_id"])).owned
    else:
        assert ready["signal"] == signal
    cleanup, cleaning_intent = _prepare_cleanup(store, payload, ready)
    _set_profile_signal(live_pair[3], "HDMI")
    monkeypatch.setattr(vwlib, "_connectcad_pair", lambda *_args: pytest.fail("Cleanup inspected endpoints"))
    response = vwlib.connectcad_circuit_job("cleanup", target, cleanup, str(cleaning_intent))
    assert response["status"] == "cleaned"
    stored = store.get(payload["stage_id"])
    if signal is None:
        assert "signal" not in response
        assert "signal" not in stored
    else:
        assert response["signal"] == stored["signal"] == signal
    assert vwlib._connectcad_census() == snapshot
    assert resource["name"] is None
    assert api.GetObjectByUuid("sheet-id") is None
    assert api.GetObject(payload["worksheet_name"]) is None
    assert api.GetObject(payload["temporary_worksheet_name"]) is None
    api.DelObject.assert_called_once_with("sheet")


@pytest.mark.parametrize("malformed", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_embedded_malformed_reserved_signal_is_not_legacy(staged_writes, malformed):
    api, target, payload, intent, store, _resource = staged_writes
    _stored_signal(store, payload["stage_id"], signal=malformed)
    result = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert "Unsupported ConnectCAD stage signal" in result["error"]
    api.CreateWS.assert_not_called()


@pytest.mark.parametrize("replay", [False, True])
@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_verify_rejects_live_signal_drift_after_exact_delta(
    worksheet_stage, live_pair, circuit_census, monkeypatch, replay, signal,
):
    _api, target, _names, profiles = live_pair
    worksheet_stage["signal"] = signal
    _set_profile_signal(profiles, signal)
    baseline, current = circuit_census
    current["worksheet-id"]["fields"]["Signal"] = signal
    worksheet_stage["authorization_census"] = baseline
    if replay:
        worksheet_stage["circuit_uuid"] = "worksheet-id"
    for end in ("source", "destination"):
        worksheet_stage[end].update(worksheet_stage["pair"][end])
    monkeypatch.setattr(vwlib, "_connectcad_census", lambda: current)
    assert vwlib.connectcad_circuit_job("verify", target, worksheet_stage)["circuit_uuid"] == "worksheet-id"
    original = current["native-id"]
    current["native-id"] = dict(original, fields=dict(original["fields"], Cable="changed"))
    with pytest.raises(vwlib.ConnectCADDeltaError, match="An original circuit changed or is missing"):
        vwlib.connectcad_circuit_job("verify", target, worksheet_stage)
    current["native-id"] = original
    profiles["first"][0]["signal"] = "???"
    with pytest.raises(vwlib.ConnectCADDeltaError, match=f"signal {signal}"):
        vwlib.connectcad_circuit_job("verify", target, worksheet_stage)


@pytest.mark.parametrize("signal", ["HDMI", "LINE"])
def test_authorization_refuses_worksheet_signal_drift(staged_writes, live_pair, signal):
    api, target, payload, intent, store, resource = staged_writes
    payload["signal"] = signal
    _stored_signal(store, payload["stage_id"], signal)
    _set_profile_signal(live_pair[3], signal)
    ready = vwlib.connectcad_circuit_job("stage", target, payload, str(intent))
    assert ready["status"] == "ready"
    resource["cells"][(4, 3)] = "???"
    with pytest.raises(ValueError, match="row 4, column 3"):
        vwlib.connectcad_circuit_job("authorize", target, dict(
            payload, worksheet_uuid="sheet-id", staging_census=ready["staging_census"],
        ))
    api.DelObject.assert_not_called()
