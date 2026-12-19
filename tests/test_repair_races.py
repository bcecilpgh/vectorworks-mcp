"""Synthetic repair races through the host and menu entry points."""

import contextlib
import importlib.util
import os
import subprocess
import sys
import threading
from pathlib import Path
from queue import Queue
from types import SimpleNamespace

import pytest
import vwmcp_bridge as menu

from vwmcp import app, cc_state, doctor, install, queue_guard, server
from vwmcp.tools import generic
from vwmcp.client import Bridge, BridgeBusy

from test_bridge import write_job

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX directory locks")

_CHILD = """
import sys
from pathlib import Path
source, action, *paths = sys.argv[1:]
sys.path.insert(0, source)
from vwmcp import install, queue_guard
from vwmcp.client import Bridge, BridgeBusy
queue_guard.on_mac = lambda: True
if action == "queue":
    sys.path.insert(0, str(Path(source).parent / "vw-plugin/vwmcp"))
    import vwmcp_bridge
    vwmcp_bridge._run_pending = lambda *args: sys.exit("menu claim entered")
    for home in map(Path, paths):
        try:
            Bridge(home, trigger=lambda: sys.exit("trigger ran"), claim_timeout=.01).run("6 * 7")
        except BridgeBusy:
            print("busy")
        try:
            with queue_guard.jobs(home, exclusive=True, create=False):
                print("picker acquired")
        except queue_guard.QueueBusy:
            print("picker busy")
        assert vwmcp_bridge.run_pending(home, vs_module=object()) == 0
        print("menu busy")
elif action == "install":
    target, home = map(Path, paths)
    try:
        install.install_plugin(target, home, platform="darwin")
    except RuntimeError as exc:
        print(exc)
    else:
        print("installed")
elif action == "interrupt":
    import os
    target, home, cut = paths
    publish = install._publish
    writes = 0

    def interrupted(path, data):
        global writes
        if int(cut) == 0:
            print("before:" + path.name, flush=True)
            os._exit(75)
        publish(path, data)
        writes += 1
        if writes == int(cut):
            print("after:" + path.name, flush=True)
            os._exit(75)

    install._publish = interrupted
    install.install_plugin(Path(target), Path(home), platform="darwin")
    sys.exit("did not hit publication cut")
elif action == "locks":
    from contextlib import ExitStack
    with ExitStack() as stack:
        for home in map(Path, paths):
            assert stack.enter_context(queue_guard.jobs(home, exclusive=True, create=False)) is not None
        print(len(paths))
"""


def _run_child(isolated_python, action, *paths, user=None, expected_status=0):
    imports, env = isolated_python
    source = Path(__file__).resolve().parents[1] / "src"
    assert Path(imports[0]) == source
    if user is not None:
        env = {**env, "HOME": str(user)}
    child = subprocess.run(
        [sys.executable, "-B", "-c", _CHILD, str(source), action, *map(str, paths)],
        env=env, text=True, capture_output=True, timeout=12,
    )
    assert child.returncode == expected_status, (child.stdout, child.stderr)
    return child.stdout.splitlines()


@pytest.fixture
def repair_world(tmp_path, monkeypatch):
    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    home = tmp_path / "user"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    target = install.plugin_dir("2027", platform="darwin", home=home)
    return home, target, tmp_path / "previous home", tmp_path / "next home"


def _check_options(home):
    return dict(home=home, vw_version="2027", platform="darwin", uptime=lambda: 600,
                environ={"VWMCP_VW_VERSION": "2027"}, apps=home / "Applications", now=10_000)


def _inventory(path):
    return {p.relative_to(path): p.read_bytes() if p.is_file() else None for p in path.rglob("*")}


@pytest.mark.parametrize("which", ["selected", "served", "absent-default"])
@pytest.mark.parametrize("conflict", ["legacy", "queued", "stage"])
def test_both_homes(repair_world, which, conflict):
    home, target, previous, selected = repair_world
    if which == "absent-default":
        blocked = home / ".vwmcp"
    else:
        install.install_plugin(target, previous, platform="darwin")
        blocked = selected if which == "selected" else previous
    if conflict == "legacy":
        (blocked / "connectcad-stages").mkdir(parents=True)
        (blocked / "connectcad-stages" / "keep").write_bytes(b"legacy evidence")
    elif conflict == "queued":
        (blocked / "jobs").mkdir(parents=True, exist_ok=True)
        (blocked / "jobs" / "old.json").write_bytes(b"queued")
    else:
        (blocked / "jobs").mkdir(parents=True, exist_ok=True)
        stage = blocked / "connectcad-live"
        stage.mkdir(parents=True, mode=0o700)
        (stage / "ambiguous").touch()
    before = _inventory(blocked), _inventory(target)
    with pytest.raises(RuntimeError, match={"legacy": "legacy", "queued": "busy", "stage": "stage"}[conflict]):
        install.install_plugin(target, selected, platform="darwin")
    assert (_inventory(blocked), _inventory(target)) == before
    if conflict == "legacy" and which != "selected":
        assert not selected.exists()


def test_publish_home(repair_world, fake_vs, monkeypatch):
    home, target, previous, selected = repair_world
    default = home / ".vwmcp"
    install.install_plugin(target, previous, platform="darwin")
    write_job(default, "untouched", "6 * 7")
    before = _inventory(default)
    setting = target / install.HOME_FILE
    monkeypatch.setattr(menu, "HOME_FILE", str(setting))
    monkeypatch.setattr(menu, "DEFAULT_ROOT", str(default))
    opened, resume = threading.Event(), threading.Event()
    real_sender = queue_guard.sender

    @contextlib.contextmanager
    def paused(*args, **kwargs):
        opened.set()
        assert resume.wait(8)
        with real_sender(*args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "sender", paused)
    result = []
    thread = threading.Thread(target=lambda: result.append(menu.run_pending(vs_module=fake_vs)))
    old_bytes = setting.read_bytes()
    selected_bytes = (str(selected) + "\n").encode()
    observed = [old_bytes]
    read_requests, receipts = Queue(), Queue()
    replace = os.replace

    def read_setting():
        while read_requests.get(timeout=12):
            try:
                receipts.put(setting.read_bytes())
            except FileNotFoundError:
                receipts.put(None)

    def observe_setting():
        read_requests.put(True)
        observed.append(receipts.get(timeout=12))

    def observe(source, dest, *args, **kwargs):
        if Path(dest).parent == target:
            observe_setting()
        replace(source, dest, *args, **kwargs)
        if Path(dest).parent == target:
            observe_setting()

    monkeypatch.setattr(os, "replace", observe)
    reader = threading.Thread(target=read_setting)
    reader.start()
    thread.start()
    try:
        assert opened.wait(8)
        install.install_plugin(target, selected, platform="darwin")
        assert observed[-2:] == [old_bytes, selected_bytes]
        assert set(observed[:-1]) == {old_bytes}
        assert setting.read_bytes() == selected_bytes
    finally:
        resume.set()
        read_requests.put(False)
        thread.join(8)
        reader.join(8)
    assert result == [0] and _inventory(default) == before
    assert not (previous / "results").exists() and not (selected / "results").exists()


def test_doctor_exclusion(repair_world, isolated_python, monkeypatch):
    home, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    (selected / "results").mkdir(parents=True)
    stale = selected / "results" / "old.json"
    stale.write_bytes(b"stale")
    os.utime(stale, (1, 1))
    original = target / "vwmcp_bridge.py"
    original.write_bytes(original.read_bytes() + b"\n# same-version local drift\n")
    original_replace = os.replace
    unlink = Path.unlink
    admissions = {}

    def before_prune(path, *args, **kwargs):
        if path == stale:
            admissions["prune"] = _run_child(isolated_python, "queue", selected, previous)
        return unlink(path, *args, **kwargs)

    def probe(source, dest, *args, **kwargs):
        if Path(dest) == original:
            assert not stale.exists()
            admissions["install"] = _run_child(isolated_python, "queue", selected, previous)
        return original_replace(source, dest, *args, **kwargs)

    monkeypatch.setattr(os, "replace", probe)
    monkeypatch.setattr(Path, "unlink", before_prune)
    checks, installed = doctor.fix_and_check(selected, **_check_options(home))
    assert next(c for c in checks if c.name == "bridge").ok
    busy = ["busy", "picker busy", "menu busy"] * 2
    assert installed and admissions == {"prune": busy, "install": busy}
    assert "removed 1 stale results" in next(c for c in checks if c.name == "runtime").detail
    assert _run_child(isolated_python, "locks", selected, previous) == ["2"]


def test_repair_exits(repair_world, isolated_python, monkeypatch):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    old_bytes = (target / install.HOME_FILE).read_bytes()
    original_replace = os.replace

    def failed_replace(source, dest, *args, **kwargs):
        if Path(dest) == target / install.HOME_FILE:
            raise OSError("injected publication failure")
        return original_replace(source, dest, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failed_replace)
    with pytest.raises(RuntimeError, match="partial install.*restart"):
        install.install_plugin(target, selected, platform="darwin")
    assert (target / install.HOME_FILE).read_bytes() == old_bytes
    assert _run_child(isolated_python, "locks", selected, previous) == ["2"]


def test_first_install_excludes_competitor(repair_world, isolated_python, monkeypatch):
    home, target, previous, selected = repair_world
    assert not target.exists()
    install_locked = install._install_locked
    outcomes = []

    def compete(operation, **kwargs):
        assert not target.exists()
        outcomes.extend(_run_child(isolated_python, "install", target, previous, user=home))
        return install_locked(operation, **kwargs)

    monkeypatch.setattr(install, "_install_locked", compete)
    install.install_plugin(target, selected, platform="darwin")
    assert len(outcomes) == 1 and "busy" in outcomes[0]
    assert queue_guard.setting(target / install.HOME_FILE, home / ".vwmcp")[2] == selected


def test_empty_stage_only_doctor_removes(repair_world, fake_vs):
    home, target, _, selected = repair_world
    stage_id = "f2fe773e323c4508ba023af736522d2b"
    stage = selected / "connectcad-live" / stage_id
    stage.mkdir(mode=0o700, parents=True)
    stage.parent.chmod(0o700)
    assert cc_state.snapshot(selected, stage_id) is None
    install.install_plugin(target, selected, platform="darwin")
    assert stage.is_dir()
    checks = doctor.run_checks(root=selected, fix=True, **_check_options(home))
    assert next(c for c in checks if c.name == "runtime").ok
    assert not stage.exists()
    assert cc_state.snapshot(selected, stage_id) is None
    assert fake_vs.calls == []


def test_mcp_doctor_fix_diagnoses_server_alias(repair_world, monkeypatch):
    home, target, _, selected = repair_world
    alias = home / "alias"
    selected.mkdir()
    alias.symlink_to(selected, target_is_directory=True)
    install.install_plugin(target, alias, platform="darwin")
    assert queue_guard.setting(target / install.HOME_FILE, home / ".vwmcp")[2] == selected
    before = _inventory(target)
    fix = doctor.fix_and_check
    monkeypatch.setattr(app, "get_bridge", lambda: SimpleNamespace(root=alias))
    monkeypatch.setattr(doctor, "fix_and_check", lambda root: fix(root, **_check_options(home)))
    out = generic.vw_doctor(fix=True)
    assert out["ok"] is False and "installed" not in out
    assert "VWMCP_HOME" in out["next_step"] and "exact absolute path" in out["next_step"]
    assert _inventory(target) == before


@pytest.mark.parametrize("entry_point", ["cli", "mcp"])
def test_doctor_refuses_server_alias_before_repair(repair_world, monkeypatch, capsys, entry_point):
    home, target, _, selected = repair_world
    alias = home / "server home link"
    selected.mkdir()
    alias.symlink_to(selected, target_is_directory=True)
    old = selected / "results" / "old.json"
    old.parent.mkdir()
    old.write_text("{}")
    os.utime(old, (1, 1))
    options = _check_options(home)
    if entry_point == "cli":
        install.install_plugin(target, selected, platform="darwin")
    before_target, before_home = _inventory(target.parent), _inventory(selected)
    if entry_point == "cli":
        run_checks = doctor.run_checks
        monkeypatch.setattr(doctor, "run_checks", lambda **kwargs: run_checks(
            root=alias, **{**options, **kwargs},
        ))
        monkeypatch.setattr(sys, "argv", ["vwmcp", "doctor", "--fix", "--vw-version", "2027"])
        with pytest.raises(SystemExit) as exit_status:
            server.main()
        assert exit_status.value.code == 1
        output = capsys.readouterr().out
        assert "FAIL runtime" in output and "canonical" in output and "VWMCP_HOME" in output
    else:
        fix = doctor.fix_and_check
        monkeypatch.setattr(app, "get_bridge", lambda: SimpleNamespace(root=alias))
        monkeypatch.setattr(doctor, "fix_and_check", lambda root: fix(root, **options))
        result = generic.vw_doctor(fix=True)
        assert result["ok"] is False and "installed" not in result
        runtime = next(c for c in result["checks"] if c["name"] == "runtime")
        assert runtime["ok"] is False and "canonical" in runtime["detail"]
        assert "exact absolute path" in result["next_step"]
        assert not target.exists() and not (home / ".vwmcp").exists()
    assert _inventory(target.parent) == before_target
    assert _inventory(selected) == before_home


@pytest.mark.parametrize("install_bridge", [False, True])
def test_doctor_repairs_canonical_missing_home(repair_world, install_bridge):
    home, target, _, selected = repair_world
    selected = selected / "nested"
    assert not selected.parent.exists()
    options = _check_options(home)
    if install_bridge:
        checks, installed = doctor.fix_and_check(selected, **options)
        assert installed and (target / install.HOME_FILE).read_text().strip() == str(selected)
    else:
        checks = doctor.run_checks(root=selected, fix=True, **options)
        assert not target.exists()
    assert (selected / "jobs").is_dir()
    assert next(c for c in checks if c.name == "runtime").ok is True


def test_mcp_doctor_reports_empty_stage_prune(repair_world):
    home, target, _, selected = repair_world
    install.install_plugin(target, selected, platform="darwin")
    stage = selected / "connectcad-live" / "f2fe773e323c4508ba023af736522d2b"
    stage.mkdir(mode=0o700, parents=True)
    stage.parent.chmod(0o700)
    checks, installed = doctor.fix_and_check(selected, **_check_options(home))
    runtime = next(c for c in checks if c.name == "runtime")
    assert runtime.ok is True and "removed 1 empty ConnectCAD stage directory" in runtime.detail
    assert installed is None and not stage.exists()


@pytest.mark.parametrize("selection", ["relative", "", "/ambiguous/../queue", "/path\r", "/path\n", "/path\udcff"])
def test_invalid_selected_home_writes_nothing(repair_world, selection):
    _, target, previous, _ = repair_world
    install.install_plugin(target, previous, platform="darwin")
    before = _inventory(target)
    with pytest.raises(RuntimeError, match="home|UTF-8"):
        install.install_plugin(target, selection, platform="darwin")
    assert _inventory(target) == before


def test_setting_change_before_lock_refuses(repair_world, monkeypatch, isolated_python):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    setting_path = target / install.HOME_FILE
    original = _inventory(target)
    changed = (str(selected) + "\n").encode()
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def change_setting(*args, **kwargs):
        setting_path.write_bytes(changed)
        with jobs(*args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", change_setting)
    with pytest.raises(install.RepairError, match="setting changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert _inventory(target) == {**original, Path(install.HOME_FILE): changed}
    assert _run_child(isolated_python, "locks", previous, selected) == ["2"]


def test_matching_path_alias_takes_one_lock(repair_world, tmp_path, monkeypatch):
    _, target, previous, _ = repair_world
    install.install_plugin(target, previous, platform="darwin")
    alias = tmp_path / "previous alias"
    alias.symlink_to(previous, target_is_directory=True)
    jobs = queue_guard.jobs
    opened = []

    @contextlib.contextmanager
    def record(home, *args, **kwargs):
        opened.append(home)
        with jobs(home, *args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", record)
    install.install_plugin(target, alias, platform="darwin")
    assert opened == [previous]
    assert (target / install.HOME_FILE).read_bytes() == (str(previous) + "\n").encode()


@pytest.mark.parametrize("leaf", [
    install.HOME_FILE, install.BRIDGE_FILE, "__init__.py", "cc_state.py",
    "vs_safety.json", install.MENU_COMMAND_FILE,
])
def test_unsafe_install_entry_is_not_followed(repair_world, tmp_path, leaf):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    destination = (target.parent if leaf == install.MENU_COMMAND_FILE else target) / leaf
    victim = tmp_path / "foreign file"
    victim.write_bytes(destination.read_bytes())
    contents = victim.read_bytes()
    destination.unlink()
    destination.symlink_to(victim)
    inventory = _inventory(target)
    with pytest.raises(install.RepairError, match="regular"):
        install.install_plugin(target, selected, platform="darwin")
    assert destination.is_symlink() and victim.read_bytes() == contents
    assert _inventory(target) == inventory


@pytest.mark.parametrize("leaf", [install.HOME_FILE, install.BRIDGE_FILE])
def test_unreadable_install_entry_is_refused(repair_world, monkeypatch, leaf):
    home, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    before = _inventory(target)
    open_file = os.open

    def deny(path, *args, **kwargs):
        if path == target / leaf:
            raise PermissionError(f"unreadable {leaf}")
        return open_file(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)
    with pytest.raises(install.RepairError, match=f"unreadable {leaf}"):
        install.install_plugin(target, selected, platform="darwin")
    check = doctor.check_bridge(home, "2027", "darwin", selected)
    assert check.ok is False and f"unreadable {leaf}" in check.detail
    assert not selected.exists() and _inventory(target) == before


def test_doctor_refuses_legacy_in_cli_and_mcp(repair_world, monkeypatch, capsys):
    home, target, _, selected = repair_world
    marker = selected / "connectcad-stages"
    marker.mkdir(parents=True)
    (marker / "evidence").write_bytes(b"old job reference")
    original = _inventory(selected)
    checks, fix = doctor.run_checks, doctor.fix_and_check
    options = _check_options(home)
    monkeypatch.setattr(doctor, "run_checks", lambda **kwargs: checks(
        root=selected, **{**options, **kwargs},
    ))
    monkeypatch.setattr(doctor, "fix_and_check", lambda root: fix(root, **options))
    monkeypatch.setattr(app, "get_bridge", lambda: Bridge(selected, trigger=lambda: None))
    monkeypatch.setattr(sys, "argv", ["vwmcp", "doctor", "--fix", "--vw-version", "2027"])
    with pytest.raises(SystemExit) as exit_status:
        server.main()
    assert exit_status.value.code == 1
    output = capsys.readouterr().out
    assert "FAIL repair" in output and "legacy" in output and "2027" in output
    out = generic.vw_doctor(fix=True)
    assert out["ok"] is False and "installed" not in out
    assert any(c["name"] == "repair" and c["ok"] is False for c in out["checks"])
    assert str(selected) in out["next_step"]
    assert _inventory(selected) == original and not target.exists()


def test_cli_install_explicit_target_and_invalid_home(repair_world, tmp_path, monkeypatch, capsys):
    home, automatic_target, _, selected = repair_world
    explicit = tmp_path / "explicit folder" / "vwmcp"
    real_install = install.install_plugin
    monkeypatch.setattr(install, "install_plugin", lambda target, home: real_install(target, home, platform="darwin"))
    argv = ["vwmcp", "install-plugin", "--vw-version", "2027", "--target", str(explicit), "--home"]
    monkeypatch.setattr(sys, "argv", [*argv, str(selected) + "\n"])
    with pytest.raises(SystemExit, match="Install refused.*home"):
        server.main()
    assert not explicit.exists() and not selected.exists()
    monkeypatch.setattr(sys, "argv", [*argv, str(selected)])
    server.main()
    assert "Installed" in capsys.readouterr().out
    assert (explicit / install.HOME_FILE).read_text().strip() == str(selected)
    assert not automatic_target.exists()


_FRESH_PUBLICATIONS = (
    install.HOME_FILE, "__init__.py", "queue_guard.py", "cc_state.py", "cc_drawing.py",
    "cc_runtime.py", "vs_types.json", "vs_safety.json", install.BRIDGE_FILE, install.MENU_COMMAND_FILE,
)


@pytest.mark.skipif(sys.platform != "darwin", reason="menu is loaded from a real Mac plug-in")
@pytest.mark.parametrize(("cut", "menu_exists"), [
    *((i, False) for i in range(len(_FRESH_PUBLICATIONS) + 1)),
    (0, True), (len(_FRESH_PUBLICATIONS) - 1, True),
])
def test_fresh_private_install_abrupt_exit(repair_world, isolated_python, fake_vs, cut, menu_exists):
    home, target, _, selected = repair_world
    default = home / ".vwmcp"
    if menu_exists:
        target.parent.mkdir(parents=True)
        (target.parent / install.MENU_COMMAND_FILE).write_bytes(b"pre-existing command")
    marker = ("before:" + install.HOME_FILE) if cut == 0 else ("after:" + _FRESH_PUBLICATIONS[cut - 1])
    assert _run_child(isolated_python, "interrupt", target, selected, cut, user=home,
                      expected_status=75) == [marker]
    assert _run_child(isolated_python, "locks", default, selected) == ["2"]
    write_job(default, "default", "6 * 7")
    before = _inventory(default)
    bridge = target / install.BRIDGE_FILE
    if bridge.exists():
        name = "offline_fresh_menu"
        spec = importlib.util.spec_from_file_location(
            name, target / "__init__.py", submodule_search_locations=[str(target)],
        )
        package = importlib.util.module_from_spec(spec)
        sys.modules[name] = package
        try:
            spec.loader.exec_module(package)
            embedded = importlib.import_module(name + ".vwmcp_bridge")
            assert Path(embedded.__file__) == bridge
            assert embedded.run_pending(vs_module=fake_vs) == 0
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]
    assert _inventory(default) == before


def test_absent_setting_serves_only_default(repair_world, monkeypatch, fake_vs):
    home, target, _, _ = repair_world
    default = home / ".vwmcp"
    install.install_plugin(target, platform="darwin")
    setting = target / install.HOME_FILE
    assert not setting.exists()
    monkeypatch.setattr(menu, "HOME_FILE", str(setting))
    monkeypatch.setattr(menu, "DEFAULT_ROOT", str(default))
    write_job(default, "default", "6 * 7")
    assert menu.run_pending(vs_module=fake_vs) == 1
    assert (default / "results/default.json").is_file()


def test_mac_repair_refuses_unsafe_runtime_library_directory(repair_world, tmp_path):
    home, target, _, selected = repair_world
    install.install_plugin(target, selected, platform="darwin")
    (selected / "results").mkdir()
    stale = selected / "results/stale.json"
    stale.write_bytes(b"keep on refusal")
    os.utime(stale, (1, 1))
    external = tmp_path / "other"
    external.mkdir()
    library = external / "old.py"
    library.write_bytes(b"keep outside job home")
    os.utime(library, (1, 1))
    (selected / "lib").symlink_to(external, target_is_directory=True)
    checks, installed = doctor.fix_and_check(selected, **{**_check_options(home), "now": 7 * 86400 + 100})
    assert installed is None and any(c.name == "repair" and c.ok is False for c in checks)
    assert stale.read_bytes() == b"keep on refusal" and library.read_bytes() == b"keep outside job home"


def test_late_legacy_recheck_refuses_before_install(repair_world, monkeypatch):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    before = _inventory(target)
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def insert_marker(home, *args, **kwargs):
        with jobs(home, *args, **kwargs) as fd:
            (selected / "connectcad-stages").mkdir(exist_ok=True)
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", insert_marker)
    with pytest.raises(install.RepairError, match="legacy"):
        install.install_plugin(target, selected, platform="darwin")
    assert _inventory(target) == before


def test_bridge_appearance_before_lock_refuses(repair_world, monkeypatch):
    _, target, _, selected = repair_world
    arrived = b"earlier install"
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def populate(home, *args, **kwargs):
        with jobs(home, *args, **kwargs) as fd:
            target.mkdir(parents=True, exist_ok=True)
            (target / install.BRIDGE_FILE).write_bytes(arrived)
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", populate)
    with pytest.raises(install.RepairError, match="Bridge changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert _inventory(target) == {Path(install.BRIDGE_FILE): arrived}


@pytest.mark.parametrize("where", ["file", "directory"])
def test_setting_sync_failure_stops_before_bridge(repair_world, monkeypatch, isolated_python, where):
    home, target, _, selected = repair_world
    fsync = os.fsync

    def cut(fd):
        import stat
        info = os.fstat(fd)
        if target.exists():
            is_dir = stat.S_ISDIR(info.st_mode)
            if is_dir == (where == "directory"):
                raise OSError(f"{where} sync failed")
        return fsync(fd)

    monkeypatch.setattr(os, "fsync", cut)
    with pytest.raises(install.RepairError, match=f"partial install.*{where} sync failed"):
        install.install_plugin(target, selected, platform="darwin")
    assert not (target / install.BRIDGE_FILE).exists()
    setting = target / install.HOME_FILE
    if where == "file":
        assert not setting.exists()
    else:
        assert setting.read_bytes() == (str(selected) + "\n").encode()
    assert _run_child(isolated_python, "locks", home / ".vwmcp", selected) == ["2"]


def test_jobs_directory_replaced_before_lock_refuses(repair_world, monkeypatch):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    old = _inventory(target)
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def replace_jobs(home, *args, **kwargs):
        if home == selected:
            (home / "jobs").rename(home / "old-jobs")
            (home / "jobs").mkdir()
        with jobs(home, *args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", replace_jobs)
    with pytest.raises(install.RepairError, match="Jobs directory changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert _inventory(target) == old


def test_nonempty_verified_stage_refuses_cleanup_and_install(repair_world):
    home, target, _, selected = repair_world
    stage_id = "f2fe773e323c4508ba023af736522d2b"
    selected.mkdir()
    with cc_state.locked(selected) as root:
        stage = root / stage_id
        stage.mkdir(mode=0o700)
        (stage / "stage.json").write_bytes(b"stage data to preserve")
    checks, installed = doctor.fix_and_check(selected, **_check_options(home))
    assert installed is None and any(c.name == "repair" and "active" in c.detail for c in checks)
    assert (stage / "stage.json").read_bytes() == b"stage data to preserve"
    assert not target.exists()


def test_installed_byte_verification_precedes_home_change(repair_world, monkeypatch):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    setting = target / install.HOME_FILE
    original = setting.read_bytes()
    publish = install._publish

    def corrupt(path, data):
        if path == target / "queue_guard.py":
            data += b"\n# corrupt at publication\n"
        return publish(path, data)

    monkeypatch.setattr(install, "_publish", corrupt)
    with pytest.raises(install.RepairError, match="Installed bytes differ.*queue_guard.py"):
        install.install_plugin(target, selected, platform="darwin")
    assert setting.read_bytes() == original


@pytest.mark.parametrize("destination", ["home", "target"])
@pytest.mark.parametrize("existing_stage", [False, True])
def test_repair_overlap_preserves_stage_tree(repair_world, destination, existing_stage):
    home, target, _, selected = repair_world
    served = home / ".vwmcp"
    stage_root = served / "connectcad-live"
    stage = stage_root / "f2fe773e323c4508ba023af736522d2b"
    if existing_stage:
        stage.mkdir(mode=0o700, parents=True)
        stage_root.chmod(0o700)
    if destination == "home":
        selected = stage
    else:
        target = stage / "vwmcp"
    before = _inventory(home), _inventory(target), selected.exists()
    with pytest.raises(install.RepairError, match="overlaps"):
        install.install_plugin(target, selected, platform="darwin")
    assert (_inventory(home), _inventory(target), selected.exists()) == before


def test_install_requires_exact_resolved_home_spelling(repair_world):
    home, target, _, parent = repair_world
    parent.mkdir()
    alias = parent.with_name(parent.name.upper())
    if not alias.exists():
        pytest.skip("case-sensitive filesystem")
    assert alias.samefile(parent)
    selected = parent / "missing home"

    with pytest.raises(install.RepairError, match="Noncanonical") as refusal:
        install.install_plugin(target, alias / selected.name, platform="darwin")
    assert str(selected) in str(refusal.value)
    assert not list(home.iterdir())
    assert not list(parent.iterdir())

    install.install_plugin(target, selected, platform="darwin")
    assert (target / install.HOME_FILE).read_text() == str(selected) + "\n"
    assert (selected / "jobs").is_dir()
    with cc_state._home(selected):
        pass


@pytest.mark.parametrize(("previous_name", "selected_name"), [
    ("Shelf", "shelf"), ("shelf", "Shelf"), ("Shelf", "Shelf"),
])
@pytest.mark.parametrize("shared_queue", [False, True])
def test_install_creates_archived_home_with_selected_spelling(
    repair_world, previous_name, selected_name, shared_queue,
):
    home, target, _, _ = repair_world
    previous_parent, selected_parent = home / previous_name, home / selected_name
    previous = previous_parent if shared_queue else previous_parent / "A" / "data"
    selected = selected_parent if shared_queue else selected_parent / "B" / "live"
    install.install_plugin(target, previous, platform="darwin")
    (previous / "retain").write_bytes(b"archived evidence")
    archived = previous_parent.rename(home / "archived")
    saved = _inventory(archived)
    assert not previous.exists() and not selected.exists()

    install.install_plugin(target, selected, platform="darwin")

    assert (target / install.HOME_FILE).read_text() == str(selected) + "\n"
    assert _inventory(archived) == saved
    with cc_state._home(selected) as parent, cc_state._directory(parent, "jobs") as jobs:
        assert os.path.samestat(os.fstat(jobs), (selected / "jobs").stat())
    if not shared_queue:
        assert (previous / "jobs").is_dir()
    checks = doctor.run_checks(root=selected, **_check_options(home))
    assert {c.name: c.ok for c in checks if c.name in ("bridge", "runtime")} == {
        "bridge": True, "runtime": True,
    }


def test_shared_queue_uses_exact_selected_home_for_stage_checks(repair_world, monkeypatch):
    _, target, _, selected = repair_world
    install.install_plugin(target, selected, platform="darwin")
    stale = selected.with_name(selected.name.upper())
    if not stale.exists():
        pytest.skip("case-sensitive filesystem")
    assert stale.samefile(selected)
    with cc_state.locked(selected):
        pass
    stage_before = _inventory(selected)
    (target / install.HOME_FILE).write_text(str(stale) + "\n")
    jobs, require_idle = queue_guard.jobs, queue_guard.require_idle
    acquired, checked = [], []

    @contextlib.contextmanager
    def record_jobs(home, **options):
        with jobs(home, **options) as fd:
            acquired.append(install._identity(home / "jobs"))
            yield fd

    def record_idle(home, **options):
        require_idle(home, **options)
        checked.append(home)

    monkeypatch.setattr(queue_guard, "jobs", record_jobs)
    monkeypatch.setattr(queue_guard, "require_idle", record_idle)
    install.install_plugin(target, selected, platform="darwin")

    assert acquired == [install._identity(selected / "jobs")]
    assert set(checked) == {selected, stale}
    assert (target / install.HOME_FILE).read_text() == str(selected) + "\n"
    assert _inventory(selected) == stage_before


@pytest.mark.parametrize("entry", ["install", "doctor-install", "doctor-prune"])
def test_repair_refuses_late_home_spelling_change(repair_world, monkeypatch, entry):
    home, target, previous, _ = repair_world
    install.install_plugin(target, previous, platform="darwin")
    parent = home / "Studio"
    selected = parent / "Rooms" / "Working"
    after = home / "studio" / selected.relative_to(parent)
    (selected / "jobs").mkdir(parents=True)
    if not after.exists():
        pytest.skip("case-sensitive filesystem")
    assert after.samefile(selected)
    stale = selected / "jobs" / "keep.cancelled"
    stale.write_bytes(b"terminal job")
    os.utime(stale, (1, 1))
    before = _inventory(target.parent), _inventory(selected)
    acquired = []
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def rename_under_leases(home, **options):
        with jobs(home, **options) as fd:
            assert options["exclusive"]
            info = os.fstat(fd)
            acquired.append((info.st_dev, info.st_ino))
            if len(acquired) == 2:
                parent.rename(parent.with_name("temporary")).rename(after.parents[1])
                assert after.samefile(selected)
            yield fd

    def unexpected_prune(*args):
        pytest.fail("Doctor entered prune after the selected spelling changed")

    monkeypatch.setattr(queue_guard, "jobs", rename_under_leases)
    monkeypatch.setattr(doctor, "_prune", unexpected_prune)
    if entry == "install":
        with pytest.raises(install.RepairError, match="Noncanonical") as refusal:
            install.install_plugin(target, selected, platform="darwin")
        detail = str(refusal.value)
    else:
        if entry == "doctor-install":
            checks, installed = doctor.fix_and_check(root=selected, **_check_options(home))
            assert installed is None
        else:
            checks = doctor.run_checks(root=selected, fix=True, **_check_options(home))
        assert any(c.name == "runtime" and c.ok is False for c in checks)
        detail = next(c.detail for c in checks if c.name == "repair" and c.ok is False)
    assert f"Noncanonical bridge home {selected}. Use {after}" == detail
    assert len(acquired) == len(set(acquired)) == 2 and acquired == sorted(acquired)
    assert (_inventory(target.parent), _inventory(after)) == before


def test_install_refuses_wrong_jobs_spelling(repair_world):
    _, target, _, selected = repair_world
    (selected / "JOBS").mkdir(parents=True)
    if not (selected / "jobs").exists():
        pytest.skip("case-sensitive filesystem")
    assert (selected / "jobs").samefile(selected / "JOBS")
    before = _inventory(selected)
    with pytest.raises(install.RepairError, match="Noncanonical ConnectCAD directory name") as refusal:
        install.install_plugin(target, selected, platform="darwin")
    assert str(selected / "jobs") in str(refusal.value)
    assert not target.parent.exists() and _inventory(selected) == before


def test_install_compares_selected_jobs_to_lease_after_idle_checks(repair_world, monkeypatch):
    _, target, previous, selected = repair_world
    install.install_plugin(target, previous, platform="darwin")
    before = _inventory(target.parent)
    require_idle = queue_guard.require_idle
    checked = set()

    def replace_after_idle(home, *, jobs_fd):
        require_idle(home, jobs_fd=jobs_fd)
        checked.add(home)
        if checked == {selected, previous}:
            jobs = selected / "jobs"
            jobs.rename(selected / "old-jobs")
            jobs.mkdir()
            assert (selected / "old-jobs").is_dir() and not jobs.samefile(selected / "old-jobs")

    monkeypatch.setattr(queue_guard, "require_idle", replace_after_idle)
    with pytest.raises(install.RepairError, match="The locked jobs directory has changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert checked == {selected, previous} and _inventory(target.parent) == before


@pytest.mark.parametrize("linked", [False, True])
def test_install_refuses_resolved_filesystem_root(repair_world, monkeypatch, linked):
    home, target, _, selected = repair_world
    if linked:
        selected.symlink_to("/", target_is_directory=True)
    else:
        selected = Path("/")
    assert install.home_bytes(selected)[0] == Path("/")
    before = _inventory(home)

    def stop_before_any_root_operations(*args):
        pytest.fail("A root selection passed the installer preflight")

    monkeypatch.setattr(install, "_exact_home", stop_before_any_root_operations)
    with pytest.raises(install.RepairError, match="filesystem root"):
        install.install_plugin(target, selected, platform="darwin")
    assert _inventory(home) == before


def test_stage_overlap_through_case_variant(repair_world):
    home, target, _, _ = repair_world
    served = home / ".vwmcp"
    served.mkdir()
    probe = served / "CaseProbe"
    probe.touch()
    if not (served / "caseprobe").exists():
        pytest.skip("case-sensitive filesystem")
    before = _inventory(home)
    with pytest.raises(install.RepairError, match="overlaps"):
        install.install_plugin(target, served / "ConnectCAD-Live" / "protected", platform="darwin")
    assert not target.exists() and _inventory(home) == before


@pytest.mark.parametrize("which", ["default", "served-default", "selected", "target"])
def test_repair_rereads_original_aliases(repair_world, tmp_path, monkeypatch, which):
    home, target, _, selected = repair_world
    initial, redirected = tmp_path / "initial", tmp_path / "redirected"
    initial.mkdir()
    (redirected / "jobs").mkdir(parents=True)
    (redirected / "jobs" / "pending.json").write_bytes(b"protected pending job")
    alias = home / ".vwmcp" if which in ("default", "served-default") else tmp_path / "alias"
    alias.symlink_to(initial, target_is_directory=True)
    if which == "default":
        selected = None
    elif which == "selected":
        selected = alias
    elif which == "target":
        target = alias / "vwmcp"
    jobs = queue_guard.jobs
    moved = []

    @contextlib.contextmanager
    def redirect(*args, **kwargs):
        if not moved:
            alias.unlink()
            alias.symlink_to(redirected, target_is_directory=True)
            moved.append(True)
        with jobs(*args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", redirect)
    before = _inventory(redirected)
    with pytest.raises(install.RepairError, match="changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert moved and alias.resolve() == redirected
    assert _inventory(redirected) == before
    assert not target.exists() and not (initial / "vwmcp").exists()


def test_empty_target_parent_exchange_is_detected(repair_world, monkeypatch):
    _, target, _, selected = repair_world
    parent = target.parent
    parent.mkdir(parents=True)
    saved = parent.with_name("saved Plug-ins")
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def exchange(*args, **kwargs):
        if not saved.exists():
            parent.rename(saved)
            parent.mkdir()
        with jobs(*args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", exchange)
    with pytest.raises(install.RepairError, match="Repair path identity changed"):
        install.install_plugin(target, selected, platform="darwin")
    assert saved.is_dir() and not target.exists()


def test_late_protected_alias_refuses_publication(repair_world, monkeypatch):
    home, target, _, selected = repair_world
    served = home / ".vwmcp"
    alias = served / "lib"
    jobs = queue_guard.jobs

    @contextlib.contextmanager
    def introduce_alias(*args, **kwargs):
        if not alias.is_symlink():
            alias.symlink_to(selected, target_is_directory=True)
        with jobs(*args, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(queue_guard, "jobs", introduce_alias)
    with pytest.raises(install.RepairError, match="overlaps"):
        install.install_plugin(target, selected, platform="darwin")
    assert alias.resolve() == selected and not target.exists()
