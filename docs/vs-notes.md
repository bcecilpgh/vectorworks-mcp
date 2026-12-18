# `vs.*` notes (Vectorworks 2026, macOS, live-tested)

Findings from building and using this server against Vectorworks 2026
Update 3 (build 846827) and, from 2026-11-17, 31.7. Embedded Python is **3.9.2**. Each run of the
menu command gets a fresh Python state (module globals don't persist).

## General

- **Pre-flight lint.** `vw_exec_python` / `vw_exec_file` check the code
  before sending it (`vslint.py`, from the PO4 fork): syntax, vs.* argument
  counts against the live docstrings (`src/vwmcp/data/vs_api_<year>.json`;
  `vwmcp dump-api` rebuilds it from a running Vectorworks, 2026-11-19: the
  2027 table from Michael's English 32.1.1 matched the fork's from the
  German build) and deprecated calls marked "will generate error" (e.g.
  `vs.GetLS`, use `GetLSN`). Wrong argument *types* still reach Vectorworks
  and open the Script Errors dialog. `vwmcp lint FILE...` checks
  menu-command scripts; `vwlib.py` lints clean.

- `vs.GetName(h)` returns `"none"` for unnamed objects. A real object named
  "none" is the one `vs.GetObject("none")` returns, though that call can
  also match the class **None**, so compare handles.
- Layer names: `vs.GetLName(layer)`. `GetName` returns `""` for layers.
- Handles print as integers and are only valid during one script run. Use
  `vs.GetObjectUuid(h)` / `vs.GetObjectByUuid(uuid)` across calls.
- A nil handle compares as `str(h) == "0"`.
- `vs.ForEachObject(fn, "(ALL)")`, `"(T=RECT)"`, `"(PON='Lighting Device')"`,
  `"(T=86)"` (plug-in objects) all work.
- `vs.GetUnits()` → `(fraction, display, format, upi, name, sqName)`, e.g.
  `(25, 3, 2, 1.0, '"', ' sq ft')` for feet-and-inches documents.
- Most `vs` functions carry a docstring with a `Definition:` signature;
  `LDevice_*` don't.
- A call with the wrong number or type of arguments doesn't raise. It
  queues a modal **Script Errors** dialog shown when the script ends.
- `vs.NameUndoEvent(...)` neither names the Undo menu item nor stops
  Vectorworks merging consecutive scripted menu-command runs into one undo.

## Spotlight

- Lighting Device = plug-in object; parameters via
  `vs.GetRField(h, "Lighting Device", field)` / `SetRField`, then
  `vs.ResetObject(h)`. The reset takes effect when the script ends, so read
  back in a separate run.
- `UniverseAddress` (`"2/101"`) or `Absolute Address` are authoritative;
  `Universe` / `DMX Address` written on their own are overwritten on reset.
  Absolute = (universe-1)*512 + address.
- Useful fields: Unit Number, Channel, Dimmer, Purpose, Position, Inst Type,
  Wattage, Color, Template / Template2 (gobos), Focus, Circuit Number/Name,
  Symbol Name, Device Type, Num Channels, Fixture Mode, GDTF Fixture Name,
  User Field 1-6. Unit numbers repeat per position and may be blank.
- Positions: `Light Position Obj` (name in `Position Name`), `Lighting Pipe`,
  `Lighting Pipe Ladder` (`Name`). Devices reference positions by name.
- `LDevice_GetParamStr(h, 0, name)` is the wrong signature (Script Errors,
  returns `""`). Real signature unknown.

## Live findings 2026-11-20 (VW 2026 31.7, blank doc, while 2027 ran alongside)

- Two versions open at once work: the 2026 server's jobs ran in 2026 only.
- `vs.ModelPt2DToScreenPt((x, y))` returns the point **unchanged** in Top/Plan
  from the menu command: it is a model/screen-plane conversion, not pixels.
  `GetProjection(ActLayer())` = 6 in Top/Plan; `GetZoom()` 115.38 (percent),
  `GetScreen()` = (0, 0, 1728, 1117). Pixel mapping needs another route
  (calibrate with an object at known coordinates).
- Class attributes: `SetClPenFore(name, RGBToColorIndex(r, g, b))` with
  0-65535 components works (`RGBToColorIndex(65535, 0, 0)` = index 1256 on
  this doc; it adds palette entries). In Python `GetClPenFore(name)` and
  `GetClFillFore(name)` return an **(r, g, b) tuple**, not an index.
  `SetClFPat(name, 1)` + fill color, `SetClLW(name, mils)` read back as set.
  `vw_apply_class_standard` created 18 classes with the right line weights
  and colors (first read-back looked white because the reader converted
  the tuple as an index).
- Feeding that tuple to `ColorIndexToRGB` opened the **"A Script error has
  occurred" alert**: a 324x130 window titled "Vectorworks" at window level 0
  (not a modal level), which blocked the next job for good. `vw_screenshot`
  now reports it as `in_front` (`screenshot.is_script_error_alert`).

## MVR pre-flight (live 2026-11-20 on the BL plot, VW 2026, 216 devices)

- Lighting Device fields present: `FixtureID` (**the fixture type name**,
  e.g. "Astera AX5", shared by all units of a type: not an MVR identity),
  `Fixture Mode`, `GDTF Fixture Mode`, `GDTF Fixture Name`, `GDTF Fixture
  Type ID`, `GDTF Fixture Custom ID`, `Vision Fixture Name`,
  `UniverseAddress`, `Universe`, `DMX Address`, `Absolute Address`, `Num
  Channels`, `UseGDTFGeometry`. No `Fixture ID` (with a space). Symbol
  definitions carry `EntEquipUniversal.MVR-ID`.
- `vs.GetSymbolType` returned 2 for a hybrid library symbol and 0 for three
  2D-only fixture symbols on the plot (`ElektraLite 30º`, `RGB WW/CW Tape`,
  `Spotting Lamp`).
- Result on the plot: 214/216 without GDTF fixture, 106 unpatched, 20
  address pairs (mostly identical addresses on paired units: now
  `address_shared`, a warning; 3 real partial overlaps at 2/311-2/330-2/349
  and 3/311-3/330 with 21-channel footprints), 44 devices without position,
  8 position names without an object (known from `vw_list_positions`).
- `vw_import_hookup` (same plot): 3 rows keyed by position + unit, dry run,
  apply (Purpose + User Field 6 on FOH TRUSS 8/20, User Field 6 on Balcony
  Rail 3), `vw_revert_last` restored all three (re-read).

### Earlier assumptions (before the live run)

- `vwlib.mvr_data` reads the MVR-relevant Lighting Device fields that exist in
  the document (`ld_field_names`), so `Fixture ID`, `GDTF Fixture Name`,
  `Fixture Mode`, `GDTF Type ID` are assumed names until checked on 2026 and
  2027; absent ones come back as `field_missing`.
- `vs.GetSymbolType(symdef)` is assumed to return 0 (2D only), 1 (3D), 2
  (hybrid) as the VectorScript reference says; `vw_mvr_check` flags 0.
  Verify on a fixture symbol and on a plain 2D symbol.

## More live findings 2026-11-20 (VW 2026, test_mcp.vwx)

- **Screenshot mapping** (`viewmap.py`): Vectorworks' zoom is true size on
  the physical display: pixels per drawing unit = display points/inch
  (`CGDisplayScreenSize`, 127.5 on this MacBook) x capture px per point (2 on
  Retina) x zoom/100 / (layer scale x units per inch). The view center
  (`GetVCenter`) is the center of the white drawing area (found in the
  capture by sampling near-white rows/columns). Verified: a 2x1 platform at
  (0..96, 0..96) at zoom 201 % on 1:48 measured 10.72 px/inch (predicted
  10.69) and its corner landed within 3 px; a second capture matched the
  rulers. A capture taken right after a job can show a stale window (the
  deck was not painted yet): fit/redraw, then capture.
- **Soft Goods**: `CreateCustomObjectPath("Soft Goods", path, None)` creates
  the object and consumes the path (length 216 for a 120+96 L), height
  applied, but opens the plug-in's **Object Preferences** dialog (250x1002,
  window level 0) and the job waits until the user clicks OK (367 s here).
  `CreateCustomObjectN("Soft Goods", p, 0, False)` + `SetCustomObjectPath(h,
  polyline)` gives the identical object (extents 123 x 99 x 120) silently.
- **Stage Ramp** (`vw_insert_stage_ramp`, first live run): 24" stage, 144"
  ramp with rails: center (0, -71, 30), size 38.5 x 142 x 60; reverted.
- **Platform** (`vw_insert_platform`): decks at (24, 48) and (72, 48), the
  "Simple" 3-step flight centerd on the front edge at (48, -18), descending
  -y; one revert removed all three. Inserting selects the new objects
  (Object Info showed "3 Objects"): the composite tools do not restore the
  user's selection yet (`vw_insert_lighting_devices` does).
- **Band** (`vw_insert_band`): `TextJust(2)`, `TextOrigin`, `CreateText`,
  `LNewObj` make a centerd text under each symbol; 2 symbols + 2 texts,
  reverted as one step; `vw_import_resource` revert removed the symbol.
- **Save As under a tool's feet**: the journal keys entries by document
  name, so after "Untitled 1" was saved as `test_mcp.vwx` the platform entry
  could not be reverted by `vw_revert_last` (guard refused, correctly); the
  entry was popped and its ops replayed by hand. Idea: remember the window
  id or offer `journal_document=`.
- `vw_switch_document` / `document=` guard worked throughout with 2027
  open beside 2026; nothing reached 2027.

## Hoists and truss corners (reads 2026-11-20; built and live 2026-11-21, VW 2026)

Live 2026-11-21 on test_mcp.vwx (hoist inserted by Michael with the Hoist tool):

- **The current hoist is the `BrxHoist` plug-in** (Braceworks family, like
  `TrussItem`); 90 parameters. Inputs that stick through `SetRField` +
  `ResetObject`: `HoistID`, `HoistName` and `SymbolUsed` (the hoist symbol),
  `Location`, `Function` (Lights/Audio/Video/Scenery/Other), `HoistPos`
  ("Hoist Up" / "Hoist Down"), `Capacity` (grams: 1000000 = 1 t), `ChainWt`
  (kg/m), `HoistWt`, `Voltage`, `Speed`, `MotorHeight` (mm), `Connector`,
  `ControlType`, `Notes`, and **`DistanceFromLow` (mm) = the hook height**:
  `HiHook`, `HookToHook`, `ChainLength` (= hook-to-hook minus motor height)
  derive from it after the reset. `MaxChainLength` is a dimension field in
  document units (19999.325 written as mm was read as inches: 665 kg of
  chain). `HiHook`, `LoHook`, `LoadTrim`, `HookToHook` ignore text writes
  ("15 m", "15000"); trims come from a connected truss. `CreateCustomObjectN
  ("BrxHoist", ...)` creates silently. `GetSymLoc` is the insertion point
  (the bbox center is offset by the symbol). The hoist symbols
  (`Libraries/Entertainment/Rigging/Hoists/*.vwx`: Block and Fall, Dead
  Hang, Double Reeve, Euro Standards, Single Reeve) carry a
  **`HoistObjectData`** record (Name, Type, Manufacturer, Motor up or down,
  Connector, Voltage, Phasing, Speed, HoistWt, ChainLength mm, ChainWt,
  Control Type, Function, Capacity g, MotorHeight) which the Hoist tool
  copies into the object; `vw_insert_hoists` does the same. Verified: two
  hoists at 12 m read back 39'4.441" hook height, 1000 kg, 57.76 lb with
  chain (same as the tool-made hoist); revert clean. Derived fields are
  empty when read in the creating job (resets run at job end): read them
  with `vw_list_hoists`.
- **Truss corners.** F34 corners in the F34 library: C20 (60 degrees), C21
  (90), C22 (120), C23 (135), C30 (3-way), C41, C55, C61, T35/T40 tees, Box.
  `BrxTrussItemRecord` of a 2-way corner: `ItemType` "Corner", `CornerType`
  "L_Corner", `Length` 0, `Center X` = what the corner takes from each leg
  (C21: 355 mm, C20: 748.82), `Low` (0,0,0) = the incoming face at the
  symbol origin, `Bottom` = the outgoing face center (C21: (355, -355, 0);
  C20: (374.41, -648.5, 0)); the turn angle is `atan2(By, Bx - Center X)`
  (negative = right turn when the piece is placed with the incoming leg
  along +x). A C21 placed at (0,0) rot 0 spans x 0..500 mm, y -355..+145:
  the insertion point is the Low face, the outgoing leg heads -y from
  (355, -355). A left turn uses the same piece entered through its Bottom
  face (rotation = heading - 90, insertion at the outgoing leg's start).
  `vw_insert_truss_path` places straights and corners this way; a U with
  two C21 corners read back as one linked system of 7 pieces, centers on
  the legs' center lines (`vw_list_truss`, `vw_render_layers`), reverted.
- **Insertion point of straights.** The F34 library straights have `Low X`
  0: their origin is the start face, so `vw_insert_truss_run` (which assumed
  centerd pieces, as the Insert Truss tool's DJ-truss pieces were) placed
  them half a piece late (seen in a screenshot). Both truss inserts now put
  the record's `Low` point on the leg (`_insertion_for_low`); a symbol whose
  origin is its center must say so through `Low X` = -Length/2. Re-check
  the DJ truss symbol on the sketch doc with the new rule. `z` raises the
  piece (`Move3DObj`): the underside sits at z, the 3D center half the
  truss height above (245.7 in for z = 240 in with a 290 mm truss).

- **Towers.** `TrussItem` has a `Vertical` parameter, and the F34 base
  plate ("800mm Steel Plate Base") and "Spindel" symbols carry
  `Vertical` True in their record, but setting `Vertical` on a straight
  piece does **not** stand it up (Michael's screenshot: pieces stacked
  flat in the air). `vs.Set3DRot(h, 0, -90, 0, x, y, z)` about the piece's
  own foot does, and survives `ResetObject` (seen upright in a Right
  Isometric capture). The base plate and spindle have no `Length` in
  `BrxTrussItemRecord`; it is in the attached **"Truss Record"** as a
  dimension string ("6mm", "500mm"), which `_truss_record` now falls back
  to. `vw_insert_truss_run(vertical=True, base_symbol=, top_symbol=)`
  stacks base, straights and spindle from z, rotates the straights, chains
  them; a 3-piece tower read back 374.25 in (9.5 m) tall, linked. The
  rotation puts the section at x -Height..0 while the plate and spindle
  are centerd at x = +Height/2, so standing pieces are placed one truss
  height along +x (Michael's zoomed capture showed the spindle beside the
  column before that; after it the sockets sit on the chords). The Object
  Info of a stood-up piece shows Hanging Angle 90 and Trim Height = its z.
  `vw_list_truss` centers of vertical pieces are off in x (the 3D bbox
  includes the flat 2D part): use the z values.

Earlier reads (2026-11-20):

- `CreateCustomObjectN("Hoist", ...)` → "plug-in 'Hoist' is not available in
  this document". The only hoist `.vso` in the app Plug-ins folder is
  `HoistVW.vso` = **"Hoist (Legacy)"**, flagged "Don't Put In Workspace"
  (parameters: MotorNumber, MotorLabel, Location, Type, MaximumLoadStr,
  BrakeType, Function, Manufacturer, HoistPos, HiHook, LoHook, LoadTrim,
  Speed, Phasing, Voltage, ChainLength, HoistWt, ChainWt, LoadWt, ControlID
  …). The current Hoist tool is native; read its plug-in name with
  `pio_name` from a hoist Michael inserted (e.g. on a real plot) before
  building `vw_insert_hoists`. The Lighting Device is native too: no
  `.vso`, so its parameter names come from a plot (`ld_field_names`).
- Truss corner symbol (`Global Truss F34Box Corner`, F34 library):
  `GetSymbolType` = 2 (hybrid), `BrxTrussItemRecord`: `ItemType` "Corner",
  `Length` 0, `Height`/`Width` 290, `Weight` 7.71, `CenterBased` True,
  `Center X` 145, connection points `Right` (290, 0, 0), `Top` (145, 145, 0),
  `Bottom` (145, -145, 0), `High` (0, 0, 290), `Low` (0, 0, 0) with
  `* Valid` flags, `CornerType` "CornerNone", `HingeGeometry` "Book Corner".
  The F34 library also has C19…C61 corners, T35/T40 tees and R10…R750
  curved pieces (`ItemType` to read). This is what a corner-aware
  `vw_insert_truss_run` needs: place the corner so its Low/start point meets
  the run's end, continue from the chosen connection point at ±90°.

## Sheets (live 2026-11-20, VW 2026)

- `CreateVP(sheet_layer_handle)` with the sheet active makes a viewport (type
  122); `SetObjectVariableReal(vp, 1003, 48)` reads back 48.0 (scale);
  `GetObjectVariableInt(vp, 1000)` = 6 (Top/Plan). `SetVPLayerVisibility`,
  `SetVPClassVisibility`, `UpdateVP` raised nothing. Deleting the sheet layer
  (`vw_revert_last`) removes viewport and title block with it.
- `CreateCustomObjectN("Title Block Border", (0, 0), 0, False)` creates a
  title block; its ~100 parameters are layout only. Sheet title/number live
  in the attached record **"Title Block Sheet Data"** (`Sheet Title`, `Sheet
  Number`, `Page Number`, `Date`, `Status`, `Scale`...), project data in
  **"Title Block Project Data"** (`Project Name`, `Project ID`, `Project
  Address`, `File Name`...), revisions in "Title Block Revision Data".
  `SetRField(h, "Title Block Sheet Data", "Sheet Title", ...)` + `ResetObject`
  sticks. `NumRecords(h)` / `GetRecord(h, i)` list the attached records.

## Class standards (live 2026-11-20, see "Live findings" above)

- `vwlib.create_sheet`: `CreateVP(sheet_layer)` while the sheet is active,
  `SetVPLayerVisibility(vp, layer_h, 0 | -1)`, `SetVPClassVisibility(vp,
  name, -1)`, scale via `SetObjectVariableReal(vp, 1003, scale)` (**index
  assumed**: read 1003 back on a hand-made viewport first), `UpdateVP`. A new
  viewport is assumed to show Top/Plan. Title block: `CreateCustomObjectN(
  "Title Block Border", (0, 0), 0, False)`; the tool only writes parameters
  that exist in the object's parametric record and reports the available
  names, so the first live run tells us what "Sheet Title" etc. are called.
- `vwlib.apply_class_attrs`: `RGBToColorIndex(r, g, b)` with 0-65535
  components, `SetClPenFore/SetClFillFore(name, index)`, `SetClFPat(name, 1)`
  solid / `0` none, `SetClLW(name, mils)`, `SetClUseGraphic(name, True)`;
  `NameClass` creates and activates (restored afterwards). Readers
  `GetClPenFore` … `ColorIndexToRGB` feed the `class_attrs` revert op.

## View mapping for screenshots (not run live, 2026-11-20)

- `vwlib.view_mapping`: `GetVCenter()`, `ModelPt2DToScreenPt((x, y))` for the
  center and center + 1 unit along x and y, `GetZoom()`, `GetLScale(ActLayer())`,
  `GetProjection(ActLayer())`, `GetScreen()`. Assumptions to check live:
  the screen point space (global screen points like the CGWindow bounds that
  `vw_screenshot` reports? window-relative? Retina pixels?), the y direction,
  and that `GetProjection` returns 6 for Top/Plan (`TOP_PLAN_PROJECTIONS`).
  Calibrate by clicking a known object in a mapped screenshot and comparing
  `vw_point_to_world` with its `GetSymLoc`.

## Drawing and 3D

- Walls from `vs.Wall(...)` have one component; `SetWallThickness` and
  `SetWallHeights` silently do nothing (even after `ConvertToUnstyledWall`).
  Use `vs.SetComponentWidth(w, 1, t)` for thickness and
  `vs.SetWallCornerHeights(w, h, 0, h, 0)` for height.
- Doors: `vs.CreateCustomObjectN('Door', pt, rot, False)` (no dialog). Set
  both `Width` and `DoorWidth` (Width alone reverts). Local frame:
  `SwingDirection` Out → local +y, In → local -y; `SwingHingeSide` Right →
  hinge at local -x, Left → +x. `vs.GetBBox` on doors is unreliable; verify
  via the arc inside `FInGroup` (`HCenter` / `GetArc`).
- Extruded circles (`ArcByCenter` inside `BeginXtrd`) render as octagons at
  low 3D conversion resolution; build round things from 48-gon polygons.
- Top/Plan view: `vs.DoMenuTextByName('Standard Views', 1)`. Zoom to objects:
  select them, then `vs.DoMenuTextByName('Fit To Objects', 0)`.

## Geometry read-back (Vectorworks 2027, live-tested)

- Vectorworks 2027 (32.1) embeds **Python 3.14** (3.14.5 in 32.1.1); 2026 embeds 3.9.
  vwlib stays 3.9-compatible so one prelude serves both.
- `vs.GetBBox(h)` is the bounding box of the projection **on the screen
  plane**: with a rotated plan view the same object returns different,
  rotated coordinates. Don't use it for exact geometry.
- Exact geometry: lines `GetSegPt1/2`; polygons `GetVertNum` + `GetPolyPt(h, i)`
  (1-based); polylines `GetPolylineVertex(h, i)` → `(p, vertexType, arcRadius)`;
  texts `GetTextOrientation(h)` → `(origin, angle, mirrored)`, `GetText`,
  `GetTextSize(h, 0)`, `GetTextJust`; dimensions `GetDimText`.
- Arcs: `HCenter` is the arc's center, `GetSegPt1/2` its start and end
  points, `GetArc` → `(startAngle, sweep)` in degrees. Radius = distance
  center → start point.
- `vs.GetObjectUuid` + `vs.GetParent` over `ForEachObject(fn, "(ALL)")` gives
  a cheap before/after snapshot to find the objects a script created.

## Layers, vertices, attributes (Vectorworks 2027, found live on plan work)

- Duplicate a design layer: `vs.CreateLayer(name, 1)` (becomes the active
  layer, restore with `vs.Layer(previous)`), `vs.SetLScale(new, vs.GetLScale(src))`,
  then `vs.CreateDuplicateObject(h, newLayerHandle)` for every top-level
  object (collect the handles first). Order and groups are kept.
- A new layer is visible and sits at the end of the layer list. Visibility is
  `Get/SetObjectVariableInt(layer, 153)` (0 visible, -1 hidden, 2 gray).
  `vs.HMoveBackward(layer, False)` / `vs.HMoveForward(layer, False)` move a
  layer in the stack; one call can jump several places (seen: 13, past the
  sheet layers), so re-read the order after every step.
- Viewports: `vs.GetVPLayerVisibility(vp, layer)` -> `(ok, vis)`,
  `vs.SetVPLayerVisibility(vp, layer, vis)`, then `vs.UpdateVP(vp)`.
  Viewports are type 122 on sheet layers.
- `vs.SetPolyPt(h, i, x, y)` works on polygons (type 5) but **silently does
  nothing on polylines (type 21)**; use
  `vs.SetPolylineVertex(h, i, (x, y), vertexType, radius, True)` there.
  `vs.InsertVertex(h, x, y, beforeVertexNum, 0, 0)` and `vs.DelVertex(h, n)`
  work on both; `vs.ResetBBox(h)` afterwards. `vs.HArea(h)` returned None.
- New objects take the document defaults, not the look of their neighbors.
  Read fill and pen first (`GetFPat`, `GetFillBack`, `GetFillFore`,
  `GetPenFore`, `GetLW`, `GetLS`, `IsFPatByClass`, `IsFillColorByClass`,
  `IsLWByClass`, `IsLSByClass`, `IsPenColorByClass`; colors are 16-bit
  tuples) and copy them, or set them by class with the `Set...ByClass` calls.
- `vs.SetParent(h, groupHandle)` moves a new object into an existing group.
- Text: `vs.SetText(h, s)` replaces the string ("\r" is a line break),
  `vs.GetTextOrientation(h)[0]` is the origin, `vs.SetTextJust(h, 1|2|3)`
  left/center/right, `vs.SetTextVerticalAlign(h, 1..5)` top .. bottom.
- Not validated live yet: `vs.DelObject(layerHandle)` to delete a layer
  (used by the revert of `vw_duplicate_layer`; it reports "missing" if the
  layer is still there afterwards), and `vw_duplicate_layer`,
  `vw_set_vertices`, the `attrs` of `vw_export_geometry` and
  `vw_render_layers` as typed tools (their vs calls all ran live through
  `vw_exec_python`).

## Screenshots (outside Vectorworks)

VectorScript can't save the viewport to a file (`ExportImageFile` only
exports existing image objects). From macOS: get the document window's id
from `CGWindowListCopyWindowInfo` (owner name "Vectorworks 2026", layer 0,
title = document name; palettes are layer 103), then
`screencapture -x -o -l <id> out.png`. That works even when the window is
covered. It needs Screen Recording permission for the calling app.
`src/vwmcp/screenshot.py` does this through ctypes; calling the same API
through JXA's ObjC bridge segfaulted `osascript` (2026-11-17).

## Drawing tools (live-tested 2026-11-17, VW 2026 build 31.7)

Call patterns first read from vicquick/vwx-mcp's `commands.py` (MIT), then
run here through the menu command on the user's sketch document
(solarplexia_dec2026.vwx), every step reverted afterwards.

- **Layer activation.** VW 2026 Python has **no `SetActiveLayerN`**; the only
  call is `vs.Layer(name)`. vwx-mcp found it hazardous from a palette callback
  or Windows timer (nested event loop), but from our menu-command context
  `CreateLayer` + `vs.Layer(previous)` ran cleanly and restored the active
  layer. Keep using it only from the menu command.
- Resources: `vs.BuildResourceListN(16, path)` → `(list_id, count)` lists the
  symbols of a library `.vwx` without opening it (49 names from Global Truss
  F34.vwx in ~0 s). `vs.GetNameFromResourceList(list_id, i)` is 1-based.
  **`vs.ImportResourceToCurrentFile(list_id, i)`** (two args, documented)
  imports one symbol; `ImportResToCurFileN` also exists but has no docstring
  and was not used. Importing a truss symbol brought only the 2D/hybrid
  definition, not a `_3d` companion like the ones Spotlight's Insert Truss
  tool had left in the file. `vs.GetObject(name)` finds a symbol definition;
  `vs.DelObject` on it removes it. `ForEachObject` with `T=SYMDEF` never sees
  resources; walk `FSymDef` / `NextSymDef` (as `list_symbols` does).
- **Truss objects are `TrussItem`**, not `Truss`. `vs.CreateCustomObjectN(
  'Truss', ...)` returns nil. `CreateCustomObjectN('TrussItem', (x, y), rot,
  False)` works; fields: `Symbol` (a truss symbol definition in the document),
  `Name`, `Type`, `PositionName`, `Length`, `Height`, `Width`, `Weight`,
  `TrussSystem`, `ItemType` ... Setting `Symbol` + `ResetObject` draws the
  truss, but `Length`/`Height`/`Width` stay 0 (Insert Truss reads them from
  the symbol's truss record); set them explicitly if Braceworks needs them.
  Existing plot: 13 TrussItem, 33 Lighting Device, 4 Light Position Obj.
- Right after `CreateCustomObjectN` the object reports an empty bbox and
  "not visible"; it regenerates by the next job. A regen can shift the
  insertion point slightly (observed 0.45 units), so a move + reverse move
  around a `ResetObject` doesn't land exactly on the start point.
- `vs.GetBBox` on the TrussItem returned coordinates ~2000 units from its
  `GetSymLoc` (0, 0): user origin vs internal origin. Use `GetSymLoc` for
  plug-in object positions.
- **A new plug-in object's class is reset by its first regeneration**, which
  happens at the end of the creating job even after an explicit
  `ResetObject`. `SetClass` in the same job as `CreateCustomObjectN` is lost
  (TrussItem came back "None"); `SetClass` in a later job sticks through
  further resets and moves. Tools therefore assign the class in a second
  job (`set_objects_class`).

## Lighting devices (live 2026-11-17)

How to make a Lighting Device by script, found by experiment on the user's
plot (33 Martin MAC One devices on 4 Light Position Objs and a truss run):

- **`CreateCustomObjectN("Lighting Device", ...)` is a dead end.** It makes a
  plug-in object with no symbol geometry (`GetSymName` ""), `Inst Type`
  empty, `Device Type` "Light", `Num Channels` 1, nothing from the symbol.
- **What works:** `vs.Symbol(fixture, pt, rot)`, select only the new symbol
  instance(s) (`DSelectAll`, `SetSelect`), then
  `vs.DoMenuTextByName("Convert to Instrument", 0)`. The selection is
  replaced by Lighting Device objects (new uuids) with `Inst Type`,
  `Device Type` "Moving Light", `Wattage`, `Num Channels` 108, `GDTF Fixture
  Name`, `GDTF Type ID` filled from the symbol's **`Light Info Record`**.
  `Weight` shows "0" until the next reset, then "9.92 lb". Works for several
  selected symbols at once. The command needs a selection, so
  `vwlib.insert_lighting_devices` records and restores the user's selection.
- **Position does not hang the device.** Writing `Position` + `ResetObject`
  sets the name but leaves z at 0; Spotlight's insertion tool sets z itself.
  So read the position's z (`GetSymLoc3D` of the Light Position Obj /
  TrussItem / pipe with that name, `POSITION_PLUGINS`) and `Move3DObj` the
  device to it. Existing devices on "palm NE" sit at the position's z (118)
  on 17" centers; the Light Position Obj itself has `StartNum`, `Increment`,
  `Direction`, `Numbering Style`, `TotalHungWeight` fields.
- The `LDevice_*` functions (`LDevice_Reset`, `LDevice_GetActSym`,
  `LDevice_SetParamStr`, ...) and `HP_ConvertToHangPos`, `SL_Import`/`SL_Export`
  have **no docstrings** in 2026; still unused. Unit Number, Channel, Purpose,
  Position are set with plain `SetRField` + `ResetObject` and stick.
- Local fixture libraries on this Mac: only 3 files under
  `Entertainment/Lighting/Instruments` (incl. "Martin Lighting Moving
  Light.vwx"); the rest is download-on-demand.

## Truss runs (live 2026-11-17)

What Spotlight's Insert Truss tool leaves behind, read from a 5-piece
DJ truss on the user's plot, and reproduced by `vwlib.insert_truss_run`:

- One `TrussItem` per piece, `CenterBased`, `GetSymLoc3D` = piece center
  with z = trim height in document units (120 = 10' on a feet-inches doc;
  `TrimHeight` field stays 0). Consecutive centers are one symbol length
  apart along the piece's rotation (`GetSymRot`).
- Dimensions come from the symbol definition's **`BrxTrussItemRecord`**
  (Length/Height/Width in mm, Weight in kg, Type, Section, Connection,
  ItemType). Writing `Length` as `"3000mm"` through `SetRField` parses
  correctly (reads back `9.84251968503937e00'`). Document units per mm =
  `GetUnits()[3] / 25.4`. The symbol also carries `Truss Record` (model,
  manufacturer, "3000mm" strings) and `EntEquipUniversal`.
- `Weight` on the TrussItem is grams (`19050` for 19.05 kg); `Distributed
  weight` is kg/m (`6.35`).
- `vw_list_truss` (live 2026-11-17): TrussItem `Length` reads back as
  "9.842519685039372e00'" on the feet-inches doc (parsed by `_dim_to_doc`);
  the sketch doc had systems T0, T2, T3, T4 with T2 mixing F34-200/300 pieces
  and a broken chain (`linked: false`), which the tool reports.
- Linking: each piece's `C_START_UUID` holds the uuid of the previous piece
  in the run (first piece empty). `TrussSystem` "T<n>", `TrussLine` "1",
  `TrussSystemLineIdent` "T<n>-1"; Insert Truss numbers systems T0, T2…
  with gaps, so pick the lowest unused. `ConStart`/`ConEnd` stayed 0.
  Michael has no Braceworks license (2026-11-17), so whether a calculation
  accepts the run is unverified and not a goal; the fields match what Insert
  Truss writes.
- Layers: `vs.CreateLayer(name, 1)` design / `2` sheet (makes it active),
  `vs.SetLScale(h, 48)` (read back 48.0), `vs.DelObject(layer_handle)` deletes.
- Classes: `vs.NameClass(name)` creates **and activates**; calling it again
  with the previous name restores; `vs.DelClass(name)` removes.
- Views: `vs.SetViewVector((1, -1, 1), (0, 0, 0), (0, 0, 1))` gives Right
  Isometric; `vs.DoMenuTextByName('Fit To Objects', 0)` fits all (no
  selection needed) and VW 2026 has no `ZoomToSel`. `ReDrawAll` after.
- Moving: `vs.HMove(h, dx, dy)` on a plug-in object works and reverses.
- `vs.CombineIntoSurface` took 215 s on vwx-mcp's test; avoid in bulk.

Library files on this Mac: `/Applications/Vectorworks 2026/Libraries/`
(Entertainment/{Lighting, Stage, Audio, Rigging/Truss, Rigging/Truss Pickups},
Visualization/People, Defaults/Stage Deck; 60 `.vwx` under Entertainment) and
`~/Library/Application Support/Vectorworks/2026/Libraries/` (user, Favorites).
Some app libraries are download-on-demand (`*.db.proxy`); only present `.vwx`
files are listed. `Libraries/defaultContent.db` is a plain SQLite index
(tables `Files` 622 rows: FileName, FilePath, FileOnLineFlag; `Resources`
20k rows: ResourceName, ResourceType 16 = symbol, Tags, FileID, PNG previews)
of the default content only; the full online catalog (`vwlibraries.db`) is
a proxy here, so people/backline libraries are invisible until downloaded.
On 2026-11-17 the only people-related file was `Human Figure Textures.vwx`.

## Stage decks (live 2026-11-17, build 31.7)

`vs.CreateCustomObjectN("Stage Deck", (x, y), rot, False)` works; the deck
regenerates at the end of the creating job (bbox 0 until then: read
geometry in a follow-up job, `vwlib.object_extents`). Findings:

- **Insertion point is the deck's corner**, not its center: a 96x48 deck
  inserted at (0, 0) spans x 0..96, y 0..48, z 0..height (center (48, 24, 18)).
  Rotation 90 turns it so it extends +y by Width and -x by Depth, so
  corner-offset tiling (`vw_insert_stage_decks`) forms a gapless platform.
- `Width`/`Depth`/`Height` written as "2438.4mm" strings read back as
  **feet in exponent notation** on a feet-inches doc ("8.000000000000002e00'");
  `DeckSize` is derived ("4' x 8'"), `TopSurfaceArea` "32 sq ft", `LegTotal` 6
  for 8x4 at the default 3 ft leg spacing. `MasterClass` "Staging",
  `ClassParts` False by default; the object itself lands in the active class.
- `vs.GetBBox` is **projected in 3D views** (the sketch doc was in a custom
  view: a flat deck came back as a 100x69 box). `vs.Get3DCntr(h)` →
  `((x, y), z)` and `vs.Get3DInfo(h)` → `(y extent, x extent, z extent)` are
  view-independent; `vwlib._extent3d` uses them (`vw_list_truss`, decks).

## Stage steps (live 2026-11-17)

`vs.CreateCustomObjectN("Stage Steps", (x, y), rot, False)`: the insertion
point is the **top center of the flight at the stage edge**; at rotation 0
the flight is `Treadwidth` wide centerd on x and descends toward -y (default
4 ft stage height, 6 steps, 36 in wide, plan depth ~62 in). Writing
`Stageheight` "609.6mm" + `StepTotal` "3" (with `BuildMethod` "Stage height
and number of steps") gave a 2 ft flight with a 6 in rise; `RailRight`
"True" adds the rail (`RailHeight` 3 ft). Type "Self-Adjusting" keeps a fixed
`StringerLength` (6 ft default), so a 2 ft flight lies at 19.47° and spans
81 in in plan with the rail; set `StringerLength` or use Type "Simple" for a
compact flight. `Get3DInfo` on the flight returned (y extent, x extent, z
extent) like the deck.

### Parameter names (from the plug-in's string table)

Spotlight's stage plug-ins are all installed on this Mac (`Plug-ins/*.vso`):
`Stage Deck` (marked "Don't Put In Workspace": inserted by the Stage Deck tool,
but `CreateCustomObjectN("Stage Deck", ...)` is the plan), `Stage Steps`,
`Stage Ramp`, `Stage Plug`, `Stage Lift`, `Soft Goods` (path object),
`Seating Layout`, `Simple/Custom/Circular Stair`, `Ramp`, `Guardrail`.
`strings "Stage Deck.vso"` lists the parameter names and popup choices
(no Vectorworks call needed), in record order:

- Shape/size: `DeckShape` (Rectangular | Round), `Height` 1200mm, `Depth`
  1200mm, `Width` 2400mm, `RoundRad`, `RoundDia`, `RoundSweep`, `DeckSize`
  (popup, "4'x8'"...; relation to Width/Depth to be checked live),
  `TopSurfaceArea` (computed), `HideDeck`, `TopThick` 25mm, `TrimHeight` 150mm.
- Structure: `StgStyle` (Legs-Basic | Legs-Braced | Folding | Deck Only |
  Border | Simple), `LegDia` 75mm, `LegProfile` (Square | Octagonal | Round),
  `LegSpace` 900mm, `LegTotal` (computed), `Additions` (None | Casters |
  Blocks), colors `TreadColor`/`EdgeColor`/`BorderColor`/`LgFrmColor`.
- Rails: `RailFront`/`RailBack`/`RailLeft`/`RailRight` (None | Straight |
  Box Open | Box Filled | Toe | Box Filled+Toe), `RailHeight` 900mm,
  `RailProfile`, `RailColor`, `CRailR1`/`CRailR2`/`CRailArc` for round decks.
- Spotlight data: `Location`, `Position`, `Unit`, `Purpose`, `SetCartID`,
  `Brand`, `Model`, `Vendor`, `Cost`, `Note`, `ClassParts`, `MasterClass`
  ("Staging").
- `Stage Steps` shares the data block and adds `Type` (Self-Adjusting | Frame
  Free-Standing | Solid Free-Standing | Open Free-Standing | Simple),
  `BuildMethod`, `Stageheight`, `Treadwidth`, `StepTotal`, `TreadRiseVar`,
  `TreadDepth`, `RailLeft`/`RailRight` (booleans), `RailHeight`.
- `Soft Goods` is a path plug-in: `GdsFunct` (Curtain | Truss Border |
  Pipe-and-Drape), `CurtHeight`, `TopTrim`/`BottomTrim`, `OpenFrom`,
  `OpenWidth`, `DraperyWidth`, `Traveler`, `AddPipe`, `AddTrack`, `TrackWidth`,
  `ShowMarkers` (None | Start | Both), pipe-and-drape: `SliderMod` (6'-10',
  2'-3', ..., Custom), `HardwareToInclude`, `BaseSize`, `Show3DUprights`,
  `StckDrpWdth`, `DrpOverlap`, `TiedFullness`; fabric: `SoftOpts` (Opaque |
  Scrim | Image), `Material`, `Color`, `TopFin` (Rope Ties | S Hooks | ... |
  Unfinished), `BtmFin` (Sewn-In Chain | Pipe Pocket ... | Sewn-In Lead
  Tape), `Fullness`, weight fields, Spotlight data block, `MasterClass`
  "SoftGoods". `vw_insert_soft_goods` (2026-11-20) builds an open polyline
  (`OpenPoly`/`BeginPoly`/`AddPoint`/`EndPoly`, `ClosePoly` after) and calls
  `CreateCustomObjectPath("Soft Goods", path, None)`; **not run live yet**.
  To verify first: the path is consumed by the plug-in (else delete it),
  `None` is accepted as the nil profile group, `OpenFrom` popup values.

## Stage ramp (default object read live on 2027, 2026-11-19)

`CreateCustomObjectN("Stage Ramp", (x, y), rot, False)` works like Stage
Steps: insertion is the **top center** at the stage edge, the ramp runs
toward -y at rotation 0, centerd on x. Default object: `Type` Legs (popup
Legs | Solid | Simple), `BuildMethod` "Ramp Length" (| Pitch Angle | Pitch
Ratio | Pitch Percent), `Stageheight` 4', `RampLength` 8' (along the
slope), `Treadwidth` 3', computed `FloorLength` 6.93' (= plan length),
`PitchAngVar` 30 (`PitchAngCalc` "30°"), `PitchRatioVar` 1.73,
`PitchPercVar` 57.7, `Extend` 0, `BottomVertical`, `DrawArrow` None | Down,
`RailLeft`/`RailRight` "True"/"False", `RailHeight` 3', legs `LegDia`
`LegProfile` `LegSpace` `LegTotal`, the usual Spotlight data block,
`MasterClass` "Staging". `Get3DCntr` → ((x, y - plan/2), height/2),
`Get3DInfo` → (plan length 83.1", width 36", height 48") for the default.
Values read back in feet exponent form like the other stage objects.
`vw_insert_stage_ramp` (ramp_length or pitch_angle) is built on this and
has **not** run live yet as a tool.

**Lesson (2026-11-19):** that default ramp was created while Michael had
switched Vectorworks 2027 to another document (his Visit Bushwick model):
the object went there, the revert found and deleted it, and a census
confirmed nothing was left. Every test write now passes `document=` so it
refuses when another file is in front. Live tests should also start with
`vw_list_documents`.

## Open menus block the bridge (live 2026-11-17)

A contextual (right-click) menu left open in Vectorworks stops it from
servicing Apple Events, exactly like a modal dialog: the job file is never
claimed, `osascript` sits until its own ~2 min timeout, and the server
reports "did not pick up the job". No crash, nothing to clean up: when the
menu closes, the pending menu hops run `MCP Run Job` with no job waiting.
CoreGraphics shows it as a Vectorworks window at level 101 (popup menu);
modal dialogs are level 8. `vw_screenshot` now returns these under
`in_front`, so Claude can say what is blocking without touching the app.

## AppleScript

See `architecture.md`: only `run VectorScript` calling
`DoMenuTextByName('MCP Run Job', 0)` is safe; `run Python script` writes,
and any script sent during launch or a modal dialog, crash Vectorworks.
The dictionary has no usable document list (`every document` → `missing value`),
but `name of every window` works; see "Switching documents".

## Switching documents (outside Vectorworks, live-tested on VW 2027 32.1, German UI)

There is no vs.* call to list open documents or activate one, and switching
inside a running script is not safe. Plain AppleScript to the app works
(Automation permission only):

- `name of every window`: open documents front to back, plus helper windows
  ("" and "Window"); window 1 is the active document.
- `documents` / `every VectorworksDocument` return nothing usable, and
  windows have `document: missing value`, so the file path is not
  available: remember it from `vs.GetFPathName()` when a document is active.
- `set index of window "X" to 1` (even after `activate`) reorders windows
  but does **not** select the document tab; `vs.GetFName()` stays the same.
- `open POSIX file "<path>"` of an already open document brings it to the
  front without opening it twice. Unsaved documents can't be reached this way.
- The app's dictionary: Contents/Resources/Vectorworks.sdef (Cocoa standard
  suite + open, run VectorScript, run Python script, translate).
- Probing from inside a job: start osascript detached (`sleep 1; osascript`
  in a new session) so the Apple Event arrives after the script has ended,
  and read its output file in the next call.

## Vectorworks 2027 (live 2026-11-19, 32.1.1 build 888839, English, macOS)

Same bridge, same trigger (`run VectorScript` → `DoMenuTextByName`), served
from a second server (`VWMCP_VW_VERSION=2027`, `VWMCP_HOME=~/.vwmcp-2027`,
bridge with `vwmcp_home.txt`). What was checked on a migrated copy of the
sketch doc: `vw_ping`, `vw_document_info`, `vw_list_layers`, `vw_list_truss`,
`vw_exec_python` (read and create + revert), `vw_export_geometry` (651
objects, a 3D layer), `vw_render_layers`, `vw_duplicate_layer` + revert
(`vs.DelObject` on the layer handle deletes it), `vw_set_vertices` + revert,
`vw_list_documents`, `vw_switch_document` (same-document no-op). Not yet on
2027: the Spotlight, truss, lighting-device and stage write tools.

- The migrated workspace (Spotlight.vww) carries the **MCP Run Job** item,
  but a `.vsm` copied into `2027/Plug-ins` after the first launch is not
  loaded until the workspace is reloaded (Tools > Workspaces > pick it
  again) or Vectorworks restarts; until then `DoMenuTextByName` silently
  does nothing and jobs time out. Michael reloading the workspace was enough.
- `name of every window` in 2027 lists a window named **"Vectorworks"**
  first (visible, index 1), the document window second, then hidden helper
  windows ("Migration Progress", "Exporting MVR", ""). `documents.py` asks
  for visible windows only and skips the app-named one.
- `vw_render_layers` on a 3D layer (extrudes, meshes, plug-ins) in a 3D
  view shows only projected gray boxes (`bbox_view` from `GetBBox`); it is a
  2D plan check, not a 3D view.
- Type codes seen on the 3D layer without a `TYPE_NAMES` entry: 24 and 113.

## Safety tables and the checked `vs` (2026-11-20, built offline)

Bridge 0.2.0 wraps `vs` in a proxy (`CheckedVS` in `vwmcp_bridge.py`, after
Keystone's design, MIT). What it catches before Vectorworks sees the call:

- argument **count** and **types** against `vs_types.json` (3,142 functions
  with type codes H/R/I/B/S/P/Q/V/C/F, from the Vectorworks developer-
  scripting stub via Keystone). Only functions whose live docstring
  ("Definition: ... vs.Name(a, b)") has the same parameter count are checked;
  a point may be one tuple or two numbers, a color must be one tuple (three
  loose numbers are silently ignored by Vectorworks), a string where a handle
  is expected gets the hint to use `GetObjectByUuid`;
- functions the stevenmorgan94 sweep (Vectorworks 2027, ~2,800 functions
  against throwaway documents) classified as **crash** (11: `UprString`,
  `TBB_AttachRecords`, `AddVectorFillLayer`, `CC_GetCircuitSource/Dest`,
  `DisplayLayerScaleDialog`, `DisplayOrganizationDialog`,
  `DisplayContextHelpOfCurrentPlugin`, `Plant_ReplacePlantParam`,
  `SetConstraintValue`, `SetTexSpaceEndCap`), **hang** (`RetrieveOpenGLPrefs`,
  `RefreshResManager`) or **interactive** (31 dialog openers such as
  `EditProperties`, `RunColorPaletteMgr`, `OLDHoistSectionDlg`): refused, the
  interactive ones unless the job has `allow_dialogs`. 99 functions have a
  recorded bad case; `wrong-object-type:crash` (the `LDevice_*`, gradient,
  light, roof and wall families) is a lint warning: a handle of the wrong
  object type crashes them, a null-handle check is not enough.

Not checked: argument values, handle object types, `Begin*`/`End*` pairing
(unpaired `BeginPoly`/`EndSym` crash). Keystone also found: a job sent while
only the start screen is open segfaults 2026 and 2027 (first `vs` call).

Live check done 2026-11-20/21 on VW 2026 31.7 (build 879357), BL
plot, 2027 untouched: see "Live findings 2026-11-21" below.

## Lightwright Data Exchange (format from Gribiche64/vectorworks-bridge; live 2026-11-20 on VW 2026)

Spotlight > Preferences > Lightwright > "Use automatic Lightwright Data
Exchange" makes Vectorworks write `<document>.xml` beside the `.vwx` on
losing focus and watch it for patches stamped `Lightwright`. `<SLData>` >
`<ExportFieldList>` (the exported fields, configurable) > `<InstrumentData>`
with one `<UID_1246_1_1_0_0>` block per fixture (Device_Type, Symbol_Name,
Inst_Type, Layer, Class, Channel, Dimmer, Absolute_Address, Position,
Purpose, Color, Template, Wattage "700 W", Unit_Number, User_Field_1..6,
Lightwright_ID, X/Y/Z_Location_mm, nested Accessories). A patch = envelope
with the ExportFieldList copied verbatim + per-fixture blocks with only the
changed fields, `Lightwright_ID`, `UID`, `AppStamp Lightwright`, 14-digit UTC
`TimeStamp`, `Action Update`; written in place (FSEvents), applied 1 to 2 s
after Vectorworks regains focus. Hazards from that project: an unknown
`Symbol_Name` breaks fixture selection drawing-wide and permanently (restore
a backup); `Wattage` is not updated on a type swap; `Delete` actions from a
stale `.lw6` removed fixtures. Our tools refuse all three. Verified live
2026-11-20 (details in "Live findings 2026-11-21"): the file is
`<document stem>.xml` beside the `.vwx` (`~/Downloads/<BL plot>.xml`), a Channel patch landed about a second after the click
into Vectorworks, the inverse patch on revert landed the same way.

## GDTF assignment (live 2026-11-21, VW 2026, test_mcp.vwx)

A `Martin MAC 250 Wash` hung from the Martin library came in with `GDTF
Fixture Name` "" and `Fixture Mode` "Martin Mac 250 wash 16.lit" (a Vision
profile), `Num Channels` 13. Writing `GDTF Fixture Name` ("Generic@LED_RGBW8",
"LED RGBW8", with or without ".gdtf") and `Fixture Mode` / `GDTF Fixture
Mode` "Default" through `SetRField` + reset: the text sticks, but `GDTF
Fixture Type ID` stays 0, `Num Channels` stays 13, `UseGDTFGeometry` False,
and changing `Fixture Mode` only flips `Vision Lit Override` to True. So the
GDTF link lives in `GDTF Fixture Type ID` (a document resource id made by
the Object Info palette's GDTF chooser) and cannot be set by field; the
record also has `GDTF Fixture Custom ID` and `GDTF CIE Color`. Vectorworks
ships seven generic GDTF files in `Plug-Ins/VW_Spotlight/Data/GDTF/`
(`Generic@LED_RGB8.gdtf`, `LED_RGBW8`, `Tungsten_8Bit`, Showcase ...); no
`.gdtf` under Libraries or the user folder. `vw_mvr_check` now reports
`gdtf_unlinked` for a typed name with type id 0.

## Live findings 2026-11-21 (safety batch on VW 2026 31.7 build 879357; BL plot; 2027 untouched)

- **Bridge upgrade without a restart.** 2026 had bridge 0.1.0 cached (uptime
  about 6 h). One job did `importlib.reload(vwmcp.vwmcp_bridge)` from inside
  the old bridge; the next job reported 0.2.0. Useful when a restart is
  unwelcome, but `install-plugin` docs still say restart.
- **Checked `vs` works.** `vs.ColorIndexToRGB((1000,2000,3000))` (the call
  that popped the Script Errors alert on 2026-11-20) came back as
  `VSArgumentError` in 9 ms, no window in the CoreGraphics list. 2,218
  functions were type-checked against their live docstrings: 0 parameter-count
  disagreements, 842 have no "Definition:" docstring (unchecked), 82 of the
  table's functions do not exist in this Vectorworks.
- **vwlib by reference:** second call `vw_s` 10 ms instead of 18 ms.
- **Document guard:** a job with `document={"name": "nope"}` was refused with
  `WrongDocument` and `never_ran`; `vw_create_layer(..., document=...)` plus
  `vw_revert_last` round-tripped cleanly (8 ms in-app).
- **Vectorworks' own dialogs do not block jobs.** Help > About Vectorworks
  and Tools > Options > Vectorworks Preferences were both open while
  `vw_ping` ran normally underneath (also the Script Errors alert and the
  Object Preferences dialog had blocked on 2026-11-20, and a right-click menu
  on 2026-11-17). So the blockers are system alerts and menu tracking, not
  Vectorworks' layout-manager dialogs. The 15 s claim/cancel path could
  therefore not be provoked live (Michael's right-click menu did not stay
  open either); it is covered by the unit tests only. Side effect found:
  `name of every window` lists those dialogs, so `vw_list_documents`
  reported "About Vectorworks" as a document; both titles are now in
  `documents.HELPER_WINDOWS`.
- **Start screen = one untitled window.** With all documents closed the
  CoreGraphics list shows a single layer-0 window, 1728 x 1002, title `""`;
  no "Vectorworks"/"Home Screen" title at all. `has_document_window` now
  returns False for "normal windows but none titled" when the Screen
  Recording permission is granted (`CGPreflightScreenCaptureAccess`, no
  prompt), None without it (every title is empty then, cannot tell). Live:
  `vw_ping` refused in 60 ms with "No document is open ... (only the start
  screen)", job renamed `.cancelled`, Vectorworks kept running. The AppleScript
  `name of every window` returned an empty name in that state ("No document
  is open" from `vw_list_documents`), consistent.
- **Lightwright round trip.** Exchange was already on for the BL plot;
  `~/Downloads/<BL plot>.xml` (697 KB, header
  TimeStamp 2025-12-08, VWVersion 3120, build 841021) held 398 fixture blocks
  (Device_Type Light 307 / Moving Light 89 / Practical 2; 36 symbol names;
  116 with a Lightwright_ID) where `vw_list_lighting_devices` lists 216
  devices: the export spans more layers (`[VENUE] - LX Rep`, `NNA#18_*`) and
  probably Lighting Devices our census filter skips; not resolved. Dry run,
  then a patch for FOH TRUSS unit 27 (UID 4690.1.1.0.0) Channel -> 998:
  about one second after Michael clicked into the window the drawing read
  998. Vectorworks then **wrote back only an acknowledgement**: the field
  list, `<InstrumentData>` with AppStamp Vectorworks, AutoRot2D true and
  **no fixtures**, the old TimeStamp kept (1,249 bytes). So after a patch
  the snapshot is empty until the next full export (`vw_lightwright_snapshot`
  now says so, `hint`). The inverse patch from `vw_revert_last` landed the
  same way. **The export was stale:** it said channel 999 for unit 27 while
  the drawing said 901, so the journaled inverse restored 999; set back to
  901 with `vw_set_lighting_device_fields`. Since then the patch tool reads
  the drawing's current values for the touched fixtures (one
  `list_lighting_devices` job per position, matched by Unit Number) and
  journals those (`inverse_from: live`), falling back to the export's values
  with a warning; and it copies the full export to `~/.vwmcp/lightwright/`
  before overwriting (`backup` in the result).

## Live findings 2026-11-25 (night pass on VW 2027 32.1.1 and VW 2026 31.7; test documents only)

Unattended session (Michael away until morning). Both apps running, each
with one throwaway document (`test_mcp.vwx` on 2026, `test_mcp 2027.vwx` on
2027, later a converted copy `mcp_truss_2027_v2027.vwx`). Every write was
reverted; both censuses ended at their baselines.

- **Bridge upgrade in place works on 2027 too.** 2027 still ran bridge
  0.1.0; `vwmcp install-plugin --vw-version 2027 --home ~/.vwmcp-2027` then
  one job with `importlib.reload(vwmcp.vwmcp_bridge)` → 0.2.0, later 0.2.1,
  no restart. The checked `vs` behaves the same: `ColorIndexToRGB((1000,
  2000, 3000))` → `VSArgumentError`, no window.
- **Two Vectorworks versions at once: windows are owned by the full app
  name** (`kCGWindowOwnerName` "Vectorworks 2026" / "Vectorworks 2027").
  Matching only "Vectorworks" made the 2027 server capture the 2026 window.
  Fixed in `screenshot.py`.
- **A plug-in object created by a job is not painted on 2027** until
  `vs.ResetObject` runs on it in a *later* job. The geometry is there at the
  end of the creating job (children: a rectangle, three type-24 objects, a
  group for a Stage Deck; `GetBBox` is still (0,0)-(0,0) inside that job,
  `object_extents` in the follow-up job is right), Fit To Objects uses its
  extent, but the canvas shows nothing; `ReDrawAll` alone in a later job
  does not help, window occlusion is irrelevant. Bridge 0.2.1 calls
  `ReDrawAll` after every job that carries a document pin, and every
  creating write runs `refresh_objects` (ResetObject on new type-86
  objects + ReDrawAll) as a follow-up job (`app.refresh_objects`, hooked
  into `_journal`). Verified: decks painted immediately, with 2026 in front.
- **Library files must match the app version.** `BuildResourceListN(16,
  path)` on 2027 returns 0 names for the 2026 `F34.vwx` (72 MB, real file),
  wherever it sits (app folder, 2027 user library, `BuildResourceListN2`
  with either flag, `BuildResourceList2(16, 14, ...)`); the same call lists
  148 symbols from a 2027 library file. Truss libraries are Resource
  Manager downloads (not in `defaultContent.db`, 645 entries, all
  `FileOnLineFlag` 1); 2027 has none on disk. A copy of F34.vwx was left
  in `~/Library/Application Support/Vectorworks/2027/Libraries/
  Entertainment/Rigging/Truss/Global Truss/` (unused; delete or keep).
- **Opening an older file in 2027** (`open POSIX file` on a copy of the 2026
  test doc) converts it silently into an unsaved document named
  `<name>_v2027.vwx` in a new tab, 20-30 s, no dialog. `vw_open_document`
  (new) does this and reports `converted`.
- **Document tabs:** with two tabs, `name of every window whose visible is
  true` lists only the front tab. All windows: the front tab visible, the
  other tab and the helper windows ("", "Vectorworks", "Window") invisible,
  and the front document listed twice. `vw_list_documents` now lists every
  window and keeps invisible ones only when named `*.vwx`.
- **`SetClPenFore(name, colourIndex)`** is right (vs-notes 2026-11-20) but
  the Keystone table types the parameter COLOR, so bridge 0.2.0 refused it
  ("must be one tuple"). The live docstring is `vs.SetClPenFore(className,
  color)`. The checker now accepts a single number for COLOR when one
  argument is left per parameter; loose r, g, b stay refused.
- **A refused job is not rolled back.** The refused class-standard job had
  already run `NameClass` 17 times; the classes stayed. `apply_class_attrs`
  is now all-or-nothing.
- **`NameClass("Soft Goods")` makes "Soft Goods-2"** once the Soft Goods
  plug-in has been used: `GetObject("Soft Goods")` is then a record format
  (type 47) and Vectorworks does not let a class share the name. The
  bundled standard's class is now "Scenery-Soft Goods" and
  `apply_class_attrs` fails (rolling back) when the created name differs
  from the requested one.
- **Nested symbols come with an import.** "Dead Hang 1 Ton Lights" brought
  "Hoist Machine Hook" and "Hoist Machine Hook Collar" (in a "Symbol Parts"
  folder); the revert deleted only the main symbol. `import_resource` now
  diffs the symbol definitions and returns `also`, journaled as resource
  ops after the main one (parents before parts). The empty "Symbol Parts"
  folder stays behind (type 92, harmless).
- **Plug-ins create their own classes** and nothing reverts them: Stage
  Deck → NonPlot, NonPlot-Loci; hoist → Rigging-Hoist, Rigging-Hoist-Hoist
  Color-Lights, Rigging-Chain Link; lighting device → Lighting-Incandescent.
- **Title block on 2027:** the four data records (Title Block Sheet Data,
  Project Data, Revision Data, Title Block Border) are attached only after
  the creating job ends; "Sheet Number" auto-fills with the sheet layer's
  name. `vw_create_sheet` now writes the fields in a follow-up job when the
  first attempt finds no records. Object variable 1003 = scale still works.
- **MVR check on a fresh 2027 document:** no "Fixture ID" field on the
  Lighting Device record (the BL 2026 plot has one); the check
  reports it as skipped. `no_gdtf`, `unpatched`, `no_position` as on 2026.
- **"Fit To Objects" fits the selection** when something is selected.
- **Read-only `vw_exec_python` probes are revert barriers** (by design): a
  view fit by raw Python costs an extra `vw_revert_last` call later.
- **Tiny floating windows** (four 32 x 27 px and one 723 x 17 px, level 3)
  showed up in `in_front` during a 2026 job; ignored below 50 px now.
- **Verified on 2027 with no code change:** stage decks (centers, sizes),
  steps, ramp, platform, soft goods (path consumed, pleats + pipe drawn),
  hoists (`BrxHoist` from "Dead Hang 1 Ton Lights": 20 ft hook = 6096 mm,
  1000 kg, 57.76 lb with chain), lighting devices via `library_path` +
  Convert to Instrument (unit/channel/purpose), hookup import dry run +
  apply + revert, class standard (18 classes, revert deletes 18),
  screenshot mapping (pixel (912, 140) → x −0.01 in on a 1200 px capture),
  truss run (3 pieces linked, position, 57.15 kg), tower (base plate +
  3 + spindle, 374.25 in), truss path U with two F34C21 corners and
  `fit="center"` (gaps 49.8 / 35.8 / 49.8 in split to both ends).
- **Verified on 2026:** tower and `fit="center"` (first live run of both).
- **Saving.** `vs.VSave(name)` saves a *saved view* ("Saves the current
  view"), not the document: two stray saved views (type 49) were made and
  deleted again. `vs.SaveActiveDocument()` with no argument raised the
  Script Errors alert on 2026 ("Invalid number of parameters to the
  callback function. : index = 0 name=strParam": it takes one string,
  untested, and it has no docstring so the checker could not refuse it);
  that alert then blocked 2026 for the rest of the night (left for Michael
  to click, as promised). `vs.DoMenuTextByName("Save", 0)` on a saved
  document is silent and writes the file (2027, mtime and size changed);
  `vw_save_document` does only that and refuses never-saved documents.
- **Error Output.** The alert's "Refer to the file Error Output" means
  `~/Library/Application Support/Vectorworks/<year>/Error Output`, which
  holds the VectorScript error line and the Python traceback.
  `vw_screenshot` now returns its tail as `error_output` next to the alert
  (`in_front`). The alert sat at window level 8 this time (level 0 on
  2026-11-20); it is recognized by its size and title at any level.
- **New lifecycle tools, live on 2026 (before the alert) and 2027:** layer
  rename via `SetName(layerHandle, name)` + `GetLName` read-back,
  `RenameClass`, `DelObject(layerHandle)` (deletes the layer's objects
  with it), `DelClass`, `HRotate(h, (cx, cy), angle)` (revert turns back),
  `HDuplicate(h, dx, dy)` (keeps plug-in parameters; the copy is a new
  object with its own uuid), all reverted cleanly; censuses at baseline.
- Files left behind on purpose: `~/Documents/mcp_truss_2027.vwx` (a copy of
  the 2026 test doc) and the unsaved converted tab
  `mcp_truss_2027_v2027.vwx` in Vectorworks 2027 (close without saving).
- **398 vs 216 (BL plot, read in a converted 2027 copy, 390 MB,
  opened in 3.8 s):** a deep walk of every layer (FInLayer/NextObj,
  into groups) finds 398 Lighting Devices; `ForEachObject("(PON='Lighting
  Device')")` finds 216. The other 182 sit on **referenced layers** (names
  `NNA#18_1 ELECTRIC`, `NNA#18_Lights`, `NNA#17_[SET] SECTION` ...: the
  `NNA#<n>_` prefix is Vectorworks' naming for layers of a referenced
  file), which `ForEachObject` does not walk. Lightwright's export counts
  them. Our census is the document's own devices; a referenced-layer count
  would need the walk (cheap enough here: one job).
- **"Fixture ID" is gone in 2027:** the Lighting Device record of the
  converted BL plot has no "Fixture ID" field either (2026 had it);
  `vw_mvr_check` reports the check as skipped. MVR summary on 2027 for the
  same plot: 214 no_gdtf, 2 gdtf_unlinked, 106 unpatched, 34 address_shared,
  6 address_overlap, 44 no_position, 81 position_without_object, 8
  symbol_without_3d (same numbers as 2026 apart from Fixture ID).

## Live findings 2026-11-27 (Windows, 2027 German)

- Vectorworks 2027 32.1.0, German, Windows 11: `GDTF Fixture Type ID` and
  `GDTF Fixture Custom ID` are "0" on all 247 GDTF devices while `GDTF Fixture
  Mode` (e.g. "Mode 1 - Standard 16 bit.Robin Forte") and `Num Channels` (54)
  are set. `vw_mvr_check` therefore skips `gdtf_unlinked` for such a document,
  but only when some device with a GDTF name also has a fixture mode: a plot
  where every name is typed in and no mode is chosen keeps the check.
- The document has no `Fixture ID` field, only `FixtureID`, which holds the
  fixture type name (as on the BL plot).
- `ForEachObject` with criteria and a direct `FLayer/FInLayer/NextObj` walk
  both return the same 273 devices, including ones on invisible layers.

## ConnectCAD schematic inventory (live 2026-12-08, VW 2026 Update 7)

- A copy of the shipped Sample Worksheets drawing returned 19 devices,
  145 profile sockets and 3 circuits through the typed tool and the checked
  bridge. Socket UUIDs matched across two reads of the open copy. The first
  read left the edited indicator clear and produced no Script Errors alert. A
  separate blank drawing returned empty device and circuit lists. The smoke
  launcher initially stopped on the sample window title's
  ` - FINGERPRINTED FILE` suffix. After the launcher recognized the suffix,
  the operator reran it and confirmed both drawings stayed unedited.
- Literal `PON='Device'` and `PON='Circuit'` criteria find placed schematic
  objects. Get a device's direct profile members with
  `GetCustomObjectProfileGroup`, `FInGroup` and `NextObj`, keeping only PIOs
  with parametric record name `Socket`.
- The Circuit record provides source and destination device and socket names
  through `Src_Dev_Name`, `Src_Skt_Name`, `Dst_Dev_Name` and `Dst_Skt_Name`.
  All six recorded endpoint pairs appeared in the sample socket inventory.
  Duplicate device names, trailing spaces and a blank circuit number were
  preserved. The internal endpoint ID fields were blank in this sample.
  The bridge's safety table blocks `CC_GetCircuitSource` and
  `CC_GetCircuitDest`, so the inventory reads the records directly.

## ConnectCAD placement and circuit attachment (live 2026-12-08, VW 2026 Update 7)

- On a saved blank scratch drawing, `vw_import_resource` imported
  `Basic Device` from the shipped `Defaults/ConnectCAD/Device/Devices.vwx`
  plus its dependent label. The placed device census stayed empty until
  `vw_insert_symbol` inserted it as a type-86 `Device` plug-in object.
  Its profile contained zero sockets. The first journal revert deleted the
  placed object and preserved the definition. The second removed the two
  imported definitions. Importing into a drawing missing the source classes
  displayed a class-visibility notice that paused the bridge job until OK
  was clicked. `Basic Distributor` and `Basic Lighting Device` also placed as
  native devices with zero profile sockets in this probe.
- The native Distribution Amplifier tool created two devices, each with
  `IN`, `OUT 1` and `OUT 2`. The native Connect tool attached
  `VDA1 / OUT 1` to `VDA2 / IN`. Moving VDA2 down two inches through
  Object Info rerouted the visible line to the new input position. The
  inventory retained the circuit UUID and the same endpoints. Both internal
  endpoint ID strings were empty on this attached circuit, and both socket
  circuit-count fields read `1`. The saved native control is
  `ConnectCAD Placement Probe.vwx` in the local probe evidence folder.
- On a separate copy, `CC_CircuitFromShape` created a Circuit from a
  polyline drawn between two unused sockets. Both internal endpoint IDs
  returned `<not connected>`. Writing endpoint names, nudging the selected
  circuit in both directions and resetting it left both IDs at that value
  and left both socket circuit-count fields blank, even though the endpoint
  names read back. A subsequent scripted MoveObjs call changed the candidate's
  bounding box while the native circuit's box stayed put, so that scripted
  move was inconclusive as an attachment test. Keep endpoint-name readback
  and actual attachment as separate acceptance checks.
- The native `Make Connections from List` command ran on the installed
  2026 Update 7 build. I created a static four-row worksheet through the
  bridge using the shipped Current Layer Circuit Report's first three header
  rows and one literal data row. In row 4, columns 1, 3, 4, 10, 11, 18 and 19
  held `MCP-002`, `???`, `1`, `VDA2`, `OUT 1`, `VDA1` and `IN`.
  I chose the worksheet in Vectorworks' Select Worksheet dialog. The command
  created one new attached arrow circuit alongside the native polyline
  control. The new circuit had the expected direction, blank internal IDs
  and both socket circuit counts set to `1`. Moving VDA2 up six inches in
  Object Info moved the new circuit's source-side bound up six inches and left
  its other bound fixed. Both endpoints and the new circuit's UUID stayed the
  same. Opening a fresh copy of the saved worksheet control returned both
  circuits. The worksheet circuit retained its UUID, endpoint names and both
  socket counts. On this copy and on the preceding probe copy,
  `vw_open_document` reported an invalid window index after opening. A
  separate `vw_document_info` confirmed the expected absolute path before
  any further bridge calls. The saved worksheet control is
  `ConnectCAD Scripted Circuit Probe.vwx`.
- Both drawings, raw results and probe scripts are under
  `~/Library/Application Support/vwmcp-connectcad/placement.LcdJQ5/`.
  [Scripting reference](https://www.vectorworks.co.jp/develop/ScriptReference/Pages/ConnectCAD.html)
  [Native circuit tool](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Creating_circuits.htm)
  [Worksheet command](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Creating_circuits_from_a_worksheet.htm)

### Worksheet probe replay

- The saved results contain a native polyline and a worksheet-created arrow
  with a circuit count of `1` at each end. The shape-conversion result had
  the requested endpoint names, blank counts, and `<not connected>` at both
  ends. A replay that held the circuit number constant still rejected that
  shape result. Changing each count and each internal ID field in isolation
  also failed the attachment check. These were offline controls using the
  saved responses. A fresh live negative should use the same circuit number
  and otherwise pass the caller's verification.
- The probe used a static 4-by-22 worksheet with the three header rows from
  the shipped Current Layer Circuit Report and one literal data row. It
  confirmed the circuit number and names through displayed cell readback.
  Worksheet UUID lookup, rename, full literal round-trip, and creation in a
  drawing without the original report still require live checks.
- The published 2026 SDK ConnectCAD headers expose electrical connection
  notifications and text links. Neither interface documents creation of a
  schematic circuit between two existing sockets.
  [ConnectCAD SDK support](https://github.com/VectorworksDeveloper/SDKExamples/blob/master/VectorworksSDK/SDK2026/SDKLib/Include/Interfaces/VectorWorks/Extension/IConnectCADSupport.h)
  [ConnectCAD text link SDK support](https://github.com/VectorworksDeveloper/SDKExamples/blob/master/VectorworksSDK/SDK2026/SDKLib/Include/Interfaces/VectorWorks/Extension/IConnectCADTextLinkSupport.h)

### Worksheet resource and cell controls (live on macOS 31.7.0 build 879357)

- After relaunch, Quick Search listed MCP Run Job as absent from the active
  workspace. The saved Design Suite (User Folder) workspace exposed it under
  Tools. The automatic trigger from the agent shell still ended in a
  confirmed unclaimed cancellation. Queuing a single path-guarded job and
  invoking MCP Run Job in the app returned the job result on the same scratch
  drawing.
- `CreateWS` returned a type-18 resource. `SetName` preserved its UUID. After
  Save, Close and Open, all 14 stored and displayed values matched the
  previous readout. `DelObject` then made both the exact worksheet name and
  UUID unresolvable. The job saw `CheckedVS`, both tables, and checked
  wrappers for `CreateWS`, `SetWSCellFormula`, `SetName` and `DelObject`.
- `VDA2`, `OUT 1`, `IN`, `A-B_1`, `Réseau`, boundary spaces, newline and
  tab values, and test strings of 63 and 255 identical letters read back as
  entered. `0012` stored and displayed `12`. `1E2` stored `100` and displayed
  `1.000e+02`. `=1+1` stored the formula and displayed `2`. This checks cell
  storage only. Native worksheet lookup still needs its own controls for
  normalization, numeric text, and unusual characters.
- A second scratch drawing had no Current Layer Circuit Report resource.
  The tool rebuilt the following static 4-by-22 sheet there. Each row below
  preserves empty cells with a separator. All 88 cells returned the entered
  text as both the stored formula and displayed string. All four rows were
  ordinary rows, and the full original Circuit record census matched before
  staging and after reopening the saved scratch drawing.

  ```text
  Cable|||||Source||||||||Destination||||||||
  Number|Cable|Signal|Circuits|Est. Length|Room|Rack|U|Slot|Device Name|Socket_Name|Adapter|Connector|Room|Rack|U|Slot|Device Name|Socket_Name|Adapter|Connector|Route
  Number|Cable|Signal|Circuits|Est. Length|Src_Room|Src_Rack|Src_RackU|Src_Slot|Src_Dev_Name|Src_Skt_Name|Src_Adapter|Src_Skt_Conn|Dst_Room|Dst_Rack|Dst_RackU|Dst_Slot|Dst_Dev_Name|Dst_Skt_Name|Dst_Adapter|Dst_Skt_Conn|Route
  MCP-003||???|1||||||VDA2|OUT 1|||||||VDA1|IN|||
  ```

- Select Worksheet listed the static resource. With the picker open,
  Computer Use exposed the dialog and worksheet name. The underlying
  window's full URL and active layer were unavailable. Two saved copies with
  the same title and worksheet were simultaneously open. The modal Window
  menu listed both titles and both worksheet labels without a full path or
  stable document identifier. The in-app full-path guard rejected the
  duplicate before resource lookup. Both picker checks ended with Cancel.
- A follow-up moved each same-title copy into a separate native window
  with Window > Undock Current Document. The front window exposed its
  exact file URL before each picker opened. The in-app check confirmed
  the active layer and rejected the other copy by full path. The two
  pickers had identical accessibility trees. The Window menu showed
  identical disabled entries, and the modal screenshot contained only
  the picker. Both attempts ended with Cancel. The before and after
  circuit censuses and worksheet identities matched, and the saved
  fixture hashes were identical. The drawing's identity remained
  unavailable during the picker.
- The ordinary design layer returned object variable 154 as `1`.
  `GetPref(6756)` returned false there and true during native Edit Group,
  while `ActLayer()` kept reporting the underlying design layer. An
  invisible design-layer duplicate (visibility `-1`) and a grouped duplicate
  remained visible to `(PON='Circuit')`, `(ALL)`, and the expanded
  `((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)` census. Their direct parents
  had types `31` and `11` respectively. The expanded scan captured all
  three Circuit records in the test. The initial guard refuses referenced
  layers and viewport objects pending coverage controls in those contexts.
  [Criteria and selectors](https://www.vectorworks.co.jp/develop/ScriptReference/Appendix/appendix.html)
  [Referenced-layer API](https://www.vectorworks.co.jp/develop/ScriptReference/Pages/Layers.html#IsLayerReferenced)
- A viewport-annotation circuit was absent from `(PON='Circuit')` and
  present in the expanded circuit scan and annotation group. Its layer
  was unavailable to the expanded census. The guarded job refused to
  establish a complete census for that drawing.
  [Viewport annotation API](https://www.vectorworks.co.jp/develop/ScriptReference/Pages/ObjectsGroups.html)
- Both the saved native polyline and worksheet arrow passed the live
  attachment predicate. A fresh shape-derived circuit used the arrow's
  same number, signal, layer and endpoint names. All original Circuit
  records were unchanged. The shape's internal endpoint IDs were blank
  after reset. Both socket circuit counts stayed blank, so the predicate
  refused it. Native Undo removed that shape-derived circuit and restored
  the exact pre-shape census. This verifies Undo for the shape control.
  Worksheet-command Undo and a destination move through Object Info
  remain unverified.
- Two tracked scratch runs created a temporary worksheet, verified the
  full readback, renamed it and persisted matching owned and terminal
  receipts. Guarded cleanup removed the sheet by its exact identities.
  The later run also checked the current SQLite reservation under a
  transaction during each writer call and used a one-time execution
  claim. The bundled Python reported SQLite `3.34.0`.

### Native Run Script handoff (live on macOS 31.7.0 build 879357)

- A checked job renamed the static worksheet in one of two byte-identical
  scratch drawings. Both copies retained the same worksheet UUID. The
  actual Select Worksheet dropdown showed only the fresh name on the
  intended drawing and only the old name on the same-title control.
  The same fresh name also appeared after activating a different layer
  in its own drawing. The dropdown distinguished the files. Layer
  identity required an in-app check.
- A small Python file run through Tools > Plug-ins > Run Script checked
  the saved path, active layer, edit context, worksheet identity, all
  worksheet cells, and the original Circuit records. It called
  `DoMenuTextByName("Make Connections from List", 0)` from that same
  Vectorworks script context. The script refused the wrong layer and the
  same-title wrong file before opening the picker. On the correct layer
  of a drawing with two design layers, it recorded the checked context,
  opened the expected picker, and returned after dismissal. The circuit
  census contained exactly one added circuit, `MCP-003`, attached at
  both ends on `Design Layer-1`. Every original record matched.
  [Running scripts](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/Scripts/Running_scripts.htm)
  [DoMenuTextByName](https://github.com/Vectorworks/developer-scripting/blob/main/Function%20Reference/Functions/DoMenuTextByName.md)
- The successful import changed the worksheet from 4 by 22 to 4 by 23
  and inserted a leftmost `Check` column. The data row said
  `* circuit not on drawing` even though the new circuit was present and
  attached. The staged matrix establishes readiness before import. The
  complete circuit census establishes the result after import.
- In a separate scratch copy, native Undo immediately after a direct
  worksheet import restored the full original Circuit census and all
  88 stored and displayed worksheet cells. The worksheet kept its UUID
  and the name it held immediately before import. An Undo attempted
  after bridge reads did not remove the circuit on the earlier control.
  The immediate Undo control ran without an intervening job or edit.
- A single read through the automatic macOS trigger from the agent
  session, with the exact scratch file open and no picker, timed out
  unclaimed. Its AppleScript process remained pending and returned no
  diagnostic before termination. The in-app Tools > MCP Run Job
  command continued to claim guarded reads.

### Public ConnectCAD workflow (live on macOS 31.7.0 build 879357)

- The stdio MCP tool staged one worksheet on a saved scratch drawing.
  Repeating the same stage after the client lost its first reply returned
  the existing stage. A separate MCP session authorized the native script.
  Its invocation receipt was readable while the picker was open and
  matched the saved drawing, active layer, and exact worksheet.
- Selecting that worksheet created one attached circuit from
  `VDA2 / OUT 1` to `VDA1 / IN`. The verify tool checked that every original
  circuit record matched the authorization census. A separate MCP server
  replayed verification and returned the same circuit UUID.
- The cleanup tool removed the exact worksheet. Saving, closing, and
  reopening the drawing preserved the original circuit and the added
  circuit with its verified UUID. The worksheet UUID and resource name
  were both absent. This run used `VWMCP_TRIGGER=manual` and the in-app
  Tools > MCP Run Job command.
- An independent scratch control admitted the ordinary VDA pair, then
  refused a native `Device-External` created by Vectorworks. A hidden
  second design layer held a Device whose recorded name was set to
  `VDA2`, `vda2`, and ` VDA2 ` in separate checks. The expanded scan
  found it and the guard refused all three. A grouped Device with a
  `vda2` name also blocked staging. These controls did not invoke the
  native picker. The circuit census still contained the original circuit.
- On another disposable drawing, the original design layer's UUID survived
  a rename and resolved back to the same layer handle. A replacement layer
  resolved under the original display name with a different UUID. The public
  cleanup action refused that layer, then removed the owned worksheet after
  the original layer was restored. The original circuit remained in place.
- A fresh stage and cleanup succeeded through the menu bridge with
  operation-specific preparation receipts enabled. Both receipts named
  their exact drawing and bridge job. The server retired both queue
  protection markers after settlement. A repeat run with the preparation
  job ID pinned in SQLite confirmed the same results and matched each
  preparation revision to its subsequent bound revision.

### ConnectCAD fork pilot on Vectorworks 2026 Update 7

- The packaged stdio server read a disposable copy of a real AV drawing.
  It returned 39 devices, 345 sockets, and 99 circuits. Ten viewports caused
  the current write census to refuse the drawing. All 99 circuit records
  had blank internal endpoint IDs. Exactly 195 of 198 endpoint references
  resolved to one literal Device and Socket pair. Ten IO sockets each
  appeared on both an incoming and an outgoing circuit with uniquely
  resolved endpoints. These counts came from read jobs.
- In a separate control drawing, both previously unused sockets and the
  literal worksheet row carried `HDMI`. The native command added one
  attached HDMI circuit and preserved the full original circuit record.
  The new record had one circuit at each socket and both internal endpoint
  IDs blank. Saving and reopening returned the same circuit UUID, both
  endpoint names, and the same signal.
  [Creating circuits from a worksheet](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Creating_circuits_from_a_worksheet.htm)
- In a copy of the shipped sample, Object Info **Save as Symbol** created a
  reusable Device resource. In a fresh drawing, `vw_list_library` found
  the exact symbol. `vw_import_resource` and `vw_insert_symbol` placed a
  native Device with the original make and model. All four socket names,
  directions, signal values, and connectors matched the library device.
  [Placing a device symbol](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Placing_a_basic_device_or_device_symbol.htm)
- The packaged `vw_trace_connectcad_signal` followed two recorded circuits
  in the real drawing copy. An independent packaged inventory read selected
  the control by matching the incoming destination and outgoing source to
  the same uniquely resolved IO socket. The trace returned those circuits
  at hops one and two, stopped at the receiving Device's separate routing
  boundary, and reported `truncated=false`. The result describes recorded
  connectivity and does not establish routing inside that Device.
- The HDMI pilot's extracted MCPB exposed 65 tools over actual stdio. The
  following public workflow controls ran on macOS Vectorworks 2026 Update 7
  (`31, 7, 0, 1, 879357`) with the manual **MCP Run Job** trigger.
- The HDMI MCPB was installed and enabled in Claude Desktop. A direct MCP
  stdio check from the installed runtime listed the tools and reproduced
  the full drawing inventory baseline. The Claude chat check was blocked
  by the usage limit before tool execution.
- The explicit `signal="HDMI"` control used two library Generic Devices with
  14 sockets and one original, natively attached `LINE` circuit. Public stage
  and authorize calls produced the exact worksheet selected in the native
  picker. While the picker was open, its invocation identity explicitly
  matched `HDMI`. Verification returned one added HDMI circuit UUID; an
  independent server replay returned the same UUID. Cleanup removed only
  the exact owned worksheet. After Save, Close and Open, the full Circuit
  census was 2 against the original 1, the original record was identical,
  the new UUID was stable, and both worksheet name and UUID were absent.
- A separate default-signal control omitted the public `signal` argument on
  an unused VDA socket pair. Stage, authorize, verify, independent replay
  and cleanup all returned `???`. Save, Close and Open again preserved the
  full census increase from 1 to 2, the identical original record, and the
  added circuit UUID. Both owned worksheet identities were absent.
- The HDMI package repeat read the disposable real AV drawing copy:
  39 Devices, 345 sockets and 99 circuits. It traced two legs through the
  same uniquely resolved IO socket with `truncated=false`. Public staging
  on the active design layer refused the viewport census before creating
  a stage. All four original source hashes were unchanged, and the real
  drawing copy remained byte-identical to its source.
- A separate presentation copy had oversized Circuit labels with a 1-inch
  schematic grid against imported 4 mm socket spacing. Native font-size
  changes alone did not fix them. Layer scale 1:1 with Scale Text off,
  native Arrow-to-Polyline changes on both Circuits, ConnectCAD Settings
  grid X/Y at 4 mm, and **Tools > Utilities > Reset All Plug-Ins** corrected
  the display; four native objects were fitted. Save, Close and Open
  preserved that copy's full post-adjustment records, both attached HDMI
  and LINE circuits, and the HDMI UUID; the owned worksheet was absent.
  The original verified demo and real drawing copy were unchanged. This
  presentation check is separate from the original-record preservation
  controls above. [Grid and scale guidance](https://app-help.vectorworks.net/2026/eng/VW2026_Guide/ConnectCAD/Getting_started_with_ConnectCAD.htm)

### Public LINE workflow (2026-12-10)

- On macOS Vectorworks 2026 Update 7 (31.7.0, build 879357), the public
  `signal="LINE"` workflow staged and authorized a worksheet for an unused
  OUT-to-IN pair in a disposable drawing. The selected worksheet and the
  invocation receipt matched the authorization before OK. The operator
  observed the picker dismiss after submission.
- The extracted MCPB verified one added LINE Circuit. An independent wheel
  server replay of verification for the same submission returned the same
  circuit UUID. Cleanup removed the staging worksheet. After Save, Close,
  and Open, the Circuit census went from two original records to three.
  Both original records were identical. The added circuit kept its UUID,
  LINE signal, and exact device and socket endpoints. Its record showed one
  attachment at each end and both internal endpoint IDs blank. The staging
  worksheet was absent by name and UUID, and the original worksheet was
  preserved.
- In a separate control drawing, requesting HDMI on LINE sockets was refused
  before creating a worksheet. Changing only the destination signal from
  LINE to HDMI after staging caused authorization to refuse. Cleanup removed
  the owned worksheet and preserved the original worksheet and circuit records.

### ConnectCAD model profile traversal (macOS 31.7.0, build 879357)

- In a disposable drawing, `FInGroup` / `NextObj` and shallow
  `ForEachObjectInList(callback, 0, 0, first)` agreed in order. Independent
  memberships gave counts of 6, 7, 7 and 8 as the probe added a direct group,
  a rectangle inside that group, and a direct rectangle. Direct members
  resolved back to the profile as their parent. Both profile walks start
  from separately read first members.
- The expanded walk reached the Devices. Model Socket UUIDs resolved in their
  owners' direct profiles. The generated Sockets in the expanded walk had
  distinct UUIDs and Device parents. Regeneration changed generated UUIDs
  while the model UUIDs persisted through reopen. These drawing observations
  precede qualification of the rebuilt writer.

### ConnectCAD staging rebuild (2026-12-18)

- On macOS Vectorworks 2026 Update 7 (31.7.0, build 879357), disposable
  drawings had separate manual submit and Cancel runs for each of `???`,
  `HDMI` and `LINE`. The test controller ran the returned script through
  **Tools > Plug-ins > Run Script**. With the staged worksheet selected
  in **Make Connections from List**, the operator clicked **OK** or
  **Cancel**. Bridge jobs and Apple Events stayed idle until the picker
  closed.
- After each submit, wheel verification and MCPB replay agreed on one
  new Circuit UUID. The two original Circuit records matched the
  baseline. The new record had the requested signal, exact Device and
  Socket endpoints, one attachment at each end and blank internal
  endpoint IDs. The worksheet grew from 4 × 22 to 4 × 23 and its new
  `Check` column said `* circuit not on drawing` despite the attachment.
  Each Cancel returned `no_change` with no new UUID or Circuit change.
  After cleanup and Save, Close and Open, the Circuit records and UUIDs
  still matched verification. The worksheet was absent by name and UUID,
  and the stage files were gone.
- The launcher refused before opening the picker for a same-title wrong
  file, replaced layer, changed Socket signal, edited worksheet cell or
  missing owned worksheet. Those attempts preserved the observed
  preconditions. A consumed script, a script from a retired stage and a
  launcher with a mismatched plug-in runtime identity also refused.
  The runtime mismatch used the same Vectorworks build.
- After Cancel, separate circuit-number and socket-occupancy edits kept
  the Circuit UUIDs but produced `drift`. Cleanup refused until the
  drawing was restored and freshly verified. An injected read failure
  during verification replay returned `unresolved`. An injected
  in-process interruption left the stage at `checking` and returned
  `uncertain`. Both blocked cleanup until fresh verification recovered
  the same attached UUID. These replay controls exercised in-process
  faults.
- The expanded census found a viewport-annotation Circuit missed by the
  ordinary query and resolved it by UUID. `NumLayers` matched the walk
  across two design layers and one sheet layer. A referenced layer was
  counted and caused refusal. The measured nonempty profile walks shared
  the same group head, and an independent profile count using `NumObj`
  remains unestablished.
- The hidden and grouped Device controls refused both exact and
  case-and-whitespace-normalized name collisions. Sampled External Device,
  adapter and custom panel records established refusal cases only.
  Their native alias lookup rules remain unestablished.
