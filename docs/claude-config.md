# Claude configuration

The macOS installer registers the qualified local wheel for both clients.
Supply its absolute path in `VWMCP_SOURCE` and the independently captured
digest in `VWMCP_WHEEL_SHA256`. Give each qualified wheel digest its own
absolute path even when two builds have the same filename. Keep the wheel
at that path. Keep both clients stopped through setup. If setup fails,
keep both clients stopped and preserve the current configuration files.
Compare them with the matching backups if available, and merge any
independent edits before restoring the configuration and bridge that match
the retained build. Restart the clients after recovery.
[Wheel setup](../README.md#1-run-setup-with-the-matching-wheel)

For manual registration, use the same wheel, Vectorworks version and
canonical bridge home as the installer. The examples use placeholders
for the wheel and home paths. Restart both clients after an upgrade.

## Claude Desktop

Edit `~/Library/Application Support/Claude/claude_desktop_config.json`
(Windows: `%APPDATA%\Claude\claude_desktop_config.json`) and add a
`vectorworks` entry under `mcpServers`:

```json
{
  "mcpServers": {
    "vectorworks": {
      "command": "/opt/homebrew/bin/uvx",
      "args": ["--from", "/absolute/path/to/<wheel-sha256>/vwmcp-<version>-py3-none-any.whl", "vwmcp"],
      "env": {
        "VWMCP_VW_VERSION": "2026",
        "VWMCP_HOME": "/absolute/path/to/bridge-home"
      }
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
claude mcp add --scope user vectorworks \
  -e VWMCP_VW_VERSION=2026 -e VWMCP_HOME=/absolute/path/to/bridge-home \
  -- uvx --from "/absolute/path/to/<wheel-sha256>/vwmcp-<version>-py3-none-any.whl" vwmcp
```

Or in a project's `.mcp.json`:

```json
{
  "mcpServers": {
    "vectorworks": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/<wheel-sha256>/vwmcp-<version>-py3-none-any.whl", "vwmcp"],
      "env": {
        "VWMCP_VW_VERSION": "2026",
        "VWMCP_HOME": "/absolute/path/to/bridge-home"
      }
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
a genuinely absent file selects the default `~/.vwmcp`. An invalid or
unreadable file on macOS blocks claims until the setting is repaired.

## ConnectCAD bridge home

Use one canonical absolute bridge home across the packaged MCPB or stdio
server, CLI, installer, menu bridge and generated launcher. The MCPB uses
the default `${HOME}/.vwmcp`. Configure every participant explicitly for
a private alternate home and check the packaged command with that
environment. Keep competing and older builds off the home. Restart
Vectorworks after changing the bridge or its home setting. Use
`VWMCP_TOOLS_OFF=connectcad` and restart the MCP session to hide the group.

### Upgrade and rollback

1. Close the picker and stop servers, triggers, Doctor, the menu bridge and
   other writers. Before any recovery call, make a private offline snapshot
   outside the working home. Include the untouched old database and sidecars,
   queued and temporary jobs, results including stale and protected files,
   protection markers, scripts and settings. Compare paths and byte hashes to
   the quiescent source. Stop if any evidence is missing or changing.
2. In the original drawing and layer, use the generating build and home to
   reconcile issued work, settle jobs and finish every active stage. Keep
   the earlier snapshot intact. Quiesce that build again, verify picker
   closure and queue and stage inactivity, then archive the settled state
   separately. If ownership or results remain uncertain, stop the cutover
   and reserve the home for that build. The earlier HDMI build cannot read
   explicit `LINE` history. Keep the LINE-aware generating build and terminal
   LINE evidence together.
3. Disable old clients and launchers. Keep archived legacy files outside
   service and preserve unrelated data. The new macOS pair refuses an
   accessible or unreadable `connectcad-stages` directory before queue
   housekeeping, publication or claims. After the offline drain, point all
   participants at the same clean home and install the matching bridge
   and server together. Restart before use.
4. To roll back, first close the picker, settle the new queue and stages,
   and privately preserve their evidence. Restore the matching earlier
   bridge, server and home as a set, then restart Vectorworks and clients.

### Stage and verify

Use a saved, top-level drawing and one matching unused OUT-to-IN pair.
In manual mode, trigger each waiting bridge job using **Tools > MCP Run Job**.

1. Call `vw_stage_connectcad_circuit` with the saved path and Device and
   socket UUIDs. Keep the ready result's `stage_id`, `picker_script` and
   `worksheet_name`.
2. With the queue idle, open the exact script through **Tools > Plug-ins >
   Run Script**. Confirm the exact worksheet selection before **OK**.
   Cancel whenever it differs or cannot be confirmed. Keep jobs, claims
   and Apple Events idle until the picker is closed.
3. After dismissal call `action="verify"` with the same `stage_id`.
   Report any verified Circuit after a reported Cancel and preserve it.
4. Call `action="cleanup"` when eligible. Check for `cleaned`. Worksheet
   cleanup preserves Circuits.

If a stage remains unresolved, check local status and inspect the drawing.
Find the reserved name `MCP ConnectCAD <stage_id>` in Resource Manager and
require matching drawing and recorded worksheet identity for cleanup.
After manual drawing resolution and quiescence, retain stuck stage files
in a private offline archive. At idle, `vw_doctor(fix=True)` can repair the
matching installation and retire verified empty stage folders. Correct disk
or home setting failures before retrying a repair. A malformed or unreadable
setting must be repaired before the menu can safely claim a job. Restart
Vectorworks after installation or a corrected home setting.
[Full workflow and verdicts](../README.md#create-one-connectcad-circuit)

## Two Vectorworks versions side by side

One server process serves one Vectorworks. To keep using 2026 while trying
2027, register a second server with its own version and folder:

```bash
VWMCP_SOURCE="/absolute/path/to/<wheel-sha256>/vwmcp-<version>-py3-none-any.whl" \
  VWMCP_WHEEL_SHA256="<qualified SHA-256>" VW_VERSION=2027 bash scripts/install-macos.sh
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
environment and use the same wheel registered for that server.

## Claude Desktop extension bundle (.mcpb)

`scripts/build-mcpb.py` writes `dist/vectorworks-mcp-<version>.mcpb`: a zip
with `manifest.json` (MCP Bundle spec 0.4, server type `uv`), the server
source, the bridge, `pyproject.toml` and `uv.lock`. Claude Desktop runs
`uv run --directory <bundle> mcpb_main.py`, so the user needs neither Python
nor a config edit; `user_config.vw_version` becomes `VWMCP_VW_VERSION` and
`VWMCP_HOME` is `~/.vwmcp`. The tools list in the manifest is generated from
the registered tools. `--validate` runs the official schema check
(`npx -y @anthropic-ai/mcpb validate`). Use the qualified fork bundle for
the matching digest and complete cutover before setup. With the bridge
idle, `vw_doctor(fix=True)` puts the matching bridge in the Vectorworks
Plug-ins folder. Restart Vectorworks afterwards.
