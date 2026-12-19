"""Exercise the generated launcher with a staged plug-in and a synthetic drawing."""

import importlib
import io
import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import BRIDGE_SOURCE, HOST_SOURCE
from test_cc_runtime import embedded, job, switch_active_for_census
from test_bridge import read_result, write_job
from vwmcp import app, calls
from vwmcp.client import Bridge
from vwmcp.journal import Journal
from vwmcp.tools.generic import vw_exec_python


@pytest.fixture
def picker(job, monkeypatch):
    guard = importlib.import_module(job.name + ".queue_guard")
    monkeypatch.setattr(guard, "on_mac", lambda: True)
    (job.home / "jobs").mkdir()
    (job.package / "vwmcp_home.txt").write_text(str(job.home) + "\n", encoding="utf-8")
    sid = job.stage()
    path = job.home / "connectcad-live" / sid / "picker.py"
    alerts, menus = [], []
    job.raw.AlrtDialog = alerts.append
    job.raw.DoMenuTextByName = lambda *args: menus.append(args)
    return SimpleNamespace(**vars(job), guard=guard, sid=sid, path=path, alerts=alerts, menus=menus)


def test_native_only(picker, monkeypatch):
    p = picker
    monkeypatch.setattr(p.bridge, "load_tables", lambda _vs: p.tables)
    monkeypatch.setitem(sys.modules, "vs", p.raw)
    for_each = p.raw.ForEachObject
    p.raw.ForEachObject = lambda fn, criteria: (
        [fn(h) for h in p.raw.expanded] if criteria == "(ALL)" else for_each(fn, criteria))
    code = p.path.read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="Run Script"):
        p.bridge._run_job({"code": code}, {}, io.StringIO(), p.raw)

    wrapped = "import runpy; runpy.run_path(%r)" % str(p.path)
    write_job(p.home, "raw", wrapped, check=False)
    assert p.bridge.run_pending(p.home, vs_module=p.raw) == 1
    raw = read_result(p.home, "raw")
    assert raw["ok"] is False and "Run Script" in raw["error"]

    def run():
        assert p.bridge.run_pending(p.home, vs_module=p.raw) == 1

    client = Bridge(root=p.home, trigger=run, timeout=2)
    monkeypatch.setattr(app, "get_bridge", lambda: client)
    monkeypatch.setattr(app, "get_journal", lambda: Journal(p.home / "journal.jsonl"))
    tracked = calls.call_result(client, "exec_tracked", code=wrapped)
    assert tracked["ok"] and "Run Script" in tracked["value"]["error"]
    public_tracked = vw_exec_python(path=str(p.path), lint=False)
    assert not public_tracked["ok"] and "Run Script" in public_tracked["error"]
    assert p.alerts == p.menus == []
    assert p.record(p.sid)["phase"] == "ready"


@pytest.mark.parametrize("route", ("marker", "checked", "checked_module", "bridge_frame", "user_frame"))
def test_guard_before_loading_or_alert(picker, monkeypatch, route):
    p = picker
    monkeypatch.setitem(sys.modules, "vs", p.raw)
    code = p.path.read_text(encoding="utf-8")
    # Deliberately break package admission. A late guard would try to alert.
    (p.package / "__init__.py").unlink()
    caller = {"runpy": runpy, "path": str(p.path)}
    if route == "marker":
        monkeypatch.setattr(sys, "_vwmcp_bridge_execution", True, raising=False)
    if route in ("checked", "checked_module"):
        class NestedProxy(p.bridge.CheckedVS):
            pass

        proxy = NestedProxy(p.raw, p.tables)
        if route == "checked":
            caller["vs"] = proxy
        else:
            monkeypatch.setitem(sys.modules, "vs", proxy)
    if route in ("bridge_frame", "user_frame"):
        caller["__name__"] = "__vwmcp__" if route == "bridge_frame" else "__vwmcp_user__"
    with pytest.raises(RuntimeError, match="Run Script"):
        exec("runpy.run_path(path)", caller)
    assert p.alerts == p.menus == []
    assert code and p.record(p.sid)["phase"] == "ready"


@pytest.fixture
def native(picker, monkeypatch):
    p = picker
    # Model Vectorworks' process with no checkout package in the import cache.
    for key in tuple(sys.modules):
        if key == "vwmcp_bridge" or key == "vwmcp" or key.startswith("vwmcp."):
            monkeypatch.delitem(sys.modules, key)
    return p


def test_picker_refuses_census_on_other_layer(native, monkeypatch):
    p = native
    record = p.path.with_name("stage.json")
    before = record.read_bytes(), p.path.read_bytes(), list(p.writes)
    reads, expected = switch_active_for_census(p, monkeypatch)
    with pytest.raises(p.drawing.Unreadable, match="pinned design layer"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert reads == expected
    assert p.menus == []
    assert (record.read_bytes(), p.path.read_bytes(), p.writes) == before


def test_picker_exclusion(native):
    p = native
    during = []

    def menu(*args):
        p.menus.append(args)
        with pytest.raises(p.guard.QueueBusy):
            with p.guard.jobs(p.home, create=False):
                pytest.fail("a sender acquired jobs during the menu")
        with pytest.raises(p.state.StateBusy):
            with p.state.locked(p.home):
                pytest.fail("a second writer acquired stage during the menu")
        during.append((p.record(p.sid)["phase"], "jobs busy", "stage busy"))

    p.raw.DoMenuTextByName = menu
    p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    during_menu, = during
    after_return = p.record(p.sid)["phase"]
    assert during_menu == ("invoking", "jobs busy", "stage busy") and after_return == "returned"
    assert p.record(p.sid)["returned"]
    assert p.menus == [("Make Connections from List", 0)]
    with p.guard.jobs(p.home, exclusive=True, create=False), p.state.locked(p.home):
        pass


@pytest.mark.parametrize(("cut", "phase", "calls"), (
    ("before-consume", "ready", 0), ("after-consume", "invoking", 0),
    ("menu", "invoking", 1), ("before-complete", "invoking", 1),
    ("after-complete", "returned", 1),
))
def test_consumption_cuts(native, monkeypatch, cut, phase, calls):
    p = native
    save = p.state.save

    def save_with_cut(root, record, **kwargs):
        operation = {"invoking": "consume", "returned": "complete"}[record["phase"]]
        if cut == "before-" + operation:
            raise OSError(cut)
        save(root, record, **kwargs)
        if cut == "after-" + operation:
            raise OSError(cut)

    def menu(*args):
        p.menus.append(args)
        if cut == "menu":
            raise OSError(cut)

    monkeypatch.setattr(p.state, "save", save_with_cut)
    p.raw.DoMenuTextByName = menu
    with pytest.raises(Exception, match="uncertain"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.record(p.sid)["phase"] == phase
    assert p.record(p.sid)["returned"] is (phase == "returned")
    assert len(p.menus) == calls
    with p.guard.jobs(p.home, exclusive=True, create=False), p.state.locked(p.home):
        pass
    if phase != "ready":
        with pytest.raises(Exception, match="ready"):
            p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
        assert len(p.menus) == calls


@pytest.mark.parametrize(("case", "reason"), (
    ("legacy", "legacy"), ("queue", "queue is busy"), ("abandoned", "queue is busy"),
    ("home", "home"), ("jobs_locked", "queue is busy"), ("stage_locked", "stage"),
    ("script", "script"), ("build", "tested macOS"), ("platform", "tested macOS"),
    ("picker_platform", "tested macOS"),
    ("worksheet", "Worksheet cell"), ("signal", "signal"), ("pair", "pair"),
    ("baseline", "baseline"), ("occupancy", "endpoint"), ("number", "number"),
    ("menu", "command"), ("stale", "Unknown stage"), ("empty_sibling", "record is missing"),
    ("reason", "Unexpected stage reason"),
))
def test_launch_preserves_ready_on_refusal(native, monkeypatch, case, reason):
    from contextlib import ExitStack

    p = native
    sid = p.sid
    original = p.record(sid)
    packet = p.path.read_bytes()
    record_path = p.path.with_name("stage.json")
    record_packet = record_path.read_bytes()
    if case in ("queue", "abandoned"):
        monkeypatch.setattr(p.drawing, "preflight_picker",
                            lambda *_: pytest.fail("drawing preflight ran with a busy queue"))
    with ExitStack() as locks:
        if case == "legacy":
            (p.home / "connectcad-stages").mkdir()
        elif case == "queue":
            (p.home / "jobs" / "pending.json").touch()
        elif case == "abandoned":
            (p.home / "results").mkdir()
            (p.home / "results" / "abandoned.tmp").touch()
        elif case == "home":
            (p.package / "vwmcp_home.txt").write_text(str(p.home / "wrong"), encoding="utf-8")
        elif case == "jobs_locked":
            locks.enter_context(p.guard.jobs(p.home, create=False))
        elif case == "stage_locked":
            locks.enter_context(p.state.locked(p.home))
        elif case == "script":
            p.path.write_bytes(packet + b"# changed\n")
        elif case == "build":
            p.raw.version = (31, 7, 0, 1, 879358)
        elif case == "platform":
            monkeypatch.setattr(p.drawing, "sys", SimpleNamespace(platform="linux"))
        elif case == "picker_platform":
            monkeypatch.setattr(p.guard, "on_mac", lambda: False)
        elif case == "worksheet":
            p.raw.display[1][-1] = "changed"
        elif case in ("signal", "pair"):
            fields = p.raw.fields(p.raw.GetObjectByUuid(original["source"]["socket_uuid"]))
            fields.update({"signal": "HDMI"} if case == "signal" else {"name": "Renamed"})
        elif case == "baseline":
            p.raw.circuit({"Number": "extra"}, layer=p.raw.active)
        elif case in ("occupancy", "number"):
            fields = p.raw.fields(p.original)
            fields.update({"Src_Dev_Name": original["source"]["device"],
                           "Src_Skt_Name": original["source"]["socket"]} if case == "occupancy"
                          else {"Number": original["circuit_number"]})
        elif case == "menu":
            p.raw.DoMenuTextByName = None
        elif case == "stale":
            sid = "54640024a5204b6cafdc03e132e47119"
        elif case == "empty_sibling":
            sibling = p.path.parent.parent / "54640024a5204b6cafdc03e132e47119"
            sibling.mkdir(mode=0o700)
        elif case == "reason":
            record_path.write_text(json.dumps(dict(original, error="invocation failed")),
                                   encoding="utf-8")
        with pytest.raises(Exception, match=reason):
            p.runtime.launch(p.raw, p.bridge, p.home, sid)
    assert p.menus == []
    if case == "script":
        p.path.write_bytes(packet)
    if case == "reason":
        assert json.loads(record_path.read_bytes())["error"] == "invocation failed"
        record_path.write_bytes(record_packet)
    assert p.record(p.sid) == original


# Execute in a fresh interpreter, retaining the test runner observer at startup.
_NATIVE_PROGRAM = r"""
import ast
import importlib
import importlib.util
import json
import os
import runpy
import sys
import sysconfig
from pathlib import Path

package, script, fixture_source = (Path(arg) for arg in sys.argv[1:4])
mode, raw_data = sys.argv[4], json.loads(sys.argv[5])
stdlib = Path(sysconfig.get_path("stdlib")).resolve()
sys.path[:] = [p for p in sys.path if p and
               (Path(p).resolve() in (stdlib, stdlib / "lib-dynload"))]
assert all(Path(p).resolve() != package.parent for p in sys.path)
assert not any(name == "vwmcp" or name.startswith("vwmcp.") for name in sys.modules)
if mode == "shadow":
    sys.path.insert(0, str(script.parent))
if mode == "foreign_loaded":
    from types import ModuleType
    shadow = ModuleType("vwmcp")
    shadow.__file__ = str(script.parent / "vwmcp" / "__init__.py")
    sys.modules["vwmcp"] = shadow

def load(name, filename, locations=None):
    spec = importlib.util.spec_from_file_location(name, filename, submodule_search_locations=locations)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

warm = None
if mode in ("bridge", "helper", "retained", "late", "top_level", "runtime_binding", "drawing_binding"):
    if mode == "top_level":
        warm = load("vwmcp_bridge", package / "vwmcp_bridge.py")
    else:
        menu = load("vwmcp", package / "__init__.py", [str(package)])
        stem = {"helper": "cc_drawing", "retained": "cc_drawing",
                "runtime_binding": "cc_drawing", "drawing_binding": "cc_state"}.get(mode, "vwmcp_bridge")
        warm = importlib.import_module("vwmcp." + stem)
        assert Path(warm.__file__) == package / (stem + ".py")
        if mode == "retained":
            sys.modules.pop(warm.__name__)
            assert getattr(menu, stem) is warm
    if mode in ("runtime_binding", "drawing_binding"):
        runtime = importlib.import_module("vwmcp.cc_runtime")
        owner, attribute = ((runtime, "drawing") if mode == "runtime_binding"
                            else (runtime.drawing, "cc_state"))
        assert getattr(owner, attribute) is warm
        sys.modules.pop(warm.__name__)
        delattr(menu, stem)
        fresh = importlib.import_module(warm.__name__)
        assert fresh is not warm and fresh.__file__ == warm.__file__
    if mode != "late":
        warm.RUNTIME_ID = "a" * 64

tree = ast.parse(fixture_source.read_bytes())
drawing, = [node for node in tree.body if isinstance(node, ast.ClassDef)
            and node.name == "FakeConnectCADDrawing"]
exec(compile(ast.Module(body=[drawing], type_ignores=[]), str(fixture_source), "exec"))
raw = FakeConnectCADDrawing(Path(raw_data["drawing"]))
raw.device("Source", "Out", "OUT")
raw.device("Destination", "In", "IN", device_type="VideoDA")
raw.circuit({"Number": "existing", "Src_Dev_Name": "Other", "Src_Skt_Name": "Out",
             "Dst_Dev_Name": "Another", "Dst_Skt_Name": "In"}, layer=raw.active)
raw.worksheet(raw_data["name"], raw_data["matrix"])
calls, alerts, launches = [], [], []
def alert(message):
    alerts.append(message)
    if mode == "broken_alert":
        raise OSError("alert unavailable")
raw.AlrtDialog = alert
def menu(*args):
    calls.append(args)
    if mode == "menu-exception":
        raise OSError("menu failed after entry")
    if mode == "process-in-menu":
        print(json.dumps(calls), flush=True)
        os._exit(73)
raw.DoMenuTextByName = menu
sys.modules["vs"] = raw

def trace(frame, event, _):
    if event == "call" and frame.f_code.co_name == "launch":
        if frame.f_code.co_filename == str(package / "cc_runtime.py"):
            assert frame.f_globals["__name__"].startswith("_vwmcp_picker_")
            helper = frame.f_globals["drawing"]
            assert Path(helper.__file__) == package / "cc_drawing.py"
            launches.append(True)
            if mode == "late":
                warm.RUNTIME_ID = "a" * 64
            if mode in ("process-consumed", "process-completed"):
                state = frame.f_globals["state"]
                atomic = state._atomic
                phase = b'"phase": "invoking"' if mode == "process-consumed" else b'"phase": "returned"'

                def interrupted(root, fd, sid, stage, name, data, files):
                    if phase not in data:
                        return atomic(root, fd, sid, stage, name, data, files)
                    replace = os.replace

                    def replaced(*args, **kwargs):
                        replace(*args, **kwargs)
                        assert phase in (root / sid / "stage.json").read_bytes()
                        print(json.dumps(calls), flush=True)
                        os._exit(73)

                    os.replace = replaced
                    try:
                        atomic(root, fd, sid, stage, name, data, files)
                    finally:
                        os.replace = replace

                state._atomic = interrupted
    return None

host = sys.platform
sys.platform = "darwin"
sys.settrace(trace)
failed = None
try:
    runpy.run_path(str(script))
    if mode == "twice":
        runpy.run_path(str(script))
except OSError as exc:
    if mode != "broken_alert":
        raise
    failed = str(exc)
finally:
    sys.settrace(None)
    sys.platform = host
assert not getattr(sys, "initializer_ran", False)
assert not any(name.startswith("_vwmcp_picker_") for name in sys.modules)
if warm is not None:
    if mode == "retained":
        assert sys.modules["vwmcp"].cc_drawing is warm and warm.__name__ not in sys.modules
    elif mode in ("runtime_binding", "drawing_binding"):
        assert getattr(owner, attribute) is warm
        assert sys.modules[warm.__name__] is fresh and fresh.RUNTIME_ID != warm.RUNTIME_ID
    else:
        assert sys.modules[warm.__name__] is warm
    assert warm.RUNTIME_ID == "a" * 64
elif mode != "foreign_loaded":
    assert not any(name == "vwmcp" or name.startswith("vwmcp.") for name in sys.modules)
print(json.dumps({"calls": calls, "alerts": alerts, "launches": launches, "error": failed}))
"""


def _native_process(picker, isolated_python, script, mode, *, exit_code=0):
    _, env = isolated_python
    drawing = {"drawing": str(picker.raw.path),
               "name": picker.record(picker.sid)["worksheet_name"],
               "matrix": picker.raw.formula}
    fake_source = Path(__file__).resolve().with_name("conftest.py")
    process = subprocess.run(
        [sys.executable, "-B", "-c", _NATIVE_PROGRAM, str(picker.package), str(script),
         str(fake_source), mode, json.dumps(drawing)], env=env, cwd=script.parent,
        capture_output=True, text=True, timeout=10,
    )
    assert process.returncode == exit_code, process.stdout + process.stderr
    return json.loads(process.stdout)


def test_visible_refusal(picker, isolated_python, tmp_path):
    p = picker
    outside = tmp_path / "Scripts with zwü̈  spaces"
    outside.mkdir()
    copy = outside / "copied.py"
    copy.write_bytes(p.path.read_bytes())
    result = _native_process(p, isolated_python, copy, "twice")
    refused_alerts = result["alerts"]
    calls_after_two_runs = [tuple(call) for call in result["calls"]]
    assert refused_alerts and calls_after_two_runs == [("Make Connections from List", 0)]
    assert "ready" in refused_alerts[0]
    assert result["launches"] == [True, True]
    assert p.record(p.sid)["phase"] == "returned"


def test_visible_uncertainty_after_native_menu_exception(picker, isolated_python):
    p = picker
    result = _native_process(p, isolated_python, p.path, "menu-exception")
    assert result["calls"] == [["Make Connections from List", 0]]
    alert, = result["alerts"]
    assert alert.startswith("The picker outcome is uncertain.")
    assert "menu failed after entry" in alert
    assert p.record(p.sid)["phase"] == "invoking"
    rerun = _native_process(p, isolated_python, p.path, "menu-exception")
    assert rerun["calls"] == []
    assert rerun["alerts"][0].startswith("ConnectCAD picker refused: The stage is no longer ready")


def test_copied_script_after_cleanup(picker, isolated_python, tmp_path):
    p = picker
    copy = tmp_path / "copy.py"
    copy.write_bytes(p.path.read_bytes())
    observed = {"worksheet_name": p.record(p.sid)["worksheet_name"]}
    assert p.run("cleanup", p.sid)["status"] == "cleaned"
    p.record = lambda _sid: observed
    result = _native_process(p, isolated_python, copy, "cold")
    assert result["calls"] == []
    assert "Unknown stage" in result["alerts"][0] and result["launches"] == [True]


@pytest.mark.parametrize("mode", ("changed", "linked", "missing", "path", "disk", "shadow",
                                  "foreign_loaded", "bridge", "helper", "retained", "late", "top_level",
                                  "broken_alert", "initializer_bytecode", "runtime_binding", "drawing_binding",
                                  "launcher_api", "launcher_version"))
def test_cold_loader(picker, isolated_python, tmp_path, mode):
    p = picker
    outside = tmp_path / "separate scripts"
    outside.mkdir()
    copy = outside / "picker.py"
    copy.write_bytes(p.path.read_bytes())
    initializer = p.package / "__init__.py"
    if mode in ("changed", "broken_alert"):
        initializer.write_text("import sys\nsys.initializer_ran = True\n", encoding="utf-8")
    elif mode == "linked":
        clean = outside / "initializer.txt"
        clean.write_bytes(initializer.read_bytes())
        initializer.unlink()
        initializer.symlink_to(clean)
    elif mode == "missing":
        initializer.unlink()
    elif mode == "path":
        p.package.rename(p.package.with_name("renamed"))
    elif mode == "disk":
        edited = p.package / "cc_drawing.py"
        edited.write_bytes(edited.read_bytes() + b"\n")
    elif mode in ("shadow", "foreign_loaded"):
        shadow = outside / "vwmcp"
        shadow.mkdir()
        (shadow / "__init__.py").write_text(
            "import sys\nsys.initializer_ran = True\n", encoding="utf-8")
    elif mode in ("launcher_api", "launcher_version"):
        code = copy.read_bytes()
        expected = b", '0.3.0', 1)\n"
        assert code.endswith(expected)
        replacement = b", '0.3.0', 2)\n" if mode == "launcher_api" else b", '0.2.1', 1)\n"
        copy.write_bytes(code[:-len(expected)] + replacement)
    elif mode == "initializer_bytecode":
        import os
        import py_compile
        inert = initializer.read_bytes()
        poison = b"import sys;sys.initializer_ran=True\n"
        times = initializer.stat()
        initializer.write_bytes(poison.ljust(len(inert), b" "))
        os.utime(initializer, ns=(times.st_atime_ns, times.st_mtime_ns))
        py_compile.compile(str(initializer), doraise=True,
                           invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
        initializer.write_bytes(inert)
        os.utime(initializer, ns=(times.st_atime_ns, times.st_mtime_ns))

    result = _native_process(p, isolated_python, copy, mode)
    if mode in ("shadow", "initializer_bytecode"):
        assert result["calls"] == [["Make Connections from List", 0]] and result["alerts"] == []
        assert result["launches"] == [True]
    else:
        assert result["calls"] == [] and len(result["alerts"]) == 1
        assert "restart vectorworks" in result["alerts"][0].lower()
        assert result["launches"] == ([True] if mode == "late" else [])
        assert result["error"] == ("alert unavailable" if mode == "broken_alert" else None)
        assert p.record(p.sid)["phase"] == "ready"



@pytest.mark.parametrize(("mode", "phase", "calls"), (
    ("process-consumed", "invoking", 0), ("process-in-menu", "invoking", 1),
    ("process-completed", "returned", 1),
))
def test_picker_process_death(picker, isolated_python, tmp_path, mode, phase, calls):
    p = picker
    copy = tmp_path / "external-picker.py"
    copy.write_bytes(p.path.read_bytes())
    receipt = _native_process(p, isolated_python, copy, mode, exit_code=73)
    assert receipt == [["Make Connections from List", 0]] * calls
    assert p.record(p.sid)["phase"] == phase
    assert p.record(p.sid)["returned"] is (phase == "returned")
    with p.guard.jobs(p.home, exclusive=True, create=False), p.state.locked(p.home):
        pass
    retry = _native_process(p, isolated_python, copy, "cold")
    assert retry["calls"] == [] and "ready" in retry["alerts"][0]
    assert p.record(p.sid)["phase"] == phase


def test_refuses_changed_queue_directory(native, monkeypatch):
    from contextlib import contextmanager

    p = native
    jobs = p.guard.jobs

    @contextmanager
    def acquire(home, **kwargs):
        with jobs(home, **kwargs) as fd:
            jobs_dir = home / "jobs"
            jobs_dir.rename(home / "previous-jobs")
            jobs_dir.mkdir()
            yield fd

    monkeypatch.setattr(p.guard, "jobs", acquire)
    monkeypatch.setattr(p.drawing, "preflight_picker",
                        lambda *_: pytest.fail("drawing preflight ran with a replaced queue"))
    with pytest.raises(p.guard.QueueError, match="locked jobs directory has changed"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"


@pytest.mark.parametrize("change", ("exchange", "job", "result", "legacy"))
def test_refuses_queue_change_during_preflight(native, monkeypatch, change):
    p = native
    original = p.record(p.sid)
    assert original["phase"] == "ready"
    preflight = p.drawing.preflight_picker
    reason = {
        "exchange": "locked jobs directory has changed",
        "job": "queue is busy.*pending.json",
        "result": "queue is busy.*pending.tmp",
        "legacy": "legacy ConnectCAD state",
    }[change]

    def change_queue(vs, record):
        preflight(vs, record)
        jobs = p.home / "jobs"
        if change == "exchange":
            jobs.rename(p.home / "previous-jobs")
            jobs.mkdir()
        elif change == "job":
            (jobs / "pending.json").write_text("{}", encoding="utf-8")
        elif change == "result":
            results = p.home / "results"
            results.mkdir()
            (results / "pending.tmp").touch()
        else:
            (p.home / "connectcad-stages").mkdir()

    monkeypatch.setattr(p.drawing, "preflight_picker", change_queue)
    with pytest.raises(p.guard.QueueError, match=reason):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid) == original


def test_refuses_setting_change_during_preflight(native, monkeypatch):
    p = native
    preflight = p.drawing.preflight_picker

    def change(vs, record):
        preflight(vs, record)
        alias = p.home.with_name("alias")
        alias.symlink_to(p.home, target_is_directory=True)
        (p.package / "vwmcp_home.txt").write_text(str(alias) + "\n", encoding="utf-8")

    monkeypatch.setattr(p.drawing, "preflight_picker", change)
    with pytest.raises(p.state.StateError, match="home selection changed"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"



def test_legacy_before_exclusion(native):
    p = native
    (p.home / "connectcad-stages").mkdir()
    with p.guard.jobs(p.home, create=False):
        with pytest.raises(p.guard.QueueError, match="legacy"):
            p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"


def test_legacy_after_exclusion(native, monkeypatch):
    from contextlib import contextmanager
    p = native
    jobs = p.guard.jobs

    @contextmanager
    def acquire(*args, **kwargs):
        with jobs(*args, **kwargs) as fd:
            (p.home / "connectcad-stages").mkdir()
            yield fd

    monkeypatch.setattr(p.guard, "jobs", acquire)
    monkeypatch.setattr(p.drawing, "preflight_picker",
                        lambda *_: pytest.fail("drawing preflight ran with legacy state"))
    with pytest.raises(p.guard.QueueError, match="legacy"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"


def test_canonical_home_before_exclusion(native):
    p = native
    alias = p.home.with_name("home-alias")
    alias.symlink_to(p.home, target_is_directory=True)
    with pytest.raises(p.state.StateError, match="stage home changed"):
        p.runtime.launch(p.raw, p.bridge, alias, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"


def test_picker_refuses_foreign_binding_before_drawing(native, monkeypatch):
    p = native
    same_stage_other_package = p.state.script(p.home, p.sid, p.package.with_name("other"))
    p.path.write_text(same_stage_other_package, encoding="utf-8")
    assert p.record(p.sid)["phase"] == "ready"
    monkeypatch.setattr(p.drawing, "preflight_picker",
                        lambda *_: pytest.fail("drawing was read before checking the bound script"))
    with pytest.raises(p.state.StateError, match="installed package"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == []


def test_picker_refuses_rebound_script_before_native_command(native, monkeypatch):
    p = native
    preflight = p.drawing.preflight_picker

    def rebind(vs, record):
        preflight(vs, record)
        p.path.write_text(p.state.script(p.home, p.sid, p.package.with_name("other")), encoding="utf-8")

    monkeypatch.setattr(p.drawing, "preflight_picker", rebind)
    with pytest.raises(p.state.StateError, match="uncertain.*installed package"):
        p.runtime.launch(p.raw, p.bridge, p.home, p.sid)
    assert p.menus == [] and p.record(p.sid)["phase"] == "ready"
