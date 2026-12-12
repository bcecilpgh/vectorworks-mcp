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

Circuit staging checks for macOS Vectorworks 2026 Update 7 (build 879357).
Native qualification of this workflow is pending. In a saved, top-level
drawing, choose one unused OUT and IN socket on Generic or VideoDA Devices
on the active design layer. Both live sockets must exactly match the
requested signal. Omit `signal` for `???`, or request `signal="HDMI"` or
`signal="LINE"`. The tool never changes sockets. An identical pending
request returns the existing stage. Ambiguous names, referenced layers
and incomplete drawing or profile inspection refuse.

With `VWMCP_TRIGGER=manual`, use **Tools > MCP Run Job** once for each
queued job while the tool call waits.

1. Call `vw_stage_connectcad_circuit` with the full saved drawing path and
   the two Device and socket UUIDs. Keep the `stage_id`, `worksheet_name`
   and exact `picker_script` that a `ready` stage returns.
2. Confirm the queue is idle and keep exclusive control of Vectorworks
   through picker dismissal. Open the exact returned script through
   **Tools > Plug-ins > Run Script**. Confirm the exact worksheet selection
   before **OK**. Cancel on mismatch or when the selection cannot be
   confirmed. Keep jobs, claims, document queries and Apple Events idle
   while the picker is open.
3. After dismissal call `vw_connectcad_circuit_stage` with `action="verify"`
   and the same `stage_id`, including after Cancel. On `verified`, retain the
   Circuit UUID. If it appears after a reported Cancel, preserve it and
   tell the user. `no_change` means a normal return and no change in the
   Circuit, endpoint and worksheet checks. A `historical_circuit_uuid`
   from local status is past evidence.
   `drift` or `unresolved` requires inspection and fresh verification.
4. Call `vw_connectcad_circuit_stage` with `action="cleanup"` when eligible.
   The worksheet is owned only when the saved drawing, layer, name and
   recorded UUID match. `cleaned` confirms retirement and preserves Circuits.
   Use Vectorworks to edit or remove a Circuit by its verified UUID.
   `vw_revert_last` addresses earlier journaled edits.

Check `action="status"` locally after the queue settles. For `stage_busy`,
wait. For `unknown_stage`, check the ID and home. For `invalid`, `refused`,
`uncertain` or `incomplete`, read the reason and inspect before acting.
After a lost stage reply, repeat only the identical request once the queue
is idle. Never replay an uncertain write through the picker.

If creation stopped early, search Resource Manager for
`MCP ConnectCAD <stage_id>`. Use the worksheet UUID to establish ownership.
If ownership or the outcome cannot be established, inspect and resolve the
drawing manually. When the queue and picker are idle, Doctor can remove
verified empty stage folders. After manual resolution, stop all writers
and archive stuck stage files privately outside the bridge home. Resolve
disk and home setting failures before using `vw_doctor(fix=True)`. Restart
Vectorworks after repairing the bridge or changing the home.

Before upgrading or rolling back, close the picker and stop all writers.
Make and hash-check a private offline snapshot before calling the generating
build to settle issued work in its original home and drawing. Archive
the settled state separately. Upgrade with matching server, installer,
menu bridge and launcher in one bridge home (MCPB default `${HOME}/.vwmcp`).
Keep the legacy archive outside that home. Roll back after settling the new
pair and preserving its evidence. Restore the matching earlier server,
bridge and home together and restart.

Earlier native evidence covers HDMI attachment and save/reopen on a
disposable drawing. On December 10, 2026, the earlier LINE workflow also
verified an attached circuit through the extracted MCPB and an independent
wheel. The circuit persisted after save and reopen.
