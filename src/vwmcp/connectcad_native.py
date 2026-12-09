"""Prepare and reconcile the private native ConnectCAD picker launcher."""

from __future__ import annotations

import os
import stat
from importlib import resources
from pathlib import Path

from vwmcp.calls import VWLIB_SOURCE
from vwmcp.connectcad_native_job import (
    _picker_identity,
    _picker_paths,
    _picker_publish,
    _picker_read,
    _picker_require_private,
)
from vwmcp.connectcad_stage import StageError, StageStore, _storage_id


_JOB_SOURCE = resources.files("vwmcp").joinpath("connectcad_native_job.py").read_text(encoding="utf-8")


def prepare_picker_script(store: StageStore, stage_id: str, launch_id: str,
                          revision: int) -> tuple[Path, Path]:
    """Publish the launcher before the caller commits the exact authorization."""
    directory = store.directory / _storage_id(stage_id)
    script, invoked, _ = _picker_paths(directory, _storage_id(launch_id))
    if type(revision) is not int or revision < 1:
        raise StageError("Invalid native picker revision")
    store.prepare_evidence(stage_id)
    args = str(directory), stage_id, launch_id, revision
    source = f"import vs\n{VWLIB_SOURCE}\n{_JOB_SOURCE}\n_run_native_picker{args!r}\n"
    try:
        _picker_require_private(directory, stat.S_ISDIR)
        _picker_publish(script, source)
    except (OSError, ValueError) as exc:
        raise StageError("The private native picker script could not be prepared") from exc
    return script, invoked


def _receipt_pid(receipt: dict, identity: dict, state: str) -> int:
    pid = receipt.get("pid")
    if (type(pid) is not int or pid < 1 or type(receipt.get("version")) is not int
            or type(receipt.get("revision")) is not int
            or receipt != dict(identity, pid=pid, state=state)):
        raise ValueError("The native picker receipt does not match the authorization")
    return pid


def picker_evidence(store: StageStore, stage: dict) -> str:
    """Read the launch ledger. Hold the operation lock before acting on it."""
    try:
        identity = _picker_identity(stage)
        directory = store.directory / _storage_id(identity["stage_id"])
        _, invoked, terminal = _picker_paths(directory, _storage_id(identity["launch_id"]))
        _picker_require_private(directory, stat.S_ISDIR)
        claim, finish = _picker_read(invoked), _picker_read(terminal)
        if claim is None:
            if finish is None:
                return "unlaunched"
            _receipt_pid(finish, identity, "refused")
            return "refused"
        pid = _receipt_pid(claim, identity, "invoking")
        if finish is not None:
            return "returned" if _receipt_pid(finish, identity, "returned") == pid else "unresolved"
    except (OSError, ValueError, KeyError, TypeError, StageError):
        return "unresolved"

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "orphaned"
    except (OSError, OverflowError):
        pass
    return "invoking"
