"""Host routing and read-only status for the checked ConnectCAD runtime."""

import os
from pathlib import Path
import stat
from uuid import UUID

from mcp.server.mcpserver.exceptions import ToolError

from vwmcp import cc_drawing as drawing, cc_state as state, queue_guard
from vwmcp.app import EXPECTED_BRIDGE_VERSION, EXPECTED_RUNTIME_ID
from vwmcp.client import BridgeAdmissionError, BridgeBusy, BridgeError, BridgeTimeout, WrongDocument

_REPAIR = "Repair the Vectorworks MCP plug-in installation and restart Vectorworks."
_SETTLE = ("Wait for queued work to settle, then check stage status. If the stage ID is unknown, "
           "explicitly repeat only the identical stage request after the queue settles.")
_NEXT = {
    "stage_busy": "Wait for the picker to close and the queue to settle, then check stage status.",
    "unknown_stage": "Check the stage ID and configured bridge home.",
    "invalid": "Inspect the stage state before proceeding.",
    "refused": "Correct the reported condition and check stage status before proceeding.",
    "uncertain": "Wait for queued work to settle, then check stage status and inspect the drawing.",
    "incomplete": "Inspect the worksheet and check stage status before attempting cleanup by stage ID.",
    "cleaned": "The staging worksheet is retired. Inspect the drawing before any new edit.",
}
_SIGNALS = ("???", "HDMI", "LINE")
_PHASES = {
    "stage": set(state._NEXT_STEP),
    "verify": {"verified", "no_change", "drift", "unresolved"},
    "cleanup": {"cleaned"},
}
_SPARSE_FAILURES = {
    "stage": {"stage_busy", "refused"},
    "verify": {"stage_busy", "refused", "unknown_stage"},
    "cleanup": {"stage_busy", "refused", "unknown_stage"},
}
_RICH_FAILURES = {
    "stage": {"stage_busy", "uncertain"},
    "verify": {"refused", "uncertain"},
    "cleanup": {"refused", "incomplete"},
}
_STAGE_RECOVERY = ("Check stage status after jobs settle. Search the worksheet name in "
                   "Vectorworks Resource Manager.")
_STAGE_INSPECTION = "Inspect the drawing and search for the worksheet in Vectorworks Resource Manager."


def _home(bridge) -> Path:
    try:
        home = state._path(str(bridge.root))
        for component in reversed((home, *home.parents)):
            try:
                info = component.lstat()
            except FileNotFoundError:
                break
            if not stat.S_ISDIR(info.st_mode):
                raise state.StateError(f"Bridge home contains a symbolic link or nondirectory: {component}")
    except (state.StateError, OSError) as exc:
        raise ToolError(str(exc)) from exc
    return home


def _current(home):
    if queue_guard.on_mac():
        try:
            queue_guard.require_current(home)
        except queue_guard.QueueError as exc:
            return str(exc)
    return None


def _diagnostic(status, error, request=None):
    result = {"status": status, "error": error, "next_step": _NEXT[status]}
    if request and "stage_id" in request:
        result["stage_id"] = request["stage_id"]
    elif status == "uncertain" and request and request["op"] == "stage":
        result["next_step"] = "Wait for queued work to settle. " + _STAGE_INSPECTION
    return result


def _known(record):
    return {
        "stage_id": record["stage_id"],
        "document_name": record["document"]["name"],
        "document_path": record["document"]["path"],
        "source": dict(record["source"]),
        "destination": dict(record["destination"]),
        **{key: record[key] for key in ("layer", "layer_uuid", "worksheet_name", "worksheet_uuid",
                                       "signal", "circuit_number")},
    }


def _history(record):
    identity = record["circuit_uuid"]
    return {} if identity is None else {"historical_circuit_uuid": identity}


def _expect(value, expected):
    if value != expected:
        raise ValueError("The bridge reply does not match the observed stage and operation.")
    return expected


def _same_selection(record, request):
    return (record["signal"] == request["signal"]
            and all(record[end][key] == identity for end, endpoint in request["pair"].items()
                    for key, identity in endpoint.items()))


def _stage_request(record, request):
    if (record["document"]["name"] != request["document"]["name"]
            or not drawing.same_document(record["document"], request["document"])
            or not _same_selection(record, request)):
        raise ValueError("The stage reply does not match the requested drawing, signal and pair.")


def _unused_uuid(record, identity):
    pinned = {record["layer_uuid"], record["worksheet_uuid"], record["circuit_uuid"],
              *record["baseline"]}
    pinned.update(record[end][key] for end in ("source", "destination")
                  for key in ("device_uuid", "socket_uuid"))
    return state.valid_uuid(identity) and identity not in pinned


def _stage_result(home, request, value):
    sid = state._sid(value.get("stage_id"))
    status = value["status"]
    interrupted = False
    try:
        record = state.snapshot(home, sid)
    except state._SnapshotConflict:
        if status != "uncertain":
            raise
        record = state.preparing_recovery(home, sid)
        interrupted = True
    if record is None:
        raise ValueError("The bridge reply names a stage that could not be observed.")
    if status == "stage_busy":
        if (not drawing.same_document(record["document"], request["document"])
                or (record["document"]["name"] == request["document"]["name"]
                    and _same_selection(record, request))):
            raise ValueError("The reported stage does not conflict with this request.")
        expected = {"status": status, "error": value["error"], "phase": record["phase"],
                    **_known(record), **_history(record)}
        return {**_expect(value, expected), "next_step": _NEXT[status]}

    _stage_request(record, request)
    if status != "uncertain":
        return _expect(value, state.view(home, record))

    # Ownership may have been captured in Vectorworks before it reached disk.
    # Only the recovery result can carry such a candidate.
    expected = {"status": status, "error": value["error"], **_known(record),
                "next_step": _STAGE_RECOVERY}
    candidate = value.get("worksheet_uuid")
    if (record["phase"] == "preparing" and record["worksheet_uuid"] is None
            and _unused_uuid(record, candidate)):
        expected["worksheet_uuid"] = candidate
    _expect(value, expected)
    if not interrupted:
        return expected
    # The committed record supplies manual search hints. The temporary and
    # any UUID that only reached the reply cannot establish ownership.
    hints = {key: expected[key] for key in ("stage_id", "document_name", "document_path",
                                            "worksheet_name")}
    if record["worksheet_uuid"] is not None:
        hints["worksheet_uuid"] = record["worksheet_uuid"]
    return {"status": status, "error": expected["error"], **hints,
            "next_step": "Check stage status after jobs settle. " + _STAGE_INSPECTION}


def _later_snapshot(home, before):
    after = state.snapshot(home, before["stage_id"])
    if after is not None and (
            any(after[key] != before[key] for key in state._PINS)
            or any(before[key] is not None and before[key] != after[key]
                   for key in ("worksheet_uuid", "circuit_uuid"))
            or (before["returned"] != after["returned"]
                and before["phase"] not in ("preparing", "ready", "invoking"))
            or (before["phase"] == "cleaning" and after != before)):
        raise ValueError("The local stage changed immutable evidence during the operation.")
    return after


def _action_failure(home, request, value, before):
    status = value["status"]

    def matches(record):
        if record is None:
            return None
        projection = {"status": status, "error": value["error"],
                      **_known(record), **_history(record)}
        if status == "refused":
            if request["op"] == "verify" and record["phase"] not in ("preparing", "ready", "cleaning"):
                return None
            projection["phase"] = record["phase"]
        elif record["worksheet_uuid"] is None:
            return None
        return projection if value == projection else None

    # Match all public facts against a single record. The reply's reason
    # describes the operation, independently of any stored verification error.
    expected = matches(before)
    if expected is None:
        expected = matches(_later_snapshot(home, before))
    if expected is None:
        raise ValueError("The action diagnostic does not match an observed stage.")
    return {**expected, "next_step": _NEXT[status]}


def _require_retired(home, sid):
    # An empty stage directory still represents unfinished retirement.
    with state._home(home) as parent, state._directory(parent, state._ROOT, 0o700) as root:
        try:
            os.stat(sid, dir_fd=root, follow_symlinks=False)
        except FileNotFoundError:
            state._root_entry(home / state._ROOT, parent, root)
        else:
            raise ValueError("ConnectCAD stage storage still exists after the reply.")


def _action_success(home, request, value, before):
    status, sid = value["status"], before["stage_id"]
    if request["op"] == "cleanup":
        expected = _expect(value, {"status": "cleaned", **_known(before)})
        if before["worksheet_uuid"] is None:
            raise ValueError("Cleanup did not have observed worksheet ownership.")
        _require_retired(home, sid)
        return {**expected, "phase": "cleaned", "next_step": _NEXT["cleaned"]}

    if before["phase"] == "cleaning":
        raise ValueError("The verify reply contradicts a stage already in cleanup.")
    after = _later_snapshot(home, before)
    if status != "verified":
        if after is None or after["phase"] != status:
            raise ValueError("The verify verdict was not observed on disk.")
        return _expect(value, state.view(home, after))

    if after is not None:
        record = after
        identity = after["circuit_uuid"]
    else:
        # The checked result can precede retirement. No local record remains
        # to establish a first Circuit UUID independently in that case.
        _require_retired(home, sid)
        record = before
        identity = before["circuit_uuid"]
        if identity is None and _unused_uuid(before, value.get("circuit_uuid")):
            identity = value["circuit_uuid"]
    if identity is None or record["worksheet_uuid"] is None:
        raise ValueError("The verify reply lacks matching worksheet and Circuit ownership.")
    return _expect(value, {"status": "verified", "phase": "verified", **_known(record),
                           "historical_circuit_uuid": identity, "circuit_uuid": identity,
                           "next_step": state._NEXT_STEP["verified"]})


def _result_value(home, request, reply, snapshot):
    value = reply.get("value")
    if type(value) is not dict or type(value.get("status")) is not str:
        raise ValueError("The bridge returned an unreadable stage result.")
    if reply.get("bridge_version") != EXPECTED_BRIDGE_VERSION:
        raise ValueError("The stage reply came from a different bridge version.")
    status, op = value["status"], request["op"]
    if op != "stage" and value.get("stage_id") != request["stage_id"]:
        raise ValueError("The stage reply identifies a different stage.")
    if status in _PHASES[op]:
        if op == "stage":
            return _stage_result(home, request, value)
        return _action_success(home, request, value, snapshot)

    error = value.get("error")
    if status not in _SPARSE_FAILURES[op] | _RICH_FAILURES[op]:
        raise ValueError("The bridge returned an unrecognized stage result for " + op + ".")
    if not state._text(error, single_line=False):
        raise ValueError("The bridge returned an unreadable stage diagnostic.")
    sparse = {"status": status, "error": error}
    if op != "stage":
        sparse["stage_id"] = request["stage_id"]
    if status in _SPARSE_FAILURES[op] and value == sparse:
        return _diagnostic(status, error, request)
    if status in _RICH_FAILURES[op]:
        if op == "stage":
            return _stage_result(home, request, value)
        return _action_failure(home, request, value, snapshot)
    raise ValueError("The bridge returned an unexpected stage diagnostic.")


def _submit(bridge, request: dict, document: dict, *, snapshot=None) -> dict:
    home = str(bridge.root)
    code = (f"_cc_dispatch({EXPECTED_BRIDGE_VERSION!r}, {state.CIRCUIT_API!r}, "
            f"{EXPECTED_RUNTIME_ID!r}, {ascii(home)}, {ascii(request)})")
    try:
        result = bridge.run(code, check=True, document=document, allow_dialogs=False, circuit=True)
    except WrongDocument as exc:
        return _diagnostic("refused", str(exc), request)
    except BridgeBusy as exc:
        return _diagnostic("stage_busy", str(exc), request)
    except BridgeAdmissionError as exc:
        raise ToolError(str(exc)) from exc
    except BridgeError as exc:
        if exc.never_ran:
            raise ToolError(str(exc)) from exc
        diagnostic = _diagnostic("uncertain", str(exc), request)
        if isinstance(exc, BridgeTimeout) and request["op"] == "stage":
            diagnostic["next_step"] = _SETTLE
        return diagnostic
    except (OSError, ValueError) as exc:
        return _diagnostic("uncertain", f"Could not confirm the bridge reply: {exc}", request)

    if not isinstance(result, dict):
        return _diagnostic("uncertain", "The bridge returned an unreadable reply.", request)
    if result.get("ok") is not True:
        error = str(result.get("error") or "The bridge returned no error detail.")
        if error == "NameError: name '_cc_dispatch' is not defined":
            raise ToolError(_REPAIR + " The running bridge lacks ConnectCAD dispatch.")
        if error.startswith("ConnectCADAdmissionError: "):
            raise ToolError(error.removeprefix("ConnectCADAdmissionError: "))
        if result.get("never_ran") is True:
            raise ToolError(error)
        return _diagnostic("uncertain", error, request)

    try:
        return _result_value(Path(home), request, result, snapshot)
    except (OSError, ValueError) as exc:
        return _diagnostic("uncertain", str(exc), request)


def stage_circuit(bridge, requested_path: str, pair: dict, signal="???") -> dict:
    """Validate the request and send one checked stage job."""
    home = _home(bridge)
    if (problem := _current(home)) is not None:
        return _diagnostic("refused", problem)
    try:
        if not state._text(requested_path) or not Path(requested_path).is_absolute():
            raise ValueError("Give the full path of a saved Vectorworks drawing")
        path = Path(requested_path).resolve(strict=True)
        if not path.is_file():
            raise ValueError("The saved drawing path must be a file")
        state._shape(pair, {"source", "destination"}, "pair selector")
        selected = {}
        for end, endpoint in pair.items():
            state._shape(endpoint, {"device_uuid", "socket_uuid"}, "endpoint selector")
            try:
                selected[end] = {key: str(UUID(value)) for key, value in endpoint.items()}
            except (TypeError, ValueError, AttributeError) as exc:
                raise ValueError("Provide the source and destination Device and Socket UUIDs") from exc
            if not all(state.valid_uuid(value) for value in selected[end].values()):
                raise ValueError("Provide nonzero Device and Socket UUIDs")
        if type(signal) is not str or signal not in _SIGNALS:
            raise ValueError("Unsupported ConnectCAD signal. Use ???, HDMI or LINE.")
    except (OSError, RuntimeError, ValueError) as exc:
        raise ToolError(str(exc)) from exc

    document = {"name": path.name, "path": str(path)}
    return _submit(bridge, {"op": "stage", "document": document, "pair": selected, "signal": signal},
                   {"name": path.name})


def circuit_stage_action(bridge, stage_id: str, action="status") -> dict:
    """Observe a local snapshot or route a single verify or cleanup job."""
    home = _home(bridge)
    try:
        state._sid(stage_id)
        if action not in ("status", "verify", "cleanup"):
            raise state.StateError("Unknown ConnectCAD stage action")
    except state.StateError as exc:
        raise ToolError(str(exc)) from exc

    request = {"op": action, "stage_id": stage_id}
    if (problem := _current(home)) is not None:
        return _diagnostic("refused", problem, request)
    try:
        snapshot = state.snapshot(home, stage_id)
        if snapshot is None:
            return _diagnostic("unknown_stage", "Unknown ConnectCAD stage", request)
        if action == "status":
            return state.view(home, snapshot)
    except state.StateBusy as exc:
        return _diagnostic("stage_busy", str(exc), request)
    except (OSError, state.StateError) as exc:
        return _diagnostic("invalid", str(exc), request)

    # Only cleanup needs a queue-level name guard. Verify checks the locked
    # record after it has made replay non-cleanable.
    document = {"name": snapshot["document"]["name"]} if action == "cleanup" else None
    return _submit(bridge, request, document, snapshot=snapshot)
