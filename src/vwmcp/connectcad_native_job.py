"""Source embedded in the private launcher that runs in Vectorworks Python 3.9."""

import json
import os
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing
from pathlib import Path


def _picker_paths(directory, launch_id):
    return (directory / (launch_id + ".picker.py"),
            directory / (launch_id + ".picker-invoked.json"),
            directory / (launch_id + ".picker-terminal.json"))


def _picker_require_private(path, path_type):
    info = path.lstat()
    if (not path_type(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077 or path.resolve(strict=True) != path):
        raise ValueError("The native picker artifact must be private to the current user")


def _picker_publish(path, content):
    """Sync a complete artifact and publish it once without replacing any prior evidence."""
    fd, temporary = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _picker_read(path):
    try:
        _picker_require_private(path, stat.S_ISREG)
    except FileNotFoundError:
        return None
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(receipt, dict):
        raise ValueError("Invalid native picker receipt")
    return receipt


def _picker_identity(stage):
    document = stage["document"]
    if (not isinstance(document, dict) or set(document) != {"name", "path"}
            or any(not isinstance(value, str) or not value for value in document.values())
            or not Path(document["path"]).is_absolute()):
        raise ValueError("Invalid saved drawing identity for the native picker")
    revision = stage["launch_revision"]
    if type(revision) is not int or revision < 1:
        raise ValueError("Invalid native picker revision")
    identity = {"version": 1, "stage_id": stage["stage_id"], "launch_id": stage["operation_id"],
                "revision": revision, "document": document}
    for key in ("layer", "layer_uuid", "worksheet_name", "worksheet_uuid"):
        value = stage[key]
        if not isinstance(value, str) or not value:
            raise ValueError("Invalid native picker " + key)
        identity[key] = value
    if "signal" in stage:
        value = stage["signal"]
        if not isinstance(value, str) or value not in ("???", "HDMI", "LINE"):
            raise ValueError("Unsupported native picker signal; expected ???, HDMI or LINE")
        identity["signal"] = value
    return identity


def _picker_authorized_stage(directory, stage_id, launch_id, revision):
    database = directory / "stages.sqlite3"
    _picker_require_private(database, stat.S_ISREG)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT file_key, phase, revision, payload FROM stages WHERE stage_id=?",
                         (stage_id,)).fetchone()
    if row is None or row[1:3] != ("authorized", revision):
        raise ValueError("The native picker authorization is no longer current")
    stage = json.loads(row[3])
    if (stage["stage_id"] != stage_id or stage["operation_id"] != launch_id
            or stage["launch_revision"] != revision or stage["picker_outcome"] is not None
            or row[0] != stage["document"]["path"]):
        raise ValueError("The native picker authorization is no longer current")
    return dict(stage, phase=row[1], revision=row[2])


def _run_native_picker(stage_path, stage_id, launch_id, revision):
    if type(vs).__name__ == "CheckedVS":
        return
    # Check the enclosing bridge scope even when tracked execution or runpy adds a new one.
    frame = sys._getframe()
    while frame is not None:
        if frame.f_globals.get("__name__") in {"__vwmcp__", "__vwmcp_user__"}:
            return
        frame = frame.f_back
    from fcntl import LOCK_EX, LOCK_NB, flock

    stage_directory = Path(stage_path)
    store_directory = stage_directory.parent
    locks = store_directory / "locks"
    _, invoked, terminal = _picker_paths(stage_directory, launch_id)
    try:
        for directory in (store_directory, stage_directory, locks):
            _picker_require_private(directory, stat.S_ISDIR)
        lock = locks / launch_id
        _picker_require_private(lock, stat.S_ISREG)
        fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
    except (OSError, ValueError):
        return
    try:
        flock(fd, LOCK_EX | LOCK_NB)
        stage = _picker_authorized_stage(store_directory, stage_id, launch_id, revision)
        identity = _picker_identity(stage)
        if _picker_read(invoked) is not None or _picker_read(terminal) is not None:
            return

        receipt = dict(identity, pid=os.getpid())
        try:
            if not isinstance(stage["authorization_census"], dict):
                raise ValueError("Invalid native picker circuit census")
            connectcad_circuit_job("authorize", stage["document"], stage)
            if not callable(vs.DoMenuTextByName):
                raise ValueError("The native picker command is unavailable")
        except Exception:
            _picker_publish(terminal, json.dumps(dict(receipt, state="refused")))
            return

        _picker_publish(invoked, json.dumps(dict(receipt, state="invoking")))
        try:
            vs.DoMenuTextByName("Make Connections from List", 0)
        except Exception:
            # A failed call can have entered Vectorworks. Keep its claim unresolved.
            return
        _picker_publish(terminal, json.dumps(dict(receipt, state="returned")))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        # No launch is possible before the claim is durable. If return publication
        # fails, the claim still prevents replay.
        return
    finally:
        os.close(fd)
