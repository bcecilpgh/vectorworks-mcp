"""Host routing and read-only status for the checked ConnectCAD runtime."""

from pathlib import Path
import stat
from uuid import UUID

from mcp.server.mcpserver.exceptions import ToolError

from vwmcp import cc_drawing as drawing, cc_state as state, queue_guard
from vwmcp.app import EXPECTED_BRIDGE_VERSION, EXPECTED_RUNTIME_ID
from vwmcp.client import BridgeAdmissionError, BridgeBusy, BridgeError, WrongDocument

_REPAIR = "Repair the Vectorworks MCP plug-in installation and restart Vectorworks."
_SETTLE = ("Wait for queued work to settle, then check stage status. If the stage ID is unknown, "
           "explicitly repeat only the identical stage request after the queue settles.")
_NEXT = {
    "stage_busy": "Wait for the picker to close and the queue to settle, then check stage status.",
    "unknown_stage": "Check the stage ID and configured bridge home.",
    "invalid": "Inspect the stage state before proceeding.",
    "refused": "Correct the reported condition and check stage status before proceeding.",
    "uncertain": _SETTLE,
    "incomplete": "Inspect the worksheet and check stage status before attempting cleanup by stage ID.",
    "cleaned": "The staging worksheet is retired. Inspect the drawing before any new edit.",
}
_SIGNALS = ("???", "HDMI", "LINE")
_PHASES = {
    "stage": set(state._NEXT_STEP),
    "verify": {"verified", "no_change", "drift", "unresolved"},
    "cleanup": {"cleaned"},
}
_FAILURES = {"stage_busy", "unknown_stage", "invalid", "refused", "uncertain", "incomplete"}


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
    return result


def _stage_reply(home, request, value, sid):
    snapshot = state.snapshot(home, sid)
    if snapshot is None or state.view(home, snapshot) != value:
        raise ValueError("The stage reply does not match the intact local stage.")
    if (snapshot["document"]["name"] != request["document"]["name"]
            or not drawing.same_document(snapshot["document"], request["document"])
            or snapshot["signal"] != request["signal"]
            or any(snapshot[end][key] != identity for end, endpoint in request["pair"].items()
                   for key, identity in endpoint.items())):
        raise ValueError("The stage reply does not match the requested drawing, signal and pair.")


def _action_reply(value, sid, status):
    # Verify and cleanup routing never supplies pins or authority to the job.
    path = state._path(value.get("document_path"))
    if (value.get("document_name") != path.name or not state._text(value.get("layer"))
            or not state.valid_uuid(value.get("layer_uuid"))
            or not state.valid_uuid(value.get("worksheet_uuid"))
            or value.get("worksheet_name") != "MCP ConnectCAD " + sid
            or value.get("circuit_number") != "MCP-" + sid[:16].upper()
            or value.get("signal") not in _SIGNALS):
        raise ValueError("The stage reply has invalid drawing or worksheet pins.")
    for end in ("source", "destination"):
        state._endpoint(value.get(end))
    history = value.get("historical_circuit_uuid")
    if history is not None and not state.valid_uuid(history):
        raise ValueError("The stage reply has an invalid historical Circuit UUID.")
    if status == "verified":
        if not state.valid_uuid(value.get("circuit_uuid")) or value["circuit_uuid"] != history:
            raise ValueError("The verify reply has no matching Circuit UUID.")
    elif "circuit_uuid" in value:
        raise ValueError("The stage reply supplies a fresh Circuit UUID without fresh verification.")


def _result_value(home, request, reply):
    value = reply.get("value")
    if not isinstance(value, dict) or not isinstance(value.get("status"), str):
        raise ValueError("The bridge returned an unreadable stage result.")
    status, op = value["status"], request["op"]
    if op != "stage" and value.get("stage_id") != request["stage_id"]:
        raise ValueError("The stage reply identifies a different stage.")
    if status in _PHASES[op]:
        if value.get("error") is not None and status not in ("drift", "unresolved"):
            raise ValueError("The stage reply reports an error in a phase that does not allow one.")
        if reply.get("bridge_version") != EXPECTED_BRIDGE_VERSION:
            raise ValueError("The stage reply came from a different bridge version.")
        sid = state._sid(value.get("stage_id"))
        phase = value.get("phase", "cleaned" if status == "cleaned" else None)
        if phase != status:
            raise ValueError("The stage reply has a conflicting phase.")
        if op == "stage":
            _stage_reply(home, request, value, sid)
        else:
            _action_reply(value, sid, status)
    elif status not in _FAILURES:
        raise ValueError("The bridge returned an unrecognized stage result for " + op + ".")
    if status != "ready":
        value.pop("picker_script", None)
    if status == "cleaned":
        value["phase"] = status
    if status in _NEXT:
        value.setdefault("next_step", _NEXT[status])
    return value


def _submit(bridge, request: dict, document: dict) -> dict:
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
        return _diagnostic("uncertain", str(exc), request)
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
        return _result_value(Path(home), request, result)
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
    except (OSError, state.StateError) as exc:
        return _diagnostic("invalid", str(exc), request)

    # Only cleanup needs a queue-level name guard. Verify checks the locked
    # record after it has made replay non-cleanable.
    document = {"name": snapshot["document"]["name"]} if action == "cleanup" else None
    return _submit(bridge, request, document)
