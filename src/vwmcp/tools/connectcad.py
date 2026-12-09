"""Read-only ConnectCAD schematic tools."""

from vwmcp.app import READ, mcp, vw


@mcp.tool(annotations=READ)
def vw_get_connectcad_schematic() -> dict:
    """Read the active Vectorworks document's ConnectCAD devices, sockets, and circuits with recorded endpoints.

    Lists placed devices and circuits in the document and sockets in each
    device's profile. Circuit endpoints are the recorded device and socket
    names. The inventory covers placed schematic objects. It excludes
    referenced layers, symbol definitions, viewport contents, and nested adapters.
    """
    return vw("get_connectcad_schematic")
