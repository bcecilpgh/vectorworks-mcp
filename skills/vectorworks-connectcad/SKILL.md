---
name: vectorworks-connectcad
description: Inspect a Vectorworks ConnectCAD schematic, trace recorded signal connections through IO sockets, place a library Device with sockets, or create and verify one supported circuit using vectorworks-mcp.
---

# ConnectCAD through vectorworks-mcp

## Confirm the drawing

Use `vw_list_documents` to confirm the active file and saved path. Use a
disposable copy for trials. While the native worksheet picker is open,
observe it through the UI and leave bridge jobs idle.

## Read devices and follow circuits

Call `vw_get_connectcad_schematic` for placed devices, profile sockets, and
recorded circuit endpoints. Choose the starting Device and its Socket by
their UUIDs, then call `vw_trace_connectcad_signal(device_uuid=...,
socket_uuid=...)`. Both UUIDs must be nonempty and the Socket must belong to
the specified Device. The trace rejects a snapshot with missing or duplicate
Device, Socket, or Circuit UUIDs; Socket UUIDs must be unique across Devices.

The default `direction="downstream"` starts at an OUT or IO socket. Use
`direction="upstream"` to start at an IN or IO socket and follow recorded
circuits in reverse. An incompatible starting type returns a
`direction_mismatch` stop. `max_hops` defaults to 32 (allowed 1–100) and
`max_circuits` to 500 (allowed 1–5000).

Each call reads one active-document snapshot and returns its document name,
start UUIDs, scope, circuit records with hop counts and endpoint resolutions,
stops, and `truncated`. Match recorded Device and Socket names literally and
case-sensitively across the whole inventory. Duplicate Device names stay
ambiguous even if only one has the named Socket; duplicate Socket names on
one Device are also ambiguous. Empty or missing endpoint names are
unresolved. A circuit's layer, a display tag, or a blank internal endpoint ID
cannot disambiguate a name.

Continue only when both circuit legs resolve uniquely to the exact same IO
Socket. The tool never bridges separate sockets inside a Device. Ordinary
IN and OUT endpoints stop with `device_routing_unknown`; ambiguous or
unresolved endpoints stop that leg while preserving the circuit as evidence.
Read endpoint resolutions and stops before describing a continuous path.
Fan-out is retained, each circuit appears once in breadth-first hop/UUID
order, and revisiting an IO Socket stops that leg. `truncated=true` means a
budget omitted eligible circuit evidence; reaching an exact budget alone
does not imply truncation.

The inventory and trace exclude referenced layers, symbol definitions,
viewport contents, and nested adapters. They do not establish full-system
coverage, electrical compatibility, device-internal routing, or active
switching state. Read again after changes: the trace describes only its
single snapshot. The tool is read-only and belongs to the `connectcad` group.

## Place a library device

Before importing, match the document's schematic grid and layer scale to
the library symbols. Vectorworks scales symbols and text on import; its
[setup guidance](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Getting_started_with_ConnectCAD.htm)
suggests 4 mm at 1:1. Choose settings for the schematic; the template is optional.

For mismatched labels, preserve a disposable copy before adjusting native
settings. In a measured 1:1 control, setting ConnectCAD Settings' schematic
grid X/Y to 4 mm and running **Tools > Utilities > Reset All Plug-Ins**
corrected oversized labels. Re-read connectivity after refreshing the display.

Use a saved ConnectCAD Device symbol that contains its sockets. Vectorworks
can create that resource with **Save as Symbol** in a Device's Object Info
palette. Find the exact resource with `vw_list_library`, import it with
`vw_import_resource`, then use `vw_insert_symbol` on the intended design
layer. Pin the document on both writes. A basic device template can produce
a Device with an empty socket profile.

Read the schematic again and match the new device UUID to the placement
result. Verify its socket names, directions, signals, and connectors against
the expected profile before using its sockets.

## Create a circuit

Use one unused OUT-to-IN pair on the same active design layer.
`vw_stage_connectcad_circuit` takes the canonical saved drawing path and the
two Device and socket UUIDs. The tool enforces the supported build, drawing
scope, and signal pair.

Omit `signal` for `???`, or request `signal="HDMI"` or `signal="LINE"`
explicitly. Both live sockets must exactly match that signal. The tool
never changes sockets. HDMI has attached-circuit and save/reopen evidence
on a disposable control drawing. On December 10, 2026, the public LINE
workflow also verified one attached circuit through both the extracted MCPB
and an independent wheel server. The circuit persisted after save and reopen.
New stages persist the immutable requested signal
and return it to the operator. Only a missing key on a legacy stage means
`???`. Explicit null, empty or unsupported stored values refuse.
The same pending pair and signal returns its existing stage; another signal
for that pair conflicts. Signal edits to the sockets or worksheet refuse
launch, and a circuit with a different signal cannot verify.

Writes require macOS Vectorworks 2026 Update 7 (build 879357), a saved drawing
at the top level, and both Devices on the pinned active design layer. Generic
and VideoDA Devices are supported. Referenced layers, viewports, External
devices and unclassified plug-in objects anywhere in the drawing remain
refused. With `VWMCP_TRIGGER=manual`, use **Tools > MCP Run Job** once per
queued job while the tool call waits. Open the native picker separately
through **Run Script**.

1. Keep the returned stage ID. Generate and retain a fresh UUIDv4 attempt ID,
   then call `vw_connectcad_circuit_stage(action="authorize")`. Continue only
   with an `authorized` result.
2. Before opening the picker, take the expected launch ID and authorized
   revision from the exact launcher's final literal `_run_native_picker(...)`
   call or by reading the `authorized` stage row in read-only mode, matching
   the stage ID and retained attempt ID. Check the launcher filename against
   the expected launch ID. Use the invoking receipt only for comparison.
   Confirm there are no queued or running bridge jobs. Keep exclusive
   control of Vectorworks through dismissal.
   Use **Tools > Plug-ins > Run Script** to open the exact `picker_script`.
   Keep the bridge idle until the picker closes, with no bridge calls or
   job claims.
3. Before **OK**, confirm the exact worksheet selection and read the private
   receipt at `picker_receipt`. Require version `1` and state `invoking`.
   Match its `launch_id` and `revision` to the pre-launch values, and its
   stage ID, saved document name and path, layer name and UUID, and worksheet
   name and UUID to the authorization. Require the same explicit
   value if the authorization includes `signal`. For explicit signals,
   cancel on a missing or different value. For legacy absent-key stages,
   keep the original receipt checks, require that the receipt also omits
   `signal`, and use `???`. Cancel if any check fails or cannot be completed.
4. After the picker closes, call `verify` with the retained attempt ID and
   the observed outcome. Use `submitted` after OK, `cancelled_before_submit`
   after a confirmed cancellation, and `unobserved` when the outcome is
   uncertain.
5. Record the verified circuit UUID. Call `cleanup` to remove the owned
   worksheet. Cleanup preserves the circuit. Use Vectorworks to change or
   remove that circuit after locating it by UUID. `vw_revert_last` addresses
   journaled edits and can reach an earlier edit here.

Before upgrading or rolling back, recover active work with the build that
generated it, the same bridge home, and the original drawing and layer.
Keep competing servers, triggers, and older Doctor processes off the home.
Close every picker, reconcile its outcome, settle all issued bridge jobs,
and finish each active stage as `cleaned` or `not_staged`. Quiesce the
generating build's producers and recheck that there are no queued or
running jobs, active stages, or open pickers before switching. If recovery
is unresolved, reserve the home for the generating build. Keep the
original attempt and receipts. Recovery never resubmits a picker
automatically.

The HDMI baseline rejects explicit `LINE` records, including terminal
history. It can stage new work after active LINE stages are drained
because it skips `cleaned` and `not_staged` records in active-stage lookup.
Preserve terminal LINE records and evidence and use a LINE-aware build for
status or history lookup. Keep pre-HDMI builds out of active LINE recovery
because they lack the HDMI baseline's signal validation.
