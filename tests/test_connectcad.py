import ast
import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

from vwmcp import calls, cc_drawing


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


def _registered_tools(isolated_python, off=None):
    _, env = isolated_python
    env.pop("VWMCP_TOOLS_OFF", None)
    if off is not None:
        env["VWMCP_TOOLS_OFF"] = off
    output = subprocess.check_output(
        [sys.executable, "-B", "-c", "import json; from vwmcp.server import mcp; "
         "print(json.dumps([t.name for t in mcp._tool_manager.list_tools()]))"],
        env=env,
        text=True,
    )
    return set(json.loads(output))


def test_connectcad_enabled_by_default(isolated_python):
    assert {"vw_ping", "vw_get_connectcad_schematic"} <= _registered_tools(isolated_python)


def test_connectcad_can_be_hidden(isolated_python):
    names = _registered_tools(isolated_python, "connectcad")
    assert "vw_ping" in names
    assert "vw_get_connectcad_schematic" not in names


@pytest.fixture
def worksheet_stage():
    return {
        "source": {"device": "VDA2", "socket": "OUT 1"},
        "destination": {"device": "VDA1", "socket": "IN"},
        "circuit_number": "MCP-002",
        "signal": "???",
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
    assert cc_drawing.cells(worksheet_stage) == captured_worksheet
