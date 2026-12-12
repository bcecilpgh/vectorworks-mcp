"""ConnectCAD public workflow against a cold stdio host and checked test executor."""

from ast import Call, Expr, Name, literal_eval, parse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError

from test_cc_runtime import embedded, job  # noqa: F401 (fixtures)

_STAGE = "vw_stage_connectcad_circuit"
_ACTION = "vw_connectcad_circuit_stage"
_ROOT = Path(__file__).resolve().parents[1]
_HOST_CODE = """
import json
from pathlib import Path
import sys
from types import SimpleNamespace

from vwmcp import app, cc_state, client, queue_guard, server
from vwmcp.tools import connectcad, generic
base = Path(sys.argv[1])
mode = sys.argv[2]
checkout = Path(sys.argv[3])
import hashlib
fingerprints = json.loads(sys.argv[4])
for module in (client, app, cc_state, queue_guard, connectcad):
    origin = Path(module.__file__).resolve()
    assert origin == checkout / "src" / (module.__name__.replace(".", "/") + ".py")
    assert hashlib.sha256(origin.read_bytes()).hexdigest() == fingerprints[module.__name__]
    assert not Path(module.__cached__).exists(), module.__cached__
connectcad.sys = SimpleNamespace(platform="darwin")
queue_guard.on_mac = lambda: True

class OfflineBridge(client.Bridge):
    def _consume(self, path, **kwargs):
        result = super()._consume(path, **kwargs)
        if mode == "lost":
            raise client.BridgeTimeout("fake loss after result publication")
        if mode == "bad_reply":
            result["value"] = {"status": "unrecognized", "picker_script": "/foreign.py"}
        return result

def trigger():
    if mode == "transport":
        raise client.TriggerError("fake transport refused send")
bridge = OfflineBridge(base, trigger=trigger, claim_timeout=2, timeout=3)
connectcad.get_bridge = lambda: bridge
generic._run_raw = lambda *a, **k: {"ok": True, "value": 72}

server.mcp.run("stdio")
"""


@asynccontextmanager
async def stdio(isolated_python, root, *, mode="", disabled=False):
    from vwmcp import app, cc_state, client, queue_guard
    from vwmcp.tools import connectcad

    _, env = isolated_python
    env = {**env, "VWMCP_HOME": str(root), "VWMCP_TOOLS_OFF": "connectcad" if disabled else ""}
    fingerprints = {mod.__name__: hashlib.sha256(Path(mod.__file__).read_bytes()).hexdigest()
                    for mod in (client, app, cc_state, queue_guard, connectcad)}
    params = StdioServerParameters(command=sys.executable, cwd=str(_ROOT), env=env,
                                   args=["-B", "-c", _HOST_CODE, str(root), mode, str(_ROOT),
                                         json.dumps(fingerprints)])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=10) as client:
            await client.initialize()
            yield client


def _stage_arguments(job):
    return {
        "document_path": job.request["document"]["path"],
        "signal": job.request["signal"],
        **{f"{end}_{key}": value for end, ids in job.request["pair"].items()
           for key, value in ids.items()},
    }


def _result(reply):
    assert reply.is_error is False, reply.content
    return json.loads(reply.content[0].text)


@pytest.fixture
def menu(job, monkeypatch):
    from vwmcp import queue_guard

    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    monkeypatch.setattr(job.runtime.queue_guard, "on_mac", lambda: True)
    (job.package / "vwmcp_home.txt").write_text(str(job.home) + "\n")
    job.raw.GetFPathName = lambda: str(job.raw.path.parent)  # directory-form guarded positive
    job.repaint = []
    job.raw.ReDrawAll = lambda: job.repaint.append(True)
    job.payloads = []

    async def pending():
        async with asyncio.timeout(5):
            while True:
                queued = list((job.home / "jobs").glob("*.json"))
                if queued:
                    assert len(queued) == 1
                    return queued[0]
                await asyncio.sleep(0.01)

    def run_menu(**kwargs):
        with monkeypatch.context() as platform:
            platform.setattr(sys, "platform", "darwin")
            return job.bridge.run_pending(vs_module=job.raw, **kwargs)

    def run(path):
        job.payloads.append(json.loads(path.read_text()))
        assert run_menu() == 1

    async def call(client, name, args):
        requested = asyncio.create_task(client.call_tool(name, args))
        queued = asyncio.create_task(pending())
        done, _ = await asyncio.wait({requested, queued}, return_when=asyncio.FIRST_COMPLETED)
        if queued in done:
            run(queued.result())
        else:
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):
                await queued
        return await requested

    job.call, job.pending, job.execute_job, job.run_menu = call, pending, run, run_menu
    return job


def test_direct_stdio(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            schema = {tool.name: tool.input_schema for tool in (await client.list_tools()).tools}[_ACTION]
            properties = schema["properties"]
            assert set(properties) == {"stage_id", "action"}
            assert properties["action"]["enum"] == ["status", "verify", "cleanup"]
            assert schema["required"] == ["stage_id"] and properties["action"]["default"] == "status"

            counts = []
            async def call(name, args):
                before = len(menu.payloads)
                result = _result(await menu.call(client, name, args))
                counts.append(len(menu.payloads) - before)
                return result

            ready = await call(_STAGE, _stage_arguments(menu))
            sid = ready["stage_id"]
            assert ready["status"] == ready["phase"] == "ready"
            picker = Path(ready["picker_script"])
            assert picker.is_file() and picker.parent.name == sid
            assert ready["document_path"] == str(menu.raw.path)
            assert ready["signal"] == "LINE" and ready["worksheet_uuid"]
            assert ready["source"]["socket"] == "Out" and ready["destination"]["socket"] == "In"
            assert ready["circuit_number"].startswith("MCP-") and ready["layer_uuid"]
            assert await call(_ACTION, {"stage_id": sid}) == ready
            menu.invoke(sid, returned=True)
            circuit = menu.raw.GetObjectUuid(menu.attach(sid))
            verified = await call(_ACTION, {"stage_id": sid, "action": "verify"})
            first_uuid = verified["circuit_uuid"]
            assert verified["status"] == "verified" and first_uuid == circuit
            replay = await call(_ACTION, {"stage_id": sid, "action": "verify"})
            assert replay["status"] == "verified" and replay["circuit_uuid"] == first_uuid
            cleaned = await call(_ACTION, {"stage_id": sid, "action": "cleanup"})
            assert cleaned["status"] == "cleaned" and menu.raw.GetObjectByUuid(circuit)
            final = await call(_ACTION, {"stage_id": sid})
            assert final["status"] == "unknown_stage" and "picker_script" not in final
            assert counts == [1, 0, 1, 1, 1, 0]
            assert len(menu.repaint) == 2
            assert not (menu.home / "connectcad-stages").exists()

            requests = []
            for payload in menu.payloads:
                body, = parse(payload["code"]).body
                assert isinstance(body, Expr) and isinstance(body.value, Call)
                assert isinstance(body.value.func, Name) and body.value.func.id == "_cc_dispatch"
                version, api, runtime_id, home, request = map(literal_eval, body.value.args)
                assert (version, api, runtime_id) == (menu.bridge.BRIDGE_VERSION,
                    menu.bridge.CIRCUIT_API, menu.bridge.RUNTIME_ID)
                assert home == str(menu.home)
                assert not {"libs", "check", "allow_dialogs"} & payload.keys()
                requests.append(request)
            assert requests == [menu.request, *({"op": op, "stage_id": sid}
                                                  for op in ("verify", "verify", "cleanup"))]
            assert [p.get("document") for p in menu.payloads] == [
                {"name": menu.raw.name}, None, None, {"name": menu.raw.name}]

    asyncio.run(scenario())


def test_lost_reply(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home, mode="lost") as client:
            lost = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert lost["status"] == "uncertain"
            assert "settle" in lost["next_step"] and not {"picker_script", "phase"} & lost.keys()
            assert len(menu.payloads) == len(menu.create_args) == 1
        sid = next((menu.home / "connectcad-live").iterdir()).name
        async with stdio(isolated_python, menu.home) as other:
            found = _result(await other.call_tool(_ACTION, {"stage_id": sid}))
            assert found["status"] == "ready"
            repeated = _result(await menu.call(other, _STAGE, _stage_arguments(menu)))
            assert repeated == found and repeated["stage_id"] == sid
            assert len(menu.payloads) == 2 and len(menu.create_args) == 1
            assert not list((menu.home / "results").glob("*.json"))

    asyncio.run(scenario())


def test_two_servers(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home) as one:
            async with stdio(isolated_python, menu.home) as two:
                first = asyncio.create_task(one.call_tool(_STAGE, _stage_arguments(menu)))
                path = await menu.pending()
                busy = _result(await two.call_tool(_STAGE, _stage_arguments(menu)))
                assert busy["status"] == "stage_busy" and "picker_script" not in busy
                assert list(path.parent.glob("*.json")) == [path]
                assert not menu.create_args
                menu.execute_job(path)
                ready = _result(await first)
                duplicate = _result(await menu.call(two, _STAGE, _stage_arguments(menu)))
                assert duplicate == ready and ready["status"] == "ready"
                assert len(menu.create_args) == 1 and len(menu.payloads) == 2

    asyncio.run(scenario())


def test_legacy_home_refuses(isolated_python, menu):
    marker = menu.home / "connectcad-stages" / "protected_jobs" / "stranded"
    marker.parent.mkdir(parents=True)
    marker.write_bytes(b"original stranded marker")
    legacy = marker.parent.parent
    (legacy / "stages.sqlite3").write_bytes(b"original store")
    jobs_dir = menu.home / "jobs"
    jobs_dir.mkdir()
    queued = jobs_dir / "preexisting.json"
    queued.write_text(json.dumps({"code": "vs.CreateWS('legacy', 4, 22)"}))
    result = menu.home / "results" / "preexisting.json"
    result.parent.mkdir()
    result.write_bytes(b"original result")
    original_bytes = {p: p.read_bytes() for p in (marker, legacy / "stages.sqlite3", queued, result)}

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            for name, args in ((_STAGE, _stage_arguments(menu)), (_ACTION, {"stage_id": uuid4().hex})):
                refused = _result(await client.call_tool(name, args))
                assert refused["status"] == "refused" and "legacy" in refused["error"]
                assert "picker_script" not in refused

    asyncio.run(scenario())
    assert menu.run_menu() == 0
    assert set(p for p in menu.home.rglob("*") if p.is_file()) == original_bytes.keys()
    assert {p: p.read_bytes() for p in original_bytes} == original_bytes
    assert not menu.writes


@pytest.mark.parametrize("case", ["missing_injection", "version", "api", "missing_helper",
                                 "stale_runtime", "missing_dispatch", "invalid_dispatch", "setting",
                                 "submitted_home", "submitted_version", "submitted_api", "submitted_runtime",
                                 "late_legacy", "table"])
def test_cached_bridge(tmp_path, isolated_python, menu, monkeypatch, case):
    run = menu.execute_job

    def execute(queued):
        if case == "missing_injection":
            original = menu.bridge._execute
            monkeypatch.setattr(menu.bridge, "_execute", lambda code, vs, libs=(), **opts: original(code, vs, libs))
        elif case == "version":
            monkeypatch.setattr(menu.bridge, "BRIDGE_VERSION", "0.2.1")
        elif case == "api":
            monkeypatch.delattr(menu.bridge, "CIRCUIT_API")
        elif case == "missing_helper":
            monkeypatch.delattr(menu.runtime.state, "runtime_sources")
        elif case == "stale_runtime":
            monkeypatch.setattr(menu.runtime, "RUNTIME_ID", "0" * 64)
        elif case == "missing_dispatch":
            monkeypatch.delattr(menu.runtime, "dispatch")
        elif case == "invalid_dispatch":
            monkeypatch.setattr(menu.runtime, "dispatch", None)
        elif case == "late_legacy":
            original = menu.bridge._run_job

            def changed(*args, **kwargs):
                legacy = menu.home / "connectcad-stages"
                legacy.mkdir()
                (legacy / "preserve").write_bytes(b"legacy arrived after claim")
                return original(*args, **kwargs)

            monkeypatch.setattr(menu.bridge, "_run_job", changed)
        elif case == "setting":
            alternate = tmp_path / "other-home"
            alternate.mkdir()
            # Queue selection and lock see the expected setting. The callable sees the changed setting.
            original = menu.bridge._run_job
            def changed(*args, **kwargs):
                try:
                    (menu.package / "vwmcp_home.txt").write_text(str(alternate) + "\n")
                    return original(*args, **kwargs)
                finally:
                    assert not list(alternate.iterdir())

            monkeypatch.setattr(menu.bridge, "_run_job", changed)
        elif case.startswith("submitted_"):
            data = json.loads(queued.read_text())
            call = parse(data["code"]).body[0].value
            values = list(map(literal_eval, call.args))
            index, violation = {
                "submitted_version": (0, "0.2.1"), "submitted_api": (1, True),
                "submitted_runtime": (2, "0" * 64), "submitted_home": (3, str(tmp_path)),
            }[case]
            assert values[index] != violation or type(values[index]) is not type(violation)
            values[index] = violation
            data["code"] = "_cc_dispatch(" + ", ".join(map(repr, values)) + ")"
            queued.write_text(json.dumps(data))
        else:
            assert menu.bridge.load_tables(menu.raw)["types"]
            (menu.package / "vs_safety.json").write_text("{}")
        run(queued)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            call = asyncio.create_task(client.call_tool(_STAGE, _stage_arguments(menu)))
            execute(await menu.pending())
            reply = await call
            assert reply.is_error
            message = reply.content[0].text.lower()
            if case in ("setting", "submitted_home"):
                assert "home" in message
            else:
                assert "repair" in message and "restart vectorworks" in message
            if case in ("version", "api", "submitted_version", "submitted_api", "submitted_runtime"):
                assert "running bridge capability differs" in message
            assert not menu.writes
            assert not (menu.home / "connectcad-live").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["relative", "symlink", "ancestor"])
def test_bad_home(tmp_path, case, monkeypatch):
    from vwmcp import connectcad_workflow as workflow

    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    home = {"relative": Path("relative"), "symlink": alias, "ancestor": alias / "nested"}[case]

    def unused(*args, **kwargs):
        pytest.fail("An invalid bridge home reached drawing or stage access")

    monkeypatch.setattr(workflow.state, "snapshot", unused)
    bridge = SimpleNamespace(root=home, run=unused)
    message = "absolute path" if case == "relative" else "symbolic link"
    with pytest.raises(ToolError, match=message):
        workflow.stage_circuit(bridge, str(tmp_path / "plot.vwx"), {})
    with pytest.raises(ToolError, match=message):
        workflow.circuit_stage_action(bridge, uuid4().hex)
    assert not list(actual.iterdir())


@pytest.mark.parametrize("case", ["relative_path", "missing_path", "malformed_uuid", "zero_uuid",
                                 "bad_pair", "bad_endpoint", "signal", "nonstring_signal"])
def test_stage_validation(tmp_path, case):
    from vwmcp import connectcad_workflow as workflow

    def unused(*args, **kwargs):
        pytest.fail("Invalid stage request was submitted")

    bridge = SimpleNamespace(root=tmp_path, run=unused)
    drawing = tmp_path / "Valid.vwx"
    drawing.touch()
    document = str(drawing)
    pair = {end: {key: str(uuid4()) for key in ("device_uuid", "socket_uuid")}
            for end in ("source", "destination")}
    signal = "LINE"
    if case == "relative_path":
        document = drawing.name
    elif case == "missing_path":
        drawing.unlink()
    elif case == "malformed_uuid":
        pair["source"]["device_uuid"] = "invalid"
    elif case == "zero_uuid":
        pair["source"]["device_uuid"] = "00000000-0000-0000-0000-000000000000"
    elif case == "bad_pair":
        pair.pop("destination")
    elif case == "bad_endpoint":
        pair["destination"]["unauthorized"] = str(uuid4())
    else:
        signal = "line" if case == "signal" else None
    with pytest.raises(ToolError):
        workflow.stage_circuit(bridge, document, pair, signal)
    assert not (tmp_path / "jobs").exists()


@pytest.mark.parametrize("signal", [None, "HDMI", "LINE"], ids=["default", "HDMI", "LINE"])
def test_stage_signal(isolated_python, menu, signal):
    for endpoint in menu.request["pair"].values():
        socket = menu.raw.GetObjectByUuid(endpoint["socket_uuid"])
        menu.raw.fields(socket)["signal"] = signal or "???"
    arguments = _stage_arguments(menu)
    if signal is None:
        arguments.pop("signal")
    else:
        arguments["signal"] = signal

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            result = _result(await menu.call(client, _STAGE, arguments))
            assert result["status"] == "ready" and result["signal"] == (signal or "???")
            assert menu.raw.formula[3][2] == result["signal"]

    asyncio.run(scenario())


def test_picker_busy_status_stays_local(isolated_python, menu):
    from vwmcp import queue_guard

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            sid = ready["stage_id"]
            menu.invoke(sid)
            with queue_guard.jobs(menu.home, exclusive=True):
                before = menu.record(sid)
                status = _result(await client.call_tool(_ACTION, {"stage_id": sid}))
                assert status["status"] == "invoking" and "picker_script" not in status
                busy = _result(await client.call_tool(_ACTION, {"stage_id": sid, "action": "verify"}))
                assert busy["status"] == "stage_busy" and "picker_script" not in busy
                assert menu.record(sid) == before
            assert len(menu.payloads) == 1
            assert not list((menu.home / "jobs").iterdir())

    asyncio.run(scenario())


def test_transport_error(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home, mode="transport") as client:
            reply = await client.call_tool(_STAGE, _stage_arguments(menu))
            assert reply.is_error and "fake transport refused send" in reply.content[0].text
            assert len(list((menu.home / "jobs").glob("*.cancelled"))) == 1
            assert not menu.create_args and not (menu.home / "connectcad-live").exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("action", ["stage", "cleanup"])
def test_wrong_document_is_known_no_run(isolated_python, menu, action):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            arguments = _stage_arguments(menu)
            name = _STAGE
            if action == "cleanup":
                ready = _result(await menu.call(client, name, arguments))
                name, arguments = _ACTION, {"stage_id": ready["stage_id"], "action": action}
            before = list(menu.writes)
            menu.raw.GetFName = lambda: "Wrong.vwx"
            refused = _result(await menu.call(client, name, arguments))
            assert refused["status"] == "refused" and "nothing was run" in refused["error"].lower()
            assert "picker_script" not in refused and menu.writes == before

    asyncio.run(scenario())


def test_replay_wrong_document_blocks_cleanup(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            sid = ready["stage_id"]
            args = {"stage_id": sid, "action": "verify"}
            menu.invoke(sid, returned=True)
            circuit = menu.raw.GetObjectUuid(menu.attach(sid))
            verified = _result(await menu.call(client, _ACTION, args))
            assert verified["status"] == "verified" and verified["circuit_uuid"] == circuit
            history = _result(await client.call_tool(_ACTION, {"stage_id": sid}))
            assert history["historical_circuit_uuid"] == circuit and "circuit_uuid" not in history
            get_name = menu.raw.GetFName
            observed = []
            def wrong():
                observed.append(menu.record(sid)["phase"])
                return "Wrong.vwx"
            menu.raw.GetFName = wrong
            failed = _result(await menu.call(client, _ACTION, args))
            assert failed["status"] == "unresolved" and observed == ["checking"]
            assert "Wrong.vwx" in failed["error"]
            assert failed["historical_circuit_uuid"] == circuit and "circuit_uuid" not in failed
            menu.raw.GetFName = get_name
            historical = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert historical["status"] == "unresolved"
            assert historical["error"] == failed["error"]
            assert historical["historical_circuit_uuid"] == circuit and "picker_script" not in historical
            refused = _result(await menu.call(client, _ACTION, dict(args, action="cleanup")))
            assert refused["status"] == "refused" and refused["phase"] == "unresolved"
            assert "picker_script" not in refused
            assert menu.raw.GetObjectByUuid(ready["worksheet_uuid"]) and menu.deleted == []

    asyncio.run(scenario())


def test_same_title_wrong_path_refuses(tmp_path, isolated_python, menu):
    alternate = tmp_path / "alternate"
    alternate.mkdir()
    (alternate / menu.raw.name).touch()
    menu.raw.GetFPathName = lambda: str(alternate)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            refused = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert refused["status"] == "refused" and "saved drawing path" in refused["error"]
            assert menu.payloads[0]["document"] == {"name": menu.raw.name}
            assert "picker_script" not in refused and not menu.create_args

    asyncio.run(scenario())


def test_locked_diagnostics_report_known_phase(isolated_python, menu, monkeypatch):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            args = _stage_arguments(menu)
            ready = _result(await menu.call(client, _STAGE, args))
            sid = ready["stage_id"]
            conflict = _result(await menu.call(client, _STAGE, {**args, "signal": "HDMI"}))
            assert conflict["status"] == "stage_busy" and conflict["phase"] == "ready"
            assert conflict["stage_id"] == sid and "picker_script" not in conflict
            refused = _result(await menu.call(client, _ACTION, {"stage_id": sid, "action": "verify"}))
            assert refused["status"] == "refused" and refused["phase"] == "ready"
            assert refused["stage_id"] == sid and "picker_script" not in refused

            def fail_retire(*args, **kwargs):
                raise OSError("fake final stage retirement failure")

            monkeypatch.setattr(menu.state, "retire", fail_retire)
            incomplete = _result(await menu.call(client, _ACTION, {"stage_id": sid, "action": "cleanup"}))
            assert incomplete["status"] == "incomplete" and incomplete["stage_id"] == sid
            assert "fake final stage retirement failure" in incomplete["error"]
            assert not {"picker_script", "phase"} & incomplete.keys()
            assert menu.record(sid)["phase"] == "cleaning" and len(menu.deleted) == 1

    asyncio.run(scenario())


def test_invalid_snapshot_refuses_locally(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            stage_id = ready["stage_id"]
            stage_file = Path(ready["picker_script"]).with_name("stage.json")
            contents = json.loads(stage_file.read_text())
            contents["signal"] = None
            stage_file.write_text(json.dumps(contents))
            invalid_bytes = stage_file.read_bytes()
            for action in ("status", "verify", "cleanup"):
                invalid = _result(await client.call_tool(_ACTION, {"stage_id": stage_id, "action": action}))
                assert invalid["status"] == "invalid" and "signal" in invalid["error"].lower()
                assert "picker_script" not in invalid and stage_file.read_bytes() == invalid_bytes
            assert len(menu.payloads) == 1 and not list((menu.home / "jobs").iterdir())

    asyncio.run(scenario())


@pytest.mark.parametrize("option", ["unchecked", "dialogs", "libs"])
def test_dispatch_injection_only_checked_jobs(isolated_python, menu, option):
    consume = menu.execute_job

    def edit(queued):
        data = json.loads(queued.read_text())
        if option == "unchecked":
            data["check"] = False
        elif option == "dialogs":
            data["allow_dialogs"] = True
        else:
            source = b"safe_lib_loaded = True\n"
            library = menu.home / "test-lib.py"
            library.write_bytes(source)
            data["libs"] = [{"name": "safelib", "sha": hashlib.sha256(source).hexdigest(),
                             "path": str(library)}]
        queued.write_text(json.dumps(data))
        consume(queued)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            request = asyncio.create_task(client.call_tool(_STAGE, _stage_arguments(menu)))
            edit(await menu.pending())
            reply = await request
            assert reply.is_error and "lacks ConnectCAD dispatch" in reply.content[0].text
            assert not menu.create_args and not (menu.home / "connectcad-live").exists()

    asyncio.run(scenario())


def test_ambiguous_reply(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home, mode="bad_reply") as client:
            reply = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert reply["status"] == "uncertain" and "unrecognized" in reply["error"]
            assert not {"picker_script", "phase"} & reply.keys()
            assert len(menu.create_args) == len(menu.payloads) == 1

    asyncio.run(scenario())


def test_serializes_document_literals(isolated_python, menu):
    old_path = menu.raw.path
    menu.raw.path = old_path.with_name("quote ' \" réseau.vwx")
    old_path.rename(menu.raw.path)
    menu.raw.name = menu.raw.path.name
    menu.request["document"] = {"name": menu.raw.name, "path": str(menu.raw.path)}

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            staged = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert staged["status"] == "ready" and staged["document_path"] == str(menu.raw.path)

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["envelope", "wrong_job", "partial_ready", "wrong_op",
                                 "wrong_stage", "wrong_script", "damaged_script",
                                 "phase", "drawing", "pair", "signal", "missing_pins", "bad_error",
                                 "bad_version", "bad_flag"])
def test_untrusted_stage_success(isolated_python, menu, monkeypatch, case):
    write = menu.bridge._write_json_atomic

    def altered(path, response):
        if case == "envelope":
            response = []
        elif case == "wrong_job":
            response["id"] = "foreign-job"
        elif case == "bad_error":
            response.update(ok=False, value=None, error=42)
        elif case == "bad_version":
            response["bridge_version"] = "0.0.0"
        elif case == "bad_flag":
            response["ok"] = 1
        elif case == "partial_ready":
            response["value"] = {"status": "ready"}
        elif case == "wrong_op":
            response["value"]["status"] = "cleaned"
        elif case == "wrong_stage":
            response["value"]["stage_id"] = uuid4().hex
        elif case == "wrong_script":
            response["value"]["picker_script"] = str(menu.home / "absent.py")
        elif case == "damaged_script":
            Path(response["value"]["picker_script"]).write_text("replaced on disk")
        elif case == "phase":
            response["value"]["phase"] = "cleaning"
        elif case == "drawing":
            response["value"]["document_path"] = str(menu.home / menu.raw.name)
        elif case == "pair":
            response["value"]["source"]["device_uuid"] = str(uuid4())
        elif case == "signal":
            response["value"]["signal"] = "HDMI"
        elif case == "missing_pins":
            response["value"].pop("layer_uuid")
        write(path, response)

    monkeypatch.setattr(menu.bridge, "_write_json_atomic", altered)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            outcome = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert outcome["status"] == "uncertain" and "picker_script" not in outcome
            if case in ("envelope", "wrong_job", "bad_error", "bad_flag"):
                assert "invalid envelope" in outcome["error"]
            assert len(menu.payloads) == len(menu.create_args) == 1
        assert len(list((menu.home / "connectcad-live").iterdir())) == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["verify_id", "verify_uuid", "verify_status", "verify_error",
                                 "cleanup_id", "cleanup_pins", "cleanup_phase"])
def test_untrusted_action_success(isolated_python, menu, monkeypatch, case):
    write = menu.bridge._write_json_atomic

    def altered(path, response):
        if case.endswith("_id"):
            foreign = uuid4().hex
            response["value"].update(stage_id=foreign, worksheet_name="MCP ConnectCAD " + foreign,
                                     circuit_number="MCP-" + foreign[:16].upper())
        elif case == "verify_uuid":
            response["value"]["circuit_uuid"] = str(uuid4())
        elif case == "verify_status":
            response["value"].update(status="ready", phase="ready")
            response["value"].pop("circuit_uuid")
        elif case == "verify_error":
            response["value"]["error"] = "verification also reports a failure"
        elif case == "cleanup_pins":
            response["value"].pop("worksheet_uuid")
        elif case == "cleanup_phase":
            response["value"]["phase"] = "ready"
        write(path, response)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            sid = ready["stage_id"]
            operation = case.split("_")[0]
            if operation == "verify":
                menu.invoke(sid, returned=True)
                menu.attach(sid)
            monkeypatch.setattr(menu.bridge, "_write_json_atomic", altered)
            outcome = _result(await menu.call(client, _ACTION, {"stage_id": sid, "action": operation}))
            assert outcome["status"] == "uncertain" and "picker_script" not in outcome
            assert outcome["stage_id"] == sid and len(menu.payloads) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("pin", ["drawing", "signal", "pair"])
def test_stage_reply_binds_request(menu, tmp_path, pin):
    from vwmcp import app, connectcad_workflow

    sid = menu.stage()
    original = menu.state.view(menu.home, menu.record(sid))
    args = _stage_arguments(menu)
    if pin == "drawing":
        alternate = tmp_path / "separate"
        alternate.mkdir()
        alternate = alternate / menu.raw.name
        alternate.touch()
        args["document_path"] = str(alternate)
    elif pin == "signal":
        args["signal"] = "HDMI"
    else:
        args["source_socket_uuid"] = str(uuid4())
    calls = []

    def staged(code, **kwargs):
        calls.append(code)
        return {"ok": True, "bridge_version": app.EXPECTED_BRIDGE_VERSION, "value": original}

    bridge = SimpleNamespace(root=menu.home, run=staged)
    pair = {end: {key: args[f"{end}_{key}"] for key in ("device_uuid", "socket_uuid")}
            for end in ("source", "destination")}
    reply = connectcad_workflow.stage_circuit(bridge, args["document_path"], pair, args["signal"])
    assert reply["status"] == "uncertain" and "requested drawing, signal and pair" in reply["error"]
    assert "picker_script" not in reply and len(calls) == 1


@pytest.mark.parametrize("case", ["success_error", "success_wrong_document", "success_never_ran",
                                 "failed_with_value", "wrong_document_without_no_run", "nonboolean_no_run"])
def test_contradictory_circuit_envelope(isolated_python, menu, monkeypatch, case):
    write = menu.bridge._write_json_atomic
    wrong_document = "WrongDocument: fake contradictory reply"

    def altered(path, response):
        assert response["ok"] is True and response["error"] is None
        assert response["value"]["status"] == "ready"
        if case == "success_error":
            response["error"] = "also reported failure"
        elif case == "success_wrong_document":
            response["error"] = wrong_document
        elif case == "success_never_ran":
            response["never_ran"] = True
        elif case == "failed_with_value":
            response.update(ok=False, error=wrong_document, never_ran=True)
        elif case == "wrong_document_without_no_run":
            response.update(ok=False, value=None, error=wrong_document, never_ran=False)
        elif case == "nonboolean_no_run":
            response.update(ok=False, value=None, error="execution result unclear", never_ran=1)
        write(path, response)

    monkeypatch.setattr(menu.bridge, "_write_json_atomic", altered)

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            result = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert result["status"] == "uncertain" and "picker_script" not in result
            assert "invalid envelope" in result["error"]

    asyncio.run(scenario())
    assert len(menu.create_args) == len(menu.payloads) == 1
    sid = next((menu.home / "connectcad-live").iterdir()).name
    assert menu.record(sid)["phase"] == "ready"


def test_failed_cleanup_cannot_report_retirement(isolated_python, menu, monkeypatch):
    write = menu.bridge._write_json_atomic

    def changed_status(path, response):
        assert response["ok"] is True and response["value"]["status"] == "incomplete"
        assert "failed to finish retirement" in response["value"]["error"]
        response["value"]["status"] = "cleaned"
        write(path, response)

    def fail_retirement(*args, **kwargs):
        raise OSError("failed to finish retirement")

    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            sid = ready["stage_id"]
            monkeypatch.setattr(menu.state, "retire", fail_retirement)
            monkeypatch.setattr(menu.bridge, "_write_json_atomic", changed_status)
            result = _result(await menu.call(client, _ACTION, {"stage_id": sid, "action": "cleanup"}))
            assert result["status"] == "uncertain" and result["stage_id"] == sid
            assert not {"picker_script", "phase"} & result.keys()
            assert menu.record(sid)["phase"] == "cleaning" and len(menu.deleted) == 1
            assert len(menu.payloads) == 2

    asyncio.run(scenario())


def test_replay_drift_preserves_error_and_history(isolated_python, menu):
    async def scenario():
        async with stdio(isolated_python, menu.home) as client:
            ready = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            sid = ready["stage_id"]
            args = {"stage_id": sid, "action": "verify"}
            menu.invoke(sid, returned=True)
            handle = menu.attach(sid)
            circuit = menu.raw.GetObjectUuid(handle)
            verified = _result(await menu.call(client, _ACTION, args))
            assert verified["status"] == "verified" and verified["circuit_uuid"] == circuit

            menu.raw.fields(handle)["Signal"] = "HDMI"
            drift = _result(await menu.call(client, _ACTION, args))
            assert drift["status"] == "drift" and "Signal" in drift["error"]
            assert drift["historical_circuit_uuid"] == circuit and "circuit_uuid" not in drift
            historical = _result(await menu.call(client, _STAGE, _stage_arguments(menu)))
            assert historical == drift and "picker_script" not in historical

    asyncio.run(scenario())
