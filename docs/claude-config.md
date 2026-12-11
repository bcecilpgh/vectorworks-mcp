# Claude configuration

The installer does this for you. To do it by hand:

## Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`
(Windows: `%APPDATA%\Claude\claude_desktop_config.json`) and add a
`vectorworks` entry under `mcpServers`:

```json
{
  "mcpServers": {
    "vectorworks": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["--from", "git+https://github.com/giorgiomoroder/vectorworks-mcp", "vwmcp"]
    }
  }
}
```

Use the full path to `uvx` (`which uvx` in Terminal); Claude Desktop doesn't
see your shell's PATH. Common locations: `/opt/homebrew/bin/uvx` (Homebrew),
`~/.local/bin/uvx` (uv installer; write it out as `/Users/<you>/.local/bin/uvx`).
Restart Claude Desktop afterwards.

## Claude Code

```bash
claude mcp add --scope user vectorworks -- uvx --from git+https://github.com/giorgiomoroder/vectorworks-mcp vwmcp
```

Or in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "vectorworks": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/giorgiomoroder/vectorworks-mcp", "vwmcp"]
    }
  }
}
```

## From a local checkout

Replace the `uvx` command with:

```json
"command": "uv",
"args": ["run", "--project", "/path/to/vectorworks-mcp", "vwmcp"]
```

## Environment variables

Set these in the server's `env` block if you need them:

| Variable | Default | Meaning |
|---|---|---|
| `VWMCP_TOOLS_OFF` | (none) | Hide tool groups, comma-separated: `spotlight` (lighting devices, positions, paperwork), `stage` (truss, decks, steps), `plan` (geometry export, render, duplicate layer, vertices), `drawing` (class standard, sheets), `connectcad` (schematic inventory, recorded signal tracing, circuit staging and stage actions). Example: `spotlight,stage` |
| `VWMCP_VW_VERSION` | the single installed version, else `2026` | Vectorworks version: app name, user Plug-ins and Libraries folders. Set it explicitly when several versions are installed (`vwmcp doctor` checks) |
| `VWMCP_APP` | `Vectorworks <version>` | Application name AppleScript talks to (override only if yours is renamed) |
| `VWMCP_TRIGGER` | `automatic` | Set to `manual` to skip Apple Events. While a request is waiting, use **Tools > MCP Run Job** in Vectorworks for each queued job. Claude Desktop exposes this as **Vectorworks job trigger**. |
| `VWMCP_HOME` | `~/.vwmcp` | Job, result, journal, log and private ConnectCAD stage folder |
| `VWMCP_CLAIM_TIMEOUT` | `15` | Seconds to wait for Vectorworks to take a job at all (a dialog or open menu blocks it); then the job is cancelled and never runs |
| `VWMCP_TIMEOUT` | `120` | Seconds to wait for the result once Vectorworks took the job (long inserts and scripts) |
| `VWMCP_MIN_UPTIME` | `30` | Seconds after launch before Claude may send requests |

The bridge in Vectorworks reads `vwmcp_home.txt` next to itself to know
which folder's jobs to run (written by `vwmcp install-plugin --home ...`);
without that file it uses `~/.vwmcp`. The menu command stays the same.

## ConnectCAD bridge home

Before upgrading or rolling back, reconcile issued bridge jobs and pickers
with the build that generated them and the same bridge home. Stop competing
servers and triggers, and keep older Doctor processes off that home. From
the original drawing and layer, settle all issued jobs, confirm every
picker is closed, reconcile its observed outcome, and finish every active
stage as `cleaned` or `not_staged`. Quiesce the generating build's producers
and recheck that no jobs are queued or running, no stages are active, and
no pickers are open before switching. If you already updated with work
pending or recovery remains unresolved, reserve that home for the
generating build until settlement. Preserve the original attempt, launcher,
and receipts. Recovery never resubmits a picker automatically.

The HDMI baseline rejects explicit `LINE` records even in terminal history.
It can stage new work after all active LINE stages are drained because its
active-stage lookup skips `cleaned` and `not_staged` records. Preserve
terminal LINE records and evidence, and keep a LINE-aware build for later
status or history lookup. Keep pre-HDMI builds out of active LINE recovery
because they lack the HDMI baseline's signal validation.

Circuit staging accepts `signal="HDMI"` or `signal="LINE"` explicitly and
defaults to `???`. Both unused OUT-to-IN sockets must exactly match the
requested signal. The tool leaves socket signals and connectors unchanged.
Use a saved drawing on the pinned active design layer in top-level editing
context, on macOS Vectorworks 2026 Update 7 (build 879357). Generic and VideoDA
Devices are supported; referenced layers, viewports, External devices and
unclassified plug-in objects remain refused anywhere in the drawing.
On December 10, 2026, the public LINE workflow verified the same attached
circuit through the extracted MCPB and an independent wheel server. The
circuit persisted after save and reopen. [LINE native verification details](vs-notes.md#public-line-workflow-2026-12-10)

New stages persist their immutable requested signal. Only a legacy missing
key means `???`; explicit null, empty or unsupported values are invalid.
Before opening the picker, get the expected launch ID and authorized
revision from the exact launcher's final literal `_run_native_picker(...)`
call or by reading the `authorized` stage row in read-only mode, matching
the stage ID and retained attempt ID. Check the launcher filename against
the expected launch ID. Use the invoking receipt only for comparison.
Confirm no bridge jobs are queued or running and keep exclusive control of
Vectorworks from launch through dismissal. Open the exact authorized
`picker_script` with **Tools > Plug-ins > Run Script**.
Keep the bridge idle until dismissal, with no bridge calls or job claims.
Before **OK**, confirm the exact worksheet selection and the private receipt
at `picker_receipt`. Require version `1` and state `invoking`. Match
`launch_id` and `revision` to the pre-launch values. Match the stage ID,
saved document name and path, layer name and UUID, and worksheet name and
UUID to the authorization. Require the same explicit `signal` if the
authorization includes it. For a legacy absent-key stage, require that
both omit `signal` and use `???`. Cancel if any check fails or cannot be
completed. Retain the original attempt ID and verify the observed outcome
after dismissal.

Before enabling circuit writes, stop older MCP servers and `vwmcp doctor`
processes using the same `VWMCP_HOME`. Every server and Doctor using that home
must recognize ConnectCAD's protected-job markers so recovery can retain
in-flight jobs and their results.

Use `VWMCP_TOOLS_OFF=connectcad` to stop offering the group in new sessions.
For recovery, enable the group in a session of the generating build with
the original home and Vectorworks target. A concurrent rollback needs its
own configured home and a separate Vectorworks instance with a bridge
verified to serve that home.
[ConnectCAD workflow](../README.md#create-one-connectcad-circuit)

## Two Vectorworks versions side by side

One server process serves one Vectorworks. To keep using 2026 while trying
2027, register a second server with its own version and folder:

```bash
VW_VERSION=2027 bash scripts/install-macos.sh
```

That installs the bridge into the 2027 user Plug-ins folder (pointing at
`~/.vwmcp-2027`) and adds a `vectorworks-2027` server to Claude Desktop and
Claude Code with `VWMCP_VW_VERSION=2027` and `VWMCP_HOME=~/.vwmcp-2027`.
Create the "MCP Run Job" menu command in the 2027 workspace too (or let
Vectorworks' migration copy it: it lives in the user Plug-ins folder as
`MCP Run Job.vsm`). Each app only ever runs its own server's jobs, and each
server has its own journal, so `vw_revert_last` can't cross over. In Claude,
tools appear twice, prefixed by server name; say which version you mean.
`vwmcp doctor` checks one server at a time: run it with that server's
environment (`VWMCP_VW_VERSION=2027 VWMCP_HOME=~/.vwmcp-2027 vwmcp doctor`).

## Claude Desktop extension bundle (.mcpb)

`scripts/build-mcpb.py` writes `dist/vectorworks-mcp-<version>.mcpb`: a zip
with `manifest.json` (MCP Bundle spec 0.4, server type `uv`), the server
source, the bridge, `pyproject.toml` and `uv.lock`. Claude Desktop runs
`uv run --directory <bundle> mcpb_main.py`, so the user needs neither Python
nor a config edit; `user_config.vw_version` becomes `VWMCP_VW_VERSION` and
`VWMCP_HOME` is `~/.vwmcp`. The tools list in the manifest is generated from
the registered tools. `--validate` runs the official schema check
(`npx -y @anthropic-ai/mcpb validate`). The bridge is not part of the bundle
install: `vw_doctor(fix=True)` puts it into the Vectorworks Plug-ins folder.
