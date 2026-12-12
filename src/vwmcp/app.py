"""Shared MCP server instance and bridge access for tool modules."""

from __future__ import annotations

import contextvars
import functools
import logging
from importlib import resources
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from vwmcp import calls, config
from vwmcp.client import Bridge, BridgeError, WrongDocument
from vwmcp.journal import Journal

# The document the current tool call works in ({"name", "path"} or None).
# Set by require_document; vw() names it in every job so the bridge refuses
# to run in another document (the user may switch documents between two of
# our jobs). Each MCP request runs in its own task (and sync tools in a
# worker thread with a copy of that context), so the value never leaks into
# the next tool call.
DOCUMENT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("vwmcp_document", default=None)

EXPECTED_BRIDGE_VERSION = "0.3.0"
EXPECTED_RUNTIME_ID = "16e66d1b208376bf00e7468b05cdc612f07a0d7924baf7c9f60629604a9b3625"
# Vectorworks major versions this release was tested against (31 = 2026).
TESTED_VW_MAJORS = {31: "2026", 32: "2027"}  # 2027: 32.1.1, live 2026-11-19 (vs-notes)

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)

INSTRUCTIONS = f"""\
Tools for a live Vectorworks session (Spotlight-focused). This server talks
to "{config.DEFAULT_APP}" only. Bridge jobs run inside the open document
via the "MCP Run Job" menu command.

- When no ConnectCAD picker is open, start with vw_list_documents (or
  vw_ping, which lists documents too). The user may switch between them. Name
  the target with document= on tools that accept it. ConnectCAD staging
  uses the canonical document_path. Test writes belong on a throwaway document.
- Vectorworks merges back-to-back MCP edits into one Cmd-Z step, so to undo
  one journaled edit use vw_revert_last. For a ConnectCAD worksheet use
  vw_connectcad_circuit_stage with action="cleanup". Cleanup removes the
  owned worksheet and leaves the circuit in the drawing.
- For authorized ConnectCAD stages, open picker_script in Tools > Plug-ins >
  Run Script. Keep exclusive control of Vectorworks and keep bridge jobs
  idle until the picker closes. Follow the complete pre-OK checklist in
  vw_connectcad_circuit_stage, including obtaining the expected launch ID
  and authorized revision before opening the picker. Cancel if the complete
  comparison cannot be performed or if any check fails. After the picker
  closes, report the observed outcome with the retained attempt ID to
  action="verify".
- Objects are identified by UUID (stable across calls); never cache handles.
- Vectorworks embeds Python 3.9: code sent to vw_exec_python must be 3.9-
  compatible. Use vw_vs_lookup to find vs.* functions and signatures.
- Prefer typed tools (lighting devices, records, find) over raw Python.
- vw_screenshot shows the document window as an image without touching
  Vectorworks: use it to check drawn results, or to see a blocking dialog
  when other tools time out.
"""

log = logging.getLogger(__name__)

mcp = MCPServer("vectorworks", instructions=INSTRUCTIONS)


@functools.cache
def get_bridge() -> Bridge:
    return Bridge()


@functools.cache
def get_journal() -> Journal:
    return Journal(get_bridge().root / "journal.jsonl")


def vw(fn: str, **kwargs):
    """Call a vwlib helper, mapping failures to MCP tool errors. Carries the
    request's document (require_document) so the bridge checks it first."""
    try:
        return calls.call(get_bridge(), fn, document=DOCUMENT.get(), **kwargs)
    except WrongDocument as e:
        want = (DOCUMENT.get() or {}).get("name", "")
        raise ToolError(f"Not done: {e} Bring {want!r} to the front (vw_switch_document) and "
                        "try again.") from e
    except calls.VWError as e:
        raise ToolError(f"{e}\n\n{e.traceback}".strip()) from e
    except BridgeError as e:
        raise ToolError(str(e)) from e


def bundled_bridge_bytes() -> bytes:
    """The in-app bridge shipped with this server (wheel or source checkout)."""
    packaged = resources.files("vwmcp").joinpath("_plugin", "vwmcp_bridge.py")
    if packaged.is_file():
        return packaged.read_bytes()
    repo = Path(__file__).resolve().parents[2] / "vw-plugin" / "vwmcp" / "vwmcp_bridge.py"
    return repo.read_bytes()


def bundled_bridge_source() -> str:
    return bundled_bridge_bytes().decode("utf-8")


BRIDGE_TABLES = ("vs_types.json", "vs_safety.json")  # installed beside the bridge


def bundled_data_bytes(name: str) -> bytes:
    return resources.files("vwmcp").joinpath("data", name).read_bytes()


def bundled_data(name: str) -> str:
    """A data file shipped in the package (src/vwmcp/data/<name>)."""
    return bundled_data_bytes(name).decode("utf-8")


DOCUMENT_HINT = ("document: name of the document this call is meant for (as vw_document_info / "
                 "vw_list_documents show it; \".vwx\" may be left out). If another document is "
                 "active, nothing is changed and the call fails; use vw_switch_document first.")


def _doc_key(name: str) -> str:
    name = (name or "").strip()
    if name.lower().endswith(".vwx"):
        name = name[:-4]
    return name.casefold()


def refresh_objects(uuids: list[str]) -> None:
    """Follow-up job after a write created objects: reset the new plug-in
    objects and repaint, so they show on screen (VW 2027 leaves a plug-in
    object created by a job unpainted until a later reset, live 2026-11-25).
    A repaint problem never fails a write that already succeeded."""
    if not uuids:
        return
    try:
        vw("refresh_objects", uuids=list(uuids))
    except ToolError as e:
        log.warning("refresh after write skipped: %s", e)


def require_document(document: str | None) -> None:
    """Refuse a write when `document` is given and another document is active,
    and make every later call of this request name the document so the
    bridge checks again right before running each job."""
    DOCUMENT.set(None)
    if not document:
        return
    current = vw("current_document")
    if _doc_key(current) != _doc_key(document):
        raise ToolError(f"Not done: the active document is {current!r}, not {document!r}. "
                        "Bring the right one to the front (vw_switch_document) and try again.")
    DOCUMENT.set({"name": document})
