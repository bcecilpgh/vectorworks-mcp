"""Picker exclusion at the filesystem, host, child and embedded entry points."""

import contextlib
import errno
import importlib
import os
import select
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import vwmcp_bridge as menu

from vwmcp import documents
from vwmcp.client import Bridge, BridgeBusy, BridgeError, BridgeTimeout, TriggerError
from vwmcp.trigger import MacTrigger
from test_bridge import write_job


@pytest.fixture
def guard(monkeypatch):
    from vwmcp import queue_guard

    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    return queue_guard


def _trigger(home, on_spawn, **kwargs):
    trigger = MacTrigger(home, app="Vectorworks 2026", uptime=lambda: 600, windows=lambda: [],
                         spawn=on_spawn, **kwargs)
    trigger.titles_visible = lambda: None
    return trigger


def _fake_child():
    return SimpleNamespace(poll=lambda: 0)


def _settings(monkeypatch, path, default):
    monkeypatch.setattr(menu, "HOME_FILE", str(path))
    monkeypatch.setattr(menu, "DEFAULT_ROOT", str(default))


def _picker(guard, home, *, inspect=True):
    try:
        with guard.jobs(home, exclusive=True, create=False):
            if inspect:
                guard.require_idle(home)
            return "acquired"
    except guard.QueueBusy:
        return "busy"


def test_lock_both_orders(guard, root, fake_vs, monkeypatch):
    (root / "jobs").mkdir(parents=True)
    counts = dict(published=0, spawned=0, claimed=0, ran=0)
    trigger = _trigger(root, lambda *a, **kw: counts.update(spawned=counts["spawned"] + 1))
    client = Bridge(root, trigger=trigger, claim_timeout=.05, poll_interval=.002)
    claim = menu._claim_oldest
    replace = os.replace

    def count_publication(src, dst, *args, **kwargs):
        if Path(dst).parent == root / "jobs" and Path(dst).suffix == ".json":
            counts["published"] += 1
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", count_publication)

    def counted_claim(path):
        counts["claimed"] += 1
        return claim(path)

    monkeypatch.setattr(menu, "_claim_oldest", counted_claim)
    with guard.jobs(root, exclusive=True):
        with pytest.raises(BridgeBusy, match="busy") as busy:
            client.run("6 * 7")
        assert busy.value.never_ran
        with pytest.raises(BridgeError, match="busy"):
            client.lib_ref("lib", "x = 1")
        with pytest.raises(BridgeError, match="busy"):
            client.housekeep()
        with pytest.raises(TriggerError, match="busy"):
            trigger()
        counts["ran"] = menu.run_pending(root, vs_module=fake_vs)
        assert tuple(counts.values()) == (0, 0, 0, 0)
        assert list(root.iterdir()) == [root / "jobs"]

    def finish():
        assert _picker(guard, root, inspect=False) == "busy"
        assert menu.run_pending(root, vs_module=fake_vs) == 1

    assert Bridge(root, trigger=finish).run("6 * 7")["value"] == 42
    assert _picker(guard, root) == "acquired"


@pytest.mark.parametrize("site", ["run", "housekeep", "lib", "documents", "menu", "trigger"])
@pytest.mark.parametrize("cut", ["before", "inside"])
def test_legacy_guard_checks_before_and_inside(guard, root, fake_vs, monkeypatch, site, cut):
    root.mkdir()
    legacy = root / "connectcad-stages"
    created = []

    def expect_no_native(*args, **kwargs):
        pytest.fail("legacy home started a native process")

    trigger = _trigger(root, expect_no_native)
    trigger.uptime = expect_no_native
    client = Bridge(root, trigger=expect_no_native)
    monkeypatch.setattr(documents.subprocess, "run", expect_no_native)
    if cut == "before":
        legacy.mkdir()

        def premature_lock(*args, **kwargs):
            pytest.fail("attempted to open jobs before checking the legacy marker")

        monkeypatch.setattr(guard, "jobs", premature_lock)
    else:
        # Simulate legacy appearing after the first check. Selection and lock already succeeded.
        real = guard.jobs

        @contextlib.contextmanager
        def arrive(*args, **kwargs):
            with real(*args, **kwargs) as fd:
                legacy.mkdir()
                created.append(legacy)
                yield fd

        monkeypatch.setattr(guard, "jobs", arrive)
        if site == "menu":
            (root / "jobs").mkdir()
    calls = {
        "run": (lambda: client.run("1"), BridgeError),
        "housekeep": (client.housekeep, BridgeError),
        "lib": (lambda: client.lib_ref("lib", "x = 1"), BridgeError),
        "documents": (lambda: documents.list_documents(root=root), documents.DocumentsError),
        "trigger": (trigger, TriggerError),
    }
    if site == "menu":
        assert menu.run_pending(root, vs_module=fake_vs) == 0
    else:
        call, error = calls[site]
        with pytest.raises(error, match="legacy"):
            call()
    assert {p.name for p in root.iterdir()} == (
        {"connectcad-stages"} if cut == "before" else {"connectcad-stages", "jobs"})
    if cut == "inside":
        assert created == [legacy]
        assert list((root / "jobs").iterdir()) == []


@pytest.mark.parametrize(("folder", "name"), [
    ("jobs", "orphan.tmp"), ("jobs", "old.json"), ("jobs", "old.running"),
    ("results", "publish.json.tmp"), ("jobs", "unknown"), ("results", "unknown"),
    ("jobs", "broken.cancelled"),
])
def test_idle_refuses_uncertain_leftovers(guard, root, folder, name):
    for directory in ("jobs", "results"):
        (root / directory).mkdir(parents=True)
    path = root / folder / name
    if name.endswith(".cancelled"):
        path.symlink_to(root / "missing")
    else:
        path.touch()
        os.utime(path, (1, 1))
    assert _picker(guard, root) == "busy"
    path.unlink()
    (root / "jobs" / "done.cancelled").touch()
    (root / "results" / "done.json").touch()
    assert _picker(guard, root) == "acquired"


def test_idle_fails_closed_on_listing_error(guard, root, monkeypatch):
    (root / "jobs").mkdir(parents=True)

    def deny(_):
        raise PermissionError(errno.EACCES, "scan denied")

    monkeypatch.setattr(guard.os, "scandir", deny)
    with pytest.raises(guard.QueueError, match="scan denied"):
        guard.require_idle(root)


def test_lock_refuses_wrong_jobs_type(guard, root):
    root.mkdir()
    other = root / "other"
    other.mkdir()
    (root / "jobs").symlink_to(other, target_is_directory=True)
    with pytest.raises(guard.QueueError):
        with guard.jobs(root):
            pytest.fail("locked the target of a replaced jobs slot")


def test_circuit_admission_through_timeout_and_settlement(guard, root, fake_vs, monkeypatch, isolated_python):
    admitted, publish, trigger_entered, execute, claimed, finish = [threading.Event() for _ in range(6)]
    errors = []
    published = []
    real_idle = guard.require_idle
    replace = os.replace

    def count_publication(src, dst, *args, **kwargs):
        if Path(dst).parent == root / "jobs" and Path(dst).suffix == ".json":
            published.append(dst)
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", count_publication)

    def pause_after_idle(home, *, jobs_fd=None):
        real_idle(home, jobs_fd=jobs_fd)
        if threading.current_thread().name == "admit-A":
            admitted.set()
            assert publish.wait(5)

    monkeypatch.setattr(guard, "require_idle", pause_after_idle)

    def run_a():
        def trigger():
            trigger_entered.set()
            assert execute.wait(5)

        try:
            Bridge(root, trigger=trigger, timeout=.05, poll_interval=.005).run(
                "vs.hold()", circuit=True)
        except BaseException as exc:
            errors.append(exc)

    def hold():
        claimed.set()
        assert finish.wait(5)
        return 42

    fake_vs.hold = hold
    a = threading.Thread(target=run_a, name="admit-A")
    executor = threading.Thread(target=menu.run_pending, args=(root,), kwargs={"vs_module": fake_vs})

    def conflict():
        b = Bridge(root, trigger=lambda: pytest.fail("competing circuit was triggered"))
        with pytest.raises(BridgeError, match="busy"):
            b.run("2", circuit=True)

    a.start()
    try:
        assert admitted.wait(5)
        roots, env = isolated_python
        contender = """
import sys
from pathlib import Path
source, plugin, home = map(Path, sys.argv[1:])
sys.path[:0] = [str(source), str(plugin)]
from vwmcp import client, queue_guard
assert Path(client.__file__).resolve() == source / 'vwmcp' / 'client.py'
assert Path(queue_guard.__file__).resolve() == source / 'vwmcp' / 'queue_guard.py'
queue_guard.on_mac = lambda: True
def unexpected_trigger():
    raise AssertionError('parallel circuit was published')
try:
    client.Bridge(home, trigger=unexpected_trigger).run('2', circuit=True)
except client.BridgeBusy as exc:
    assert exc.never_ran
else:
    raise AssertionError('contender did not receive busy')
"""
        subprocess.run([sys.executable, "-c", contender, *roots, str(root)],
                       env=env, timeout=5, check=True)
        assert list((root / "jobs").iterdir()) == []
        publish.set()
        assert trigger_entered.wait(5)
        conflict()
        assert len(list((root / "jobs").glob("*.json"))) == 1
        executor.start()
        assert claimed.wait(5)
        conflict()
        execute.set()
        a.join(5)
        assert not a.is_alive() and len(errors) == 1 and type(errors[0]) is BridgeTimeout
        assert list((root / "jobs").glob("*.running"))
        conflict()
        assert len(published) == 1
    finally:
        publish.set()
        execute.set()
        finish.set()
        a.join(5)
        if executor.ident is not None:
            executor.join(5)
    assert not executor.is_alive()
    assert Bridge(root, trigger=lambda: menu.run_pending(root, vs_module=fake_vs)).run(
        "6 * 7", circuit=True)["value"] == 42


@pytest.mark.parametrize(("first_circuit", "second_circuit"), [(True, False), (False, True), (False, False)])
def test_publish_admission_shared_for_ordinary_jobs(guard, root, monkeypatch, first_circuit, second_circuit):
    entered, release = threading.Event(), threading.Event()
    settled = []
    first = Bridge(root, trigger=lambda: pytest.fail("unexpected first trigger"))
    second = Bridge(root, trigger=lambda: pytest.fail("unexpected second trigger"))
    publish = first._publish

    def pause(*args):
        entered.set()
        assert release.wait(5)
        return publish(*args)

    monkeypatch.setattr(first, "_publish", pause)
    monkeypatch.setattr(Bridge, "_await_result", lambda *args: {"ok": True})

    def first_sender():
        try:
            settled.append(first.run("1", circuit=first_circuit))
        except BaseException as exc:
            settled.append(exc)

    worker = threading.Thread(target=first_sender)
    worker.start()
    try:
        assert entered.wait(5)
        if first_circuit or second_circuit:
            with pytest.raises(BridgeBusy, match="busy") as busy:
                second.run("2", circuit=second_circuit)
            assert busy.value.never_ran
            assert list(first.jobs.iterdir()) == []
        else:
            assert second.run("2") == {"ok": True}
            published, = first.jobs.iterdir()
            assert published.suffix == ".json"
    finally:
        release.set()
        worker.join(5)
    assert settled == [{"ok": True}]
    assert len(list(first.jobs.glob("*.json"))) == (1 if first_circuit or second_circuit else 2)


@pytest.mark.parametrize("configured", [False, True])
def test_menu_claim_shares_ordinary_publication_but_excludes_circuit_admission(
        guard, root, fake_vs, tmp_path, monkeypatch, configured):
    setting = tmp_path / "vwmcp_home.txt"
    setting.write_text(str(root) + "\n")
    _settings(monkeypatch, setting, root)
    write_job(root, "older", "vs.calls.append('older')")
    sender = Bridge(root, trigger=lambda: pytest.fail("unexpected trigger"))
    publish = sender._publish
    claims = []

    def claim():
        return menu.run_pending(None if configured else root, vs_module=fake_vs)

    def during_publication(*args):
        claims.append(claim())
        return publish(*args)

    monkeypatch.setattr(sender, "_publish", during_publication)
    monkeypatch.setattr(sender, "_await_result", lambda *args: {"ok": True})
    with guard.jobs(root), guard.admission(root):
        assert claim() == 0
        assert (root / "jobs/older.json").exists() and fake_vs.calls == []
    assert sender.run("vs.calls.append('newer')") == {"ok": True}
    assert claims == [1] and fake_vs.calls == ["older"]
    assert claim() == 1 and fake_vs.calls == ["older", "newer"]


def test_menu_claim_keeps_explicit_root_validation(guard, root, fake_vs):
    write_job(root, "queued", "vs.calls.append('ran')")
    ambiguous = root / ".." / root.name
    assert menu.run_pending(ambiguous, vs_module=fake_vs) == 0
    assert (root / "jobs/queued.json").exists() and fake_vs.calls == []
    assert menu.run_pending(root, vs_module=fake_vs) == 1
    assert fake_vs.calls == ["ran"]


def test_mac_housekeeping_preserves_temporary_evidence(guard, root):
    client = Bridge(root, trigger=lambda: None)
    for folder in (client.jobs, client.results):
        folder.mkdir(parents=True)
        for name in ("old.tmp", "live.tmp"):
            (folder / name).touch()
        os.utime(folder / "old.tmp", (1, 1))
    for path in (client.jobs / "old.cancelled", client.results / "old.json"):
        path.touch()
        os.utime(path, (1, 1))
    assert client.housekeep() == 2
    assert {p.name for p in client.jobs.iterdir()} == {"old.tmp", "live.tmp"}
    assert {p.name for p in client.results.iterdir()} == {"old.tmp", "live.tmp"}


@pytest.mark.parametrize("send", ["list", "open", "open-poll", "switch", "switch-poll"])
def test_every_document_send(guard, root, tmp_path, monkeypatch, send):
    default = tmp_path / "default-A"
    (default / "jobs").mkdir(parents=True)
    (root / "jobs").mkdir(parents=True)
    monkeypatch.setattr(documents, "DEFAULT_ROOT", default)
    drawing = tmp_path / "Plot.vwx"
    drawing.touch()
    attempts = []
    threshold = {"list": 0, "open": 1, "open-poll": 2, "switch": 1, "switch-poll": 2}[send]
    stack = contextlib.ExitStack()

    def spawn(argv, **kwargs):
        assert len(kwargs["pass_fds"]) == 1
        assert os.fstat(kwargs["pass_fds"][0]).st_ino == (root / "jobs").stat().st_ino
        attempts.append(argv)
        assert len(attempts) <= threshold
        windows = "Front.vwx\ttrue\n"
        if send.startswith("switch"):
            windows += "Plot.vwx\tfalse\n"
        return SimpleNamespace(returncode=0, stderr="", stdout=windows)

    real = documents._osascript
    seen = []

    def gate(script, *args, root):
        if len(seen) == threshold:
            stack.enter_context(guard.jobs(root, exclusive=True, create=False))
        seen.append(root)
        return real(script, *args, root=root)

    monkeypatch.setattr(documents.subprocess, "run", spawn)
    monkeypatch.setattr(documents, "_osascript", gate)
    if send.startswith("switch"):
        operation = lambda: documents.switch_document(str(drawing), root=root)
    elif send.startswith("open"):
        operation = lambda: documents.open_document(str(drawing), root=root)
    else:
        operation = lambda: documents.list_documents(root=root)
    with stack, pytest.raises(documents.DocumentsError, match="busy"):
        operation()
    assert seen == [root] * (threshold + 1)
    assert len(attempts) == threshold
    assert not (root / "trigger.vss").exists()


def test_stale_menu(guard, root, tmp_path, fake_vs, monkeypatch):
    default = tmp_path / "default"
    new = tmp_path / "changed"
    target = tmp_path / "vwmcp_home.txt"
    _settings(monkeypatch, target, default)
    write_job(root, "old", "vs.calls.append('old')")
    write_job(default, "default", "vs.calls.append('default')")
    target.write_text(str(root))
    locked = guard.jobs

    @contextlib.contextmanager
    def pause(home, **kwargs):
        assert home == root
        with locked(home, exclusive=True, create=False):
            target.write_text(str(new))
        with locked(home, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(guard, "jobs", pause)
    assert menu.run_pending(vs_module=fake_vs) == 0
    assert fake_vs.calls == []
    assert [p.name for p in (root / "jobs").iterdir()] == ["old.json"]
    assert [p.name for p in (default / "jobs").iterdir()] == ["default.json"]
    assert not (root / "results").exists() and not (default / "results").exists()


@pytest.mark.parametrize("data", [b"", b" \n", b"relative", b"~/vwmcp", b"/first\n/second", b"\xff", b"/a\0x"])
def test_invalid_setting_does_not_select_default(guard, root, tmp_path, fake_vs, monkeypatch, data):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "vwmcp_home.txt"
    _settings(monkeypatch, target, root)
    write_job(root, "default", "vs.calls.append('default')")
    if data.startswith(b"/"):
        data = os.fsencode(tmp_path) + data
    target.write_bytes(data)
    assert menu.run_pending(vs_module=fake_vs) == 0
    assert fake_vs.calls == [] and not (root / "results").exists()
    target.unlink()
    assert menu.run_pending(vs_module=fake_vs) == 1
    assert fake_vs.calls == ["default"]


@pytest.mark.parametrize("fault", ["claim", "execute", "result", "remove"])
def test_menu_lock_lifetime_and_release(guard, root, fake_vs, monkeypatch, fault):
    write_job(root, "one", "17")
    write_job(root, "two", "18")
    observed = []
    fd_mode = {"claim": "_claim_oldest", "execute": "_run_job", "result": "_write_json_atomic"}
    owner, symbol = (menu.os, "remove") if fault == "remove" else (menu, fd_mode[fault])

    def fail(*args, **kwargs):
        observed.append(_picker(guard, root, inspect=False))
        raise OSError("injected " + fault)

    with monkeypatch.context() as patch:
        patch.setattr(owner, symbol, fail)
        if fault == "execute":
            assert menu.run_pending(root, vs_module=fake_vs, max_jobs=2) == 2
        else:
            with pytest.raises(OSError, match="injected " + fault):
                menu.run_pending(root, vs_module=fake_vs, max_jobs=2)
    assert observed == ["busy"] * (2 if fault == "execute" else 1)
    with guard.jobs(root, exclusive=True, create=False):
        pass
    assert os.stat(root / "jobs").st_ino > 0


def test_setting_read_error_and_broken_link_refuse(guard, root, tmp_path, fake_vs, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    _settings(monkeypatch, target, root)
    write_job(root, "default", "vs.calls.append('default')")
    target.symlink_to(tmp_path / "missing-setting")
    assert menu.run_pending(vs_module=fake_vs) == 0
    target.unlink()
    target.write_text(str(root))

    real_open = os.open

    def deny(path, *args, **kwargs):
        if path == target:
            raise PermissionError(errno.EACCES, "setting read denied")
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", deny)
        assert menu.run_pending(vs_module=fake_vs) == 0
    assert fake_vs.calls == [] and not (root / "results").exists()
    assert menu.run_pending(vs_module=fake_vs) == 1
    assert fake_vs.calls == ["default"]


def test_stale_menu_refuses_even_with_same_canonical_home(guard, root, tmp_path, fake_vs, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    _settings(monkeypatch, target, root)
    target.write_text(str(root))
    write_job(root, "queued", "vs.calls.append('ran')")
    jobs = guard.jobs

    @contextlib.contextmanager
    def update_bytes(home, **kwargs):
        target.write_text(str(root) + "\n")
        with jobs(home, **kwargs) as fd:
            yield fd

    monkeypatch.setattr(guard, "jobs", update_bytes)
    assert menu.run_pending(vs_module=fake_vs) == 0
    assert fake_vs.calls == [] and not (root / "results").exists()
    assert [path.name for path in (root / "jobs").iterdir()] == ["queued.json"]


@pytest.mark.parametrize("failure", ["first", "lost-cancel", "refire"])
def test_trigger_spawn_failure_preserves_job_outcome(guard, root, fake_vs, failure, bridge_clock):
    attempts = []

    def fail_or_claim(args, *, pass_fds):
        attempts.append(args)
        if failure == "refire" and len(attempts) == 1:
            return _fake_child()
        if failure == "lost-cancel":
            assert menu.run_pending(root, vs_module=fake_vs) == 1
        raise OSError("cannot start sender")

    trigger = _trigger(root, fail_or_claim)
    client = Bridge(root, trigger=trigger, claim_timeout=10, poll_interval=2)
    client.retrigger_after = 4
    if failure == "lost-cancel":
        assert client.run("vs.calls.append('ran')")["ok"]
        assert fake_vs.calls == ["ran"]
        assert not list((root / "jobs").iterdir())
    else:
        error = BridgeTimeout if failure == "refire" else TriggerError
        with pytest.raises(error) as exc:
            client.run("vs.calls.append('ran')")
        assert exc.value.never_ran
        assert len(list((root / "jobs").glob("*.cancelled"))) == 1
        assert fake_vs.calls == []
    assert len(attempts) == (3 if failure == "refire" else 1)
    assert _picker(guard, root) == "acquired"


def test_trigger_first_and_repeated_calls_refuse_legacy_before_probes(guard, root):
    (root / "connectcad-stages").mkdir(parents=True)

    def no_probe_or_spawn(*args, **kwargs):
        pytest.fail("started a probe or process on a legacy home")

    trigger = _trigger(root, no_probe_or_spawn)
    trigger.uptime = no_probe_or_spawn
    for _ in range(2):
        with pytest.raises(TriggerError, match="legacy"):
            trigger()
    assert [p.name for p in root.iterdir()] == ["connectcad-stages"]


def test_trigger_argv_keeps_special_path_out_of_source(guard, tmp_path):
    home = tmp_path / 'Bridge "α" \\ Scratch'
    calls = []

    def spawn(args, *, pass_fds):
        assert len(pass_fds) == 1
        assert os.fstat(pass_fds[0]).st_ino == (home / "jobs").stat().st_ino
        assert _picker(guard, home, inspect=False) == "busy"
        calls.append((args, pass_fds[0]))
        return _fake_child()

    _trigger(home, spawn)()
    [(argv, fd)] = calls
    assert argv[:2] == ["osascript", "-e"]
    assert len(argv) == 4 and argv[-1] == str(home / "trigger.vss") and argv[-1] not in argv[-2]
    assert "on run argv\n" in argv[-2] and "item 1 of argv" in argv[-2]
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(fd)
    assert _picker(guard, home) == "acquired"


@pytest.mark.parametrize("name", ["", 'bad"app', "bad\\app", "bad\napp"])
def test_trigger_rejects_invalid_application_literal(guard, root, name):
    called = []
    trigger = _trigger(root, lambda *a, **kw: called.append(a))
    trigger.uptime = lambda: called.append("uptime")
    trigger.app = name
    with pytest.raises(TriggerError, match="application name"):
        trigger()
    assert called == []
    assert not (root / "trigger.vss").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="The AppleScript parser is supplied by macOS")
def test_applescript_argv_parser(tmp_path):
    path = tmp_path / 'Bridge "α" \\ Scratch' / "trigger.vss"
    parsed = subprocess.run(["/usr/bin/osascript", "-e", "on run argv\nreturn item 1 of argv\nend run", str(path)],
                            capture_output=True, text=True, check=True, timeout=10)
    assert parsed.stdout.removesuffix("\n") == str(path)


def _read_byte(fd):
    assert select.select([fd], [], [], 8)[0], "sender pipe failed to signal"
    return os.read(fd, 1)


_HOLD_CHILD = """
import os, select, sys
read_fd, write_fd = map(int, sys.argv[1:])
os.write(write_fd, b'L')
assert select.select([read_fd], [], [], 6)[0]
assert os.read(read_fd, 1) == b'X'
os.write(write_fd, b'Q')
"""


_SENDER_PARENT = """
import os, subprocess, sys, types
from pathlib import Path
source, plugin, home = map(Path, sys.argv[1:4])
sys.path[:0] = [str(source), str(plugin)]
from vwmcp import client, queue_guard, trigger
import vwmcp_bridge as menu
assert Path(client.__file__).resolve() == source / 'vwmcp' / 'client.py'
assert Path(queue_guard.__file__).resolve() == source / 'vwmcp' / 'queue_guard.py'
assert Path(trigger.__file__).resolve() == source / 'vwmcp' / 'trigger.py'
assert Path(menu.__file__).resolve() == plugin / 'vwmcp_bridge.py'
assert Path.home() == Path(os.environ['HOME'])
assert client.DEFAULT_ROOT == Path(os.environ['VWMCP_HOME'])
assert Path(menu.DEFAULT_ROOT) == Path.home() / '.vwmcp'
queue_guard.on_mac = lambda: True
read_fd, write_fd = map(int, sys.argv[4:6])
mode, hold = sys.argv[6:8]
records = []
def spawn(args, *, pass_fds):
    records.append(pass_fds)
    keep = () if mode == 'stripped' else pass_fds
    return subprocess.Popen([sys.executable, '-c', hold, str(read_fd), str(write_fd)],
                            pass_fds=(read_fd, write_fd, *keep), env=os.environ.copy())

sender = trigger.MacTrigger(home, app='Vectorworks 2026', uptime=lambda: 600, windows=lambda: [], spawn=spawn)
sender.titles_visible = lambda: None
if mode in ('death', 'stripped'):
    sender()
elif mode == 'cancelled':
    try:
        client.Bridge(home, trigger=sender, claim_timeout=0).run('1')
    except client.BridgeTimeout as exc:
        assert exc.never_ran
    else:
        raise AssertionError('job did not cancel')
    [cancelled] = list((home / 'jobs').glob('*.cancelled'))
    cancelled.unlink()
elif mode == 'result':
    def fire():
        sender()
        assert menu.run_pending(home, vs_module=types.SimpleNamespace()) == 1
    assert client.Bridge(home, trigger=fire).run('42', check=False)['value'] == 42

assert len(records) == 1
os._exit(0)
"""


@pytest.mark.parametrize("mode", ["death", "cancelled", "result", "stripped"])
def test_delayed_sender(guard, root, isolated_python, mode):
    roots, env = isolated_python
    r, w = os.pipe()
    a, b = os.pipe()
    try:
        with subprocess.Popen(
            [sys.executable, "-c", _SENDER_PARENT, *roots, str(root), str(r), str(b), mode, _HOLD_CHILD],
            pass_fds=(r, b), env=env,
        ) as parent:
            assert parent.wait(timeout=8) == 0
        os.close(r)
        r = None
        os.close(b)
        b = None
        assert _read_byte(a) == b"L"
        empty_queue = not list((root / "jobs").iterdir())
        parent_exited = parent.poll() == 0
        picker_while_child_alive = _picker(guard, root)
        os.write(w, b"X")
        assert _read_byte(a) == b"Q"
        assert _read_byte(a) == b""
        deadline = time.monotonic() + 5
        while (after_child_exit := _picker(guard, root)) == "busy":
            assert time.monotonic() < deadline
            time.sleep(.002)
        assert empty_queue and parent_exited
        if mode == "stripped":
            assert picker_while_child_alive == after_child_exit == "acquired"
        else:
            assert picker_while_child_alive == "busy" and after_child_exit == "acquired"
    finally:
        for fd in (r, w, a, b):
            if fd is not None:
                os.close(fd)


@pytest.mark.parametrize("death", ["before-claim", "after-claim"])
def test_client_death_leaves_concrete_busy_evidence(guard, root, isolated_python, death):
    roots, env = isolated_python
    program = """
import os, sys, types
from pathlib import Path
source, plugin, home = map(Path, sys.argv[1:4])
sys.path[:0] = [str(source), str(plugin)]
from vwmcp import client, queue_guard
import vwmcp_bridge as menu
assert Path(client.__file__).resolve() == source / 'vwmcp' / 'client.py'
assert Path(queue_guard.__file__).resolve() == source / 'vwmcp' / 'queue_guard.py'
assert Path(menu.__file__).resolve() == plugin / 'vwmcp_bridge.py'
queue_guard.on_mac = lambda: True
def fire():
    if sys.argv[4] == 'before-claim':
        os._exit(19)
    vs = types.SimpleNamespace(stop=lambda: os._exit(19))
    menu.run_pending(home, vs_module=vs)
client.Bridge(home, trigger=fire).run('vs.stop()', check=False, circuit=True)
"""
    completed = subprocess.run([sys.executable, "-c", program, *roots, str(root), death],
                               env=env, timeout=8)
    assert completed.returncode == 19
    assert _picker(guard, root, inspect=False) == "acquired"
    [leftover] = list((root / "jobs").iterdir())
    assert leftover.suffix == (".json" if death == "before-claim" else ".running")
    assert _picker(guard, root) == "busy"
    with pytest.raises(BridgeError, match="busy"):
        Bridge(root, trigger=lambda: pytest.fail("submitted replacement")).run("42", circuit=True)
    assert list((root / "jobs").iterdir()) == [leftover]


def test_lost_menu_admission_does_not_claim(guard, root, fake_vs):
    write_job(root, "queued", "vs.calls.append('ran')")
    with guard.admission(root):
        assert menu.run_pending(root, vs_module=fake_vs) == 0
        assert fake_vs.calls == []
        assert [p.name for p in (root / "jobs").iterdir()] == ["queued.json"]
    assert menu.run_pending(root, vs_module=fake_vs) == 1
    assert fake_vs.calls == ["ran"]


def test_jobs_acquisition_error_releases_descriptor(guard, root, monkeypatch):
    import fcntl

    seen = []

    def reject(fd, flags):
        seen.append(fd)
        assert os.fstat(fd).st_ino == (root / "jobs").stat().st_ino
        raise PermissionError(errno.EACCES, "lock denied")

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", reject)
        with pytest.raises(guard.QueueError, match="lock denied"):
            with guard.jobs(root):
                pytest.fail("entered the locked region despite a lock error")
    [fd] = seen
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(fd)
    assert _picker(guard, root, inspect=False) == "acquired"


def test_lock_refuses_directory_swapped_during_acquisition(guard, root, monkeypatch):
    import fcntl

    original = fcntl.flock

    def swap(fd, flags):
        (root / "jobs").rename(root / "previous")
        (root / "jobs").mkdir()
        return original(fd, flags)

    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", swap)
        with pytest.raises(guard.QueueError, match="identity changed"):
            with guard.jobs(root):
                pytest.fail("used the replacement directory with a lock on the old one")
    assert _picker(guard, root, inspect=False) == "acquired"


def test_legacy_probe_permission_failure_and_broken_marker(guard, root, monkeypatch):
    marker = root / "connectcad-stages"
    root.mkdir()
    marker.symlink_to(root / "missing-marker")
    with pytest.raises(guard.QueueError, match="legacy"):
        guard.require_current(root)
    marker.unlink()
    real_lstat = Path.lstat

    def denied(self):
        if self == marker:
            raise PermissionError(errno.EACCES, "marker probe denied")
        return real_lstat(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", denied)
        with pytest.raises(guard.QueueError, match="marker probe denied"):
            guard.require_current(root)
    assert list(root.iterdir()) == []


def test_warm_library_write_refuses_while_picker_holds_queue(guard, root):
    client = Bridge(root, trigger=lambda: pytest.fail("library write started trigger"))
    ref = client.lib_ref("lib", "x = 1")
    path = Path(ref["path"])
    path.unlink()
    with guard.jobs(root, exclusive=True):
        with pytest.raises(BridgeBusy, match="busy"):
            client.lib_ref("lib", "x = 1")
        assert not path.exists()
    assert client.lib_ref("lib", "x = 1") == ref and path.is_file()


def test_absent_queue_does_not_create_menu_scaffolding(guard, root, fake_vs):
    assert menu.run_pending(root, vs_module=fake_vs) == 0
    assert not root.exists()


@pytest.mark.parametrize("case", ["bytes", "trailing-blank", "setting-type", "home-type", "link"])
def test_strict_setting_snapshot(guard, root, tmp_path, case):
    target = tmp_path / "vwmcp_home.txt"
    default = tmp_path / "default"
    assert guard.setting(target, default) == (False, b"", default)
    if case == "bytes":
        target.write_bytes(os.fsencode(root) + b"/\xff")
    elif case == "trailing-blank":
        target.write_bytes(os.fsencode(root) + b"\n\n")
    elif case == "setting-type":
        target.mkdir()
    elif case == "home-type":
        root.touch()
        target.write_bytes(os.fsencode(root))
    else:
        root.symlink_to(tmp_path / "absent")
        target.write_bytes(os.fsencode(root))
    with pytest.raises(guard.QueueError):
        guard.setting(target, default)
    if target.is_dir():
        target.rmdir()
    if root.is_symlink() or root.is_file():
        root.unlink()
    destination = tmp_path / 'Accepted "α" \\ directory'
    destination.mkdir()
    root.symlink_to(destination)
    raw = os.fsencode(root) + b"\n"
    target.write_bytes(raw)
    assert guard.setting(target, default) == (True, raw, destination)


def test_setting_refuses_replacement_between_lstat_and_open(guard, root, tmp_path, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    new = tmp_path / "replacement"
    other = tmp_path / "other"
    target.write_bytes(os.fsencode(root))
    new_bytes = os.fsencode(other)
    new.write_bytes(new_bytes)
    real_open = os.open

    def replace_before_open(path, *args, **kwargs):
        if path == target:
            os.replace(new, target)
        return real_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", replace_before_open)
        with pytest.raises(guard.QueueError, match="changed while opening"):
            guard.setting(target, root)
    assert not new.exists()
    assert guard.setting(target, root) == (True, new_bytes, other)


def test_setting_refuses_in_place_change_during_read(guard, root, tmp_path, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    raw = os.fsencode(root)
    target.write_bytes(raw)
    real_fdopen = os.fdopen

    @contextlib.contextmanager
    def change_during_read(fd, *args, **kwargs):
        with real_fdopen(fd, *args, **kwargs) as stream:
            def read():
                before = stream.read()
                with target.open("ab") as changed:
                    changed.write(b"\n")
                return before
            yield SimpleNamespace(fileno=stream.fileno, read=read)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fdopen", change_during_read)
        with pytest.raises(guard.QueueError, match="changed while reading"):
            guard.setting(target, root)
    assert guard.setting(target, root) == (True, raw + b"\n", root)


def test_setting_refuses_replacement_at_end_of_read(guard, root, tmp_path, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    replacement = tmp_path / "replacement"
    new_home = tmp_path / "other"
    target.write_bytes(os.fsencode(root))
    replacement.write_bytes(os.fsencode(new_home))
    original = target.stat().st_ino
    fstat = os.fstat
    reads = []

    def replace_after_fstat(fd):
        info = fstat(fd)
        if info.st_ino == original:
            reads.append(info)
            if len(reads) == 2:
                os.replace(replacement, target)
        return info

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", replace_after_fstat)
        with pytest.raises(guard.QueueError, match="changed while reading"):
            guard.setting(target, root)
    assert len(reads) == 2
    assert guard.setting(target, root)[2] == new_home


@pytest.mark.parametrize("invalid", ["relative", "dotdot", "double-root", "newline", "tab"])
def test_parse_home_rejects_ambiguous_path(guard, root, tmp_path, invalid):
    payloads = {
        "relative": b"relative",
        "dotdot": os.fsencode(tmp_path / "sub") + b"/../vwmcp",
        "double-root": b"/" + os.fsencode(root),
        "newline": os.fsencode(tmp_path / "odd\npath"),
        "tab": os.fsencode(tmp_path / "odd\tpath"),
    }
    with pytest.raises(guard.QueueError, match="absolute"):
        guard.parse_home(payloads[invalid])
    assert guard.parse_home(os.fsencode(root) + b"\n") == root


def test_setting_refuses_special_leaf_without_opening(guard, root, tmp_path, monkeypatch):
    target = tmp_path / "vwmcp_home.txt"
    target.symlink_to(tmp_path / "absent")
    real_open = os.open

    def forbid(path, *args, **kwargs):
        if path == target:
            pytest.fail("opened a nonregular setting")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", forbid)
    with pytest.raises(guard.QueueError, match="not a regular file"):
        guard.setting(target, root)


def test_jobs_rejects_symlink_before_flock(guard, root, monkeypatch):
    import fcntl

    root.mkdir()
    other = root / "other"
    other.mkdir()
    (root / "jobs").symlink_to(other, target_is_directory=True)
    with monkeypatch.context() as patch:
        patch.setattr(fcntl, "flock", lambda *a: pytest.fail("flocked the symlink target"))
        with pytest.raises(guard.QueueError, match="Cannot open queue directory"):
            with guard.jobs(root, create=False):
                pytest.fail("entered through a symlink")


def test_result_directory_identity_change_fails_closed(guard, root, monkeypatch):
    (root / "jobs").mkdir(parents=True)
    results = root / "results"
    results.mkdir()
    real_scandir = os.scandir

    @contextlib.contextmanager
    def swap_results(fd):
        if os.fstat(fd).st_ino == results.stat().st_ino:
            results.rename(root / "previous")
            results.mkdir()
        with real_scandir(fd) as entries:
            yield entries

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", swap_results)
        with pytest.raises(guard.QueueError, match="identity changed"):
            guard.require_idle(root)
    assert (root / "previous").is_dir()
    guard.require_idle(root)


@pytest.fixture
def embedded_package(tmp_path, monkeypatch):
    """Import staged bridge and helper bytes inside a disposable Python package."""
    from vwmcp import queue_guard

    name = "task3_embedded"
    directory = tmp_path / name
    directory.mkdir()
    (directory / "__init__.py").touch()
    bridge_src = Path(menu.__file__).resolve()
    guard_src = Path(queue_guard.__file__).resolve()
    (directory / "vwmcp_bridge.py").write_bytes(bridge_src.read_bytes())
    monkeypatch.syspath_prepend(str(tmp_path))

    class EmbeddedSys:
        platform = "darwin"

        def __getattr__(self, name):
            return getattr(sys, name)

    def load(*, foreign=False):
        helper = directory / "queue_guard.py"
        if foreign:
            outside = tmp_path / "queue_guard.py"
            outside.write_bytes(guard_src.read_bytes())
            helper.symlink_to(outside)
        else:
            helper.write_bytes(guard_src.read_bytes())
        embedded = importlib.import_module(f"{name}.vwmcp_bridge")
        sibling = importlib.import_module(f"{name}.queue_guard")
        monkeypatch.setattr(embedded, "sys", EmbeddedSys())
        monkeypatch.setattr(sibling, "on_mac", lambda: True)
        assert Path(embedded.__file__).read_bytes() == bridge_src.read_bytes()
        assert Path(sibling.__file__).read_bytes() == guard_src.read_bytes()
        return embedded, sibling

    try:
        yield load
    finally:
        for module in (f"{name}.vwmcp_bridge", f"{name}.queue_guard", name):
            sys.modules.pop(module, None)


def test_embedded_bridge_rejects_helper_outside_its_package(embedded_package):
    embedded, sibling = embedded_package(foreign=True)
    actual = Path(sibling.__file__).resolve()
    assert actual.parent != Path(embedded.__file__).parent
    with pytest.raises(ImportError, match="sibling queue_guard"):
        embedded._mac_queue_guard()


def test_embedded_explicit_root_refusal_preserves_both_queues(
    embedded_package, root, tmp_path, fake_vs, capsys, offline_syslog,
):
    embedded, sibling = embedded_package()
    assert embedded._mac_queue_guard() is sibling
    configured = root
    alternate = tmp_path / "explicit-root"
    Path(embedded.HOME_FILE).write_text(str(configured) + "\n")
    write_job(configured, "configured", "vs.calls.append('configured')", check=False)
    write_job(alternate, "alternate", "vs.calls.append('alternate')", check=False)
    assert embedded.run_pending(root=alternate, vs_module=fake_vs) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "differs from the installed setting" in captured.err
    assert offline_syslog.messages == []
    assert fake_vs.calls == []
    assert not (configured / "results").exists() and not (alternate / "results").exists()
    assert [p.name for p in (configured / "jobs").iterdir()] == ["configured.json"]
    assert [p.name for p in (alternate / "jobs").iterdir()] == ["alternate.json"]
    assert embedded.run_pending(root=configured, vs_module=fake_vs) == 1
    assert fake_vs.calls == ["configured"]


@pytest.fixture
def queued_embedded_menu(embedded_package, root, monkeypatch):
    embedded, guard = embedded_package()
    assert embedded._mac_queue_guard() is guard
    Path(embedded.HOME_FILE).write_text(str(root) + "\n")
    write_job(root, "queued", "raise AssertionError('refused job ran')", check=False)

    def unexpected_claim(*args, **kwargs):
        pytest.fail("refused menu attempted a queue claim")

    class NoVectorworks:
        def __getattr__(self, name):
            pytest.fail("refused menu attempted vs." + name)

    monkeypatch.setattr(embedded, "_claim_oldest", unexpected_claim)
    return embedded, guard, root / "jobs" / "queued.json", NoVectorworks()


@pytest.mark.parametrize("lock", ["jobs", "admission"])
def test_embedded_menu_logs_busy_without_script_output(
    queued_embedded_menu, root, capfd, offline_syslog, lock,
):
    embedded, guard, pending, vs = queued_embedded_menu
    original = pending.read_bytes()
    lease = guard.jobs(root, exclusive=True) if lock == "jobs" else guard.admission(root)

    with lease:
        assert embedded.run_pending(vs_module=vs) == 0

    assert capfd.readouterr() == ("", "")
    assert offline_syslog.messages == [
        (offline_syslog.LOG_NOTICE, "Vectorworks MCP queue: Vectorworks queue is busy"),
    ]
    assert list(pending.parent.iterdir()) == [pending]
    assert pending.read_bytes() == original
    results = root / "results"
    if lock == "jobs":
        assert not results.exists()
    else:
        assert list(results.iterdir()) == []


@pytest.mark.parametrize("logger", ["available", "missing-module", "unavailable-sink", "programming-error"])
def test_embedded_menu_busy_logger_options(
    queued_embedded_menu, capfd, offline_syslog, monkeypatch, logger,
):
    embedded, guard, pending, vs = queued_embedded_menu
    original = pending.read_bytes()
    message = "Vectorworks MCP queue: Vectorworks queue is busy"

    def refuse(*args, **kwargs):
        raise guard.QueueBusy("busy details from a private path")

    monkeypatch.setattr(guard, "sender", refuse)
    if logger == "missing-module":
        monkeypatch.setitem(sys.modules, "syslog", None)
    elif logger in {"unavailable-sink", "programming-error"}:
        def fail(*args):
            if logger == "unavailable-sink":
                raise OSError("logging unavailable")
            raise RuntimeError("unexpected logging bug")

        monkeypatch.setattr(offline_syslog, "syslog", fail)

    if logger == "programming-error":
        with pytest.raises(RuntimeError, match="unexpected logging bug"):
            embedded.run_pending(vs_module=vs)
        assert capfd.readouterr() == ("", "")
    else:
        assert embedded.run_pending(vs_module=vs) == 0
        if logger == "available":
            assert capfd.readouterr() == ("", "")
            assert offline_syslog.messages == [(offline_syslog.LOG_NOTICE, message)]
        else:
            assert capfd.readouterr() == ("", message + "\n")
    assert pending.read_bytes() == original


def test_embedded_menu_keeps_nonbusy_admission_diagnostic(
    queued_embedded_menu, capfd, offline_syslog, monkeypatch,
):
    embedded, guard, pending, vs = queued_embedded_menu
    original = pending.read_bytes()

    def refuse(path, *, exclusive, canonical):
        raise guard.QueueError("Cannot lock queue directory: permission denied")

    monkeypatch.setattr(guard, "admission", refuse)
    assert embedded.run_pending(vs_module=vs) == 0
    assert capfd.readouterr() == (
        "", "Vectorworks MCP queue: Cannot lock queue directory: permission denied\n",
    )
    assert offline_syslog.messages == []
    assert pending.read_bytes() == original


def test_idle_distinguishes_missing_results_from_missing_jobs(guard, root):
    root.mkdir()
    with pytest.raises(guard.QueueError, match="Cannot inspect queue directory"):
        guard.require_idle(root)
    (root / "jobs").mkdir()
    guard.require_idle(root)
