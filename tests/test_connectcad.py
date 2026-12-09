import ast
import json
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from vwmcp import calls, vwlib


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
    monkeypatch.setattr(vwlib, "vs", api, raising=False)
    return api, {"name": drawing.name, "path": str(drawing)}


def test_connectcad_identifies_saved_document_from_directory_path(saved_document):
    api, target = saved_document
    assert vwlib.connectcad_circuit_job("identify", target, {}) == {
        "document": target, "layer": "Design Layer-1",
    }
    api.GetPref.assert_called_once_with(6756)
    api.GetObjectByUuid.assert_not_called()


@pytest.mark.parametrize(("probe", "value", "message"), [
    ("GetFPathName", "", "saved drawing"),
    ("GetFPathName", "Schematic.vwx", "saved drawing"),
    ("GetFName", "Different.vwx", "drawing name"),
    ("GetVersionEx", (31, 6, 0, 1, 879357), "build"),
    ("GetVersionEx", (31, 7, 0, 1, 879358), "build"),
    ("GetPref", True, "top-level"),
    ("GetPref", None, "top-level"),
    ("GetObjectVariableInt", 2, "design layer"),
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
    monkeypatch.setattr(vwlib, "all_objects", lambda _criteria: objects)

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
    handles = {"device-1": "first", "device-2": "second", "in-socket": "in", "out-socket": "out"}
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
    monkeypatch.setattr(vwlib, "all_objects", lambda _criteria: list(names))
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
    with pytest.raises(ValueError, match="endpoint"):
        vwlib.connectcad_circuit_job("verify", target, worksheet_stage)
