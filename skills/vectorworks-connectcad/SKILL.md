---
name: vectorworks-connectcad
description: Inspect a Vectorworks ConnectCAD schematic, follow recorded circuit endpoints, place a library Device with sockets, or create and verify one supported circuit using vectorworks-mcp.
---

# ConnectCAD through vectorworks-mcp

## Confirm the drawing

Use `vw_list_documents` to confirm the active file and saved path. Use a
disposable copy for trials. While the native worksheet picker is open,
observe it through the UI and leave bridge jobs idle.

## Read devices and follow circuits

Call `vw_get_connectcad_schematic` for placed devices, profile sockets, and
recorded circuit endpoints. Match device and socket names exactly. Carry
the UUIDs through each match. Where two sockets share the same recorded
endpoint name, report the ambiguity. A display tag can differ from the name
used in a circuit.

Follow the recorded source-to-destination direction. Continue through
another circuit when both legs resolve to the same IO socket. At a device
with separate input and output sockets, use a documented internal route
before treating the legs as a continuous signal path.

## Place a library device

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

1. Keep the returned stage ID. Generate and retain a fresh UUIDv4 attempt ID,
   then call `vw_connectcad_circuit_stage(action="authorize")`.
2. Open the exact authorized script through **Tools > Plug-ins > Run Script**.
   Before submitting, match the selected worksheet and the invocation receipt
   to the authorization, including the launch ID, saved path, layer name and
   UUID, and worksheet name and UUID.
3. After the picker closes, call `verify` with the retained attempt ID and
   the observed outcome. Use `submitted` after OK, `cancelled_before_submit`
   after a confirmed cancellation, and `unobserved` when the outcome is
   uncertain.
4. Record the verified circuit UUID. Call `cleanup` to remove the owned
   worksheet. Cleanup preserves the circuit. Use Vectorworks to change or
   remove that circuit after locating it by UUID. `vw_revert_last` addresses
   journaled edits and can reach an earlier edit here.
