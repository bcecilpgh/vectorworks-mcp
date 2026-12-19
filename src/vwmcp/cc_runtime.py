"""Authoritative ConnectCAD stage operations inside the Vectorworks bridge."""

import importlib
import sys
from pathlib import Path
from uuid import uuid4

from . import cc_drawing as drawing, cc_state as state, queue_guard

RUNTIME_ID = "05c1c3bc137135d99a0939e036d5765beb88319ee5412d518f22fbd7a060c7cc"


_VERIFY_PHASES = {"invoking", "returned", "checking", "verified", "no_change", "drift", "unresolved"}
_CLEANUP_PHASES = {"preparing", "ready", "verified", "no_change", "cleaning"}


class PickerUncertain(state.StateError):
    """The consumption or completion of a native invocation is uncertain."""


def _request_op(request):
    if type(request) is not dict:
        raise state.StateError("Expected a ConnectCAD request")
    op = request.get("op")
    if op == "stage":
        state._shape(request, {"op", "document", "pair", "signal"}, "stage request")
        document, pair = request["document"], request["pair"]
        state._shape(document, {"name", "path"}, "document selector")
        # The active drawing supplies the durable path. The caller supplies a selector.
        if not state._text(document["name"]) or not state._text(document["path"]):
            raise state.StateError("Expected a saved drawing name and path")
        state._shape(pair, {"source", "destination"}, "pair selector")
        for endpoint in pair.values():
            state._shape(endpoint, {"device_uuid", "socket_uuid"}, "endpoint selector")
            if not all(state.valid_uuid(value) for value in endpoint.values()):
                raise state.StateError("Expected exact Device and Socket UUIDs")
        drawing._signal(request["signal"])
    elif op in ("verify", "cleanup"):
        state._shape(request, {"op", "stage_id"}, "stage ID request")
        state._sid(request["stage_id"])
    else:
        raise state.StateError("Unknown ConnectCAD operation")
    return op


def require_runtime(bridge, expected_runtime_id: str) -> Path:
    """Check one real installed package and all five loaded runtime identities."""
    action = "Repair the Vectorworks MCP plug-in installation and restart Vectorworks."
    if not __package__ or getattr(bridge, "__package__", None) != __package__:
        raise state.StateError(action + " A sibling installed runtime is required.")
    package = Path(__file__).parent
    state.runtime_sources(package, expected_runtime_id)
    bindings = {"cc_drawing": drawing, "cc_runtime": sys.modules[__name__],
                "cc_state": state, "queue_guard": queue_guard, "vwmcp_bridge": bridge}
    parent = sys.modules.get(__package__)
    state.check_loaded(parent, package, "__init__.py", expected_runtime_id,
                       state.BRIDGE_VERSION, state.CIRCUIT_API, action)
    for name, module in bindings.items():
        filename = name + ".py"
        for loaded in (module, sys.modules.get(__package__ + "." + name), getattr(parent, name, None)):
            state.check_loaded(loaded, package, filename, expected_runtime_id,
                               state.BRIDGE_VERSION, state.CIRCUIT_API, action)
    return package


def launch(vs, bridge, home: Path, sid: str) -> None:
    """Consume one ready stage from the native Vectorworks Run Script context."""
    if getattr(sys, "_vwmcp_bridge_execution", False) or isinstance(vs, bridge.CheckedVS):
        raise state.StateError("Use Vectorworks Run Script outside the MCP bridge.")
    if not queue_guard.on_mac():
        raise state.StateError("ConnectCAD requires a tested macOS build.")
    home = state._path(str(home))
    if home.resolve(strict=True) != home:
        raise state.StateError("The stage home changed. Check the installation and stage status.")
    queue_guard.require_current(home)
    with queue_guard.jobs(home, exclusive=True, create=False) as jobs_fd:
        with state.locked(home, create=False) as root:
            package = require_runtime(bridge, RUNTIME_ID)
            state.check_menu_cache(package, RUNTIME_ID, state.BRIDGE_VERSION, state.CIRCUIT_API)
            setting_path, default = package / "vwmcp_home.txt", Path(bridge.DEFAULT_ROOT)
            setting = queue_guard.setting(setting_path, default)
            if setting[2] != home:
                raise state.StateError("The installed home differs from the stage home. Restore the stage home setting.")
            queue_guard.require_current(home)
            queue_guard.require_idle(home, jobs_fd=jobs_fd)
            state._sid(sid)
            records = _durable_records(root, package)
            record = next((item for item in records if item["stage_id"] == sid), None)
            if record is None:
                raise state.StateError("Unknown stage")
            if record["phase"] != "ready":
                raise state.StateError("The stage is no longer ready")
            drawing.preflight_picker(vs, record)
            command = getattr(vs, "DoMenuTextByName", None)
            if not callable(command):
                raise state.StateError("The native picker command is unavailable. Check the Vectorworks installation.")
            if queue_guard.setting(setting_path, default) != setting:
                raise state.StateError("The installed home selection changed. Recheck the setup and stage status.")
            queue_guard.require_current(home)
            queue_guard.require_idle(home, jobs_fd=jobs_fd)
            try:
                invoking = dict(record, phase="invoking")
                state.save(root, invoking, package=package)
                command("Make Connections from List", 0)
                state.save(root, dict(invoking, phase="returned", returned=True), package=package)
            except Exception as exc:
                raise PickerUncertain(
                    "The picker outcome is uncertain. Dismiss the picker if open, inspect the drawing"
                    " and check stage status before proceeding. " + _reason(exc)
                ) from exc


def _writers(vs, *names):
    from . import vwmcp_bridge

    if type(vs) is not vwmcp_bridge.CheckedVS:
        raise state.StateError("ConnectCAD writes require the installed bridge's CheckedVS")
    if vs._vw_dialogs is not False:
        raise state.StateError("ConnectCAD writes require dialogs disabled")
    tables = vs._vw_tables
    if not tables.get("types") or not tables.get("safety"):
        raise state.StateError("ConnectCAD writes require both checked bridge tables")
    methods = tuple(getattr(vs, name, None) for name in names)
    if any(not callable(method) or getattr(method, "_vwmcp_checked", None) is not True
           for method in methods):
        raise state.StateError("A required ConnectCAD writer is unchecked")
    return methods


def _reason(exc):
    # Keep a reason persistable even when a failing native read has an empty message.
    value = str(exc)
    return value if state._text(value, single_line=False) else type(exc).__name__


def _known(record):
    return {"stage_id": record["stage_id"],
            "document_name": record["document"]["name"],
            "document_path": record["document"]["path"],
            "layer": record["layer"], "layer_uuid": record["layer_uuid"],
            "worksheet_name": record["worksheet_name"], "worksheet_uuid": record["worksheet_uuid"],
            "source": dict(record["source"]), "destination": dict(record["destination"]),
            "signal": record["signal"], "circuit_number": record["circuit_number"]}


def _problem(status, error, record=None):
    result = {"status": status, "error": error}
    if record is not None:
        result.update(_known(record))
        if status in ("stage_busy", "refused"):
            result["phase"] = record["phase"]
        if record["circuit_uuid"] is not None:
            result["historical_circuit_uuid"] = record["circuit_uuid"]
    return result


def _context(vs, name_guard, document, pin=None):
    problem = name_guard(vs, {"name": document["name"]})
    if problem is not None:
        raise drawing.Unreadable(str(problem) or "Bridge document check refused")
    return drawing.context(vs, document, pin)


def _durable_records(root, package, *, drain_target=None):
    records = state.records(root, package=package, drain_target=drain_target)
    for index, record in enumerate(records):
        if any(drawing.same_document(record["document"], earlier["document"])
               for earlier in records[:index]):
            raise state.StateError("Multiple ConnectCAD stages claim the same saved drawing")
    return records


def _same_pair(record, pair):
    return all(record[end][key] == value for end, ids in pair.items() for key, value in ids.items())


def _stage(vs, root, request, name_guard, package, records):
    pins = _context(vs, name_guard, request["document"])
    ids, signal = request["pair"], request["signal"]
    for existing in records:
        if drawing.same_document(existing["document"], pins["document"]):
            if existing["document"]["name"] != pins["document"]["name"]:
                return _problem("stage_busy", "The same saved file has a stage under a different drawing name",
                                existing)
            if signal == existing["signal"] and _same_pair(existing, ids):
                return state.view(root.parent, existing)
            return _problem("stage_busy", "The saved drawing already has a ConnectCAD stage", existing)

    used = {record["stage_id"] for record in records}
    sid = uuid4().hex
    while sid in used:
        sid = uuid4().hex
    name = "MCP ConnectCAD " + sid
    if not drawing._nil(vs.GetObject(name)):
        raise drawing.Mismatch("The reserved worksheet name already belongs to a drawing object")
    census = drawing.scan(vs)
    drawing.pinned_scan_layer(vs, census, pins)
    record = {
        **pins, **drawing.pair(vs, census, ids, signal),
        "stage_id": sid, "worksheet_name": name, "worksheet_uuid": None,
        "circuit_number": "MCP-" + sid[:16].upper(), "signal": signal,
        "baseline": sorted(census["circuits"]), "phase": "preparing",
        "returned": False, "error": None, "circuit_uuid": None,
    }
    rows = drawing.cells(record)
    drawing.unused(vs, census, record)
    create, set_formula = _writers(vs, "CreateWS", "SetWSCellFormula")
    try:
        state.save(root, record)
        sheet = create(name, 4, 22)
        if drawing._object_type(vs, sheet) != 18:
            raise drawing.Mismatch("CreateWS did not return a worksheet")
        candidate = dict(record, worksheet_uuid=vs.GetObjectUuid(sheet))
        if not drawing._same(sheet, drawing.owned(vs, candidate)):
            raise drawing.Mismatch("CreateWS returned a different worksheet")
        record = candidate
        state.save(root, record)
        for row, cells in enumerate(rows, start=1):
            for column, value in enumerate(cells, start=1):
                if value:
                    set_formula(sheet, row, column, row, column, value)
        drawing.matrix(vs, record)
        state.publish_script(root, sid, state.script(root.parent, sid, package))
        ready = dict(record, phase="ready")
        state.save(root, ready)
        return state.view(root.parent, ready)
    except Exception as exc:
        result = _problem("uncertain", "Stage did not complete with a durable reply. " + _reason(exc), record)
        result["next_step"] = "Check stage status after jobs settle. Search the worksheet name in Vectorworks Resource Manager."
        return result


def _verify(vs, root, record, name_guard):
    if record["phase"] not in _VERIFY_PHASES:
        return _problem("refused", "This stage has no picker invocation to verify", record)

    checking = dict(record, phase="checking", error=None)
    try:
        state.save(root, checking)
    except Exception as exc:
        return _problem("uncertain", "Verification entry could not be confirmed. " + _reason(exc), record)

    try:
        _context(vs, name_guard, checking["document"], checking)
        verdict, observed_uuid, reason = drawing.delta(vs, checking, drawing.scan(vs))
    except Exception as exc:
        verdict, observed_uuid, reason = "unresolved", None, _reason(exc)

    completed = dict(checking, phase=verdict, error=reason,
                     circuit_uuid=checking["circuit_uuid"] or observed_uuid)
    try:
        state.save(root, completed)
    except Exception as exc:
        return _problem("uncertain", "Verification verdict could not be confirmed. " + _reason(exc), checking)
    result = state.view(root.parent, completed)
    if verdict == "verified":
        result["circuit_uuid"] = completed["circuit_uuid"]
    return result


def _cleanup(vs, root, record, name_guard, package):
    if record["phase"] not in _CLEANUP_PHASES or record["worksheet_uuid"] is None:
        return _problem("refused", "This stage does not admit cleanup with known ownership", record)
    try:
        _context(vs, name_guard, record["document"], record)
        sheet = drawing.owned(vs, record)
        delete, = _writers(vs, "DelObject")
    except Exception as exc:
        return _problem("refused", _reason(exc), record)

    try:
        if record["phase"] != "cleaning":
            state.save(root, dict(record, phase="cleaning", error=None))
        if sheet is not None:
            if not drawing._same(sheet, drawing.owned(vs, record)):
                raise drawing.Mismatch("The owned worksheet changed before deletion")
            delete(sheet)
        if drawing.owned(vs, record) is not None:
            raise drawing.Mismatch("The owned worksheet is still present after deletion")
        state.retire(root, record["stage_id"], package=package)
    except Exception as exc:
        return _problem("incomplete", "Cleanup did not fully retire the stage. " + _reason(exc), record)
    return {"status": "cleaned", **_known(record)}


def dispatch(vs, home: Path, request: dict, name_guard) -> dict:
    """Run one stage operation with the outer bridge jobs lock already held."""
    sid = None
    try:
        op = _request_op(request)
        if op != "stage":
            sid = request["stage_id"]
        bridge = importlib.import_module(".vwmcp_bridge", __package__)
        package = require_runtime(bridge, RUNTIME_ID)
        with state.locked(home) as root:
            records = _durable_records(root, package, drain_target=sid)
            if op == "stage":
                return _stage(vs, root, request, name_guard, package, records)
            record = next((item for item in records if item["stage_id"] == sid), None)
            if record is None:
                return {"status": "unknown_stage", "stage_id": sid, "error": "Unknown ConnectCAD stage"}
            if op == "verify":
                return _verify(vs, root, record, name_guard)
            return _cleanup(vs, root, record, name_guard, package)
    except state.StateBusy as exc:
        result = _problem("stage_busy", _reason(exc))
    except Exception as exc:
        result = _problem("refused", _reason(exc))
    if sid is not None:
        result["stage_id"] = sid
    return result
