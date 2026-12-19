#!/bin/bash
# macOS setup for the fork, adapted from giorgiomoroder/vectorworks-mcp (MIT).
# Supply VWMCP_SOURCE (absolute qualified wheel) and VWMCP_WHEEL_SHA256.
# Optional overrides: VW_VERSION, VWMCP_HOME and SERVER_NAME.
# Quit Claude Desktop and Claude Code before running setup.
set -euo pipefail

if ! command -v python3 >/dev/null 2>&1; then
  printf '%s\n' 'Python 3 is required to verify the wheel and prepare the configuration.' >&2
  exit 1
fi

exec python3 -B -c '
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4


def override(name, default=None):
    value = os.environ.get(name, default)
    if not value:
        raise ValueError(f"{name} must be set to a nonempty value")
    return value


def queue_home(value):
    # Match queue_guard.parse_home before the host package is available.
    payload = (value + "\n").encode("utf-8")
    value = payload.decode("utf-8").removesuffix("\n")
    path = Path(value)
    if not value.isprintable() or path.anchor != "/" or ".." in path.parts:
        raise ValueError("VWMCP_HOME must contain one unambiguous absolute path")
    resolved = Path("/")
    for name in path.parts[1:]:
        resolved /= name
        try:
            resolved.lstat()
        except FileNotFoundError:
            continue
        resolved = resolved.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError(f"VWMCP_HOME contains a nondirectory: {resolved}")
    return resolved


def _exact_home(path):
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
            raise ValueError(f"Cannot verify the directory name at {candidate}")
    return exact


def snapshot(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def regular_entry(path, parent=None):
    try:
        entry = os.stat(path if parent is None else path.name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(entry.st_mode) or (parent is not None and entry.st_nlink != 1):
        raise ValueError(f"Expected a regular, non-link file at {path}")
    return snapshot(entry)


def read_regular(path, read, *, parent=None, missing=False):
    before = regular_entry(path, parent)
    if before is None:
        if missing:
            return None
        raise FileNotFoundError(f"File is absent: {path}")
    fd = os.open(path if parent is None else path.name,
                 os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as stream:
        if snapshot(os.fstat(fd)) != before:
            raise ValueError(f"File changed while opening: {path}")
        result = read(stream)
        if snapshot(os.fstat(fd)) != before or regular_entry(path, parent) != before:
            raise ValueError(f"File changed while reading: {path}")
        return result


def sha256(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.hexdigest()


def verify_wheel(path, expected):
    if path.resolve(strict=True) != path or read_regular(path, sha256) != expected:
        raise ValueError(f"VWMCP_SOURCE differs from the qualified local wheel: {path}")


def check_config_parent(path, parent):
    opened = os.fstat(parent)
    entry = path.parent.lstat()
    if (not stat.S_ISDIR(entry.st_mode)
            or (entry.st_dev, entry.st_ino) != (opened.st_dev, opened.st_ino)
            or path.parent.resolve(strict=True) != path.parent):
        raise ValueError(f"Configuration directory changed or uses a link: {path.parent}")


@contextmanager
def config_parent(path):
    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        check_config_parent(path, parent)
        yield parent
    finally:
        os.close(parent)


def config_entry(path):
    with config_parent(path) as parent:
        return regular_entry(path, parent)


def require_config(path, parent, expected):
    check_config_parent(path, parent)
    if regular_entry(path, parent) != expected:
        raise ValueError(f"Configuration file changed: {path}")


PENDING_CLI_OBSERVATION = object()


class PendingPublication(NamedTuple):
    signature: tuple
    data: bytes


def write_config(path, data, expected, *, changed=None):
    with config_parent(path) as parent:
        require_config(path, parent, expected)
        if data is None:
            if expected is not None:
                os.unlink(path.name, dir_fd=parent)
                os.fsync(parent)
            return
        temporary = path.with_name(f".{path.name}.{uuid4().hex}")
        fd = os.open(temporary.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     mode=0o600, dir_fd=parent)
        opened = None
        try:
            with os.fdopen(fd, "wb") as stream:
                opened = snapshot(os.fstat(stream.fileno()))
                stream.write(data)
                stream.flush()
                written = snapshot(os.fstat(stream.fileno()))
                os.fsync(stream.fileno())
            if regular_entry(temporary, parent) != written:
                raise ValueError(f"Configuration temporary changed: {temporary}")
            require_config(path, parent, expected)
            if changed is not None:
                changed[path] = PendingPublication(written, data)
            try:
                os.replace(temporary.name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
            finally:
                published = regular_entry(path, parent)
                # Rename can change ctime. Remember the actual published signature for rollback.
                if published is not None and published[:-1] == written[:-1]:
                    opened = None
                    if changed is not None:
                        changed[path] = published
            if opened is not None:
                raise ValueError(f"Configuration publication changed: {path}")
            os.fsync(parent)
        finally:
            if opened is not None:
                try:
                    entry = os.stat(temporary.name, dir_fd=parent, follow_symlinks=False)
                    if (entry.st_dev, entry.st_ino) == opened[:2] and entry.st_nlink == 1:
                        os.unlink(temporary.name, dir_fd=parent)
                except FileNotFoundError:
                    pass


def register_config(path, args, expected, changed):
    if config_entry(path) != expected:
        raise ValueError(f"Configuration file changed: {path}")
    changed[path] = PENDING_CLI_OBSERVATION
    try:
        subprocess.run(args, check=True)
    finally:
        # Let the setup signal handler run after the signature is saved.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, (signal.SIGHUP, signal.SIGINT, signal.SIGTERM))
        try:
            changed[path] = config_entry(path)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def clients_stopped():
    pgrep = shutil.which("pgrep")
    if pgrep is None:
        raise RuntimeError("pgrep is required to confirm Claude clients are stopped")
    for name in ("Claude", "claude"):
        result = subprocess.run([pgrep, "-x", name], stdout=subprocess.DEVNULL)
        if result.returncode != 1:
            raise RuntimeError("Quit Claude Desktop and Claude Code before setup")


@contextmanager
def setup_lease(user):
    fd = os.open(user, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another vwmcp setup is already running for this user") from exc
        opened, current = os.fstat(fd), user.lstat()
        if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
            raise RuntimeError("The setup user directory changed before locking")
        yield
    finally:
        os.close(fd)


def interrupted(signum, frame):
    raise InterruptedError(f"Setup interrupted ({signal.Signals(signum).name})")


def install():
    user = Path.home().resolve(strict=True)
    raw_source = override("VWMCP_SOURCE")
    source = Path(raw_source)
    if not raw_source.isprintable() or not source.is_absolute() or source.suffix != ".whl":
        raise ValueError("VWMCP_SOURCE must be the absolute path to the qualified local wheel")
    expected = override("VWMCP_WHEEL_SHA256").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("VWMCP_WHEEL_SHA256 must be the independent qualified wheel digest")
    verify_wheel(source, expected)

    version = os.environ.get("VW_VERSION")
    if version is None:
        installed = (app.name[-4:] for app in Path("/Applications").glob("Vectorworks 20[0-9][0-9]"))
        version = max(installed, default="2026")
    if not re.fullmatch(r"20[0-9]{2}", version):
        raise ValueError("VW_VERSION must be a four-digit Vectorworks year")
    suffix = "" if version == "2026" else f"-{version}"
    server = override("SERVER_NAME", f"vectorworks{suffix}")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", server):
        raise ValueError("SERVER_NAME must contain only letters, numbers, hyphens or underscores")
    selected = queue_home(override("VWMCP_HOME", str(user / f".vwmcp{suffix}")))
    if selected == Path("/"):
        raise ValueError("VWMCP_HOME must name a directory below the filesystem root")
    if queue_home(str(selected)) != selected:
        raise ValueError("VWMCP_HOME does not round-trip through the bridge setting")
    exact = _exact_home(selected)
    if exact != selected:
        raise ValueError(f"Noncanonical VWMCP_HOME {selected}. Use {exact}")
    env = {"VWMCP_VW_VERSION": version, "VWMCP_HOME": str(selected)}
    clients_stopped()
    with setup_lease(user):
        configure(user, source, expected, server, env)


def configure(user, source, expected, server, env):
    verify_wheel(source, expected)
    clients_stopped()
    claude = shutil.which("claude")
    desktop = user / "Library/Application Support/Claude/claude_desktop_config.json"
    code = user / ".claude.json"
    paths = ([desktop] if desktop.parent.is_dir() else []) + ([code] if claude else [])
    originals, entries = {}, {}
    for path in paths:
        with config_parent(path) as parent:
            entries[path] = regular_entry(path, parent)
            originals[path] = read_regular(path, lambda stream: stream.read(), parent=parent, missing=True)
            require_config(path, parent, entries[path])
    configurations = {path: json.loads(data) if data and data.strip() else {} for path, data in originals.items()}
    for path, config in configurations.items():
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise ValueError(f"Expected an MCP configuration object at {path}")
    backups = {path: path.with_name(path.name + ".bak-vwmcp")
               for path, data in originals.items() if data is not None}
    backup_entries = {backup: config_entry(backup) for backup in backups.values()}
    uvx = shutil.which("uvx")
    if uvx is None:
        local = user / ".local/bin/uvx"
        if not os.access(local, os.X_OK):
            print("Installing uv from astral.sh ...", flush=True)
            bootstrap = subprocess.check_output(["curl", "-LsSf", "https://astral.sh/uv/install.sh"])
            subprocess.run(["/bin/sh"], input=bootstrap, check=True)
            verify_wheel(source, expected)
            clients_stopped()
        uvx = str(local)
    if not os.access(uvx, os.X_OK):
        raise RuntimeError(f"Cannot execute uvx at {uvx}")

    command = [uvx, "--from", str(source), "vwmcp"]
    changed = {}
    try:
        for path, backup in backups.items():
            write_config(backup, originals[path], backup_entries[backup])
        if desktop in originals:
            config = configurations[desktop]
            config.setdefault("mcpServers", {})[server] = {
                "command": uvx, "args": command[1:], "env": env,
            }
            write_config(desktop, (json.dumps(config, indent=2) + "\n").encode("utf-8"),
                         entries[desktop], changed=changed)
        if claude:
            scope = ["--scope", "user", server]
            if server in configurations[code].get("mcpServers", {}):
                register_config(code, [claude, "mcp", "remove", *scope], entries[code], changed)
            flags = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
            register_config(code, [claude, "mcp", "add", *scope, *flags, "--", *command],
                            changed.get(code, entries[code]), changed)
        verify_wheel(source, expected)
        clients_stopped()
        subprocess.run([*command, "install-plugin", "--vw-version", env["VWMCP_VW_VERSION"],
                        "--home", env["VWMCP_HOME"]], check=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        for path in reversed(changed):
            try:
                expected = changed[path]
                if expected is PENDING_CLI_OBSERVATION:
                    raise RuntimeError("CLI write could not be verified. Manual recovery may be needed")
                elif isinstance(expected, PendingPublication):
                    # A failed first observation leaves ctime unknown. Verify
                    # the written inode and content before trusting its current signature.
                    with config_parent(path) as parent:
                        current = regular_entry(path, parent)
                        if current == entries[path]:
                            continue
                        if (current is None or current[:-1] != expected.signature[:-1]
                                or read_regular(path, lambda stream: stream.read(), parent=parent) != expected.data):
                            raise ValueError(f"Configuration file changed: {path}")
                        expected = current
                write_config(path, originals[path], expected)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if path in backups:
                    action = (f"Preserve the current configuration and compare it with the matching backup at "
                              f"{backups[path]}. Merge any independent edits before restoring.")
                else:
                    action = ("Preserve the current configuration if present. Review its contents against the "
                              "retained wheel and bridge before restoring a matching configuration.")
                print(f"Could not restore {path}: {exc}. {action}", file=sys.stderr)
        raise

    print(
        "Almost done. Restart Vectorworks to load the matching bridge.\n"
        "If needed, use Tools > Workspaces > Edit Current Workspace > Menus to drag "
        "MCP Run Job (under Miscellaneous) into a menu.\n"
        "Reopen the Claude clients. Allow macOS Automation access when prompted."
    )


for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
    signal.signal(sig, interrupted)

try:
    install()
except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
    print(f"Setup failed: {exc}", file=sys.stderr)
    print("Keep Claude Desktop and Claude Code closed. Check the matching bridge and configuration before restarting.", file=sys.stderr)
    sys.exit(1)
'
