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
    Get the Device and Socket UUIDs from vw_get_connectcad_schematic.
    An identical request returns the existing stage. If status is ready,
    open picker_script in Vectorworks via Tools > Plug-ins > Run Script.
    Check the exact worksheet name and cancel on mismatch. Keep bridge jobs
    idle through dismissal, then verify and clean up by stage_id.
    """
    if sys.platform != "darwin":
        raise ToolError("ConnectCAD circuit writes require macOS and Vectorworks 2026 Update 7.")

    from vwmcp.connectcad_workflow import stage_circuit

    pair = {
        "source": {"device_uuid": source_device_uuid, "socket_uuid": source_socket_uuid},
        "destination": {"device_uuid": destination_device_uuid, "socket_uuid": destination_socket_uuid},
    }
    return stage_circuit(get_bridge(), document_path, pair, signal)


@mcp.tool(annotations=WRITE)
def vw_connectcad_circuit_stage(
    stage_id: Annotated[str, Field(description="Stage identifier returned by vw_stage_connectcad_circuit.")],
    action: Annotated[Literal["status", "verify", "cleanup"], Field(description=(
        "Read local stage status, verify the live drawing after picker dismissal, or remove the owned worksheet."
    ))] = "status",
) -> dict:
    """Read stage status, verify the current drawing, or remove an owned ConnectCAD worksheet.

    Status is a local observation. Only an intact ready stage supplies
    picker_script. Dismiss the native picker before verify, including
    after Cancel. A stored circuit UUID is historical. Verify reads the
    drawing again and reports the observed result. If a Circuit verifies
    after a reported Cancel, preserve it and tell the user about the discrepancy.
    Cleanup removes the owned worksheet and preserves all Circuits.
    """
    if sys.platform != "darwin":
        raise ToolError("ConnectCAD circuit writes require macOS and Vectorworks 2026 Update 7.")

    from vwmcp.connectcad_workflow import circuit_stage_action

    return circuit_stage_action(get_bridge(), stage_id, action)
