"""Tool definitions as an agent sees them (Glama's TDQS lint, 2026-11-21:
every parameter needs a schema description; names follow vw_<verb>_<thing>)."""

import asyncio
import json
import re
import sqlite3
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
def test_connectcad_stdio_tools_and_schema(tmp_path, disabled):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "vwmcp.server"],
        cwd=PROJECT_ROOT,
        env={"VWMCP_HOME": str(tmp_path), "VWMCP_TOOLS_OFF": "connectcad" if disabled else ""},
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
            assert set(action["required"]) == {"stage_id", "action"}
            props = action["properties"]
            assert props["action"]["enum"] == ["status", "authorize", "verify", "cleanup"]
            assert props["attempt_id"]["default"] is None
            assert props["picker_outcome"]["enum"] == ["unobserved", "cancelled_before_submit", "submitted"]
            assert props["picker_outcome"]["default"] == "unobserved"
            invalid = await client.call_tool("vw_connectcad_circuit_stage", {"stage_id": "test", "action": "undo"})
            assert invalid.is_error

    asyncio.run(check())
    assert not list(tmp_path.iterdir())


def test_connectcad_stdio_signal_validation_and_forwarding(tmp_path):
    code = """
from pathlib import Path
from types import SimpleNamespace
import sys
from vwmcp.server import mcp
from vwmcp.tools import connectcad
from vwmcp import connectcad_workflow

root = Path(sys.argv[1])
def bridge():
    (root / "bridge-opened").touch()
    return SimpleNamespace(root=root)
def stage(bridge, store, document_path, pair, signal="???"):
    return {"document_path": document_path, "pair": pair, "signal": signal}
connectcad.get_bridge = bridge
connectcad.sys = SimpleNamespace(platform="darwin")
connectcad_workflow.stage_circuit = stage
mcp.run("stdio")
"""
    arguments = {
        "document_path": str(tmp_path / "Drawing.vwx"),
        "source_device_uuid": "source", "source_socket_uuid": "out",
        "destination_device_uuid": "destination", "destination_socket_uuid": "in",
    }
    params = StdioServerParameters(
        command=sys.executable, args=["-c", code, str(tmp_path)], cwd=PROJECT_ROOT,
        env={"VWMCP_HOME": str(tmp_path), "VWMCP_TOOLS_OFF": ""},
    )

    async def check():
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=10) as client:
            await client.initialize()
            listed = (await client.list_tools()).tools
            assert CONNECTCAD_TOOLS <= {tool.name for tool in listed}
            for signal in ("LAN", "line", None, "", 123, ["LINE"], "SDI"):
                invalid = await client.call_tool("vw_stage_connectcad_circuit", {**arguments, "signal": signal})
                assert invalid.is_error
                message = invalid.content[0].text
                assert "validation error" in message
                assert "\nsignal\n" in message
                assert "type=literal_error" in message
                assert "Input should be '???', 'HDMI' or 'LINE'" in message
                assert not list(tmp_path.iterdir()), "invalid signal must not open the bridge or create a worksheet"
            for explicit in ({}, {"signal": "???"}, {"signal": "HDMI"}, {"signal": "LINE"}):
                result = await client.call_tool("vw_stage_connectcad_circuit", {**arguments, **explicit})
                assert not result.is_error
                assert json.loads(result.content[0].text) == {
                    "document_path": arguments["document_path"],
                    "pair": {"source": {"device_uuid": "source", "socket_uuid": "out"},
                             "destination": {"device_uuid": "destination", "socket_uuid": "in"}},
                    "signal": explicit.get("signal", "???"),
                }

    asyncio.run(check())
    assert {path.name for path in tmp_path.iterdir()} == {"bridge-opened"}


@pytest.mark.parametrize("invalid_signal", ["LAN", "line", None, "", 123, ["LINE"], "SDI"])
def test_connectcad_stdio_malformed_persisted_signal_is_descriptive_and_unchanged(tmp_path, invalid_signal):
    from vwmcp.connectcad_stage import StageStore

    drawing = tmp_path / "Drawing.vwx"
    drawing.touch()
    root = tmp_path / "bridge"
    store = StageStore(root)
    pair = {end: {key: str(uuid4()) for key in ("device_uuid", "socket_uuid")}
            for end in ("source", "destination")}
    stage = store.reserve_stage(
        {"path": str(drawing.resolve()), "name": drawing.name}, pair,
        {"stage_id": uuid4().hex, "operation_id": uuid4().hex, "verb": "stage", "signal": "HDMI"},
    )["stage"]
    with sqlite3.connect(store.database) as db:
        payload = json.loads(db.execute("SELECT payload FROM stages").fetchone()[0])
        payload["signal"] = invalid_signal
        db.execute("UPDATE stages SET payload=?", (json.dumps(payload),))
    with sqlite3.connect(store.database) as db:
        original = db.execute("SELECT * FROM stages").fetchall()

    code = """
from pathlib import Path
from types import SimpleNamespace
import sys
from vwmcp.server import mcp
from vwmcp.tools import connectcad
from vwmcp import calls

root = Path(sys.argv[1])
def unexpected(*args, **kwargs):
    (root / "unexpected-live-call").touch()
    raise AssertionError("malformed stored signal reached live bridge work")
class Bridge:
    def __init__(self):
        self.root = root
    def __getattr__(self, name):
        return unexpected(name)
connectcad.get_bridge = Bridge
connectcad.sys = SimpleNamespace(platform="darwin")
calls.call_result = unexpected
mcp.run("stdio")
"""
    params = StdioServerParameters(
        command=sys.executable, args=["-c", code, str(root)], cwd=PROJECT_ROOT,
        env={"VWMCP_HOME": str(root), "VWMCP_TOOLS_OFF": ""},
    )

    async def check():
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=10) as client:
            await client.initialize()
            listed = (await client.list_tools()).tools
            assert CONNECTCAD_TOOLS <= {tool.name for tool in listed}
            requests = [("vw_stage_connectcad_circuit", {
                "document_path": str(drawing), "signal": "HDMI",
                **{f"{end}_{key}": value for end, ids in pair.items() for key, value in ids.items()},
            })]
            requests.extend(("vw_connectcad_circuit_stage", {"stage_id": stage["stage_id"], "action": action})
                            for action in ("status", "authorize", "verify", "cleanup"))
            for tool, arguments in requests:
                result = await client.call_tool(tool, arguments)
                assert result.is_error
                assert "Unsupported ConnectCAD stage signal; expected ???, HDMI or LINE" in result.content[0].text
                assert not (root / "unexpected-live-call").exists()
                with sqlite3.connect(store.database) as db:
                    assert db.execute("SELECT * FROM stages").fetchall() == original

    asyncio.run(check())


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_connectcad_stdio_unsupported_host_without_fcntl(tmp_path, platform):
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
        args=["-c", code, platform],
        cwd=PROJECT_ROOT,
        env={"VWMCP_HOME": str(tmp_path), "VWMCP_TOOLS_OFF": ""},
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
    assert not list(tmp_path.iterdir())
