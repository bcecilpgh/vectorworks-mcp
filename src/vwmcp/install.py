"""Install the in-app bridge into a Vectorworks user Plug-ins folder."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import unicodedata
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from vwmcp import app, cc_state, config, queue_guard

MENU_SCRIPT = "from vwmcp import vwmcp_bridge\nvwmcp_bridge.run_pending()\n"
MENU_SCRIPT_LISTEN = "from vwmcp import vwmcp_bridge; vwmcp_bridge.listen()\n"
LISTEN_STEP = (
    "Windows has no automatic trigger: create a second menu command 'MCP Listen' once "
    "(Tools > Plug-ins > Plug-in Manager > New > Command, Language: Python) with:\n\n"
    + MENU_SCRIPT_LISTEN
    + "\nAdd it to a menu like 'MCP Run Job'. While its window is open, Claude's requests run "
    "on their own; click Stop to edit the drawing yourself."
)
LISTEN_INSTALLED_STEP = (
    "Windows has no automatic trigger: add 'MCP Listen' (under Scripts) to a menu next to "
    "'MCP Run Job' (Tools > Workspaces > Edit Current Workspace > Menus; standard workspaces "
    "are read-only, duplicate yours first). While its window is open, Claude's requests run "
    "on their own; click Stop to edit the drawing yourself. The window must be open before "
    "a request is sent."
)
LISTEN_COMMAND_FILE = "MCP Listen.vsm"
HOME_FILE = "vwmcp_home.txt"  # read by the bridge: which folder's jobs to run
MENU_COMMAND_FILE = "MCP Run Job.vsm"
MENU_STEP = (
    "If 'MCP Run Job' is not in a menu yet: Tools > Workspaces > Edit Current Workspace > "
    "Menus, drag it (under Miscellaneous) into Tools, OK. If it is missing from that list, "
    "restart Vectorworks once."
)


def bundled_menu_command() -> Path | None:
    """The prebuilt 'MCP Run Job' menu command (.vsm) shipped in the package
    (src/vwmcp/menu/). Vectorworks can't make .vsm files from text, but a
    copy works in any user Plug-ins folder."""
    path = Path(__file__).resolve().parent / "menu" / MENU_COMMAND_FILE
    return path if path.is_file() else None


def bundled_listen_command() -> Path | None:
    """The prebuilt 'MCP Listen' menu command (.vsm), Windows only."""
    path = Path(__file__).resolve().parent / "menu" / LISTEN_COMMAND_FILE
    return path if path.is_file() else None


def plugin_dir(
    vw_version: str = config.VW_VERSION,
    platform: str = sys.platform,
    home: Path | None = None,
    appdata: Path | None = None,
) -> Path:
    if platform == "darwin":
        home = home or Path.home()
        base = home / "Library/Application Support/Vectorworks"
    elif platform == "win32":
        appdata = appdata or Path(os.environ["APPDATA"])
        base = appdata / "Nemetschek/Vectorworks"
    else:
        raise SystemExit(f"Vectorworks does not run on {platform}")
    return base / vw_version / "Plug-ins" / "vwmcp"


BRIDGE_FILE = "vwmcp_bridge.py"
HELPERS = ("queue_guard.py", "cc_state.py", "cc_drawing.py", "cc_runtime.py")
PACKAGE_FILES = ("__init__.py", *HELPERS, *app.BRIDGE_TABLES, BRIDGE_FILE)
RESTART = "Quit and reopen Vectorworks to load the matching bridge."


class RepairError(RuntimeError):
    """A repair was refused or could not finish safely."""


@dataclass(frozen=True)
class Repair:
    target: Path
    selected: Path | None
    platform: str
    fresh: bool = False
    setting_payload: bytes | None = None
    stage_root: Path | None = None
    empty_stages: tuple[str, ...] = ()


def repair_action(home: Path | str, year: str) -> str:
    return (f"Drain jobs and ConnectCAD stages, then use vw_doctor(fix=True) on the matching "
            f"Vectorworks {year} server with VWMCP_HOME={str(home)!r}. {RESTART}")


def home_bytes(home: Path | str) -> tuple[Path, bytes]:
    """Validate raw input with the embedded setting parser before writing anything."""
    try:
        raw = (os.fspath(home) + "\n").encode("utf-8")
        selected = queue_guard.parse_home(raw)
        payload = (str(selected) + "\n").encode("utf-8")
        if queue_guard.parse_home(payload) != selected:
            raise queue_guard.QueueError("Queue home setting does not round-trip")
    except (UnicodeError, ValueError, queue_guard.QueueError) as exc:
        raise RepairError(f"Invalid bridge home: {exc}") from exc
    return selected, payload


def _exact_home(path: Path) -> Path:
    """Find the on-disk spelling of an already resolved home and its existing parents."""
    exact = Path("/")
    for index, name in enumerate(path.parts[1:], start=1):
        candidate = exact / name
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return exact.joinpath(*path.parts[index:])
        if name in os.listdir(exact):
            exact = candidate
            continue
        for entry in exact.iterdir():
            if os.path.samestat(entry.lstat(), info):
                exact = entry
                break
        else:
            raise RepairError(f"Cannot verify the directory name at {candidate}")
    return exact


def _require_exact_home(selected: Path) -> None:
    exact = _exact_home(selected)
    if exact != selected:
        raise RepairError(f"Noncanonical bridge home {selected}. Use {exact}")


def _regular_entry(path: Path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RepairError(f"Expected a regular, non-link file at {path}")
    return info


def _mac_target(target: Path) -> Path:
    if not target.name:
        raise RepairError(f"Expected a bridge directory below the filesystem root: {target}")
    parent = queue_guard._canonical_home(target.absolute().parent)
    resolved = parent / target.name
    try:
        directory = resolved.lstat()
    except FileNotFoundError:
        return resolved
    if not stat.S_ISDIR(directory.st_mode):
        raise RepairError(f"Expected a real bridge directory at {resolved}")
    return resolved

def _bridge_snapshot(target: Path):
    path = target / BRIDGE_FILE
    info = _regular_entry(path)
    if info is not None:
        cc_state.runtime_file(path)
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    return None


def _empty_stages(stack: ExitStack, home: Path):
    path = home / cc_state._ROOT
    try:
        path.lstat()
    except FileNotFoundError:
        return None, ()
    root = stack.enter_context(cc_state.locked(home, create=False))
    fd = cc_state._locked(root)
    members = cc_state._membership(fd, sync=True)
    for sid, identity in members.items():
        with cc_state._directory(fd, sid, 0o700) as stage:
            if cc_state._identity(os.fstat(stage)) != identity or os.listdir(stage):
                raise RepairError(f"ConnectCAD stage is active or ambiguous: {root / sid}")
    if cc_state._membership(fd) != members:
        raise RepairError(f"ConnectCAD stage membership changed: {root}")
    return root, tuple(members)


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino


def _ancestors(path: Path):
    return (path, *path.parents)


def _storage_location(path: Path):
    # Use the real ancestor's identity. Treat an unwritten case variant as a
    # potential alias because the directory's name does not exist to stat yet.
    missing = []
    for ancestor in _ancestors(path):
        identity = _identity(ancestor)
        if identity is not None:
            return identity, tuple(reversed(missing))
        missing.append(unicodedata.normalize("NFD", ancestor.name.casefold()))
    raise RepairError(f"Cannot resolve the filesystem containing {path}")


def _reject_overlap(target: Path, homes: list[Path]) -> None:
    protected = {}
    for home in homes:
        for name in (cc_state._ROOT, "connectcad-stages", "jobs", "results", "lib"):
            directory = home / name
            protected[_storage_location(directory)] = directory
    for path in (target, *homes):
        for ancestor in _ancestors(path):
            overlap = protected.get(_storage_location(ancestor))
            if overlap is not None:
                raise RepairError(f"Repair path {path} overlaps protected storage at {overlap}")


@contextmanager
def repair(target: Path, selected: Path, default: Path, platform: str):
    """Exclude producers, menu claims and pickers for the whole Mac repair."""
    if platform != "darwin":
        yield Repair(target, selected, platform)
        return
    try:
        original_target, original_selected, original_default = target, selected, default
        target = _mac_target(original_target)
        selected, payload = home_bytes(original_selected)
        if selected == Path("/"):
            raise RepairError("Bridge home must name a directory below the filesystem root")
        _require_exact_home(selected)
        default, _ = home_bytes(original_default)
        bridge = _bridge_snapshot(target)
        setting_path = target / HOME_FILE
        setting = queue_guard.setting(setting_path, default)
        served = setting[2]
        # The selected spelling takes priority for creation and shared queues.
        homes = list(dict.fromkeys((selected, served)))
        for home in homes:
            queue_guard.require_current(home)
        _reject_overlap(target, homes)
        checked_paths = {path for root in (target, default, *homes) for path in _ancestors(root)}
        existing = {path: identity for path in checked_paths if (identity := _identity(path)) is not None}
        with ExitStack() as stack:
            lock_paths = {}
            home_identities = {}
            for home in homes:
                jobs = home / "jobs"
                jobs.mkdir(parents=True, exist_ok=True)
                info = jobs.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise RepairError(f"Expected a real jobs directory at {jobs}")
                identity = info.st_dev, info.st_ino
                home_identities[home] = identity
                lock_paths.setdefault(identity, home)
            leases = {}
            for identity, home in sorted(lock_paths.items()):
                fd = stack.enter_context(queue_guard.jobs(home, exclusive=True, create=False))
                if fd is None:
                    raise RepairError("Mac repair requires POSIX queue locking")
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != identity:
                    raise RepairError(f"Jobs directory changed before locking: {home}")
                leases[identity] = fd
            if _mac_target(original_target) != target or _bridge_snapshot(target) != bridge:
                raise RepairError(f"Bridge changed before repair: {target}")
            if home_bytes(original_selected)[0] != selected:
                raise RepairError(f"Selected bridge home changed before repair: {selected}")
            if home_bytes(original_default)[0] != default:
                raise RepairError(f"Default bridge home changed before repair: {default}")
            for path, identity in existing.items():
                if _identity(path) != identity:
                    raise RepairError(f"Repair path identity changed before locking: {path}")
            if queue_guard.setting(setting_path, default) != setting:
                raise RepairError(f"Bridge home setting changed before repair: {setting_path}")
            _reject_overlap(target, homes)
            stage_root, empty_stages = None, ()
            for home in homes:
                queue_guard.require_current(home)
                queue_guard.require_idle(home, jobs_fd=leases[home_identities[home]])
            try:
                with cc_state._home(selected) as parent, cc_state._directory(parent, "jobs") as fd:
                    if not os.path.samestat(os.fstat(fd), os.fstat(leases[home_identities[selected]])):
                        raise RepairError("The locked jobs directory has changed")
            except cc_state.StateError as exc:
                _require_exact_home(selected)
                raise RepairError(f"Cannot verify selected jobs directory {selected / 'jobs'}: {exc}") from exc
            for home in lock_paths.values():
                residue = _empty_stages(stack, home)
                if home_identities[home] == home_identities[selected]:
                    stage_root, empty_stages = residue
            for name in PACKAGE_FILES:
                _regular_entry(target / name)
            _regular_entry(target.parent / MENU_COMMAND_FILE)
            selection = payload if setting[0] or selected != default else None
            yield Repair(target, selected, platform, bridge is None, selection, stage_root, empty_stages)
    except RepairError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise RepairError(str(exc)) from exc


def packaged_files(platform: str) -> dict[str, bytes]:
    contents = {"__init__.py": cc_state._checks["_INITIALIZER"]}
    if platform == "darwin":
        package = resources.files("vwmcp")
        contents.update((name, package.joinpath(name).read_bytes()) for name in HELPERS)
    contents.update((name, app.bundled_data_bytes(name)) for name in app.BRIDGE_TABLES)
    contents[BRIDGE_FILE] = app.bundled_bridge_bytes()
    return contents


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, data: bytes) -> None:
    _regular_entry(path)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        _sync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


def _install_locked(
    operation: Repair, *, menu_command: Path | None = None,
    listen_command: Path | None = None,
) -> str:
    target, home, platform = operation.target, operation.selected, operation.platform
    mac = platform == "darwin"
    try:
        files = packaged_files(platform)
        vsm = menu_command if menu_command is not None else bundled_menu_command()
        dest = target.parent / MENU_COMMAND_FILE
        menu_present = _regular_entry(dest) is not None if mac else dest.exists()
        menu_data = Path(vsm).read_bytes() if vsm is not None and not menu_present else None
        target.mkdir(parents=True, exist_ok=True)
        if mac:
            home_file = target / HOME_FILE
            payload = operation.setting_payload
            if payload is not None and operation.fresh:
                _publish(home_file, payload)
            for name, data in files.items():
                _publish(target / name, data)
            if menu_data is not None:
                _publish(dest, menu_data)
            for name, expected in files.items():
                if cc_state.runtime_file(target / name) != expected:
                    raise RepairError(f"Installed bytes differ for {target / name}")
            if payload is not None and not operation.fresh:
                _publish(home_file, payload)
        else:
            for name, data in files.items():
                (target / name).write_bytes(data)
            home_file = target / HOME_FILE
            if home:
                home_file.write_text(str(home) + "\n", encoding="utf-8")
            else:
                home_file.unlink(missing_ok=True)
            if menu_data is not None:
                dest.write_bytes(menu_data)
    except (OSError, RuntimeError) as exc:
        if not mac:
            raise
        raise RepairError(f"Possible partial install at {target}: {exc}. Repair and restart Vectorworks before use.") from exc

    where = f" (jobs from {home})" if home else ""
    msg = (f"Installed vwmcp bridge {app.EXPECTED_BRIDGE_VERSION} with the vs.* type and safety "
           f"tables to {target}{where}\n")
    if menu_present:
        msg += f"Menu command already present: {dest}\n"
    elif menu_data is not None:
        msg += f"Installed the 'MCP Run Job' menu command: {dest}\n"
    else:
        msg += (
            "No menu command file bundled: create 'MCP Run Job' once in Vectorworks "
            "(Tools > Plug-ins > Plug-in Manager > New > Command, Language: Python) with:\n\n"
            + MENU_SCRIPT
        )
    msg += "\n" + MENU_STEP + "\n"
    if mac:
        msg += RESTART + "\n"
    if platform == "win32":
        lsm = listen_command if listen_command is not None else bundled_listen_command()
        ldest = target.parent / LISTEN_COMMAND_FILE
        if ldest.exists():
            msg += f"Listen command already present: {ldest}\n"
        elif lsm is not None:
            ldest.write_bytes(Path(lsm).read_bytes())
            msg += f"Installed the 'MCP Listen' menu command: {ldest}\n"
        else:
            return msg + "\n" + LISTEN_STEP + "\n"
        msg += "\n" + LISTEN_INSTALLED_STEP + "\n"
    return msg


def install_plugin(
    target: Path,
    home: Path | str | None = None,
    menu_command: Path | None = None,
    listen_command: Path | None = None,
    platform: str = sys.platform,
) -> str:
    """Install the bridge and menu command for the selected job home."""
    default = Path.home() / ".vwmcp"
    selected = default if platform == "darwin" and home is None else home
    with repair(target, selected, default, platform) as operation:
        return _install_locked(operation, menu_command=menu_command,
                               listen_command=listen_command)
