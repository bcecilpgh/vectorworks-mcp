"""`vwmcp doctor`: check the install without touching Vectorworks.

Everything here is file and process inspection. It never sends an Apple
Event or a job, so it is safe to run at any time, even while Vectorworks is
launching or showing a dialog. What it cannot check (the "MCP Run Job" menu
command and the macOS Automation permission) needs a live `vw_ping`.
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import time
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from vwmcp import app, cc_state, config, install, queue_guard
from vwmcp.client import DEFAULT_ROOT

STALE_RESULT_AGE = 60 * 60  # results nobody collected (server timed out / died)
STALE_JOB_AGE = 10 * 60  # jobs far older than any server timeout
_STALE_FILES = (
    ("results", (".json",), STALE_RESULT_AGE),
    ("jobs", (".json", ".tmp"), STALE_JOB_AGE),
    ("jobs", (".cancelled",), STALE_JOB_AGE),
    ("lib", (".py",), 7 * 86400),
)


@dataclass
class Check:
    name: str
    ok: bool | None  # None = could not check here
    detail: str
    fix: str = ""

    @property
    def mark(self) -> str:
        return {True: "ok  ", False: "FAIL", None: "skip"}[self.ok]


def claude_desktop_config(home: Path, platform: str = sys.platform, environ=os.environ) -> Path:
    if platform == "win32":
        return Path(environ.get("APPDATA", home / "AppData/Roaming")) / "Claude/claude_desktop_config.json"
    return home / "Library/Application Support/Claude/claude_desktop_config.json"


def _configured_versions(home: Path, platform: str, environ) -> set[str]:
    """VWMCP_VW_VERSION values set on server entries in the Claude configs."""
    out = set()
    for path in (claude_desktop_config(home, platform, environ), home / ".claude.json"):
        try:
            config_data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        servers = config_data.get("mcpServers") if isinstance(config_data, dict) else None
        if not isinstance(servers, dict):
            continue
        for entry in servers.values():
            env = entry.get("env") if isinstance(entry, dict) else None
            version = env.get("VWMCP_VW_VERSION") if isinstance(env, dict) else None
            if isinstance(version, str) and version:
                out.add(version)
    return out


def check_version_choice(
    vw_version: str, environ=os.environ, apps: Path = Path("/Applications"), configured: set[str] = frozenset()
) -> Check:
    """With several Vectorworks versions installed, the version must be explicit:
    in this process' env or on a server entry in the Claude configs."""
    found = config.installed_versions(apps)
    explicit = environ.get("VWMCP_VW_VERSION") or environ.get("VWMCP_APP") or vw_version in configured
    if len(found) > 1 and not explicit:
        return Check(
            "version", False,
            f"Vectorworks {', '.join(found)} are installed and nothing says which one this server is for "
            f"(assuming {vw_version})",
            "Set VWMCP_VW_VERSION in the matching server configuration.",
        )
    if vw_version not in found and found:
        return Check("version", None, f"Vectorworks {vw_version} is not in /Applications (installed: {', '.join(found)})")
    return Check("version", True, f"Vectorworks {vw_version}" + (" (only version installed)" if len(found) == 1 else ""))


def _target(home: Path, vw_version: str, platform: str, environ) -> Path:
    appdata = Path(environ.get("APPDATA", home / "AppData/Roaming"))
    return install.plugin_dir(vw_version, platform=platform, home=home, appdata=appdata)


def check_bridge(
    home: Path, vw_version: str, platform: str, root: Path | None = None,
    *, environ=os.environ, target: Path | None = None,
) -> Check:
    default = home / ".vwmcp"
    expected_home = default if root is None else root
    fix = install.repair_action(expected_home, vw_version)
    try:
        folder = target if target is not None else _target(home, vw_version, platform, environ)
    except SystemExit as e:
        return Check("bridge", None, str(e))
    try:
        if platform == "darwin":
            folder = install._mac_target(folder)
            setting = folder / install.HOME_FILE
            try:
                present, _, bridge_root = queue_guard.setting(setting, default)
            except queue_guard.QueueError as exc:
                return Check(
                    "bridge", False, f"Cannot select the installed bridge home at {setting}: {exc}",
                    f"Correct {setting} manually. Use a regular UTF-8 file containing the matching "
                    "absolute bridge home, then restart Vectorworks.",
                )
            expected, _ = install.home_bytes(expected_home)
            queue_guard.require_current(bridge_root)
            queue_guard.require_current(expected)
            reader = cc_state.runtime_file
        else:
            setting = folder / install.HOME_FILE
            present = setting.exists()
            bridge_root = Path(setting.read_text(encoding="utf-8").strip()).expanduser() if present else default
            expected = Path(expected_home).expanduser()
            reader = Path.read_bytes

        try:
            source = reader(folder / install.BRIDGE_FILE)
        except FileNotFoundError:
            return Check("bridge", False, f"not installed at {folder}", fix)
        version = re.search(rb'^BRIDGE_VERSION\s*=\s*"([^"]+)"', source, re.M)
        found = version[1].decode("utf-8", errors="replace") if version else "unknown"
        if found != app.EXPECTED_BRIDGE_VERSION:
            return Check("bridge", False, f"{found} installed, server expects {app.EXPECTED_BRIDGE_VERSION}", fix)

        if platform == "darwin":
            for name, required in install.packaged_files(platform).items():
                try:
                    actual = source if name == install.BRIDGE_FILE else reader(folder / name)
                except FileNotFoundError:
                    return Check("bridge", False, f"{found} at {folder}, but {name} is missing", fix)
                if actual != required:
                    return Check("bridge", False, f"{found} at {folder}, but {name} is outdated or has changed", fix)
        else:
            for name in app.BRIDGE_TABLES:
                try:
                    actual = (folder / name).read_text(encoding="utf-8")
                except FileNotFoundError:
                    return Check("bridge", False, f"{found} at {folder}, but {name} (vs.* check table) is missing", fix)
                if actual != app.bundled_data(name):
                    return Check("bridge", False, f"{found} at {folder}, but {name} is outdated", fix)

        if root is not None and bridge_root != expected:
            return Check("bridge", False, f"{found} at {folder} runs jobs from {bridge_root}, but this server uses {expected}", fix)
        menu = folder.parent / install.MENU_COMMAND_FILE
        menu_present = install._regular_entry(menu) is not None if platform == "darwin" else menu.exists()
        if not menu_present:
            return Check("bridge", False, f"{found} at {folder}, but no '{install.MENU_COMMAND_FILE}' in {folder.parent}", fix)
        return Check("bridge", True, f"{found} at {folder}" + (f", jobs from {bridge_root}" if present else ""))
    except (OSError, RuntimeError, UnicodeError) as exc:
        return Check("bridge", False, str(exc), fix)


def find_server(servers: dict, vw_version: str) -> tuple[str, dict] | None:
    """The mcpServers entry for this Vectorworks version: one whose env sets
    VWMCP_VW_VERSION to it, else (for the default version) the entry named
    'vectorworks' without a version in its env."""
    for name, entry in servers.items():
        env = (entry or {}).get("env") or {}
        if env.get("VWMCP_VW_VERSION") == vw_version:
            return name, entry
    entry = servers.get("vectorworks")
    if entry and vw_version == "2026" and not (entry.get("env") or {}).get("VWMCP_VW_VERSION"):
        return "vectorworks", entry
    return None


def _server_entry(path: Path, vw_version: str) -> tuple[bool | None, str]:
    """(ok, detail) for the Claude config file's server entry for vw_version."""
    if not path.exists():
        return None, f"no config at {path}"
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return False, f"cannot read {path}: {e}"
    servers = cfg.get("mcpServers", {}) if isinstance(cfg, dict) else None
    if not isinstance(servers, dict) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("env") or {}, dict)
        for entry in servers.values()
    ):
        return False, f"invalid MCP server configuration at {path}"
    found = find_server(servers, vw_version)
    if not found:
        return False, f"no server for Vectorworks {vw_version} in {path}"
    name, entry = found
    command = entry.get("command", "")
    args = entry.get("args", [])
    if not isinstance(command, str) or not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        return False, f"'{name}': invalid command or arguments in {path}"
    if command and not Path(command).is_absolute():
        return True, f"'{name}': command {command!r} (not an absolute path; Claude Desktop needs one)"
    if command and not Path(command).exists():
        return False, f"'{name}': command {command!r} does not exist"
    return True, f"'{name}': {command} {' '.join(args)}".strip()


def check_claude_desktop(home: Path, platform: str, vw_version: str = config.VW_VERSION, environ=os.environ) -> Check:
    ok, detail = _server_entry(claude_desktop_config(home, platform, environ), vw_version)
    return Check("claude_desktop", ok, detail, "" if ok else "See docs/claude-config.md for matched fork setup.")


def check_claude_code(home: Path, vw_version: str = config.VW_VERSION) -> Check:
    ok, detail = _server_entry(home / ".claude.json", vw_version)
    if ok is None:
        detail = "Claude Code not set up (no ~/.claude.json)"
    name = "vectorworks" if vw_version == "2026" else f"vectorworks-{vw_version}"
    return Check("claude_code", ok, detail, "" if ok else
                 f"Configure {name} with the matched fork wheel and job home. See docs/claude-config.md.")

def check_vectorworks(uptime: float | None, app_name: str, platform: str) -> Check:
    if platform != "darwin":
        return Check("vectorworks", None, "process check only implemented on macOS")
    if uptime is None:
        return Check("vectorworks", False, f"{app_name} is not running", "Open Vectorworks with a document")
    if uptime < 30:
        return Check("vectorworks", False, f"{app_name} launched {uptime:.0f}s ago; requests wait until 30s", "Wait a moment")
    return Check("vectorworks", True, f"{app_name} running for {uptime / 60:.0f} min")


def _older_than(folder: Path, pattern: str, age: float, now: float, *, mac: bool) -> list[Path]:
    try:
        if mac:
            if not stat.S_ISDIR(folder.lstat().st_mode):
                raise install.RepairError(f"Expected a real runtime directory at {folder}")
            paths = [path for path in folder.iterdir() if path.match(pattern)]
        else:
            paths = folder.glob(pattern)
    except FileNotFoundError:
        return []
    stale = []
    for path in paths:
        try:
            info = path.lstat() if mac else path.stat()
            if mac and not stat.S_ISREG(info.st_mode):
                continue
            if now - info.st_mtime > age:
                stale.append(path)
        except FileNotFoundError:
            continue
    return stale


def _stale_counts(results: int, jobs: int, cancelled: int, libs: int) -> str:
    return f"{results} stale results, {jobs} stale jobs, {cancelled} cancelled jobs, {libs} stale libraries"


def _missing_runtime(root: Path) -> Check:
    return Check("runtime", True, f"{root} not created yet (first request creates it)")


def _runtime(root: Path, now: float, fix: bool, *, mac: bool) -> Check:
    if not root.exists():
        return _missing_runtime(root)
    stale = [
        [path for suffix in suffixes for path in _older_than(root / name, f"*{suffix}", age, now, mac=mac)]
        for name, suffixes, age in _STALE_FILES
    ]
    if not any(stale):
        return Check("runtime", True, f"{root} clean")
    counts = _stale_counts(*map(len, stale))
    if fix:
        for group in stale:
            for path in group:
                path.unlink(missing_ok=True)
        return Check("runtime", True, f"removed {counts}")
    return Check("runtime", True, f"{counts} in {root}", "Run Doctor repair after draining outstanding work.")


def _directory_entries(home_fd, directory: Path):
    """Inspect names relative to the observed home without following queue links."""
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(cc_state._directory(home_fd, directory.name))
        except FileNotFoundError:
            return [], False
        before = cc_state._signature(os.fstat(fd))
        entries = []
        for name in os.listdir(fd):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            entries.append((name, info))
        cc_state._directory_entry(home_fd, directory.name, fd)
        return entries, before != cc_state._signature(os.fstat(fd))


def _queue_activity(parent, root: Path, now: float):
    # As in require_idle, only cancelled jobs and published results are terminal.
    kinds = {"jobs": {".json": "queued job", ".running": "running job",
                      ".tmp": "unfinished job", ".cancelled": None},
             "results": {".tmp": "unfinished result", ".json": None}}
    activity = Counter()
    observed = {}
    changed = False
    for name, suffixes in kinds.items():
        folder = root / name
        try:
            entries, moved = _directory_entries(parent, folder)
        except (OSError, cc_state.StateError) as exc:
            raise install.RepairError(f"Cannot inspect queue directory {folder}: {exc}") from exc
        changed |= moved
        observed[name] = entries
        for leaf, info in entries:
            suffix = Path(leaf).suffix
            if suffix not in suffixes or not stat.S_ISREG(info.st_mode):
                raise install.RepairError(f"Unexpected or unsafe queue entry: {folder / leaf}")
            if label := suffixes[suffix]:
                activity[label] += 1
    observed["lib"], _ = _directory_entries(parent, root / "lib")
    stale = tuple(
        sum(leaf.endswith(suffixes) and stat.S_ISREG(info.st_mode) and now - info.st_mtime > age
            for leaf, info in observed[name])
        for name, suffixes, age in _STALE_FILES
    )
    return activity, stale, changed


def _stage_activity(parent, root: Path) -> tuple[int, int]:
    storage = root / cc_state._ROOT
    with ExitStack() as stack:
        try:
            fd = stack.enter_context(cc_state._directory(parent, storage.name, 0o700))
        except FileNotFoundError:
            return 0, 0
        members = cc_state._membership(fd)
        active = 0
        for sid, identity in members.items():
            with cc_state._directory(fd, sid, 0o700) as stage:
                opened = os.fstat(stage)
                cc_state._require(cc_state._identity(opened) == identity, "ConnectCAD stage directory changed")
                observed = cc_state._read_stage(storage, stage, sid, allow_empty=True)
                cc_state._directory_entry(fd, sid, stage, 0o700)
                cc_state._require(cc_state._signature(os.fstat(stage)) == cc_state._signature(opened),
                                  "ConnectCAD stage changed while checking")
                active += observed is not None
        cc_state._directory_entry(parent, storage.name, fd, 0o700)
        cc_state._require(cc_state._membership(fd) == members, "ConnectCAD stage membership changed")
    return active, len(members) - active


def _mac_home_failure(root: Path, exc: Exception) -> Check:
    return Check(
        "runtime", False, f"Cannot inspect the canonical ConnectCAD server home {root}: {exc}",
        "Set VWMCP_HOME to the exact absolute path of the matching bridge home, using its "
        "on-disk spelling and no symbolic links, then restart this server.",
    )


def _mac_runtime(root: Path, now: float) -> Check:
    root = Path(root)
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(cc_state._home(root))
        except FileNotFoundError:
            return _missing_runtime(root)
        except (OSError, cc_state.StateError) as exc:
            return _mac_home_failure(root, exc)

        try:
            os.stat("connectcad-stages", dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return Check("runtime", False, f"Bridge home contains legacy ConnectCAD state: {root / 'connectcad-stages'}")

        activity, stale, changed = _queue_activity(parent, root, now)
        try:
            active, empty = _stage_activity(parent, root)
        except (OSError, cc_state.StateError) as exc:
            return Check("runtime", False, f"Cannot inspect ConnectCAD stage storage {root / cc_state._ROOT}: {exc}")

    details = [f"{count} {label}{'s' if count != 1 else ''}" for label, count in activity.items()]
    if changed:
        details.append("queue changed during inspection")
    if active:
        details.append(f"{active} active ConnectCAD stage{'s' if active != 1 else ''}")
    if empty:
        details.append(f"{empty} empty ConnectCAD stage director{'ies' if empty != 1 else 'y'}")
    if any(stale):
        details.append(_stale_counts(*stale))
    if not details:
        return Check("runtime", True, f"{root} clean")
    fix = "Run Doctor repair after draining outstanding work." if empty or any(stale) else ""
    return Check("runtime", True, f"{', '.join(details)} in {root}", fix)


def check_runtime(root: Path, now: float, fix: bool, platform: str = sys.platform) -> Check:
    if platform == "darwin" and fix:
        return Check("runtime", False, "Mac runtime repair requires the matching Doctor context.")
    try:
        if platform == "darwin":
            return _mac_runtime(root, now)
        return _runtime(root, now, fix, mac=False)
    except (OSError, install.RepairError, cc_state.StateError) as exc:
        return Check("runtime", False, str(exc))


def _prune(operation: install.Repair, now: float) -> Check:
    result = _runtime(operation.selected, now, True, mac=operation.platform == "darwin")
    if operation.empty_stages:
        for sid in operation.empty_stages:
            cc_state.remove_empty(operation.stage_root, sid)
        count = len(operation.empty_stages)
        removed = f"removed {count} empty ConnectCAD stage director{'ies' if count != 1 else 'y'}"
        result.detail = f"{result.detail}; {removed}" if result.detail.startswith("removed ") else removed
    return result


def check_log(root: Path, now: float) -> Check:
    log = root / "vwmcp.log"
    if not log.exists():
        return Check("log", True, "no errors logged")
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return Check("log", False, str(exc))
    recent = [ln for ln in lines[-200:] if _log_age(ln, now) < 24 * 3600]
    if not recent:
        return Check("log", True, "no errors in the last 24 h")
    return Check("log", True, f"{len(recent)} errors in the last 24 h; last: {recent[-1]}")


def _log_age(line: str, now: float) -> float:
    try:
        stamp = time.mktime(time.strptime(line[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return float("inf")
    return now - stamp


def _diagnose(
    home, root, vw_version, platform, app_name, uptime, now, apps, environ,
    *, target=None, runtime=None,
) -> list[Check]:
    if app_name is None:
        app_name = environ.get("VWMCP_APP", f"Vectorworks {vw_version}")
    if uptime is None:
        if platform == "darwin":
            from vwmcp.trigger import mac_app_uptime
            uptime = lambda: mac_app_uptime(app_name)  # noqa: E731
        else:
            uptime = lambda: None  # noqa: E731
    if runtime is None:
        runtime = check_runtime(root, now, False, platform)
    log = check_log(root, now) if runtime.ok else Check("log", None, "Runtime home could not be checked")
    return [
        check_version_choice(vw_version, environ, apps, _configured_versions(home, platform, environ)),
        check_bridge(home, vw_version, platform, root, environ=environ, target=target),
        check_claude_desktop(home, platform, vw_version, environ),
        check_claude_code(home, vw_version),
        check_vectorworks(uptime(), app_name, platform),
        runtime,
        log,
    ]


def _repair_checks(home, root, vw_version, platform, app_name, uptime, now, apps, environ,
                   *, install_bridge: bool):
    args = (home, root, vw_version, platform, app_name, uptime, now, apps, environ)
    if platform == "darwin":
        try:
            with cc_state._home(root):
                pass
        except FileNotFoundError:
            pass
        except (OSError, cc_state.StateError) as exc:
            return _diagnose(*args, runtime=_mac_home_failure(root, exc)), None

    try:
        target = _target(home, vw_version, platform, environ)
    except SystemExit:
        return _diagnose(*args, runtime=check_runtime(root, now, True, platform)), None

    default = home / ".vwmcp"
    try:
        with install.repair(target, root, default, platform) as operation:
            if not install_bridge:
                return _diagnose(*args, target=operation.target, runtime=_prune(operation, now)), None
            checks = _diagnose(*args, target=operation.target)
            pruned = _prune(operation, now)
            installed = None
            if any(c.name == "bridge" and c.ok is False for c in checks):
                installed = install._install_locked(operation)
            verified = _diagnose(*args, target=operation.target)
            if installed is not None:
                bridge = next(c for c in verified if c.name == "bridge")
                if bridge.ok is not True:
                    raise install.RepairError(f"Possible partial install: {bridge.detail}. Repair and restart before use.")
            if platform == "darwin" and pruned.detail.startswith("removed "):
                runtime = next(c for c in verified if c.name == "runtime")
                runtime.detail += f"; {pruned.detail}"
            return verified, installed
    except install.RepairError as exc:
        checks = _diagnose(*args, target=target)
        bridge = next(c for c in checks if c.name == "bridge")
        checks.append(Check("repair", False, str(exc), bridge.fix or install.repair_action(root, vw_version)))
        return checks, None


def run_checks(
    home: Path | None = None,
    root: Path = DEFAULT_ROOT,
    vw_version: str = config.VW_VERSION,
    platform: str = sys.platform,
    app_name: str | None = None,
    uptime: Callable[[], float | None] | None = None,
    now: float | None = None,
    fix: bool = False,
    apps: Path = Path("/Applications"),
    environ=os.environ,
) -> list[Check]:
    home = home or Path.home()
    root = Path(root)
    now = time.time() if now is None else now
    args = (home, root, vw_version, platform, app_name, uptime, now, apps, environ)
    return _repair_checks(*args, install_bridge=False)[0] if fix else _diagnose(*args)


def fix_and_check(
    root: Path,
    *,
    home: Path | None = None,
    vw_version: str = config.VW_VERSION,
    platform: str = sys.platform,
    app_name: str | None = None,
    uptime: Callable[[], float | None] | None = None,
    now: float | None = None,
    apps: Path = Path("/Applications"),
    environ=os.environ,
) -> tuple[list[Check], str | None]:
    return _repair_checks(home or Path.home(), Path(root), vw_version, platform, app_name,
                          uptime, time.time() if now is None else now, apps, environ, install_bridge=True)


def format_report(checks: list[Check]) -> str:
    lines = [f"vwmcp {app.EXPECTED_BRIDGE_VERSION} doctor"]
    for c in checks:
        lines.append(f"  {c.mark} {c.name:15} {c.detail}")
        if c.fix and c.ok is not True:
            lines.append(f"       fix: {c.fix}")
        elif c.fix:
            lines.append(f"       {c.fix}")
    lines.append(
        "Not checked here: whether 'MCP Run Job' is in a menu, and the macOS Automation "
        "permission. Ask Claude to ping Vectorworks to test those."
    )
    return "\n".join(lines)
