"""ConnectCAD schematic inventory and worksheet circuit tools."""

import sys
from typing import Annotated, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from vwmcp.app import READ, WRITE, get_bridge, mcp, vw
from vwmcp.connectcad_trace import _validate_request, trace_signal


@mcp.tool(annotations=READ)
def vw_get_connectcad_schematic() -> dict:
    """Read the active Vectorworks document's ConnectCAD devices, sockets, and circuits with recorded endpoints.

    Lists placed devices and circuits in the document and sockets in each
    device's profile. Circuit endpoints are the recorded device and socket
    names. The inventory covers placed schematic objects. It excludes
    referenced layers, symbol definitions, viewport contents, and nested adapters.
    """
    return vw("get_connectcad_schematic")


@mcp.tool(annotations=READ)
def vw_trace_connectcad_signal(
    device_uuid: Annotated[str, Field(min_length=1, strict=True, description="UUID of the starting ConnectCAD Device from the schematic inventory.")],
    socket_uuid: Annotated[str, Field(min_length=1, strict=True, description="UUID of a Socket belonging to the starting Device.")],
    direction: Annotated[Literal["downstream", "upstream"], Field(description="Follow recorded circuits downstream from OUT/IO, or upstream from IN/IO.")] = "downstream",
    max_hops: Annotated[int, Field(ge=1, le=100, strict=True, description="Maximum recorded circuit hops to follow, from 1 through 100.")] = 32,
    max_circuits: Annotated[int, Field(ge=1, le=5000, strict=True, description="Maximum circuit evidence records to return, from 1 through 5000.")] = 500,
) -> dict:
    """Trace recorded ConnectCAD circuits from one Socket using a single active-document inventory snapshot.

    Continues only through the exact same IO Socket. Separate Device sockets
    never imply an internal route. Literal endpoint names can be ambiguous or
    unresolved; stops preserve those limits. Excludes referenced layers,
    symbol definitions, viewport contents, and nested adapters. Does not report
    electrical compatibility or active switching state. Read again after changes.
    """
    try:
        _validate_request(device_uuid, socket_uuid, direction, max_hops, max_circuits)
        return trace_signal(vw("get_connectcad_schematic"), device_uuid, socket_uuid,
                            direction, max_hops, max_circuits)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(annotations=WRITE)
def vw_stage_connectcad_circuit(
    document_path: Annotated[str, Field(description="Absolute canonical path of the active, saved .vwx drawing.")],
    source_device_uuid: Annotated[str, Field(description="UUID of the native ConnectCAD source Device.")],
    source_socket_uuid: Annotated[str, Field(description="UUID of the unused OUT socket in the source Device profile.")],
    destination_device_uuid: Annotated[str, Field(description="UUID of the native ConnectCAD destination Device.")],
    destination_socket_uuid: Annotated[str, Field(description="UUID of the unused IN socket in the destination Device profile.")],
    signal: Annotated[Literal["???", "HDMI", "LINE"], Field(description=(
        "Reserved circuit signal. Both live sockets must exactly match ??? (default), HDMI, or LINE; sockets are never changed."
    ))] = "???",
) -> dict:
    """Stage a worksheet for one ConnectCAD circuit between unused OUT and IN sockets on the active design layer.

    Requires macOS and Vectorworks 2026 Update 7 in top-level editing context.
    Both sockets must exactly match signal (??? by default, or explicit HDMI or LINE).
    Get their Device and socket UUIDs
    from vw_get_connectcad_schematic. Use a drawing with Generic or VideoDA
    Devices, Sockets, Circuits, and regular geometry. Referenced layers,
    viewports, External devices, and unclassified plug-in objects are refused.
    The worksheet is prepared for a native picker handoff. An identical
    pending pair and signal returns its existing stage; another signal conflicts.
    Advance the returned stage_id with vw_connectcad_circuit_stage.
    """
    if sys.platform != "darwin":
        raise ToolError("ConnectCAD circuit writes require macOS and Vectorworks 2026 Update 7.")

    from vwmcp.connectcad_stage import StageError, StageStore
    from vwmcp.connectcad_workflow import stage_circuit

    bridge = get_bridge()
    pair = {
        "source": {"device_uuid": source_device_uuid, "socket_uuid": source_socket_uuid},
        "destination": {"device_uuid": destination_device_uuid, "socket_uuid": destination_socket_uuid},
    }
    try:
        return stage_circuit(bridge, StageStore(bridge.root), document_path, pair, signal)
    except StageError as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool(annotations=WRITE)
def vw_connectcad_circuit_stage(
    stage_id: Annotated[str, Field(description="Stage identifier returned by vw_stage_connectcad_circuit.")],
    action: Annotated[Literal["status", "authorize", "verify", "cleanup"], Field(description=(
        "Read stage status, authorize one native picker attempt, verify its result, or remove the owned worksheet."
    ))],
    attempt_id: Annotated[str | None, Field(description=(
        "For authorize, generate and retain a fresh UUIDv4 before calling. For verify, supply that exact ID, "
        "including when the authorization reply was lost. Omit for status and cleanup."
    ))] = None,
    picker_outcome: Annotated[Literal["unobserved", "cancelled_before_submit", "submitted"], Field(description=(
        "For verify, report submitted only after clicking OK and confirming closure. Report cancelled_before_submit "
        "only when the picker never launched or closed without clicking OK and the old attempt cannot submit. "
        "Use unobserved when closure or the outcome is uncertain."
    ))] = "unobserved",
) -> dict:
    """Check, authorize, verify, or clean up a staged ConnectCAD circuit worksheet and its native picker attempt.

    Status is a local observation. Only a successful authorization gives
    picker permission. Keep exclusive control of Vectorworks through picker
    dismissal. Before opening the picker, obtain the expected launch ID and
    authorized revision from the exact launcher's final literal _run_native_picker
    call or the matching authorized stage row. Open the returned picker_script
    in Tools > Plug-ins > Run Script. Before OK, confirm the exact worksheet_name
    is selected and the version 1 receipt at picker_receipt has state invoking.
    Match the receipt's launch_id and revision to the expected values. Also
    match the authorized stage ID, saved document name and path, and layer and
    worksheet names and UUIDs. If the authorization contains signal, match that
    exact signal in the receipt. For legacy stages, confirm the receipt also
    omits signal and use ???. Cancel if any check fails or cannot be completed.
    Keep bridge jobs idle until the picker closes. After dismissal, verify
    with the retained attempt_id and observed outcome. An unobserved outcome
    leaves the attempt reserved. An unchanged, confirmed cancellation can
    return retry_ready. A verified_receipt is historical. A verify replay
    rechecks the drawing and can report drift. Use cleanup separately to
    remove the owned worksheet outside the vw_revert_last journal.
    """
    if sys.platform != "darwin":
        raise ToolError("ConnectCAD circuit writes require macOS and Vectorworks 2026 Update 7.")

    from vwmcp.connectcad_stage import StageError, StageStore
    from vwmcp.connectcad_workflow import circuit_stage_action

    bridge = get_bridge()
    try:
        return circuit_stage_action(bridge, StageStore(bridge.root), stage_id, action, attempt_id, picker_outcome)
    except StageError as exc:
        raise ToolError(str(exc)) from exc
