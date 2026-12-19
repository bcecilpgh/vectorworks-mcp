import ast
import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from vwmcp import cc_state as state


SID = "26346a9c41054200a053d3f98ab2e859"
OTHER = "f42a65ec594449b5a0ca88b9b58ed089"
UUIDS = ["4f9b7e1c-1c2d-4e5f-8a9b-0c1d2e3f4a%02x" % index for index in range(10)]
PACKAGE = Path("/User Plugins/Vectorworks/vwmcp")


@pytest.fixture
def sample(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    drawing = tmp_path / "Plan.vwx"
    drawing.touch()
    return home, {
        "stage_id": SID, "document": {"name": drawing.name, "path": str(drawing)},
        "layer": "Design Layer-1", "layer_uuid": UUIDS[0],
        "source": {"device_uuid": UUIDS[1], "socket_uuid": UUIDS[2],
                   "device": "Video-A", "socket": "OUT 1", "device_type": "VideoDA"},
        "destination": {"device_uuid": UUIDS[3], "socket_uuid": UUIDS[4],
                        "device": "Video-B", "socket": "IN 1", "device_type": "Generic"},
        "signal": "LINE", "circuit_number": "MCP-" + SID[:16].upper(),
        "worksheet_name": "MCP ConnectCAD " + SID, "worksheet_uuid": None,
        "baseline": UUIDS[5:7], "phase": "preparing", "returned": False,
        "error": None, "circuit_uuid": None,
    }


def put_preparing(root, record):
    state.save(root, record)
    owned = dict(record, worksheet_uuid=UUIDS[7])
    state.save(root, owned)
    return owned


def put_ready(root, home, record):
    owned = put_preparing(root, record)
    script = state.publish_script(root, SID, state.script(home, SID, PACKAGE))
    assert script == root / SID / "picker.py"
    ready = dict(owned, phase="ready")
    state.save(root, ready)
    return ready


def put_checking(root, home, record, returned=False):
    ready = put_ready(root, home, record)
    invoking = dict(ready, phase="invoking")
    state.save(root, invoking)
    if returned:
        state.save(root, dict(invoking, phase="returned", returned=True))
    checking = dict(invoking, phase="checking", returned=returned)
    state.save(root, checking)
    return checking


def test_record_boundary(sample):
    home, record = sample
    root = home / "connectcad-live"
    assert state.snapshot(home, SID) is None
    assert not root.exists()
    with pytest.raises(state.StateError):
        state.save(root, record)
    with state.locked(home) as locked:
        assert locked == root and state.records(root) == []
        ready = put_ready(root, home, record)
        assert state.records(root) == [ready]
        assert state.snapshot(home, SID) == ready
        stage = root / SID
        assert set(p.name for p in stage.iterdir()) == {"picker.py", "stage.json"}
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in (root, stage))
        assert all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in stage.iterdir())
        assert state.view(home, ready)["picker_script"] == str(stage / "picker.py")
        assert state.check_script(root, SID, PACKAGE) == stage / "picker.py"
        assert state.records(root, package=PACKAGE) == [ready]
        with pytest.raises(state.StateError):
            state.check_script(root, SID, Path("/different/package"))
        with pytest.raises(state.StateError):
            state.records(root, package=Path("/different/package"))
    Path(record["document"]["path"]).unlink()
    assert state.snapshot(home, SID) == ready
    with state.locked(home) as root:
        assert state.records(root) == [ready]


@pytest.mark.parametrize("sid", [SID.upper(), "x" * 32, "../outside", "/" + SID,
                                 "26346a9c41053200a053d3f98ab2e859",
                                 "26346a9c410542004053d3f98ab2e859"])
def test_invalid_stage_id(sample, sid):
    home, record = sample
    with pytest.raises(state.StateError):
        state.snapshot(home, sid)
    with state.locked(home) as root:
        for call in (state.retire, state.remove_empty):
            with pytest.raises(state.StateError):
                call(root, sid)
        with pytest.raises(state.StateError):
            state.save(root, dict(record, stage_id=sid))
        assert list(root.iterdir()) == []


@pytest.mark.parametrize(("field", "value"), [
    ("extra", True), ("phase", "staged"), ("returned", 0),
    ("signal", "line"), ("layer_uuid", UUIDS[0].upper()), ("layer", ""),
    ("circuit_number", "MCP-OTHER"), ("worksheet_name", "Renamed"),
    ("baseline", [UUIDS[6], UUIDS[5]]), ("baseline", [UUIDS[5], UUIDS[5]]),
    ("baseline", [UUIDS[0]]), ("baseline", [17]), ("error", False),
    ("document", {"name": "Plan.vwx", "path": "Plan.vwx"}),
    ("document", {"name": "Plan.vwx", "path": "/a/../Plan.vwx"}),
    ("source", {"device_uuid": UUIDS[1], "socket_uuid": UUIDS[2],
                "device": "Video-A", "socket": "OUT 1 ", "device_type": "VideoDA"}),
    ("source", {"device_uuid": UUIDS[1], "socket_uuid": UUIDS[2],
                "device": "=1+1", "socket": "OUT 1", "device_type": "VideoDA"}),
    ("source", {"device_uuid": UUIDS[1], "socket_uuid": UUIDS[2],
                "device": "video-b", "socket": "OUT 1", "device_type": "VideoDA"}),
    ("source", {"device_uuid": UUIDS[1], "socket_uuid": UUIDS[2],
                "device": "Video-A", "socket": "OUT 1", "device_type": "External"}),
])
def test_invalid_record_on_read_and_write(sample, field, value):
    home, record = sample
    corrupt = dict(record, **{field: value})
    with state.locked(home) as root:
        with pytest.raises(state.StateError):
            state.save(root, corrupt)
        assert not list(root.iterdir())
        state.save(root, record)
        path = root / SID / "stage.json"
        path.write_text(json.dumps(corrupt))
        with pytest.raises(state.StateError):
            state.records(root)
        with pytest.raises(state.StateError):
            state.snapshot(home, SID)


def test_duplicate_keys_and_wrong_record_id(sample):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
        path = root / SID / "stage.json"
        text = path.read_text()
        path.write_text(text.replace('"returned":', '"returned": true, "returned":', 1))
        assert path.read_text() != text
        with pytest.raises(state.StateError, match="Duplicate"):
            state.snapshot(home, SID)
        path.write_text(text.replace(SID, OTHER).replace(SID[:16].upper(), OTHER[:16].upper()))
        with pytest.raises(state.StateError):
            state.snapshot(home, SID)


@pytest.mark.parametrize("value", [
    "not-a-uuid", 12345, "00000000-0000-0000-0000-000000000000",
    UUIDS[7].upper(), "{" + UUIDS[7] + "}", "urn:uuid:" + UUIDS[7],
])
def test_agreeing_malformed_worksheet_identity_is_never_settled(sample, value):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
        with pytest.raises(state.StateError):
            state.save(root, dict(record, worksheet_uuid=value))
        assert state.records(root) == [record]
        stored = root / SID / "stage.json"
        renamed = dict(record, phase="cleaning", worksheet_name="Renamed worksheet",
                       worksheet_uuid=value)
        for bad in (dict(renamed, worksheet_name=record["worksheet_name"]),
                    dict(renamed, worksheet_uuid=UUIDS[7]), renamed):
            stored.write_text(json.dumps(bad))
            with pytest.raises(state.StateError):
                state.retire(root, SID)
            assert json.loads(stored.read_text()) == bad


@pytest.mark.parametrize("operation", ["write", "snapshot", "records", "retire"])
def test_document_basename_must_match(sample, operation):
    home, record = sample
    other_name = dict(record["document"], name="Other.vwx")
    with state.locked(home) as root:
        if operation == "write":
            with pytest.raises(state.StateError, match="basename"):
                state.save(root, dict(record, document=other_name))
            assert state.records(root) == []
            return

        owned = put_preparing(root, record)
        cleaning = dict(owned, phase="cleaning")
        state.save(root, cleaning)
        stored = root / SID / "stage.json"
        malformed = json.dumps(dict(cleaning, document=other_name)).encode()
        stored.write_bytes(malformed)
        calls = {
            "snapshot": lambda: state.snapshot(home, SID),
            "records": lambda: state.records(root),
            "retire": lambda: state.retire(root, SID),
        }
        with pytest.raises(state.StateError, match="basename"):
            calls[operation]()
        assert stored.read_bytes() == malformed


def test_saved_path_canonical_on_creation(sample):
    home, record = sample
    source = Path(record["document"]["path"])
    alias = home / source.name
    alias.symlink_to(source)
    with state.locked(home) as root:
        with pytest.raises(state.StateError):
            state.save(root, dict(record, document={"name": source.name, "path": str(alias)}))
        state.save(root, record)


@pytest.mark.parametrize("damage", ["root mode", "stage mode", "leaf mode", "stage link",
                                    "leaf link", "hard link", "fifo", "unexpected"])
def test_private_paths(sample, damage):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
    stage = root / SID
    leaf = stage / "stage.json"
    if damage == "root mode":
        root.chmod(0o755)
    elif damage == "stage mode":
        stage.chmod(0o755)
    elif damage == "leaf mode":
        leaf.chmod(0o644)
    elif damage == "stage link":
        target = home / "moved"
        stage.rename(target)
        stage.symlink_to(target, target_is_directory=True)
    elif damage == "leaf link":
        target = home / "moved"
        leaf.rename(target)
        leaf.symlink_to(target)
    elif damage == "hard link":
        os.link(leaf, home / "hard")
    elif damage == "fifo":
        leaf.unlink()
        os.mkfifo(leaf, 0o600)
    else:
        (stage / ".partial.tmp").write_text("untrusted")
    with pytest.raises((OSError, state.StateError)):
        state.snapshot(home, SID)
    with pytest.raises((OSError, state.StateError)):
        with state.locked(home) as root:
            state.records(root)


@pytest.mark.parametrize("kind", ["directories", "read", "temporary"])
def test_storage_open_uses_no_follow(sample, monkeypatch, kind):
    home, record = sample
    opened = []
    original = os.open

    def spy(name, flags, *args, **kwargs):
        cases = {
            "directories": name in ("connectcad-live", SID),
            "read": name == "stage.json",
            "temporary": str(name).startswith(".pending-"),
        }
        if cases[kind]:
            assert flags & os.O_NOFOLLOW, (name, flags)
            assert kwargs["dir_fd"] is not None
            opened.append(name)
        return original(name, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    with state.locked(home) as root:
        state.save(root, record)
        assert state.snapshot(home, SID) == record
    if kind == "directories":
        assert set(opened) == {"connectcad-live", SID}
    else:
        assert len(opened) == 1


def test_hard_link_refused_before_open(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
    alias = home / "alias"
    leaf = root / SID / "stage.json"
    os.link(leaf, alias)
    assert leaf.stat().st_nlink == 2
    opened = []
    original = os.open

    def spy(name, *args, **kwargs):
        if name == "stage.json":
            opened.append(name)
        return original(name, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    with pytest.raises(state.StateError):
        state.snapshot(home, SID)
    assert not opened
    alias.unlink()
    assert state.snapshot(home, SID) == record and opened == ["stage.json"]


def test_hard_link_added_on_open_is_refused(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
    leaf = root / SID / "stage.json"
    alias = home / "alias"
    original = os.open
    observed_counts = []

    def link_after_open(name, *args, **kwargs):
        fd = original(name, *args, **kwargs)
        if name == "stage.json":
            observed_counts.append(os.fstat(fd).st_nlink)
            os.link(leaf, alias)
            observed_counts.append(os.fstat(fd).st_nlink)
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", link_after_open)
        with pytest.raises(state.StateError, match="Unsafe opened stage file"):
            state.snapshot(home, SID)
    assert observed_counts == [1, 2]
    alias.unlink()
    assert state.snapshot(home, SID) == record


def test_home_and_root_anchors(sample):
    home, record = sample
    alias = home.parent / "alias"
    alias.symlink_to(home, target_is_directory=True)
    for wrong in (Path("home"), home / ".." / "home", alias):
        with pytest.raises((OSError, state.StateError)):
            with state.locked(wrong):
                pytest.fail("accepted an invalid home")
    if home.with_name("HOME").exists():
        with pytest.raises(state.StateError, match="Noncanonical"):
            with state.locked(home.with_name("HOME")):
                pytest.fail("accepted a case alias")
    with state.locked(home) as root:
        state.save(root, record)
        detached = home / "detached"
        root.rename(detached)
        root.mkdir(mode=0o700)
        with pytest.raises(state.StateError):
            state.records(root)
        assert (detached / SID / "stage.json").is_file()
        assert not list(root.iterdir())


def test_phase_matrix(sample):
    home, record = sample
    with state.locked(home) as root:
        def refuse(base, **change):
            with pytest.raises(state.StateError):
                state.save(root, dict(base, **change))
            assert state.records(root) == [base]

        state.save(root, record)
        refuse(record, phase="cleaning")
        refuse(record, phase="ready", worksheet_uuid=UUIDS[7])
        refuse(record, returned=True)
        refuse(record, layer="Different layer", worksheet_uuid=UUIDS[7])
        owned = dict(record, worksheet_uuid=UUIDS[7])
        state.save(root, owned)
        refuse(owned, worksheet_uuid=UUIDS[8])
        refuse(owned, phase="ready")
        state.publish_script(root, SID, state.script(home, SID, PACKAGE))
        ready = dict(owned, phase="ready")
        state.save(root, ready)
        refuse(ready, phase="checking")
        refuse(ready, phase="invoking", returned=True)
        refuse(ready, phase="invoking", circuit_uuid=UUIDS[8])
        invoking = dict(ready, phase="invoking")
        state.save(root, invoking)
        refuse(invoking, phase="ready")
        refuse(invoking, phase="cleaning")
        refuse(invoking, phase="checking", returned=True)
        refuse(invoking, phase="returned", returned=True, circuit_uuid=UUIDS[8])
        returned = dict(invoking, phase="returned", returned=True)
        state.save(root, returned)
        refuse(returned, phase="no_change")
        checking = dict(returned, phase="checking")
        state.save(root, checking)
        refuse(checking, phase="cleaning")
        refuse(checking, phase="verified")
        refuse(checking, phase="verified", circuit_uuid=UUIDS[5])
        refuse(checking, phase="checking", circuit_uuid=UUIDS[8])
        refuse(checking, phase="no_change", circuit_uuid=UUIDS[8])
        refuse(checking, phase="drift")
        refuse(checking, phase="unresolved")
        verified = dict(checking, phase="verified", circuit_uuid=UUIDS[8])
        state.save(root, verified)
        assert state.view(home, verified)["historical_circuit_uuid"] == UUIDS[8]
        assert "circuit_uuid" not in state.view(home, verified)
        replay = dict(verified, phase="checking")
        state.save(root, replay)
        refuse(replay, phase="verified", circuit_uuid=UUIDS[9])
        refuse(replay, phase="drift", returned=False, error="changed")
        refuse(replay, phase="unresolved", circuit_uuid=None, error="missing")
        drift = dict(replay, phase="drift", error="different worksheet")
        state.save(root, drift)
        refuse(drift, phase="cleaning")
        state.save(root, replay)
        state.save(root, verified)
        cleaning = dict(verified, phase="cleaning")
        state.save(root, cleaning)
        refuse(cleaning, phase="checking")


def test_worksheet_ownership_is_immutable_into_ready(sample):
    home, record = sample
    with state.locked(home) as root:
        owned = put_preparing(root, record)
        state.publish_script(root, SID, state.script(home, SID, PACKAGE))
        ready = dict(owned, phase="ready")
        with pytest.raises(state.StateError, match="Worksheet ownership changed"):
            state.save(root, dict(ready, worksheet_uuid=UUIDS[8]))
        assert state.records(root) == [owned]
        state.save(root, ready)
        assert state.records(root) == [ready]


@pytest.mark.parametrize("phase", ("preparing", "ready", "invoking", "returned",
                                  "checking", "verified", "no_change", "cleaning"))
def test_snapshot_rejects_unexpected_stage_reason(sample, phase):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
        path = root / SID / "stage.json"
        value = dict(ready, phase=phase,
                     returned=phase in ("returned", "no_change"),
                     circuit_uuid=UUIDS[8] if phase == "verified" else None)
        path.write_text(json.dumps(value), encoding="utf-8")
        assert state.snapshot(home, SID) == value
        value["error"] = "verification failed"
        path.write_text(json.dumps(value), encoding="utf-8")
        with pytest.raises(state.StateError, match="Unexpected stage reason"):
            state.snapshot(home, SID)


@pytest.mark.parametrize("normal_return", [False, True])
def test_no_change_requires_return(sample, normal_return):
    home, record = sample
    with state.locked(home) as root:
        checking = put_checking(root, home, record, returned=normal_return)
        no_change = dict(checking, phase="no_change")
        if normal_return:
            state.save(root, no_change)
            state.save(root, dict(no_change, phase="cleaning"))
        else:
            with pytest.raises(state.StateError):
                state.save(root, no_change)
            state.save(root, dict(checking, phase="verified", circuit_uuid=UUIDS[8]))
        assert state.records(root)[0]["returned"] is normal_return


def test_script_bytes_frozen():
    from vwmcp import app

    assert state.RUNTIME_ID == app.EXPECTED_RUNTIME_ID
    data = state.script(Path('/Fixed Home/with "\\special'), SID, PACKAGE)
    ast.parse(data, feature_version=(3, 9))
    ast.parse(Path(state.__file__).read_text(), feature_version=(3, 9))
    assert data.count(state.RUNTIME_ID) == 1
    template = data.replace(state.RUNTIME_ID, "0" * 64)
    assert hashlib.sha256(template.encode()).hexdigest() == "9f1da55137b971ba35484faaffb3ffaedfd717a41edfdb4be95a4d9fe3e604d0"
    assert "launch(" in data and "Run Script" in data


@pytest.mark.parametrize("alter", ["home", "sid", "code", "runtime", "json", "relative", "dots", "long"])
def test_script_binding(sample, alter, monkeypatch):
    home, record = sample
    real_open = os.open

    def no_package_access(path, *args, **kw):
        assert not str(path).startswith(str(PACKAGE))
        return real_open(path, *args, **kw)

    monkeypatch.setattr(os, "open", no_package_access)
    with state.locked(home) as root:
        owned = put_preparing(root, record)
        text = state.script(home, SID, PACKAGE)
        first, rest = text.split("\n", 1)
        replacements = {
            "home": state.script(home / "elsewhere", SID, PACKAGE),
            "sid": state.script(home, OTHER, PACKAGE),
            "code": text + "unexpected()\n",
            "runtime": text.replace(state.RUNTIME_ID, "a" * 64),
            "json": first + " []\n" + rest,
            "relative": text.replace(str(PACKAGE), "relative/package"),
            "dots": text.replace(str(PACKAGE), str(PACKAGE) + "/../vwmcp"),
            "long": "# package: " + "x" * 5000 + "\n" + rest,
        }
        with pytest.raises(state.StateError):
            state.publish_script(root, SID, replacements[alter])
        path = state.publish_script(root, SID, text)
        ready = dict(owned, phase="ready")
        state.save(root, ready)
        path.write_text(replacements[alter])
        with pytest.raises(state.StateError):
            state.view(home, ready)
        with pytest.raises(state.StateError):
            state.records(root)


_CHILD = """
import json, os, sys
from pathlib import Path

project, home, operation, inode, circuit = sys.argv[1:]
source = Path(project) / "src"
home, inode = Path(home), int(inode)
sys.path.insert(0, str(source))
from vwmcp import cc_state as state

assert Path(state.__file__).resolve() == source / "vwmcp" / "cc_state.py"
real_sync = os.fsync
real_replace = os.replace
if operation in {"persistent", "transient"}:
    def fail(fd):
        if os.fstat(fd).st_ino == inode:
            if operation == "transient":
                os.fsync = real_sync
            raise OSError("injected sync")
        real_sync(fd)
    os.fsync = fail
if operation in {"before", "after"}:
    def cut(src, dst, *args, **kwargs):
        assert dst == "stage.json"
        if operation == "after":
            real_replace(src, dst, *args, **kwargs)
        os._exit(75)
    os.replace = cut

actions = []
status = None
try:
    with state.locked(home) as root:
        found = state.records(root)
        if operation in {"before", "after"}:
            state.save(root, dict(found[0], phase="verified", circuit_uuid=circuit))
            raise AssertionError("missed replacement cut")
        actions.extend(record["phase"] for record in found)
except state.StateBusy:
    status = "busy"
except (OSError, state.StateError) as exc:
    status = str(exc)
if operation != "transient":
    print(json.dumps([status, actions]))
else:
    assert status == "injected sync" and actions == []
    with state.locked(home) as root:
        print(json.dumps([status, [record["phase"] for record in state.records(root)]]))
"""


def child(home, operation, inode=0, expected_code=0):
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [sys.executable, "-c", _CHILD, str(project), str(home), operation, str(inode), UUIDS[8]],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == expected_code, (result.stdout, result.stderr)
    return json.loads(result.stdout) if not expected_code else None


def test_regular_file_sync_failure_precedes_replace(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        checking = put_checking(root, home, record)
        stage = root / SID
        stored = stage / "stage.json"
        original = stored.read_bytes()
        sync = os.fsync
        synced_temporary = []

        def fail_regular_file(fd):
            if stat.S_ISREG(os.fstat(fd).st_mode):
                temporary, = stage.glob(".pending-*")
                synced_temporary.append(json.loads(temporary.read_bytes()))
                assert stored.read_bytes() == original
                raise OSError("injected file sync failure")
            sync(fd)

        monkeypatch.setattr(os, "fsync", fail_regular_file)
        verified = dict(checking, phase="verified", circuit_uuid=UUIDS[8])
        with pytest.raises(OSError, match="injected file sync failure"):
            state.save(root, verified)
        assert synced_temporary == [verified]
        assert stored.read_bytes() == original
        with pytest.raises(state.StateError, match="Unexpected files"):
            state.records(root)


def test_visible_replace(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        checking = put_checking(root, home, record)
        inode = (root / SID).stat().st_ino
    real_sync = os.fsync

    def fail(fd):
        if os.fstat(fd).st_ino == inode:
            path = root / SID / "stage.json"
            if json.loads(path.read_text())["phase"] == "verified":
                raise OSError("injected sync")
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with state.locked(home) as root:
            with pytest.raises(OSError, match="injected sync"):
                state.save(root, dict(checking, phase="verified", circuit_uuid=UUIDS[8]))
            assert child(home, "normal") == ["busy", []]
    unlocked_status = state.snapshot(home, SID)["phase"]
    problem, actions_during_sync_fault = child(home, "persistent", inode)
    assert problem == "injected sync"
    assert unlocked_status == "verified" and actions_during_sync_fault == []
    assert child(home, "transient", inode) == ["injected sync", ["verified"]]

    events = []
    real_open = os.open

    def timed_sync(fd):
        real_sync(fd)
        if os.fstat(fd).st_ino == inode:
            events.append("directory synced")

    def timed_open(path, *args, **kw):
        fd = real_open(path, *args, **kw)
        if path == "stage.json":
            events.append("reread" if "directory synced" in events else "read")
        return fd

    monkeypatch.setattr(os, "fsync", timed_sync)
    monkeypatch.setattr(os, "open", timed_open)
    with state.locked(home) as root:
        assert state.records(root)[0]["phase"] == "verified"
        events.append("accepted")
        assert child(home, "normal") == ["busy", []]
    assert events.index("directory synced") < events.index("reread") < events.index("accepted")



def test_snapshot_reports_pending_write_only_during_contention(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
    stage = root / SID
    replace = os.replace
    calls = []

    def pause_before_replace(src, dst, **kwargs):
        if dst == "stage.json":
            calls.append(src)
            assert (stage / src).is_file()
            with pytest.raises(state.StateBusy, match="busy"):
                state.snapshot(home, SID)
        replace(src, dst, **kwargs)

    monkeypatch.setattr(os, "replace", pause_before_replace)
    with state.locked(home) as root:
        assert state.snapshot(home, SID) == ready
        state.save(root, dict(ready, phase="invoking"))
    pending, = calls
    (stage / pending).touch(mode=0o600)
    with pytest.raises(state.StateError, match="Unexpected files") as failure:
        state.snapshot(home, SID)
    assert not isinstance(failure.value, state.StateBusy)


def test_snapshot_keeps_unrelated_malformed_data_invalid(sample):
    home, record = sample
    with state.locked(home) as root:
        put_ready(root, home, record)
        stage = root / SID
        (stage / "stage.json").write_text("{")
        with pytest.raises(state.StateError, match="Unreadable stage JSON") as invalid:
            state.snapshot(home, SID)
        assert not isinstance(invalid.value, state.StateBusy)
        (stage / "anything.tmp").touch(mode=0o600)
        with pytest.raises(state.StateError, match="Unexpected files") as debris:
            state.snapshot(home, SID)
        assert not isinstance(debris.value, state.StateBusy)


def test_ready_projection_detects_completed_phase_transition(sample):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
        state.save(root, dict(ready, phase="invoking"))
        state.save(root, dict(ready, phase="returned", returned=True))
    with pytest.raises(state.StateBusy, match="changed before display"):
        state.view(home, ready)


def test_ready_projection_detects_completed_retirement(sample):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
        state.save(root, dict(ready, phase="cleaning"))
        state.retire(root, SID)
    with pytest.raises(state.StateBusy, match="changed before display"):
        state.view(home, ready)


@pytest.mark.parametrize("resolves_as", ["alias", "replacement", "symlink", "unreadable"])
def test_directory_entry_rejects_negative_listing_when_lookup_cannot_confirm_absence(
        sample, monkeypatch, resolves_as):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
    stage = root / SID
    alias = root / (SID + "-alias")
    root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    stage_fd = os.open(stage, os.O_RDONLY | os.O_DIRECTORY)
    lookup = os.stat
    lookups = []

    def lookup_during_rename(name, *, dir_fd=None, follow_symlinks=True):
        if name != SID or dir_fd != root_fd:
            return lookup(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        assert follow_symlinks is False
        lookups.append(name)
        if len(lookups) == 1:
            entry = lookup(name, dir_fd=dir_fd, follow_symlinks=False)
            stage.rename(alias)
            return entry
        if resolves_as == "alias":
            return lookup(alias.name, dir_fd=dir_fd, follow_symlinks=False)
        if resolves_as == "replacement":
            stage.mkdir(mode=0o700)
        elif resolves_as == "symlink":
            stage.symlink_to(alias)
        else:
            raise PermissionError("fixture lookup denied")
        return lookup(name, dir_fd=dir_fd, follow_symlinks=False)

    try:
        with monkeypatch.context() as fault:
            fault.setattr(os, "stat", lookup_during_rename)
            if resolves_as == "unreadable":
                with pytest.raises(PermissionError, match="fixture lookup denied"):
                    state._directory_entry(root_fd, SID, stage_fd, 0o700)
            else:
                with pytest.raises(state.StateError, match="Noncanonical ConnectCAD directory name"):
                    state._directory_entry(root_fd, SID, stage_fd, 0o700)
    finally:
        os.close(stage_fd)
        os.close(root_fd)
    assert lookups == [SID, SID]
    assert (alias / "stage.json").is_file()


@pytest.mark.parametrize("replacement", ["transition", "retired", "empty", "malformed"])
def test_snapshot_conflict_after_writer_releases(sample, monkeypatch, replacement):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
    leaf = state._leaf_entry
    changed = []

    def observe_then_replace(fd, name):
        entry = leaf(fd, name)
        if name == "stage.json" and not changed:
            changed.append(name)
            with state.locked(home) as root:
                if replacement in ("retired", "empty"):
                    state.save(root, dict(ready, phase="cleaning"))
                    with monkeypatch.context() as fault:
                        if replacement == "empty":
                            def fail_rmdir(name, *, dir_fd):
                                assert name == SID and dir_fd == state._locked(root)
                                assert list((root / SID).iterdir()) == []
                                raise OSError("fixture stopped at rmdir")

                            fault.setattr(os, "rmdir", fail_rmdir)
                            with pytest.raises(OSError, match="fixture stopped at rmdir"):
                                state.retire(root, SID)
                        else:
                            state.retire(root, SID)
                else:
                    state.save(root, dict(ready, phase="invoking"))
                    if replacement == "malformed":
                        (root / SID / name).write_text("{")
        return entry

    monkeypatch.setattr(state, "_leaf_entry", observe_then_replace)
    if replacement == "transition":
        with pytest.raises(state.StateBusy, match="changed"):
            state.snapshot(home, SID)
    elif replacement in ("retired", "empty"):
        assert state.snapshot(home, SID) is None
        stage = home / "connectcad-live" / SID
        if replacement == "empty":
            assert list(stage.iterdir()) == []
            assert state.snapshot(home, SID) is None
        else:
            assert not stage.exists()
    else:
        with pytest.raises(state.StateError, match="Unreadable stage JSON") as failure:
            state.snapshot(home, SID)
        assert not isinstance(failure.value, state.StateBusy)
    assert changed == ["stage.json"]


def test_changed_membership_during_directory_sync(sample, monkeypatch):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
        stage = root / SID
        swap = home / "swap"
        swap.mkdir(mode=0o700)
        saved = swap / "stage.json"
        saved.write_bytes((stage / "stage.json").read_bytes())
        saved.chmod(0o600)
        inode = root.stat().st_ino
        original = os.fsync

        def replace_at_sync(fd):
            original(fd)
            if os.fstat(fd).st_ino == inode:
                stage.rename(home / "original")
                swap.rename(stage)

        monkeypatch.setattr(os, "fsync", replace_at_sync)
        with pytest.raises(state.StateError, match="membership changed"):
            state.records(root)
        assert not swap.exists()


@pytest.mark.parametrize("same_bytes", [False, True])
def test_change_between_reads(sample, monkeypatch, same_bytes):
    home, record = sample
    with state.locked(home) as root:
        state.save(root, record)
        stage = root / SID
        old = stage / "stage.json"
        replacement = json.loads(old.read_text())
        if not same_bytes:
            replacement["worksheet_uuid"] = UUIDS[7]
        temporary = home / "swap"
        temporary.write_bytes(old.read_bytes() if same_bytes else json.dumps(replacement).encode())
        temporary.chmod(0o600)
        inode = stage.stat().st_ino
        original = os.fsync

        def replace_at_sync(fd):
            original(fd)
            if os.fstat(fd).st_ino == inode:
                os.replace(temporary, old)

        monkeypatch.setattr(os, "fsync", replace_at_sync)
        with pytest.raises(state.StateError, match="changed"):
            state.records(root)
        assert not temporary.exists()
        assert child(home, "normal") == ["busy", []]


@pytest.mark.parametrize("cut", ["before", "after"])
def test_process_death_at_replace(sample, cut):
    home, record = sample
    with state.locked(home) as root:
        put_checking(root, home, record)
    child(home, cut, expected_code=75)
    if cut == "after":
        assert child(home, "normal") == [None, ["verified"]]
    else:
        assert json.loads((root / SID / "stage.json").read_text())["phase"] == "checking"
        reason, actions = child(home, "normal")
        assert reason and "unexpected" in reason.lower() and not actions
        assert len(list((root / SID).iterdir())) == 3


def test_root_parent_sync_recovery(sample, monkeypatch):
    home, _ = sample
    inode = home.stat().st_ino
    original = os.fsync

    def fail_parent(fd):
        if os.fstat(fd).st_ino == inode:
            raise OSError("injected sync")
        original(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_parent)
        with pytest.raises(OSError, match="injected sync"):
            with state.locked(home):
                pytest.fail("admitted after failed parent sync")
    root = home / "connectcad-live"
    assert root.is_dir()
    root_inode = root.stat().st_ino
    assert child(home, "persistent", inode) == ["injected sync", []]
    assert child(home, "normal") == [None, []]
    assert root.stat().st_ino == root_inode


@pytest.mark.parametrize("failure", [None, "picker.py", "picker sync", "stage.json",
                                     "record sync", "empty directory", "root sync"])
def test_retire_order(sample, monkeypatch, failure):
    home, record = sample
    with state.locked(home) as root:
        ready = put_ready(root, home, record)
        stage_dir = root / SID
        with pytest.raises(state.StateError):
            state.retire(root, SID)
        state.save(root, dict(ready, phase="cleaning"))
        real_unlink, real_rmdir, real_fsync = os.unlink, os.rmdir, os.fsync
        root_ino, stage_ino = root.stat().st_ino, stage_dir.stat().st_ino
        retired = []
        synced = []

        def crash(boundary):
            if failure == boundary:
                raise OSError("retirement stopped: " + boundary)

        def unlink(name, *, dir_fd):
            crash(name)
            real_unlink(name, dir_fd=dir_fd)
            retired.append(name)

        def rmdir(name, *, dir_fd):
            crash("empty directory")
            real_rmdir(name, dir_fd=dir_fd)
            retired.append("empty directory")

        def sync(fd):
            inode = os.fstat(fd).st_ino
            if retired and inode == stage_ino:
                edge = "picker sync" if retired[-1] == "picker.py" else "record sync"
                crash(edge)
                synced.append(edge)
            if retired and inode == root_ino:
                crash("root sync")
                synced.append("root sync")
            real_fsync(fd)

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", unlink)
            patch.setattr(os, "rmdir", rmdir)
            patch.setattr(os, "fsync", sync)
            if failure:
                with pytest.raises(OSError, match=failure):
                    state.retire(root, SID)
            else:
                state.retire(root, SID)

        assert root.is_dir()
        order = ["picker.py", "stage.json", "empty directory"]
        if failure is None:
            assert retired == order and synced == ["picker sync", "record sync", "root sync"]
        else:
            completed = {"picker.py": 0, "picker sync": 1, "stage.json": 1, "record sync": 2,
                         "empty directory": 2, "root sync": 3}
            assert retired == order[:completed[failure]]
            if completed[failure] < 2:
                state.retire(root, SID)
            else:
                with pytest.raises(state.StateError):
                    state.retire(root, SID)
                if stage_dir.exists():
                    state.remove_empty(root, SID)
        assert not stage_dir.exists()


def test_empty_repair_and_retirement_refuse_unknown_entries(sample):
    home, record = sample
    with state.locked(home) as root:
        owned = put_preparing(root, record)
        state.save(root, dict(owned, phase="cleaning"))
        target = root / SID
        sibling = root / OTHER
        sibling.mkdir(mode=0o700)
        (sibling / "keep").write_text("untouched")
        unexpected = target / ".stage.tmp"
        unexpected.write_bytes(b"uncertain")
        with pytest.raises(state.StateError):
            state.retire(root, SID)
        with pytest.raises(state.StateError):
            state.remove_empty(root, SID)
        assert unexpected.read_bytes() == b"uncertain"
        unexpected.unlink()
        (target / "stage.json").unlink()
        assert state.snapshot(home, SID) is None
        with pytest.raises(state.StateError, match="record is missing"):
            state.records(root)
        state.remove_empty(root, SID)
        assert state.snapshot(home, SID) is None
        assert not target.exists()
        assert (sibling / "keep").read_text() == "untouched"


def test_runtime_critical_file_uses_nonblocking_nofollow(sample, monkeypatch):
    home, _ = sample
    critical = home / "__init__.py"
    critical.write_bytes(b"safe bootstrap bytes")
    real_open = os.open
    seen = []

    def opening(path, flags, *args, **kwargs):
        if path == critical:
            seen.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    assert state.runtime_file(critical) == b"safe bootstrap bytes"
    assert len(seen) == 1
    assert seen[0] & os.O_NOFOLLOW and seen[0] & os.O_NONBLOCK


def test_runtime_critical_file_refuses_link_before_open(sample, monkeypatch):
    home, _ = sample
    inert = home / "inert"
    inert.write_bytes(b"inert")
    linked = home / "__init__.py"
    linked.symlink_to(inert)
    real_open = os.open

    def opening(path, flags, *args, **kwargs):
        assert path != linked, "a linked source reached os.open"
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    with pytest.raises(RuntimeError, match="regular, non-link"):
        state.runtime_file(linked)
