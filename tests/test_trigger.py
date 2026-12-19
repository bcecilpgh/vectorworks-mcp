import pytest

from vwmcp.client import TriggerError
from vwmcp import trigger
from vwmcp.trigger import MacTrigger, parse_etime


class FakeProc:
    def __init__(self, done=True):
        self.done = done

    def poll(self):
        return 0 if self.done else None


def make(root, uptime, procs=None):
    procs = [] if procs is None else procs

    def spawn(args, *, pass_fds):
        procs.append(args)
        return FakeProc(done=False)

    t = MacTrigger(root, app="Vectorworks 2026", uptime=lambda: uptime, spawn=spawn,
                   busy_grace=0.05, poll_interval=0.001, windows=lambda: [])
    return t, procs


def test_refuses_when_vectorworks_not_running(root):
    t, procs = make(root, uptime=None)
    with pytest.raises(TriggerError, match="not running"):
        t()
    assert procs == []


def test_refuses_while_vectorworks_is_still_starting(root):
    # Scripts sent during launch crash Vectorworks 2026.
    t, procs = make(root, uptime=5)
    with pytest.raises(TriggerError, match="starting"):
        t()
    assert procs == []


def test_sends_menu_command_via_vectorscript_file(root):
    t, procs = make(root, uptime=600)
    t()
    (args,) = procs
    assert args[0] == "osascript"
    joined = " ".join(args)
    assert 'tell application "Vectorworks 2026" to run VectorScript' in joined
    assert args[-1] == str(root / "trigger.vss")
    assert args[-1] not in args[-2]
    vss = (root / "trigger.vss").read_text()
    assert "DoMenuTextByName('MCP Run Job', 0)" in vss


def test_mac_manual_trigger_keeps_the_job_for_the_native_menu(root, monkeypatch):
    monkeypatch.setattr(trigger.sys, "platform", "darwin")
    monkeypatch.delenv("VWMCP_TRIGGER", raising=False)
    assert isinstance(trigger.default_trigger(root), MacTrigger)
    monkeypatch.setenv("VWMCP_TRIGGER", "manual")
    manually = trigger.default_trigger(root)
    assert manually is trigger.manual_trigger
    manually()
    assert not (root / "trigger.vss").exists()


def test_will_not_stack_events_while_previous_is_stuck(root):
    t, procs = make(root, uptime=600)
    t()
    with pytest.raises(TriggerError, match="dialog"):
        t()
    assert len(procs) == 1


@pytest.mark.parametrize(
    "text,secs", [("00:07", 7), ("12:34", 754), ("01:00:00", 3600), ("2-00:00:01", 172801)]
)
def test_parse_etime(text, secs):
    assert parse_etime(text) == secs


class SlowProc:
    """Finishes after a few polls, like osascript returning just after the result lands."""

    def __init__(self, polls_until_done=3):
        self.left = polls_until_done

    def poll(self):
        self.left -= 1
        return 0 if self.left <= 0 else None


def test_waits_briefly_for_previous_event_to_finish(root):
    procs = []
    t = MacTrigger(root, uptime=lambda: 600, spawn=lambda a, **kwargs: procs.append(a) or SlowProc(),
                   busy_grace=1.0, poll_interval=0.001, windows=lambda: [])
    t()
    t()  # previous proc finishes within the grace period
    assert len(procs) == 2


def test_in_flight_and_target_alive(root):
    t, procs = make(root, uptime=120)
    assert t.in_flight() is False
    t()
    assert t.in_flight() is True  # FakeProc(done=False)
    assert t.target_alive() is True
    t.uptime = lambda: None
    assert t.target_alive() is False


def test_refuses_when_only_the_start_screen_is_open(root):
    from vwmcp.screenshot import Window
    t, procs = make(root, uptime=120)
    t.windows = lambda: [Window(1, "Vectorworks 2026", 0, 0, 0, 1400, 900)]
    with pytest.raises(TriggerError, match="No document is open"):
        t()
    assert procs == []


def test_refuses_while_the_script_errors_alert_is_up(root, monkeypatch, tmp_path):
    # Live 2026-11-25: the alert (small window titled "Vectorworks", level 8
    # here) blocked 2026 for the night; a job sent then only times out.
    from vwmcp import screenshot
    from vwmcp.screenshot import Window
    monkeypatch.setattr(screenshot.Path, "home", classmethod(lambda cls: tmp_path))
    f = tmp_path / "Library/Application Support/Vectorworks/2026/Error Output"
    f.parent.mkdir(parents=True)
    f.write_text("Error: Invalid number of parameters to the callback function.\n")
    t, procs = make(root, uptime=120)
    t.windows = lambda: [Window(1, "Plot.vwx", 0, 0, 0, 1400, 900), Window(2, "Vectorworks", 8, 700, 250, 324, 130)]
    with pytest.raises(TriggerError, match="Script Errors alert.*Invalid number of parameters"):
        t()
    assert procs == []


def test_sends_when_a_document_window_exists_or_titles_are_unknown(root):
    from vwmcp.screenshot import Window
    t, procs = make(root, uptime=120)
    t.windows = lambda: [Window(1, "Plot.vwx", 0, 0, 0, 1400, 900)]
    t()
    t.windows = lambda: []
    t._pending = None
    t()
    assert len(procs) == 2


def test_refuses_on_the_untitled_start_screen_when_titles_are_visible(root):
    from vwmcp.screenshot import Window
    t, procs = make(root, uptime=120)
    t.windows = lambda: [Window(1, "", 0, 0, 0, 1728, 1002)]
    t.titles_visible = lambda: True
    with pytest.raises(TriggerError, match="No document is open"):
        t()
    assert procs == []
    t.titles_visible = lambda: False  # no Screen Recording permission: cannot tell, send
    t()
    assert len(procs) == 1
