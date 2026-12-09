import ast
import json
import os
import subprocess
import sys
from unittest.mock import Mock

from vwmcp import calls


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
