import contextlib
import json
import threading

import pytest
import vwmcp_bridge

from vwmcp import queue_guard
from vwmcp.client import Bridge, BridgeAdmissionError, BridgeError, BridgeTimeout, TriggerError


class FakeExecutor:
    """Plays the Vectorworks side: each trigger runs the real bridge code."""

    def __init__(self, root, vs_module, delay=0.0):
        self.root, self.vs, self.delay, self.triggers = root, vs_module, delay, 0

    def __call__(self):
        self.triggers += 1
        run = lambda: vwmcp_bridge.run_pending(self.root, vs_module=self.vs)
        threading.Timer(self.delay, run).start()


def make_bridge(root, trigger, **kw):
    return Bridge(root=root, trigger=trigger, poll_interval=0.01, **kw)


def test_round_trip_returns_value_and_stdout(root, fake_vs):
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    res = b.run("print('hi')\nvs.GetFName()")
    assert res["ok"] and res["value"] == "Plot.vwx" and res["stdout"] == "hi\n"


def test_job_ids_sort_in_submission_order(root, fake_vs):
    b = make_bridge(root, lambda: None, timeout=0.05)
    ids = [b._new_job_id() for _ in range(50)]
    assert ids == sorted(ids) and len(set(ids)) == 50


def test_timeout_when_vectorworks_never_claims_job(root, fake_vs):
    b = make_bridge(root, lambda: None, claim_timeout=0.1)
    b.platform = "darwin"  # the MCP Run Job wording is the macOS one; Windows says MCP Listen
    with pytest.raises(BridgeTimeout) as e:
        b.run("1")
    assert "MCP Run Job" in str(e.value)
    # An unclaimed job must not linger and run later by surprise.
    assert list((root / "jobs").glob("*.json")) == []


def test_timeout_is_logged_with_timestamp(root, fake_vs):
    b = make_bridge(root, lambda: None, claim_timeout=0.05)
    with pytest.raises(BridgeTimeout):
        b.run("1")
    log = (root / "vwmcp.log").read_text()
    assert "cancelled" in log.lower() and log[:4].isdigit()


def test_slow_job_that_was_claimed_is_waited_for(root, fake_vs):
    b = make_bridge(root, FakeExecutor(root, fake_vs, delay=0.15), timeout=1)
    assert b.run("41 + 1")["value"] == 42


def test_trigger_failure_surfaces_as_error_and_removes_job(root, fake_vs):
    def broken():
        raise TriggerError("Vectorworks 2026 is not running")

    b = make_bridge(root, broken)
    with pytest.raises(TriggerError):
        b.run("1")
    assert list((root / "jobs").glob("*.json")) == []
    assert "not running" in (root / "vwmcp.log").read_text()


def test_result_file_is_consumed(root, fake_vs):
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    b.run("1")
    assert list((root / "results").glob("*.json")) == []


@pytest.mark.parametrize("warm", [False, True])
def test_legacy_refuses_first_use_and_warm_bridge(root, fake_vs, monkeypatch, warm):
    import os
    import time

    from vwmcp import queue_guard

    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    trigger = FakeExecutor(root, fake_vs)
    bridge = make_bridge(root, trigger)
    if warm:
        assert bridge.run("42")["value"] == 42
        assert bridge.supports_libs()
    jobs, results = root / "jobs", root / "results"
    jobs.mkdir(parents=True, exist_ok=True)
    results.mkdir(exist_ok=True)
    marker = root / "connectcad-stages" / "protected_jobs" / "stranded"
    marker.parent.mkdir(parents=True)
    paths = (marker, jobs / "stranded.cancelled", jobs / "other.tmp", results / "stranded.json")
    old = time.time() - 7200
    for i, path in enumerate(paths):
        path.write_bytes(f"preserve {i}".encode())
        os.utime(path, (old, old))
    before = {path: path.read_bytes() for path in paths}
    previous = trigger.triggers
    from vwmcp.client import BridgeAdmissionError
    with pytest.raises(BridgeAdmissionError, match="legacy"):
        bridge.run("23")
    with pytest.raises(BridgeAdmissionError, match="legacy"):
        bridge.housekeep()
    with pytest.raises(BridgeAdmissionError, match="legacy"):
        bridge.lib_ref("unwanted", "1")
    assert trigger.triggers == previous
    assert not bridge.libdir.exists()
    assert set(jobs.iterdir()) | set(results.iterdir()) == set(paths[1:])
    assert {path: path.read_bytes() for path in paths} == before


def test_circuit_does_not_retrigger_unclaimed_job(root, bridge_clock):
    calls = []
    bridge = Bridge(root, trigger=lambda: calls.append(True), claim_timeout=5, poll_interval=1)
    with pytest.raises(BridgeTimeout) as error:
        bridge.run("23", circuit=True)
    assert error.value.never_ran and calls == [True]
    assert len(list(bridge.jobs.glob("*.cancelled"))) == 1


def test_job_carries_ttl_so_stale_jobs_never_run(root, fake_vs):
    seen = {}

    def peek():
        job = next((root / "jobs").glob("*.json"))
        seen.update(json.loads(job.read_text()))
        vwmcp_bridge.run_pending(root, vs_module=fake_vs)

    make_bridge(root, peek, claim_timeout=5).run("1")
    assert seen["ttl"] == 65  # claim timeout + a generous margin: never refuse a job we still wait for


# ------------------------------------------ claim phase, cancel, liveness, libs

import os
import time

from vwmcp.client import BridgeError, WrongDocument


class CountingTrigger:
    def __init__(self):
        self.fired = 0
        self.alive = True

    def __call__(self):
        self.fired += 1

    def in_flight(self):
        return False

    def target_alive(self):
        return self.alive


def test_unclaimed_job_is_cancelled_by_rename_and_never_ran(root, fake_vs):
    b = make_bridge(root, lambda: None, claim_timeout=0.1, timeout=5)
    with pytest.raises(BridgeTimeout) as e:
        b.run("1")
    assert e.value.never_ran is True
    assert list((root / "jobs").glob("*.json")) == []
    assert len(list((root / "jobs").glob("*.cancelled"))) == 1
    # a bridge arriving late finds nothing to run
    assert vwmcp_bridge.run_pending(root, vs_module=fake_vs) == 0


def test_trigger_is_refired_while_unclaimed(root, bridge_clock):
    clock = bridge_clock
    fired = []

    def trigger():
        queued, = (root / "jobs").glob("*.json")
        fired.append((clock.monotonic(), queued))

    b = Bridge(root, trigger=trigger, claim_timeout=10, poll_interval=2)
    b.retrigger_after = 4
    with pytest.raises(BridgeTimeout) as exc:
        b.run("1")
    assert exc.value.never_ran
    assert [tick for tick, _ in fired] == [0, 4, 8]
    [job_path] = {path for _, path in fired}
    assert list((root / "jobs").iterdir()) == [job_path.with_suffix(".cancelled")]


def test_claimed_job_waits_for_result_beyond_claim_timeout(root, fake_vs):
    # claimed at once, result after 0.3 s: claim_timeout 0.1 must not cut it off
    class SlowExecutor(FakeExecutor):
        def __call__(self):
            self.triggers += 1

            def run():
                claimed = vwmcp_bridge._claim_oldest(str(self.root / "jobs"))
                time.sleep(0.3)
                os.replace(claimed, claimed[: -len(".running")] + ".json")  # put it back, then run it
                vwmcp_bridge.run_pending(self.root, vs_module=self.vs)

            threading.Thread(target=run).start()

    b = make_bridge(root, SlowExecutor(root, fake_vs), claim_timeout=0.1, timeout=2)
    assert b.run("2")["value"] == 2


def test_result_timeout_message_says_vectorworks_is_still_working(root, fake_vs):
    class ClaimOnly:
        def __call__(self):
            vwmcp_bridge._claim_oldest(str(root / "jobs"))

    b = make_bridge(root, ClaimOnly(), claim_timeout=0.5, timeout=0.1)
    with pytest.raises(BridgeTimeout, match="still working"):
        b.run("1")


def test_stops_waiting_when_vectorworks_is_gone(root, fake_vs):
    class ClaimThenDie(CountingTrigger):
        def __call__(self):
            self.fired += 1
            vwmcp_bridge._claim_oldest(str(root / "jobs"))
            self.alive = False

    b = make_bridge(root, ClaimThenDie(), claim_timeout=0.5, timeout=5)
    b.alive_every = 0.02
    with pytest.raises(BridgeError, match="quit or restarted"):
        b.run("1")


def test_wrong_document_result_raises_wrong_document(root, fake_vs):
    fake_vs.GetFPathName = lambda: "/x/Plot.vwx"
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    with pytest.raises(WrongDocument) as e:
        b.run("1", document={"name": "Other"})
    assert e.value.never_ran is True and "Plot" in str(e.value)


def test_lib_ref_writes_the_library_once_and_bridge_version_is_learned(root, fake_vs):
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    assert b.supports_libs() is False  # version unknown before the first result
    b.run("1")
    assert b.bridge_version == vwmcp_bridge.BRIDGE_VERSION and b.supports_libs() is True
    ref = b.lib_ref("vwlib", "def helper():\n    return 7\n")
    assert (root / "lib" / f"{ref['sha']}.py").is_file()
    same = b.lib_ref("vwlib", "def helper():\n    return 7\n")
    assert same == ref and len(list((root / "lib").glob("*.py"))) == 1
    assert b.run("helper()", libs=[ref])["value"] == 7


def test_housekeep_removes_old_leftovers(root, fake_vs):
    b = make_bridge(root, lambda: None)
    (root / "jobs").mkdir(parents=True)
    (root / "results").mkdir(parents=True)
    old = root / "jobs" / "x.cancelled"
    old.write_text("{}")
    fresh = root / "results" / "y.json"
    fresh.write_text("{}")
    assert b.housekeep(now=time.time() + 7200) == 2  # both older than an hour at that time
    assert not old.exists() and not fresh.exists()


@pytest.mark.parametrize("automatic", [False, True], ids=["standalone", "automatic"])
@pytest.mark.parametrize("folder", ["results", "lib"])
def test_mac_housekeeping_refuses_linked_directory(root, tmp_path, monkeypatch, folder, automatic):
    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    bridge = make_bridge(root, lambda: pytest.fail("Unsafe queue was triggered"))
    bridge.jobs.mkdir(parents=True)
    cancelled = bridge.jobs / "old.cancelled"
    preserved = tmp_path / "preserved"
    preserved.mkdir()
    evidence = preserved / ("old.json" if folder == "results" else "old.py")
    for path in (cancelled, evidence):
        path.write_text("keep")
        os.utime(path, (1, 1))
    (root / folder).symlink_to(preserved, target_is_directory=True)
    listdir = os.listdir
    preserved_stat = preserved.stat()

    def list_verified(fd):
        if isinstance(fd, int) and os.path.samestat(os.fstat(fd), preserved_stat):
            pytest.fail("Housekeeping listed a directory through a queue link")
        return listdir(fd)

    monkeypatch.setattr(os, "listdir", list_verified)
    with pytest.raises(BridgeAdmissionError, match=folder):
        if automatic:
            bridge.run("1")
        else:
            bridge.housekeep()
    assert list(bridge.jobs.iterdir()) == [cancelled]
    assert cancelled.read_text() == evidence.read_text() == "keep"


def test_mac_housekeeping_refuses_replaced_jobs_directory(root, monkeypatch):
    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    bridge = make_bridge(root, lambda: None)
    sender = queue_guard.sender
    former_jobs = root / "former-jobs"

    @contextlib.contextmanager
    def replace_jobs(home):
        with sender(home) as fd:
            bridge.jobs.rename(former_jobs)
            bridge.jobs.mkdir()
            cancelled = bridge.jobs / "old.cancelled"
            cancelled.touch()
            os.utime(cancelled, (1, 1))
            yield fd

    bridge.jobs.mkdir(parents=True)
    locked_leftover = bridge.jobs / "locked.cancelled"
    locked_leftover.touch()
    os.utime(locked_leftover, (1, 1))
    monkeypatch.setattr(queue_guard, "sender", replace_jobs)
    with pytest.raises(BridgeAdmissionError, match="jobs"):
        bridge.housekeep()
    assert (bridge.jobs / "old.cancelled").is_file()
    assert (former_jobs / locked_leftover.name).is_file()


def test_mac_housekeeping_prunes_only_regular_stale_entries(root, tmp_path, monkeypatch):
    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    bridge = make_bridge(root, lambda: None)
    bridge.results.mkdir(parents=True)
    bridge.libdir.mkdir()
    now = 9 * 86400
    regular = bridge.results / "old.json"
    recent = bridge.libdir / "recent.py"
    linked = bridge.results / "link.json"
    directory = bridge.results / "directory.json"
    library = bridge.libdir / "old.py"
    for path, stamp in ((regular, 1), (library, 1), (recent, now - 6 * 86400)):
        path.touch()
        os.utime(path, (stamp, stamp))
    preserved = tmp_path / "preserved"
    preserved.touch()
    os.utime(preserved, (1, 1))
    linked.symlink_to(preserved)
    os.utime(linked, (1, 1), follow_symlinks=False)
    directory.mkdir()
    os.utime(directory, (1, 1))

    assert bridge.housekeep(now=now) == 2
    assert set(bridge.results.iterdir()) == {linked, directory}
    assert linked.is_symlink() and preserved.is_file()
    assert list(bridge.libdir.iterdir()) == [recent]


def test_not_claimed_message_names_mcp_listen_on_windows(root, fake_vs):
    b = make_bridge(root, lambda: None, claim_timeout=0.05)
    b.platform = "win32"
    assert "MCP Listen" in b._not_claimed_message()
    b.platform = "darwin"
    assert "MCP Listen" not in b._not_claimed_message()
    assert "MCP Run Job" in b._not_claimed_message()


def test_non_mac_housekeeping_still_removes_old_temporaries(root, monkeypatch):
    import time

    from vwmcp import queue_guard

    monkeypatch.setattr(queue_guard, "on_mac", lambda: False)
    client = Bridge(root, trigger=lambda: None)
    for directory in (client.jobs, client.results):
        directory.mkdir(parents=True)
        (directory / "sample.tmp").touch()
    assert client.housekeep(now=time.time() + 7200) == 2
    assert list(client.jobs.iterdir()) == list(client.results.iterdir()) == []


def test_circuit_rejects_invalid_result_object(root, fake_vs):
    def trigger():
        assert vwmcp_bridge.run_pending(root, vs_module=fake_vs) == 1
        result = next((root / "results").glob("*.json"))
        result.write_text('["invalid result"]')

    bridge = make_bridge(root, trigger)
    with pytest.raises(BridgeError, match="invalid envelope"):
        bridge.run("'sent'", circuit=True)
    assert not list((root / "results").iterdir())


@pytest.mark.parametrize("nested", [False, True], ids=["envelope", "nested"])
@pytest.mark.parametrize("circuit", [False, True], ids=["ordinary", "circuit"])
def test_duplicate_result_keys(root, nested, circuit):
    from vwmcp import connectcad_workflow

    replies = []

    def trigger():
        job, = bridge.jobs.glob("*.json")
        job.unlink()
        result = bridge.results / job.name
        replies.append(result)
        value = {"status": "refused", "stage_id": "stage", "error": "Fixture refusal"}
        encoded = json.dumps(value)
        disputed = (f'"value":{{"status":"drift",{encoded[1:]}' if nested else
                    f'"value":{{"status":"drift"}},"value":{encoded}')
        version = json.dumps(connectcad_workflow.EXPECTED_BRIDGE_VERSION)
        result.write_text(f'{{"id":{json.dumps(job.stem)},"ok":true,"bridge_version":{version},{disputed}}}')

    bridge = make_bridge(root, trigger)
    if circuit:
        reply = connectcad_workflow._submit(bridge, {"op": "verify", "stage_id": "stage"}, None)
        assert reply["status"] == "uncertain"
        assert "Duplicate ConnectCAD result JSON key" in reply["error"]
    else:
        assert bridge.run("1")["value"]["status"] == "refused"
    assert len(replies) == 1 and not replies[0].exists()


def test_circuit_admission_checks_locked_directory(root, monkeypatch):
    from vwmcp import queue_guard
    from vwmcp.client import BridgeAdmissionError

    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)
    idle = queue_guard.require_idle

    def replace_jobs(home, *, jobs_fd=None):
        jobs = home / "jobs"
        jobs.rename(home / "former-jobs")
        jobs.mkdir()
        idle(home, jobs_fd=jobs_fd)

    def no_trigger():
        pytest.fail("A mismatched queue was triggered")

    monkeypatch.setattr(queue_guard, "require_idle", replace_jobs)
    bridge = make_bridge(root, no_trigger)
    with pytest.raises(BridgeAdmissionError, match="locked jobs directory has changed"):
        bridge.run("no writes", circuit=True)
    assert not list(bridge.jobs.iterdir())
