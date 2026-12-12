"""Tool definitions as an agent sees them (Glama's TDQS lint, 2026-11-21:
every parameter needs a schema description; names follow vw_<verb>_<thing>)."""

import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from vwmcp.server import mcp  # noqa: F401  (registers every tool)
from vwmcp.app import mcp as app_mcp

CONNECTCAD_TOOLS = {
    "vw_get_connectcad_schematic",
    "vw_trace_connectcad_signal",
    "vw_stage_connectcad_circuit",
    "vw_connectcad_circuit_stage",
}
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _tools():
    return list(app_mcp._tool_manager.list_tools())


def test_every_parameter_has_a_description():
    missing = []
    for t in _tools():
        props = t.parameters.get("properties", {})
        for name, schema in props.items():
            if not str(schema.get("description", "")).strip():
                missing.append(f"{t.name}.{name}")
    assert not missing, "parameters without a description:\n" + "\n".join(missing)


def test_every_tool_has_a_description_of_a_useful_length():
    short = [t.name for t in _tools() if len((t.description or "").strip()) < 80]
    assert not short, f"descriptions under 80 characters: {short}"


def test_tool_names_follow_the_verb_thing_pattern():
    bad = [t.name for t in _tools() if not re.fullmatch(r"vw_[a-z]+(_[a-z0-9]+)*", t.name)]
    assert not bad, bad


def test_merged_tools_are_gone_and_the_count_is_known():
    # 2026-11-21 consolidation: plug-in parameters are records (vw_get_record /
    # vw_set_record with record omitted), a script file is vw_exec_python(path=),
    # the two library tools are vw_list_library.
    names = {t.name for t in _tools()}
    assert not names & {"vw_get_pio_parameters", "vw_set_pio_parameters", "vw_exec_file",
                        "vw_list_library_files", "vw_list_library_resources"}
    assert {"vw_list_library", "vw_get_record", "vw_set_record", "vw_exec_python"} <= names
    assert len(names) == 65  # 61 existing tools plus four ConnectCAD tools


def test_connectcad_annotations_and_registration():
    assert Counter(t.name for t in _tools() if t.name in CONNECTCAD_TOOLS) == {
        name: 1 for name in CONNECTCAD_TOOLS
    }
    tools = {t.name: t for t in _tools() if t.name in CONNECTCAD_TOOLS}
    assert tools["vw_get_connectcad_schematic"].annotations.read_only_hint is True
    assert tools["vw_trace_connectcad_signal"].annotations.read_only_hint is True
    assert tools["vw_stage_connectcad_circuit"].annotations.read_only_hint is False
    assert tools["vw_connectcad_circuit_stage"].annotations.read_only_hint is False


@pytest.mark.parametrize("disabled", [False, True])
def test_connectcad_stdio_tools_and_schema(tmp_path, isolated_python, disabled):
    _, env = isolated_python
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-m", "vwmcp.server"],
        cwd=PROJECT_ROOT,
        env={**env, "VWMCP_HOME": str(tmp_path / "bridge"), "VWMCP_TOOLS_OFF": "connectcad" if disabled else ""},
    )

    async def check():
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=10) as client:
            await client.initialize()
            listed = (await client.list_tools()).tools
            assert Counter(t.name for t in listed if t.name in CONNECTCAD_TOOLS) == (
                {} if disabled else {name: 1 for name in CONNECTCAD_TOOLS}
            )
            assert any(t.name == "vw_ping" for t in listed)
            if disabled:
                return
            tools = {t.name: t for t in listed}
            trace = tools["vw_trace_connectcad_signal"].input_schema
            assert set(trace["required"]) == {"device_uuid", "socket_uuid"}
            trace_props = trace["properties"]
            assert trace_props["device_uuid"]["minLength"] == 1
            assert trace_props["socket_uuid"]["minLength"] == 1
            assert trace_props["direction"]["enum"] == ["downstream", "upstream"]
            assert trace_props["direction"]["default"] == "downstream"
            assert (trace_props["max_hops"]["minimum"], trace_props["max_hops"]["maximum"], trace_props["max_hops"]["default"]) == (1, 100, 32)
            assert (trace_props["max_circuits"]["minimum"], trace_props["max_circuits"]["maximum"], trace_props["max_circuits"]["default"]) == (1, 5000, 500)
            for invalid_args in ({"device_uuid": "", "socket_uuid": "x"},
                                 {"device_uuid": "x", "socket_uuid": "y", "direction": "both"},
                                 {"device_uuid": "x", "socket_uuid": "y", "max_hops": 0},
                                 {"device_uuid": "x", "socket_uuid": "y", "max_circuits": 5001}):
                invalid_trace = await client.call_tool("vw_trace_connectcad_signal", invalid_args)
                assert invalid_trace.is_error
            staging = tools["vw_stage_connectcad_circuit"].input_schema
            assert set(staging["required"]) == {
                "document_path", "source_device_uuid", "source_socket_uuid",
                "destination_device_uuid", "destination_socket_uuid",
            }
            signal_schema = staging["properties"]["signal"]
            assert signal_schema["enum"] == ["???", "HDMI", "LINE"]
            assert signal_schema["default"] == "???"
            assert "exactly match" in signal_schema["description"]
            action = tools["vw_connectcad_circuit_stage"].input_schema
            assert action["required"] == ["stage_id"]
            assert set(action["properties"]) == {"stage_id", "action"}
            assert action["properties"]["action"]["enum"] == ["status", "verify", "cleanup"]
            assert action["properties"]["action"]["default"] == "status"
            invalid = await client.call_tool("vw_connectcad_circuit_stage", {"stage_id": uuid4().hex, "action": "undo"})
            assert invalid.is_error

    asyncio.run(check())


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_connectcad_stdio_unsupported_host_without_fcntl(tmp_path, isolated_python, platform):
    _, env = isolated_python
    # Restrict the simulated missing module to application imports. On a POSIX
    # test host the stdio transport itself may need fcntl to set up its streams.
    code = """
import builtins
import sys
from types import SimpleNamespace

real_import = builtins.__import__
def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name == "fcntl" and (globals or {}).get("__name__", "").startswith("vwmcp"):
        raise ModuleNotFoundError("fcntl unavailable")
    return real_import(name, globals, locals, fromlist, level)
builtins.__import__ = guarded_import

from vwmcp.server import mcp
from vwmcp.tools import connectcad

def unexpected_bridge():
    raise AssertionError("bridge opened for unsupported ConnectCAD write")
connectcad.get_bridge = unexpected_bridge
connectcad.sys = SimpleNamespace(platform=sys.argv[1])
connectcad.vw = lambda name: {
    "document": "Example.vwx", "helper": name,
    "devices": [{"uuid": "A", "name": "Source", "sockets": [{"uuid": "a", "name": "OUT", "type": "OUT"}]},
                {"uuid": "B", "name": "Destination", "sockets": [{"uuid": "b", "name": "IN", "type": "IN"}]}],
    "circuits": [{"uuid": "circuit", "source": {"device": "Source", "socket": "OUT"},
                  "destination": {"device": "Destination", "socket": "IN"}}],
}
mcp.run("stdio")
"""
    params = StdioServerParameters(
        command=sys.executable,
        args=["-B", "-c", code, platform],
        cwd=PROJECT_ROOT,
        env={**env, "VWMCP_HOME": str(tmp_path / "bridge"), "VWMCP_TOOLS_OFF": ""},
    )

    async def check():
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=10) as client:
            await client.initialize()
            read_result = await client.call_tool("vw_get_connectcad_schematic")
            assert not read_result.is_error
            assert json.loads(read_result.content[0].text)["helper"] == "get_connectcad_schematic"
            trace_result = await client.call_tool("vw_trace_connectcad_signal", {"device_uuid": "A", "socket_uuid": "a"})
            assert not trace_result.is_error
            trace = json.loads(trace_result.content[0].text)
            assert trace["document"] == "Example.vwx"
            assert [(c["uuid"], c["hop"]) for c in trace["circuits"]] == [("circuit", 1)]
            assert trace["stops"][0]["reason"] == "device_routing_unknown"
            wrong_owner = await client.call_tool("vw_trace_connectcad_signal", {"device_uuid": "B", "socket_uuid": "a"})
            assert wrong_owner.is_error
            assert "does not belong" in wrong_owner.content[0].text
            for tool, arguments in (
                ("vw_stage_connectcad_circuit", {
                    "document_path": str(tmp_path / "Drawing.vwx"),
                    "source_device_uuid": "device-out", "source_socket_uuid": "socket-out",
                    "destination_device_uuid": "device-in", "destination_socket_uuid": "socket-in",
                }),
                ("vw_connectcad_circuit_stage", {"stage_id": "test", "action": "status"}),
            ):
                result = await client.call_tool(tool, arguments)
                assert result.is_error
                assert "require macOS" in result.content[0].text

    asyncio.run(check())
    assert not (tmp_path / "bridge").exists()


@pytest.mark.parametrize("disabled", [False, True])
def test_obsolete_keys(tmp_path, isolated_python, disabled):
    from test_connectcad_workflow import _ACTION, _STAGE, stdio

    home = tmp_path / "obsoleted"
    drawing = tmp_path / "Drawing.vwx"
    drawing.touch()
    valid = {"document_path": str(drawing),
             **{f"{end}_{key}_uuid": str(uuid4()) for end in ("source", "destination")
                for key in ("device", "socket")}}
    sid = uuid4().hex

    async def scenario():
        async with stdio(isolated_python, home, disabled=disabled) as client:
            ordinary = await client.call_tool("vw_exec_python", {
                "code": "72", "modifies_document": False, "attempt_id": None})
            assert not ordinary.is_error
            assert json.loads(ordinary.content[0].text)["value"] == 72
            for name, args in ((_STAGE, valid), (_ACTION, {"stage_id": sid})):
                for field, value in (("attempt_id", None), ("picker_outcome", None), ("action", "authorize")):
                    stale = await client.call_tool(name, {**args, field: value})
                    assert stale.is_error, stale.content
                    obsolete = "action=authorize" if field == "action" else field
                    wanted = f"Unknown tool: {name}" if disabled else f"Obsolete ConnectCAD arguments: {obsolete}."
                    assert wanted in stale.content[0].text
                    assert not list((home / "jobs").glob("*"))

    asyncio.run(scenario())
