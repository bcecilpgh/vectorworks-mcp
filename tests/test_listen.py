import json
import time

import vwmcp_bridge as bridge

TIMER_TICK = 12345  # any item id that is not setup (12255), OK (1) or Cancel (2)


def write_job(root, job_id, code):
    (root / "jobs").mkdir(parents=True, exist_ok=True)
    job = {"id": job_id, "code": code, "created": time.time()}
    (root / "jobs" / f"{job_id}.json").write_text(json.dumps(job))


def add_dialog(vs, events, on_tick=None):
    """Fake layout-dialog API: RunLayoutDialog replays `events` into the handler."""
    vs.calls = []
    vs.CreateLayout = lambda *a: vs.calls.append(("CreateLayout",) + a) or 7
    vs.CreateStaticText = lambda *a: vs.calls.append(("CreateStaticText",) + a)
    vs.SetFirstLayoutItem = lambda *a: vs.calls.append(("SetFirstLayoutItem",) + a)
    vs.SetBelowItem = lambda *a: vs.calls.append(("SetBelowItem",) + a)
    vs.SetItemText = lambda *a: vs.calls.append(("SetItemText",) + a)
    vs.RegisterDialogForTimerEvents = lambda *a: vs.calls.append(("Register",) + a)
    vs.DeregisterDialogFromTimerEvents = lambda *a: vs.calls.append(("Deregister",) + a)

    def run(dialog, handler):
        vs.calls.append(("Run", dialog))
        for item in events:
            if on_tick:
                on_tick(item)
            handler(item, 0)
        return 1

    vs.RunLayoutDialog = run
    return vs


def test_timer_ticks_run_queued_jobs_until_stop(root, fake_vs):
    write_job(root, "j1", "1 + 1")
    write_job(root, "j2", "2 + 2")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, TIMER_TICK, TIMER_TICK, 1])
    assert bridge.listen(root, vs_module=vs, interval_ms=50) == 2
    assert json.loads((root / "results" / "j1.json").read_text())["value"] == 2
    assert json.loads((root / "results" / "j2.json").read_text())["value"] == 4
    assert ("Register", 7, 50) in vs.calls
    assert vs.calls[-1] == ("Deregister", 7)


def test_job_arriving_mid_session_is_picked_up(root, fake_vs):
    calls = {"n": 0}

    def drop_job_on_second_tick(item):
        calls["n"] += 1
        if calls["n"] == 3:
            write_job(root, "late", "'late'")

    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, TIMER_TICK, TIMER_TICK, 2],
                    on_tick=drop_job_on_second_tick)
    assert bridge.listen(root, vs_module=vs) == 1
    assert json.loads((root / "results" / "late.json").read_text())["value"] == "late"


def test_setup_may_drain_once_but_stop_and_cancel_run_nothing(root, fake_vs):
    write_job(root, "j1", "1")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, 1])
    # the setup event drains j1 once; the click on Stop runs nothing further
    ran = bridge.listen(root, vs_module=vs)
    assert ran == 1
    assert (root / "results" / "j1.json").exists()
    vs2 = add_dialog(fake_vs, [2])
    write_job(root, "j2", "2")
    assert bridge.listen(root, vs_module=vs2) == 0
    assert (root / "jobs" / "j2.json").exists()


def test_failing_job_does_not_end_the_session(root, fake_vs):
    write_job(root, "bad", "1/0")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, TIMER_TICK, 1])
    assert bridge.listen(root, vs_module=vs) == 1
    write_job(root, "good", "3")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, 1])
    assert bridge.listen(root, vs_module=vs) == 1
    assert json.loads((root / "results" / "bad.json").read_text())["ok"] is False
    assert json.loads((root / "results" / "good.json").read_text())["ok"] is True


def test_counter_label_updates(root, fake_vs):
    write_job(root, "j1", "1")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, 1])
    bridge.listen(root, vs_module=vs)
    assert ("SetItemText", 7, 5, "Jobs run: 1") in vs.calls


def test_deregisters_even_when_dialog_raises(root, fake_vs):
    vs = add_dialog(fake_vs, [])

    def boom(dialog, handler):
        raise RuntimeError("dialog failed")

    vs.RunLayoutDialog = boom
    try:
        bridge.listen(root, vs_module=vs)
    except RuntimeError:
        pass
    assert vs.calls[-1] == ("Deregister", 7)


def test_handler_survives_errors_outside_job_execution(root, fake_vs, monkeypatch):
    real_claim = bridge._claim_oldest
    calls = {"n": 0}

    def flaky_claim(jobs_dir):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("folder locked")
        return real_claim(jobs_dir)

    monkeypatch.setattr(bridge, "_claim_oldest", flaky_claim)
    write_job(root, "j1", "7")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, TIMER_TICK, 1])
    assert bridge.listen(root, vs_module=vs) == 1  # tick 1 raised, tick 2 ran the job
    labels = [c for c in vs.calls if c[0] == "SetItemText"]
    assert any("errors: 1" in c[3] and "OSError: folder locked" in c[3] for c in labels)
    assert vs.calls[-1] == ("Deregister", 7)


def test_error_count_stays_on_label_after_later_success(root, fake_vs, monkeypatch):
    real_claim = bridge._claim_oldest
    calls = {"n": 0}

    def flaky_claim(jobs_dir):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("folder locked")
        return real_claim(jobs_dir)

    monkeypatch.setattr(bridge, "_claim_oldest", flaky_claim)
    write_job(root, "j1", "7")
    vs = add_dialog(fake_vs, [bridge.SETUP_DIALOG, TIMER_TICK, TIMER_TICK, 1])
    assert bridge.listen(root, vs_module=vs) == 1
    labels = [c for c in vs.calls if c[0] == "SetItemText"]
    assert "errors: 1" in labels[-1][3] and "Jobs run: 1" in labels[-1][3]


def test_windows_listener_and_direct_imports_without_fcntl(root):
    import subprocess
    import sys
    from pathlib import Path

    project = Path(__file__).resolve().parents[1]
    program = """
import importlib.abc
import json
import sys
import types
from pathlib import Path

project, root = map(Path, sys.argv[1:])
source = project / "src"
plugin = project / "vw-plugin" / "vwmcp"
sys.path[:0] = [str(source), str(plugin)]

# Load MCP dependencies on this interpreter’s real platform before simulating Windows.
from mcp.server import mcpserver

class NoFcntl(importlib.abc.MetaPathFinder):
    attempts = []

    def find_spec(self, fullname, path=None, target=None):
        if fullname == "fcntl":
            self.attempts.append(fullname)
            raise ModuleNotFoundError("fcntl unavailable", name=fullname)

sys.platform = "win32"
sys.modules.pop("fcntl", None)
block = NoFcntl()
sys.meta_path.insert(0, block)
from vwmcp import cc_state, doctor, install, server
import vwmcp_bridge as bridge

for module in (cc_state, doctor, install, server):
    assert Path(module.__file__).resolve() == source.joinpath(*module.__name__.split(".")).with_suffix(".py")
assert Path(bridge.__file__).resolve() == plugin / "vwmcp_bridge.py"

(root / "jobs").mkdir(parents=True)
(root / "jobs" / "job.json").write_text(json.dumps({"id": "job", "code": "6 * 7"}))
vs = types.ModuleType("vs")
for method in ("CreateStaticText", "SetFirstLayoutItem", "SetBelowItem", "SetItemText",
               "RegisterDialogForTimerEvents", "DeregisterDialogFromTimerEvents"):
    setattr(vs, method, lambda *args: None)
vs.CreateLayout = lambda *args: 7
def run(dialog, handler):
    handler(bridge.SETUP_DIALOG, 0)
    handler(1, 0)
    return 1
vs.RunLayoutDialog = run
assert bridge.listen(root, vs_module=vs) == 1
assert json.loads((root / "results" / "job.json").read_text())["value"] == 42
assert not block.attempts
"""
    result = subprocess.run([sys.executable, "-c", program, str(project), str(root)],
                            capture_output=True, text=True, timeout=10, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
