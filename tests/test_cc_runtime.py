"""Checked ConnectCAD jobs, using an isolated copy of the embedded package."""

from copy import deepcopy
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from conftest import BRIDGE_SOURCE, HOST_SOURCE
from vwmcp import cc_runtime  # collection control when the runtime is missing


@pytest.fixture
def embedded(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    package = tmp_path / "Plug-ins" / "vwmcp"
    package.mkdir(parents=True)
    home = tmp_path / "bridge"
    home.mkdir(mode=0o700)
    source = HOST_SOURCE / "vwmcp"
    origins = {
        "__init__.py": BRIDGE_SOURCE / "__init__.py",
        "vwmcp_bridge.py": BRIDGE_SOURCE / "vwmcp_bridge.py",
        **{name: source / name for name in
           ("cc_runtime.py", "cc_drawing.py", "cc_state.py", "queue_guard.py")},
        **{name: source / "data" / name for name in ("vs_types.json", "vs_safety.json")},
    }
    for name, path in origins.items():
        shutil.copyfile(path, package / name)

    name = "_tested_connectcad_runtime"
    spec = importlib.util.spec_from_file_location(
        name, package / "__init__.py", submodule_search_locations=[str(package)])
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    try:
        runtime, drawing, state, bridge = (
            importlib.import_module(name + "." + part)
            for part in ("cc_runtime", "cc_drawing", "cc_state", "vwmcp_bridge")
        )
        for sibling in (runtime, drawing, state, bridge):
            loaded = Path(sibling.__file__).resolve(strict=True)
            assert loaded.parent == package
            assert hashlib.sha256(loaded.read_bytes()).digest() == hashlib.sha256(
                origins[loaded.name].read_bytes()).digest()
        assert runtime is not cc_runtime
        cache = runtime.__spec__.cached
        assert cache is not None and not Path(cache).exists(), cache
        # Simulate a supported platform in this fixture only.
        monkeypatch.setattr(drawing, "sys", SimpleNamespace(platform="darwin"))
        yield SimpleNamespace(package=package, home=home, runtime=runtime, drawing=drawing,
                              state=state, bridge=bridge, name=name)
    finally:
        for key in tuple(sys.modules):
            if key.startswith(name + "."):
                sys.modules.pop(key)


@pytest.fixture
def job(embedded, fake_cc_vs):
    e, raw = embedded, fake_cc_vs
    writes = []
    create_args = []
    renames = []
    deleted = []
    device, socket = raw.device("Source", "Out", "OUT")
    other_device, other_socket = raw.device("Destination", "In", "IN", device_type="VideoDA")
    original = raw.circuit({
        "Number": "existing", "Src_Dev_Name": "Other", "Src_Skt_Name": "Out",
        "Dst_Dev_Name": "Another", "Dst_Skt_Name": "In",
    }, layer=raw.active)
    request = {"op": "stage", "document": {"name": raw.name, "path": str(raw.path)},
               "pair": {
                   "source": {"device_uuid": raw.GetObjectUuid(device),
                              "socket_uuid": raw.GetObjectUuid(socket)},
                   "destination": {"device_uuid": raw.GetObjectUuid(other_device),
                                   "socket_uuid": raw.GetObjectUuid(other_socket)},
               }, "signal": "LINE"}

    def create(name, rows, cols):
        """Definition: vs.CreateWS(name, rows, cols)"""
        create_args.append((name, rows, cols))
        writes.append(("create", name))
        return raw.worksheet(name, [[""] * cols for _ in range(rows)])

    def formula(h, top, left, bottom, right, value):
        """Definition: vs.SetWSCellFormula(h, top, left, bottom, right, value)"""
        writes.append(("cell", h, top, left, bottom, right, value))
        assert (top, left) == (bottom, right)
        assert raw.GetTypeN(h) == 18
        raw.formula[top - 1][left - 1] = raw.display[top - 1][left - 1] = value

    def delete(h):
        """Definition: vs.DelObject(handle)"""
        writes.append(("delete", h))
        deleted.append(h)
        item = raw.objects.pop(h)
        raw.uuid_lookup.pop(item["uuid"], None)
        raw.name_lookup.pop(item["name"], None)

    raw.CreateWS, raw.SetWSCellFormula, raw.DelObject = create, formula, delete
    raw.SetName = lambda *args: renames.append(args)
    tables = e.bridge.load_tables(raw)
    assert {"CreateWS", "SetWSCellFormula", "DelObject"} <= tables["types"].keys()
    assert tables["safety"]

    def checked(*, dialogs=False, tables=tables):
        return e.bridge.CheckedVS(raw, tables, dialogs)

    def run(action=None, sid=None, *, vs=None, guard=None):
        if action is None:
            action = request
        elif isinstance(action, str):
            action = {"op": action, "stage_id": sid}
        return e.runtime.dispatch(checked() if vs is None else vs, e.home, action,
                                  e.bridge._wrong_document if guard is None else guard)

    def stage():
        result = run()
        assert result["status"] == "ready", result
        return result["stage_id"]

    def record(sid):
        return e.state.snapshot(e.home, sid)

    def save(value):
        with e.state.locked(e.home) as root:
            e.state.save(root, value)

    def invoke(sid, *, returned=False):
        save(dict(record(sid), phase="invoking"))
        if returned:
            save(dict(record(sid), phase="returned", returned=True))

    def attach(sid):
        current = record(sid)
        fields = {"Number": current["circuit_number"], "Signal": current["signal"]}
        for end, prefix in (("source", "Src"), ("destination", "Dst")):
            fields[prefix + "_Dev_Name"] = current[end]["device"]
            fields[prefix + "_Skt_Name"] = current[end]["socket"]
            fields[prefix + "_Skt_Circs"] = "1"
            fields["__" + prefix + "_ID"] = ""
        return raw.circuit(fields, layer=raw.active)

    def hide_circuit(h):
        raw.expanded.remove(h)
        raw.ordinary.remove(h)

    return SimpleNamespace(**vars(e), raw=raw, create_args=create_args, renames=renames,
                           writes=writes, deleted=deleted, request=request, run=run, stage=stage,
                           record=record, save=save, invoke=invoke, attach=attach, tables=tables,
                           original=original, hide_circuit=hide_circuit, checked=checked)


def switch_active_for_census(job, monkeypatch):
    raw = job.raw
    pinned = raw.active
    other = raw.add_layer(raw.GetLName(pinned))
    assert raw.GetObjectUuid(other) != raw.GetObjectUuid(pinned)
    for endpoint in job.request["pair"].values():
        device = raw.GetObjectByUuid(endpoint["device_uuid"])
        raw.objects[device].update(layer=other, parent=other)
    reads = []

    def act_layer():
        handle = other if reads else pinned
        reads.append(handle)
        return handle

    monkeypatch.setattr(raw, "ActLayer", act_layer)
    return reads, [pinned, other]


def test_stage_refuses_census_on_other_layer(job, monkeypatch):
    reads, expected = switch_active_for_census(job, monkeypatch)
    result = job.run()
    assert reads == expected
    assert result["status"] == "refused" and "pinned design layer" in result["error"]
    assert job.writes == []
    assert list((job.home / "connectcad-live").iterdir()) == []


def test_single_stage(job):
    sid = job.stage()
    expected_name = "MCP ConnectCAD " + sid
    record = job.record(sid)
    picker = job.home / "connectcad-live" / sid / "picker.py"
    content = picker.read_bytes()
    assert content == job.state.script(job.home, sid, job.package).encode()
    assert picker.stat().st_mode & 0o777 == 0o600
    assert job.raw.formula == job.raw.display == list(map(list, job.drawing.cells(record)))
    before = job.writes.copy()
    assert all(action[-1] for action in before if action[0] == "cell")
    duplicate = job.run()
    assert duplicate["stage_id"] == sid and duplicate["picker_script"] == str(picker)
    assert picker.read_bytes() == content and job.writes == before

    reverse = dict(job.request, pair=dict(zip(("destination", "source"),
                                              job.request["pair"].values())))
    conflicting = job.run(reverse)
    assert conflicting["status"] == "stage_busy"
    assert "picker_script" not in conflicting
    assert job.run(dict(job.request, signal="HDMI"))["status"] == "stage_busy"
    assert job.create_args == [(expected_name, 4, 22)] and job.renames == []
    assert job.run("verify", sid)["status"] == "refused"
    assert job.record(sid) == record

    job.invoke(sid)
    job.attach(sid)
    job.raw.expanded.clear()  # duplicate outcome must not depend on scan or free sockets
    after = job.run()
    assert after["stage_id"] == sid and after["status"] == "invoking"
    assert "picker_script" not in after and before == job.writes


@pytest.mark.parametrize("kind", ("raw", "foreign_class", "dialogs", "types", "safety", "types_uncached",
                                  "CreateWS", "SetWSCellFormula", "DelObject", "noncallable"))
def test_checked_writers(job, kind):
    cleanup = kind == "DelObject"
    sid = job.stage() if cleanup else None
    writes = job.writes.copy()
    tables = deepcopy(job.tables)
    if kind == "raw":
        vs = job.raw
    elif kind == "foreign_class":
        class CheckedVS(job.bridge.CheckedVS):
            pass

        vs = CheckedVS(job.raw, tables)
    elif kind in ("types", "safety", "types_uncached"):
        vs = job.checked(tables=tables)
        if kind != "types_uncached":
            assert vs.CreateWS._vwmcp_checked and vs.SetWSCellFormula._vwmcp_checked
        tables[kind.split("_")[0]].clear()
    elif kind == "noncallable":
        vs = job.checked()
        vs.CreateWS = SimpleNamespace(_vwmcp_checked=True)
    elif kind in ("CreateWS", "SetWSCellFormula", "DelObject"):
        vs = job.checked()
        assert getattr(vs, kind)._vwmcp_checked
        setattr(vs, kind, getattr(job.raw, kind))
    else:
        vs = job.checked(dialogs=True)
    result = job.run("cleanup" if cleanup else None, sid, vs=vs)
    assert result["status"] == "refused"
    assert job.writes == writes
    if cleanup:
        assert job.record(sid)["phase"] == "ready"


@pytest.mark.parametrize("value", ("", "WrongDocument: deliberately refused"))
@pytest.mark.parametrize("operation", ("stage", "verify", "cleanup"))
def test_name_guard_short_circuit(job, monkeypatch, operation, value):
    sid = None if operation == "stage" else job.stage()
    if operation == "verify":
        job.invoke(sid)
    before = job.writes.copy()

    def unexpected(*args):
        pytest.fail("read past the bridge name guard")

    monkeypatch.setattr(job.raw, "GetVersionEx", unexpected)
    action = None if operation == "stage" else operation
    result = job.run(action, sid, guard=lambda vs, document: value)
    assert result["status"] == ("unresolved" if operation == "verify" else "refused")
    assert job.writes == before


def test_canonical_single_ownership(job, monkeypatch):
    sid = job.stage()
    alias = job.raw.path.parent / "subdirectory"
    alias.mkdir()
    alternate = alias / job.raw.name
    os.link(job.raw.path, alternate)
    request = dict(job.request, document={"name": job.raw.name, "path": str(alternate)})
    other_raw_path = job.raw.reported_path
    job.raw.reported_path = str(alternate)
    result = job.run(request)
    assert result["stage_id"] == sid
    assert len(job.create_args) == 1
    assert result["document_path"] == str(job.raw.path)

    # Two independently valid records whose saved paths now name the same file.
    alternate.unlink()
    alternate.touch()
    job.raw.reported_path = str(alternate)
    second = job.run(request)
    assert second["status"] == "ready", second
    assert second["stage_id"] != sid
    job.raw.reported_path = other_raw_path
    alternate.unlink()
    os.link(job.raw.path, alternate)
    writes = job.writes.copy()
    result = job.run()
    assert result["status"] == "refused" and job.writes == writes
    result = job.run("cleanup", sid)
    assert result["status"] == "refused" and job.writes == writes

    guard = importlib.import_module(job.name + ".queue_guard")
    monkeypatch.setattr(guard, "on_mac", lambda: True)
    for name in tuple(sys.modules):
        if name == "vwmcp_bridge" or name == "vwmcp" or name.startswith("vwmcp."):
            monkeypatch.delitem(sys.modules, name)
    (job.home / "jobs").mkdir()
    (job.package / "vwmcp_home.txt").write_text(str(job.home) + "\n", encoding="utf-8")
    job.raw.reported_path = str(alternate)
    menus = []
    job.raw.DoMenuTextByName = lambda *args: menus.append(args)
    with pytest.raises(job.state.StateError, match="Multiple ConnectCAD stages"):
        job.runtime.launch(job.raw, job.bridge, job.home, second["stage_id"])
    assert menus == [] and job.writes == writes
    assert job.record(second["stage_id"])["phase"] == job.record(sid)["phase"] == "ready"


def test_same_file_with_different_title_is_stage_conflict(job, monkeypatch):
    sid = job.stage()
    alias = job.raw.path.with_name("Different Title.vwx")
    os.link(job.raw.path, alias)
    monkeypatch.setattr(job.raw, "name", alias.name)
    monkeypatch.setattr(job.raw, "reported_path", str(alias))
    writes = job.writes.copy()
    result = job.run(dict(job.request, document={"name": alias.name, "path": str(alias)}))
    assert result["status"] == "stage_busy", result
    assert result["stage_id"] == sid
    assert result["phase"] == "ready"
    assert "different drawing name" in result["error"]
    assert "picker_script" not in result and job.writes == writes


def test_reserved_name_conflict(job, monkeypatch):
    sid = "84185203c9d34119b2114089bf62fa56"
    monkeypatch.setattr(job.runtime, "uuid4", lambda: SimpleNamespace(hex=sid))
    name = "MCP ConnectCAD " + sid
    other = job.raw.obj(10, name)
    job.raw.name_lookup[name] = other
    result = job.run()
    assert result["status"] == "refused"
    assert job.writes == [] and job.record(sid) is None


@pytest.mark.parametrize("cut", ("reserve", "create", "ownership", "cell", "matrix",
                                 "publish"))
def test_fail_each_write(job, monkeypatch, cut):
    save = job.state.save
    if cut in ("reserve", "ownership"):
        def save_at_cut(root, record):
            phase, uuid = record["phase"], record["worksheet_uuid"]
            if (cut == "reserve" and phase == "preparing" and uuid is None
                    or cut == "ownership" and phase == "preparing" and uuid is not None):
                raise OSError("synthetic stage record failure")
            save(root, record)

        monkeypatch.setattr(job.state, "save", save_at_cut)
    elif cut == "create":
        create = job.raw.CreateWS

        def create_then_fail(name, rows, cols):
            """Definition: vs.CreateWS(name, rows, cols)"""
            create(name, rows, cols)
            raise OSError("synthetic interrupted creation")

        monkeypatch.setattr(job.raw, "CreateWS", create_then_fail)
    elif cut == "cell":
        formula = job.raw.SetWSCellFormula

        def write_then_fail(h, top, left, bottom, right, value):
            """Definition: vs.SetWSCellFormula(h, top, left, bottom, right, value)"""
            formula(h, top, left, bottom, right, value)
            if sum(action[0] == "cell" for action in job.writes) == 3:
                raise OSError("synthetic cell write failure")

        monkeypatch.setattr(job.raw, "SetWSCellFormula", write_then_fail)
    elif cut == "matrix":
        monkeypatch.setattr(job.raw, "GetWSCellString", lambda h, r, c: "unexpected text")
    else:
        def publish(*args):
            raise OSError("synthetic script publication failure")

        monkeypatch.setattr(job.state, "publish_script", publish)

    result = job.run()
    assert result["status"] == "uncertain", result
    sid = result["stage_id"]
    assert result["worksheet_name"] == "MCP ConnectCAD " + sid
    assert result["document_path"] == str(job.raw.path)
    assert "picker_script" not in result and result["error"]
    assert len(job.create_args) == (0 if cut == "reserve" else 1)
    assert job.deleted == job.renames == []
    current = job.record(sid)
    if cut == "reserve":
        assert current is None
        return
    assert current["phase"] == "preparing"
    if cut in ("create", "ownership"):
        assert current["worksheet_uuid"] is None
        assert (result.get("worksheet_uuid") is not None) == (cut == "ownership")
        assert job.run("cleanup", sid)["status"] == "refused"
    else:
        assert current["worksheet_uuid"] == result["worksheet_uuid"]
    expected_cells = {"create": 0, "ownership": 0, "cell": 3}
    if cut in expected_cells:
        assert sum(action[0] == "cell" for action in job.writes) == expected_cells[cut]
    once = job.writes.copy()
    assert job.run()["stage_id"] == sid and job.writes == once


@pytest.mark.parametrize("bad", ("nil", "different_handle", "name_lookup", "uuid_lookup", "type"))
def test_create_requires_return_and_both_lookups(job, monkeypatch, bad):
    create = job.raw.CreateWS

    def malformed(name, rows, cols):
        """Definition: vs.CreateWS(name, rows, cols)"""
        h = create(name, rows, cols)
        if bad == "nil":
            return 0
        if bad == "different_handle":
            other = job.raw.worksheet("Another", [[""] * cols for _ in range(rows)])
            job.raw.objects[other]["uuid"] = job.raw.GetObjectUuid(h)
            return other
        if bad == "name_lookup":
            job.raw.name_lookup.pop(name)
        elif bad == "uuid_lookup":
            job.raw.uuid_lookup.pop(job.raw.GetObjectUuid(h))
        else:
            job.raw.objects[h]["kind"] = 86
        return h

    monkeypatch.setattr(job.raw, "CreateWS", malformed)
    result = job.run()
    assert result["status"] == "uncertain"
    assert job.record(result["stage_id"])["worksheet_uuid"] is None
    assert [action[0] for action in job.writes] == ["create"]


def test_replay_poison(job, monkeypatch):
    sid = job.stage()
    job.invoke(sid, returned=True)
    h = job.attach(sid)
    original = job.raw.GetObjectUuid(h)
    verified = job.run("verify", sid)
    assert verified["status"] == "verified" and verified["circuit_uuid"] == original

    other = job.raw.path.parent / "wrong"
    other.mkdir()
    (other / job.raw.name).touch()
    with monkeypatch.context() as patch:
        patch.setattr(job.raw, "reported_path", str(other / job.raw.name))
        result = job.run("verify", sid)
        assert result["status"] == "unresolved" and "pinned path" in result["error"]
        assert "circuit_uuid" not in result
    assert job.record(sid)["circuit_uuid"] == original
    assert job.run("cleanup", sid)["status"] == "refused"

    with monkeypatch.context() as patch:
        def unreadable(*args):
            raise RuntimeError("offline synthetic scan failure")

        patch.setattr(job.raw, "ForEachObject", unreadable)
        result = job.run("verify", sid)
        assert result["status"] == "unresolved" and "scan" in result["error"]
    assert job.record(sid)["returned"] is True
    assert job.run("cleanup", sid)["status"] == "refused"

    job.hide_circuit(h)
    replacement = job.attach(sid)
    assert job.raw.GetObjectUuid(replacement) != original
    assert job.run("verify", sid)["status"] == "drift"
    assert job.record(sid)["circuit_uuid"] == original
    assert job.run("cleanup", sid)["status"] == "refused"

    job.hide_circuit(replacement)
    job.raw.expanded.append(h)
    job.raw.ordinary.append(h)
    assert job.run("verify", sid)["circuit_uuid"] == original


@pytest.mark.parametrize("returned,added,phase", (
    (False, False, "unresolved"), (False, True, "verified"),
    (True, False, "no_change"), (True, True, "verified"),
))
def test_picker_return_and_drawing_delta(job, returned, added, phase):
    sid = job.stage()
    job.invoke(sid, returned=returned)
    h = job.attach(sid) if added else None
    result = job.run("verify", sid)
    assert result["status"] == phase
    current = job.record(sid)
    assert current["returned"] is returned and current["phase"] == phase
    uuid = job.raw.GetObjectUuid(h) if added else None
    assert result.get("circuit_uuid") == current["circuit_uuid"] == uuid
    assert result.get("error") == current["error"]


def test_checking_precedes_all_drawing_access(job, monkeypatch):
    sid = job.stage()
    job.invoke(sid, returned=True)
    save = job.state.save
    phase_seen = []

    def save_entry(root, record):
        if record["phase"] == "checking":
            raise OSError("synthetic failed checking publication")
        return save(root, record)

    def guard(vs, document):
        phase_seen.append(job.record(sid)["phase"])
        assert document == {"name": job.raw.name}

    with monkeypatch.context() as patch:
        patch.setattr(job.state, "save", save_entry)
        result = job.run("verify", sid, guard=guard)
        assert result["status"] == "uncertain"
    assert phase_seen == [] and job.record(sid)["phase"] == "returned"
    result = job.run("verify", sid, guard=guard)
    assert result["status"] == "no_change" and phase_seen == ["checking"]


def test_verify_refuses_foreign_package_launcher(job):
    sid = job.stage()
    job.invoke(sid, returned=True)
    path = job.home / "connectcad-live" / sid / "picker.py"
    path.write_text(job.state.script(job.home, sid, job.package.with_name("other")),
                    encoding="utf-8")
    assert job.record(sid)["phase"] == "returned"  # T2 historical display accepts the header
    writes = job.writes.copy()
    assert job.run("verify", sid)["status"] == "refused"
    assert job.record(sid)["phase"] == "returned" and job.writes == writes


@pytest.mark.parametrize("replaced", (False, True), ids=("before_replace", "after_replace"))
def test_verdict_io_and_resync(job, monkeypatch, replaced):
    sid = job.stage()
    job.invoke(sid)
    job.attach(sid)
    assert job.run("verify", sid)["status"] == "verified"
    entry = job.home / "connectcad-live" / sid
    observation = []
    save, atomic, fsync, replace = job.state.save, job.state._atomic, os.fsync, os.replace
    stage_stat = entry.stat()
    stage_id = (stage_stat.st_dev, stage_stat.st_ino)

    def remember_save(root, record):
        observation.append(record["phase"])
        save(root, record)

    def fail_sync(fd):
        stat = os.fstat(fd)
        if (stat.st_dev, stat.st_ino) == stage_id:
            raise OSError("synthetic persistent stage directory sync error")
        fsync(fd)

    def fail_replace(source, destination, **kwargs):
        if not replaced:
            raise OSError("synthetic error just before verdict replacement")
        replace(source, destination, **kwargs)

    def fail_verdict(root, fd, sid, stage, name, data, files):
        if name == "stage.json" and json.loads(data)["phase"] == "verified":
            monkeypatch.setattr(os, "replace", fail_replace)
            if replaced:
                monkeypatch.setattr(os, "fsync", fail_sync)
        return atomic(root, fd, sid, stage, name, data, files)

    monkeypatch.setattr(job.state, "save", remember_save)
    monkeypatch.setattr(job.state, "_atomic", fail_verdict)
    result = job.run("verify", sid)
    assert result["status"] == "uncertain" and "picker_script" not in result
    assert observation == ["checking", "verified"]
    record_bytes_phase = json.loads((entry / "stage.json").read_bytes())["phase"]
    assert record_bytes_phase == ("verified" if replaced else "checking")
    assert job.run("cleanup", sid)["status"] == "refused"
    if not replaced:
        temp, = entry.glob(".pending-*")
        assert json.loads(temp.read_bytes())["phase"] == "verified"
        assert job.run("verify", sid)["status"] == "refused"
        temp.unlink()  # simulated manual removal after inspection; never runtime authority
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(job.state, "_atomic", atomic)
    if not replaced:
        assert job.run("cleanup", sid)["status"] == "refused"
        assert job.run("verify", sid)["status"] == "verified"
    assert job.run("cleanup", sid)["status"] == "cleaned"


def test_temp_file_blocks_admission(job):
    sid = job.stage()
    job.invoke(sid, returned=True)
    entry = job.home / "connectcad-live" / sid
    record_before = (entry / "stage.json").read_bytes()
    pending = entry / ".pending-test"
    pending.write_bytes(record_before)
    pending.chmod(0o600)
    checks = []
    result = job.run("verify", sid, guard=lambda *args: checks.append(args))
    not_admitted_with_temp = result["status"] == "refused" and not checks
    assert not_admitted_with_temp  # stage.json is valid independently
    assert (entry / "stage.json").read_bytes() == record_before
    pending.unlink()
    assert job.run("verify", sid)["status"] == "no_change"


_CRASH_PROGRAM = r"""
import hashlib, importlib, importlib.util, os, sys
from pathlib import Path
from types import SimpleNamespace

package, home = map(Path, sys.argv[1:3])
sid, cut, digest = sys.argv[3:]
name = "_test_cc_child"
spec = importlib.util.spec_from_file_location(
    name, package / "__init__.py", submodule_search_locations=[str(package)])
module = importlib.util.module_from_spec(spec)
sys.modules[name] = module
spec.loader.exec_module(module)
runtime, drawing, state = (importlib.import_module(name + "." + part)
                           for part in ("cc_runtime", "cc_drawing", "cc_state"))
for submodule in (runtime, drawing, state):
    assert Path(submodule.__file__).resolve(strict=True).parent == package
    cache = submodule.__spec__.cached
    assert cache is not None and not Path(cache).exists(), cache
assert hashlib.sha256(Path(runtime.__file__).read_bytes()).hexdigest() == digest

def interrupt(point):
    assert state.snapshot(home, sid)["phase"] == "checking"
    os.write(1, (point + "\n").encode())
    os._exit(73)

def guard(vs, document):
    assert state.snapshot(home, sid)["phase"] == "checking"
    if cut == "before_scan":
        interrupt("before_scan")

drawing.context = lambda *args: None
drawing.scan = lambda *args: {"read": True}
observed = []
def delta(vs, record, scan):
    assert scan == {"read": True}
    observed.append(True)
    return "verified", record["circuit_uuid"], None
drawing.delta = delta
save, atomic, replace = state.save, state._atomic, os.replace

def save_result(root, record):
    if record["phase"] == "verified" and cut == "after_observation":
        assert observed == [True]
        interrupt("after_observation")
    save(root, record)

def atomic_result(root, fd, sid, stage, name, data, files):
    if b'"phase": "verified"' in data:
        def replace_result(*args, **kwargs):
            if cut == "before_replace":
                os.write(1, b"before_replace\n")
                os._exit(73)
            replace(*args, **kwargs)
            # Read the replaced bytes directly, before the real directory sync.
            assert b'"phase": "verified"' in (root / sid / "stage.json").read_bytes()
            os.write(1, b"replaced\n")
            os._exit(73)
        os.replace = replace_result
    atomic(root, fd, sid, stage, name, data, files)

state.save = save_result
if cut in ("before_replace", "replaced"):
    state._atomic = atomic_result
result = runtime.dispatch(SimpleNamespace(), home, {"op": "verify", "stage_id": sid}, guard)
raise AssertionError(result)
"""


@pytest.mark.parametrize("cut", ("before_scan", "after_observation", "before_replace", "replaced"))
def test_process_interruption(job, isolated_python, cut):
    sid = job.stage()
    job.invoke(sid, returned=True)
    job.attach(sid)
    assert job.run("verify", sid)["status"] == "verified"
    _, env = isolated_python
    digest = hashlib.sha256(Path(job.runtime.__file__).read_bytes()).hexdigest()
    child = subprocess.run([sys.executable, "-B", "-c", _CRASH_PROGRAM, str(job.package),
                            str(job.home), sid, cut, digest],
                           env=env, cwd=job.package.parent, capture_output=True, timeout=5)
    assert child.returncode == 73, (child.stdout, child.stderr)
    assert child.stdout.decode().strip() == cut
    entry = job.home / "connectcad-live" / sid
    actual = json.loads((entry / "stage.json").read_bytes())["phase"]
    if cut == "replaced":
        assert actual == "verified"
    else:
        crash_before_observation = actual
        cleanup_after_crash = job.run("cleanup", sid)["status"]
        assert crash_before_observation == "checking" and cleanup_after_crash == "refused"
        if cut == "before_replace":
            pending, = entry.glob(".pending-*")
            assert job.run("verify", sid)["status"] == "refused"
            pending.unlink()
        assert job.run("verify", sid)["status"] == "verified"
    assert job.run("cleanup", sid)["status"] == "cleaned"


@pytest.mark.parametrize("state", ("partial", "check_column", "retired", "ready",
                                   "replacement", "uuid_only", "name_only", "circuit",
                                   "noop", "layer_changed"))
def test_cleanup_identity(job, monkeypatch, state):
    if state == "partial":
        def fail_cells(*args):
            """Definition: vs.SetWSCellFormula(h, top, left, bottom, right, value)"""
            raise OSError("synthetic partial worksheet")

        with monkeypatch.context() as patch:
            patch.setattr(job.raw, "SetWSCellFormula", fail_cells)
            result = job.run()
        sid = result["stage_id"]
        assert result["status"] == "uncertain" and job.record(sid)["phase"] == "preparing"
    else:
        sid = job.stage()
    record = job.record(sid)
    uuid, name = record["worksheet_uuid"], record["worksheet_name"]
    owned_sheet = job.raw.GetObjectByUuid(uuid)

    if state == "check_column":
        job.invoke(sid, returned=True)
        job.attach(sid)
        assert job.run("verify", sid)["status"] == "verified"
        job.raw.dimensions = (4, 23)
    elif state == "retired":
        job.raw.DelObject(owned_sheet)
        job.deleted.clear()
    elif state == "replacement":
        job.raw.DelObject(owned_sheet)
        job.deleted.clear()
        job.raw.obj(10)  # keep the replacement handle distinct
        job.raw.worksheet(name, job.drawing.cells(record))
    elif state == "uuid_only":
        job.raw.name_lookup.pop(name)
    elif state == "name_only":
        job.raw.uuid_lookup.pop(uuid)
    elif state == "circuit":
        job.raw.name_lookup[name] = job.raw.uuid_lookup[uuid] = job.original
    elif state == "noop":
        def no_delete(h):
            """Definition: vs.DelObject(handle)"""
            job.deleted.append(h)

        monkeypatch.setattr(job.raw, "DelObject", no_delete)
    elif state == "layer_changed":
        job.raw.active = job.raw.add_layer("Design")

    def forbidden(*args):
        pytest.fail("cleanup read the matrix or scanned the drawing")

    monkeypatch.setattr(job.raw, "GetWSRowColumnCount", forbidden)
    monkeypatch.setattr(job.raw, "ForEachObject", forbidden)
    before_cleanup = {h for h in job.raw.ordinary if h in job.raw.objects}
    result = job.run("cleanup", sid)
    deleted_handles = job.deleted
    surviving_circuits = {h for h in job.raw.ordinary if h in job.raw.objects}
    if state in ("partial", "check_column", "ready"):
        assert result["status"] == "cleaned", result
        assert deleted_handles == [owned_sheet] and surviving_circuits == before_cleanup
    elif state == "retired":
        assert result["status"] == "cleaned" and deleted_handles == []
    elif state == "noop":
        assert result["status"] == "incomplete" and deleted_handles == [owned_sheet]
        assert job.record(sid)["phase"] == "cleaning"
    else:
        assert result["status"] == "refused" and deleted_handles == []
        assert job.record(sid)["phase"] == "ready"
    assert surviving_circuits == before_cleanup
    if result["status"] == "cleaned":
        assert job.record(sid) is None
        assert job.run("cleanup", sid)["status"] == "unknown_stage"


@pytest.mark.parametrize("cut", ("cleaning", "delete", "picker", "record", "directory"))
def test_cleanup_interruption(job, monkeypatch, cut):
    sid = job.stage()
    directory = job.home / "connectcad-live" / sid
    real_save, real_delete, real_unlink, real_rmdir = (
        job.state.save, job.raw.DelObject, os.unlink, os.rmdir)
    with monkeypatch.context() as patch:
        def save(root, record):
            real_save(root, record)
            if record["phase"] == "cleaning" and cut == "cleaning":
                raise OSError("failed after cleaning replacement")

        def delete(h):
            """Definition: vs.DelObject(handle)"""
            real_delete(h)
            if cut == "delete":
                raise OSError("failed after worksheet deletion")

        def unlink(path, *args, **kwargs):
            real_unlink(path, *args, **kwargs)
            if (cut, path) in (("picker", "picker.py"), ("record", "stage.json")):
                raise OSError("failed after retirement unlink")

        def rmdir(path, *args, **kwargs):
            real_rmdir(path, *args, **kwargs)
            if cut == "directory" and path == sid:
                raise OSError("failed after stage directory removal")

        patch.setattr(job.state, "save", save)
        patch.setattr(job.raw, "DelObject", delete)
        patch.setattr(os, "unlink", unlink)
        patch.setattr(os, "rmdir", rmdir)
        result = job.run("cleanup", sid)
    assert result["status"] == "incomplete"
    assert len(job.deleted) == (0 if cut == "cleaning" else 1)
    if cut in ("cleaning", "delete", "picker"):
        assert job.record(sid)["phase"] == "cleaning"
        assert job.run("cleanup", sid)["status"] == "cleaned"
        assert len(job.deleted) == 1
    elif cut == "record":
        assert directory.is_dir() and not list(directory.iterdir())
        assert job.run("cleanup", sid)["status"] == "refused"
    else:
        assert not directory.exists() and job.run("cleanup", sid)["status"] == "unknown_stage"
    assert job.original in job.raw.objects


def test_cleanup_refuses_unexpected_files_before_delete(job):
    sid = job.stage()
    entry = job.home / "connectcad-live" / sid
    (entry / "unrelated.txt").write_text("keep me", encoding="utf-8")
    result = job.run("cleanup", sid)
    assert result["status"] == "refused"
    assert job.deleted == [] and (entry / "unrelated.txt").read_text() == "keep me"


def test_drain_live_stage_past_interrupted_retirement(job, monkeypatch):
    sid = job.stage()
    job.invoke(sid, returned=True)
    first_path = job.raw.reported_path
    other = job.raw.path.parent / "other"
    other.mkdir()
    alternate = other / job.raw.name
    alternate.touch()
    job.raw.reported_path = str(alternate)
    request = dict(job.request, document={"name": job.raw.name, "path": str(alternate)})
    second = job.run(request)
    assert second["status"] == "ready", second
    other_sid = second["stage_id"]
    directory = job.home / "connectcad-live" / other_sid
    unlink = os.unlink

    def interrupt_after_record_unlink(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path == "stage.json":
            raise OSError("interrupted after record unlink")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt_after_record_unlink)
        result = job.run("cleanup", other_sid)
    assert result["status"] == "incomplete" and "interrupted after record unlink" in result["error"]
    assert directory.is_dir() and not list(directory.iterdir())
    assert job.record(other_sid) is None

    job.raw.reported_path = first_path
    with job.state.locked(job.home) as root:
        with pytest.raises(job.state.StateError, match="record is missing"):
            job.state.records(root)
    reads = []
    for action, target in (("verify", other_sid), ("cleanup", other_sid),
                           ("cleanup", "84185203c9d34119b2114089bf62fa56"), (None, None)):
        result = job.run(action, target, guard=lambda *_: reads.append(True))
        assert result["status"] == "refused" and "record is missing" in result["error"]
    assert reads == []

    attached = job.attach(sid)
    final_uuid = job.raw.GetObjectUuid(attached)
    verified = job.run("verify", sid)
    assert verified["status"] == "verified" and verified["circuit_uuid"] == final_uuid, verified
    assert job.run("cleanup", sid)["status"] == "cleaned"
    assert job.record(sid) is None and directory.is_dir() and not list(directory.iterdir())
    assert {job.original, attached} <= job.raw.objects.keys()


@pytest.mark.parametrize(("fault", "reason"), (
    ("debris", "Unexpected files"), ("malformed", "Unreadable stage JSON"),
    ("private", "owner-private"), ("unreadable", "synthetic directory read failure"),
    ("sync", "synthetic directory sync failure"), ("reread", "synthetic directory read failure"),
    ("populated", "Unexpected files"),
    ("changed", "stage changed between reads"), ("replaced", "stage directory changed"),
))
def test_drain_refuses_unsafe_sibling(job, monkeypatch, fault, reason):
    sid = job.stage()
    original = job.record(sid)
    sibling = job.home / "connectcad-live" / "84185203c9d34119b2114089bf62fa56"
    sibling.mkdir(mode=0o700)
    if fault == "private":
        sibling.chmod(0o755)
    inode = sibling.stat().st_ino
    extra = sibling / "debris"
    if fault == "debris":
        extra.touch()
    if fault == "malformed":
        path = sibling / "stage.json"
        path.write_bytes(b"{")
        path.chmod(0o600)
    listdir, fsync = os.listdir, os.fsync
    touched = []

    def read(path):
        if isinstance(path, int) and os.fstat(path).st_ino == inode:
            if fault == "unreadable" or (fault == "reread" and "sync" in touched):
                touched.append("read")
                raise OSError("synthetic directory read failure")
        return listdir(path)

    def sync(fd):
        if os.fstat(fd).st_ino == inode:
            touched.append("sync")
            if fault == "sync":
                raise OSError("synthetic directory sync failure")
            if fault == "populated":
                extra.touch()
            if fault == "changed":
                os.utime(sibling, (1, 1))
            if fault == "replaced":
                sibling.rename(job.home / "moved-sibling")
                sibling.mkdir(mode=0o700)
        fsync(fd)

    before = job.writes.copy()
    reads = []
    with monkeypatch.context() as patch:
        patch.setattr(os, "listdir", read)
        patch.setattr(os, "fsync", sync)
        result = job.run("cleanup", sid, guard=lambda *_: reads.append(True))
    assert result["status"] == "refused" and reason in result["error"], result
    expected_events = {
        "unreadable": ["read"], "reread": ["sync", "read"], "sync": ["sync"],
        "populated": ["sync"], "changed": ["sync"], "replaced": ["sync"],
    }
    assert touched == expected_events.get(fault, [])
    assert reads == [] and job.writes == before and job.record(sid) == original
    assert sibling.is_dir()


@pytest.mark.parametrize("phase", ("ready", "verified", "no_change", "cleaning"))
def test_cleanup_refuses_a_reason_in_an_eligible_phase(job, phase):
    sid = job.stage()
    if phase == "cleaning":
        job.save(dict(job.record(sid), phase=phase))
    elif phase != "ready":
        job.invoke(sid, returned=True)
        if phase == "verified":
            job.attach(sid)
        assert job.run("verify", sid)["status"] == phase
    path = job.home / "connectcad-live" / sid / "stage.json"
    invalid = dict(job.record(sid), error="the worksheet could not be verified")
    path.write_text(json.dumps(invalid), encoding="utf-8")
    reads = []
    result = job.run("cleanup", sid, guard=lambda *_: reads.append(True))
    assert result["status"] == "refused" and "Unexpected stage reason" in result["error"], result
    assert reads == [] and job.deleted == [] and json.loads(path.read_bytes()) == invalid


@pytest.mark.parametrize("action", (
    {"op": "delete_circuit", "stage_id": "invalid"},
    {"op": "cleanup", "stage_id": "not-a-stage"},
    {"op": "verify", "stage_id": "84185203c9d34119b2114089bf62fa56", "picker_outcome": "ok"},
    {"op": "stage", "document": {}, "pair": {}, "worksheet_uuid": "foreign", "signal": "LINE"},
))
def test_caller_authority_is_never_consumed(job, action):
    assert job.run(action)["status"] == "refused"
    assert job.writes == []


def test_ready_replace_without_sync(job, monkeypatch):
    atomic = job.state._atomic
    sync_receipts = []

    def cut(root, fd, sid, stage, name, data, files):
        if name == "stage.json" and json.loads(data)["phase"] == "ready":
            inode = os.fstat(stage).st_ino
            real_fsync = os.fsync

            def persistent(fd):
                if os.fstat(fd).st_ino == inode:
                    sync_receipts.append(json.loads((root / sid / name).read_bytes())["phase"])
                    raise OSError("synthetic stage directory sync failure")
                real_fsync(fd)

            monkeypatch.setattr(os, "fsync", persistent)
        return atomic(root, fd, sid, stage, name, data, files)

    with monkeypatch.context() as patch:
        # Restore the global os wrapper with the local fault scope as well.
        monkeypatch = patch
        patch.setattr(job.state, "_atomic", cut)
        result = job.run()
        sid = result["stage_id"]
        assert result["status"] == "uncertain" and "picker_script" not in result
        assert job.record(sid)["phase"] == "ready"
        assert job.record(sid)["worksheet_uuid"] == result["worksheet_uuid"]
        assert result["worksheet_name"] == "MCP ConnectCAD " + sid
        assert result["document_path"] == str(job.raw.path)
        duplicate = job.run()
        assert duplicate["status"] == "refused" and "picker_script" not in duplicate
        assert job.run("cleanup", sid)["status"] == "refused"
        assert sync_receipts == ["ready", "ready", "ready"]

    assert job.run()["stage_id"] == sid
    assert len(job.create_args) == 1 and job.renames == job.deleted == []


@pytest.mark.parametrize("part", ("cc_state", "cc_drawing", "vwmcp_bridge"))
def test_sibling_origin_before_write(job, monkeypatch, part):
    sibling = {"cc_state": job.state, "cc_drawing": job.drawing, "vwmcp_bridge": job.bridge}[part]
    origin = (BRIDGE_SOURCE if part == "vwmcp_bridge" else HOST_SOURCE / "vwmcp") / (part + ".py")
    monkeypatch.setattr(sibling, "__file__", str(origin))
    assert job.run()["status"] == "refused"
    assert job.writes == []


def test_fresh_stage_id_on_collision(job, monkeypatch):
    occupied = job.stage()
    reserved = "84185203c9d34119b2114089bf62fa56"
    tokens = iter([occupied, reserved])
    monkeypatch.setattr(job.runtime, "uuid4", lambda: SimpleNamespace(hex=next(tokens)))
    directory = job.raw.path.parent / "elsewhere"
    directory.mkdir()
    saved = directory / job.raw.name
    saved.touch()
    job.raw.reported_path = str(saved)
    alternate = dict(job.request, document={"name": job.raw.name, "path": str(saved)})
    result = job.run(alternate)
    assert result["status"] == "ready" and result["stage_id"] == reserved
    assert job.record(occupied)["document"]["path"] == str(job.raw.path)
    assert job.record(reserved)["document"]["path"] == str(saved)


@pytest.mark.parametrize("conflict", ("number", "source", "destination"))
def test_occupancy_refuses_before_reservation(job, monkeypatch, conflict):
    sid = "84185203c9d34119b2114089bf62fa56"
    monkeypatch.setattr(job.runtime, "uuid4", lambda: SimpleNamespace(hex=sid))
    values = {
        "number": ("Number", "MCP-" + sid[:16].upper()),
        "source": ("Src_Dev_Name", "Source"),
        "destination": ("Dst_Dev_Name", "Destination"),
    }
    key, value = values[conflict]
    job.raw.fields(job.original)[key] = value
    result = job.run()
    assert result["status"] == "refused"
    assert job.create_args == [] and job.record(sid) is None


def test_stage_failures_gate_the_next_action(job, monkeypatch):
    save, create, set_formula, publish = (job.state.save, job.raw.CreateWS,
                                         job.raw.SetWSCellFormula, job.state.publish_script)
    receipts = []

    def save_record(root, record):
        receipts.append(("save", record["phase"], record["worksheet_uuid"]))
        save(root, record)

    def create_sheet(name, rows, cols):
        """Definition: vs.CreateWS(name, rows, cols)"""
        sid = name.rsplit(" ", 1)[-1]
        record = job.record(sid)
        assert record["phase"] == "preparing" and record["worksheet_uuid"] is None
        receipts.append(("create",))
        return create(name, rows, cols)

    def write_cell(h, top, left, bottom, right, value):
        """Definition: vs.SetWSCellFormula(h, top, left, bottom, right, value)"""
        sid = job.raw.GetName(h).rsplit(" ", 1)[-1]
        record = job.record(sid)
        assert record["phase"] == "preparing" and record["worksheet_uuid"] == job.raw.GetObjectUuid(h)
        return set_formula(h, top, left, bottom, right, value)

    def publish_after_matrix(*args):
        assert job.raw.positions["formula"] == job.raw.positions["display"] == set(range(88))
        receipts.append(("publish",))
        return publish(*args)

    monkeypatch.setattr(job.state, "save", save_record)
    monkeypatch.setattr(job.raw, "CreateWS", create_sheet)
    monkeypatch.setattr(job.raw, "SetWSCellFormula", write_cell)
    monkeypatch.setattr(job.state, "publish_script", publish_after_matrix)
    sid = job.stage()
    uuid = job.record(sid)["worksheet_uuid"]
    assert receipts == [
        ("save", "preparing", None), ("create",), ("save", "preparing", uuid),
        ("publish",), ("save", "ready", uuid),
    ]


def test_create_type_checked_before_get_uuid(job, monkeypatch):
    real_create, real_type, real_uuid = job.raw.CreateWS, job.raw.GetTypeN, job.raw.GetObjectUuid
    returned = []

    def create_sheet(name, rows, cols):
        """Definition: vs.CreateWS(name, rows, cols)"""
        h = real_create(name, rows, cols)
        returned.append(h)
        return h

    def get_type(h):
        if h in returned:
            return 86
        return real_type(h)

    def get_uuid(h):
        assert h not in returned, "the wrong returned object type must block the UUID read"
        return real_uuid(h)

    monkeypatch.setattr(job.raw, "CreateWS", create_sheet)
    monkeypatch.setattr(job.raw, "GetTypeN", get_type)
    monkeypatch.setattr(job.raw, "GetObjectUuid", get_uuid)
    result = job.run()
    assert result["status"] == "uncertain" and "did not return a worksheet" in result["error"]


def test_cleanup_rechecks_identity_before_delete(job, monkeypatch):
    sid = job.stage()
    record = job.record(sid)
    uuid, name = record["worksheet_uuid"], record["worksheet_name"]
    original = job.raw.GetObjectByUuid(uuid)
    save = job.state.save

    def move_identity(root, record):
        save(root, record)
        if record["phase"] == "cleaning":
            substitute = job.raw.worksheet(name, job.drawing.cells(record))
            assert substitute != original
            job.raw.objects[substitute]["uuid"] = uuid
            job.raw.uuid_lookup[uuid] = substitute

    monkeypatch.setattr(job.state, "save", move_identity)
    result = job.run("cleanup", sid)
    assert result["status"] == "incomplete"
    assert job.deleted == [] and job.record(sid)["phase"] == "cleaning"


def test_cleanup_absent_still_requires_checked_writer(job):
    sid = job.stage()
    record = job.record(sid)
    job.raw.DelObject(job.raw.GetObjectByUuid(record["worksheet_uuid"]))
    job.deleted.clear()
    assert job.run("cleanup", sid, vs=job.raw)["status"] == "refused"
    assert job.record(sid)["phase"] == "ready" and job.deleted == []


def test_conflicting_stage_lock_refuses_before_reads(job):
    with job.state.locked(job.home):
        def guard(*args):
            pytest.fail("contended stage lock allowed a drawing read")

        assert job.run(guard=guard)["status"] == "stage_busy"
    assert job.writes == []


def test_vectorworks_directory_form_path(job):
    job.raw.reported_path = str(job.raw.path.parent)
    sid = job.stage()
    assert job.record(sid)["document"] == {"name": job.raw.name, "path": str(job.raw.path)}
    job.invoke(sid, returned=True)
    assert job.run("verify", sid)["status"] == "no_change"
    assert job.run("cleanup", sid)["status"] == "cleaned"


def test_same_title_wrong_path_refuses_stage_and_cleanup(job, monkeypatch):
    sid = job.stage()
    elsewhere = job.raw.path.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / job.raw.name).touch()
    monkeypatch.setattr(job.raw, "reported_path", str(elsewhere))
    assert job.run()["status"] == "refused"
    assert job.run("cleanup", sid)["status"] == "refused"
    assert job.record(sid)["phase"] == "ready"
    assert len(job.create_args) == 1 and job.deleted == []


def test_cleanup_unowned_refuses_before_reads(job, monkeypatch):
    def fail_create(*args):
        """Definition: vs.CreateWS(name, rows, cols)"""
        raise RuntimeError("synthetic interrupt before ownership")

    monkeypatch.setattr(job.raw, "CreateWS", fail_create)
    sid = job.run()["stage_id"]
    assert job.record(sid)["worksheet_uuid"] is None

    def guard(*args):
        pytest.fail("cleanup inspected the drawing for an unowned stage")

    assert job.run("cleanup", sid, guard=guard)["status"] == "refused"


@pytest.mark.parametrize("phase", ("invoking", "returned", "checking", "drift", "unresolved"))
def test_cleanup_phase_refuses_before_reads(job, phase):
    sid = job.stage()
    job.invoke(sid, returned=phase != "invoking")
    if phase in {"checking", "drift", "unresolved"}:
        job.save(dict(job.record(sid), phase="checking"))
    if phase in {"drift", "unresolved"}:
        job.save(dict(job.record(sid), phase=phase, error="synthetic observation"))
    assert job.record(sid)["phase"] == phase

    def guard(*args):
        pytest.fail("cleanup inspected the drawing before admission")

    assert job.run("cleanup", sid, guard=guard)["status"] == "refused"
    assert job.deleted == []


def test_verify_ready_refuses_before_writing_checking(job, monkeypatch):
    sid = job.stage()

    def save(*args):
        pytest.fail("preadmission refusal attempted a stage transition")

    monkeypatch.setattr(job.state, "save", save)
    assert job.run("verify", sid)["status"] == "refused"
    assert job.record(sid)["phase"] == "ready"


@pytest.mark.parametrize("endpoint", ("source", "destination"))
@pytest.mark.parametrize("key", ("device_uuid", "socket_uuid"))
def test_duplicate_checks_all_ordered_pair_selectors(job, endpoint, key):
    sid = job.stage()
    other = deepcopy(job.request)
    other["pair"][endpoint][key] = "aabbccdd-0000-4000-8000-777777777777"
    result = job.run(other)
    assert result["status"] == "stage_busy" and result["stage_id"] == sid
    assert "picker_script" not in result


def test_stale_id_cannot_select_live_stage(job):
    sid = job.stage()
    old = "84185203c9d34119b2114089bf62fa56"
    assert sid != old
    for operation in ("verify", "cleanup"):
        result = job.run(operation, old)
        assert result["status"] == "unknown_stage" and result["stage_id"] == old
    assert job.record(sid)["phase"] == "ready" and job.deleted == []


@pytest.mark.parametrize("malformed,error", (
    ("wrong_type", "Expected a ConnectCAD request"),
    ("stage_extra", "Invalid stage request fields"),
    ("document_extra", "Invalid document selector fields"),
    ("document_blank", "Expected a saved drawing name and path"),
    ("pair_extra", "Invalid pair selector fields"),
    ("endpoint_extra", "Invalid endpoint selector fields"),
    ("invalid_uuid", "Expected exact Device and Socket UUIDs"),
    ("invalid_signal", "Unsupported ConnectCAD signal"),
    ("verify_extra", "Invalid stage ID request fields"),
    ("invalid_id", "Invalid ConnectCAD stage ID"),
    ("invalid_op", "Unknown ConnectCAD operation"),
), ids=("wrong_type", "stage_extra", "document_extra", "document_blank", "pair_extra",
        "endpoint_extra", "invalid_uuid", "invalid_signal", "verify_extra", "invalid_id", "invalid_op"))
def test_reject_invalid_selector_before_context(job, malformed, error):
    action = deepcopy(job.request)
    if malformed == "wrong_type":
        action = ["stage"]
    elif malformed == "stage_extra":
        action["worksheet_uuid"] = action["pair"]["source"]["device_uuid"]
    elif malformed == "document_extra":
        action["document"]["is_current"] = True
    elif malformed == "document_blank":
        action["document"]["path"] = " "
    elif malformed == "pair_extra":
        action["pair"]["layer"] = "Design"
    elif malformed == "endpoint_extra":
        action["pair"]["source"]["device"] = "Source"
    elif malformed == "invalid_uuid":
        action["pair"]["source"]["device_uuid"] = "Source"
    elif malformed == "invalid_signal":
        action["signal"] = "line"
    elif malformed == "verify_extra":
        action = {"op": "verify", "stage_id": "84185203c9d34119b2114089bf62fa56",
                  "picker_outcome": "ok"}
    elif malformed == "invalid_id":
        action = {"op": "cleanup", "stage_id": "invalid"}
    else:
        action = {"op": "replace_circuit"}

    def guard(*args):
        pytest.fail("invalid request reached document inspection")

    result = job.run(action, guard=guard)
    assert result == {"status": "refused", "error": error}


@pytest.mark.parametrize("message", ("", "invalid\0reason"))
def test_verification_records_a_persistable_failure_reason(job, message):
    sid = job.stage()
    job.invoke(sid, returned=True)

    def guard(*args):
        raise RuntimeError(message)

    result = job.run("verify", sid, guard=guard)
    assert result["status"] == "unresolved"
    assert result["error"] == job.record(sid)["error"] == "RuntimeError"


@pytest.mark.parametrize("signal", ("???", "HDMI", "LINE"))
def test_stage_preserves_exact_supported_signals(job, signal):
    job.request["signal"] = signal
    for endpoint in job.request["pair"].values():
        socket = job.raw.GetObjectByUuid(endpoint["socket_uuid"])
        job.raw.fields(socket)["signal"] = signal
    sid = job.stage()
    assert job.record(sid)["signal"] == job.raw.formula[3][2] == signal


def test_runtime_id_framing(embedded):
    import ast
    import re
    import struct
    from vwmcp import app

    paths = [BRIDGE_SOURCE / "vwmcp_bridge.py"]
    paths += [HOST_SOURCE / "vwmcp" / (name + ".py")
              for name in ("cc_runtime", "cc_drawing", "cc_state", "queue_guard")]
    files = {path.name: path.read_bytes() for path in paths}

    def digest(contents):
        frames = []
        for name, raw in sorted(contents.items()):
            normalized = raw.decode().replace("\r\n", "\n").replace("\r", "\n")
            tree = ast.parse(normalized, feature_version=(3, 9))
            literal, = [node.value for node in tree.body if isinstance(node, ast.Assign)
                        and any(isinstance(target, ast.Name) and target.id == "RUNTIME_ID"
                                for target in node.targets)]
            assert re.fullmatch(r"[0-9a-f]{64}", literal.value)
            assert literal.value == app.EXPECTED_RUNTIME_ID
            raw = normalized.encode()
            offset = sum(len(line) + 1 for line in raw.split(b"\n")[:literal.lineno - 1])
            start = offset + literal.col_offset + 1
            for field in (name.encode(), raw[:start] + b"0" * 64 + raw[start + 64:]):
                frames.extend((struct.pack(">Q", len(field)), field))
        return hashlib.sha256(b"".join(frames)).hexdigest()

    installed = {name: (embedded.package / name).read_bytes() for name in files}
    assert digest(files) == digest(installed) == app.EXPECTED_RUNTIME_ID
    changed = dict(files)
    changed["cc_drawing.py"] += b"\n"
    assert digest(changed) != digest(files)
    for ending in (b"\r\n", b"\r"):
        assert digest({name: raw.replace(b"\n", ending) for name, raw in files.items()}) == digest(files)


@pytest.mark.parametrize("case", ("valid", "wrong_host", "bridge", "helper", "disk", "disk_id", "missing", "split",
                                  "capability", "origin", "spec_origin"))
def test_runtime_admission(embedded, monkeypatch, case):
    from vwmcp import app

    e, expected = embedded, app.EXPECTED_RUNTIME_ID
    if case == "wrong_host":
        expected = "a" * 64
    elif case in ("bridge", "helper"):
        module = e.bridge if case == "bridge" else e.drawing
        monkeypatch.setattr(module, "RUNTIME_ID", "a" * 64, raising=False)
    elif case == "disk":
        path = e.package / "cc_state.py"
        path.write_bytes(path.read_bytes() + b"\n# mixed installer cut\n")
    elif case == "disk_id":
        path = e.package / "cc_state.py"
        source = path.read_bytes()
        old = ('RUNTIME_ID = "%s"' % expected).encode()
        assert source.count(old) == 1
        path.write_bytes(source.replace(old, b'RUNTIME_ID = "' + b"a" * 64 + b'"'))
    elif case == "missing":
        (e.package / "queue_guard.py").unlink()
    elif case == "split":
        monkeypatch.setattr(e.bridge, "__package__", "")
    elif case == "capability":
        monkeypatch.setattr(e.bridge, "CIRCUIT_API", True, raising=False)
    elif case == "origin":
        monkeypatch.setattr(e.drawing, "__file__", str(HOST_SOURCE / "vwmcp" / "cc_drawing.py"))
    elif case == "spec_origin":
        monkeypatch.setattr(e.drawing.__spec__, "origin", str(HOST_SOURCE / "vwmcp" / "cc_drawing.py"))
    if case == "valid":
        assert e.runtime.require_runtime(e.bridge, expected) == e.package
    else:
        with pytest.raises(Exception, match="restart Vectorworks"):
            e.runtime.require_runtime(e.bridge, expected)


@pytest.mark.parametrize(("table", "contents"), (
    ("vs_types.json", None), ("vs_safety.json", None),
    ("vs_types.json", b"{}"), ("vs_safety.json", b"{}"),
    ("vs_types.json", b'{"f":{"CreateWS":{"a":"name, rows, cols","t":"???"}}}'),
    ("vs_safety.json", b'{"crash":[],"hang":[],"interactive":"SetWSCellFormula"}'),
    ("vs_safety.json", b'{"crash":[],"hang":[],"interactive":[]}'),
    ("vs_types.json", b'{"f": {}, "f": {"CreateWS":{"a":"name, rows, cols","t":"SII"}}}'),
), ids=("missing_types", "missing_safety", "empty_types", "empty_safety",
        "bad_type_codes", "bad_safety_value", "empty_policy", "duplicate_types"))
def test_fresh_check_refuses_invalid_warm_tables(job, table, contents):
    e = job
    assert e.bridge.load_tables(e.raw)["types"]
    path = e.package / table
    if contents is None:
        path.unlink()
    else:
        path.write_bytes(contents)
    with pytest.raises(Exception, match="checked.*tables"):
        e.bridge._fresh_checked_vs(e.raw, e.package)


def test_fresh_check_uses_current_disk_with_same_mtime(job):
    e = job
    old = e.bridge.load_tables(e.raw)
    path = e.package / "vs_safety.json"
    times = path.stat()
    data = json.loads(path.read_bytes())
    data["interactive"].append("CreateWS")
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert e.bridge.load_tables(e.raw) is old and "CreateWS" not in old["safety"]
    safe = e.bridge._fresh_checked_vs(e.raw, e.package)
    assert type(safe) is e.bridge.CheckedVS and safe._vw_dialogs is False
    with pytest.raises(e.bridge.VSUnsafeError):
        safe.CreateWS("unused", 4, 22)
    assert e.writes == []
