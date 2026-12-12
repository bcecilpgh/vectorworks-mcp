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
import tempfile
from contextlib import contextmanager
from pathlib import Path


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


def snapshot(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_regular(path, read, *, missing=False):
    try:
        before = path.lstat()
    except FileNotFoundError:
        if missing:
            return None
        raise
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"Expected a regular, non-link file at {path}")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if snapshot(os.fstat(fd)) != snapshot(before):
            raise ValueError(f"File changed while opening: {path}")
        result = read(stream)
        if snapshot(os.fstat(fd)) != snapshot(before) or snapshot(path.lstat()) != snapshot(before):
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


def write_config(path, data):
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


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
    if queue_home(str(selected)) != selected:
        raise ValueError("VWMCP_HOME does not round-trip through the bridge setting")
    env = {"VWMCP_VW_VERSION": version, "VWMCP_HOME": str(selected)}
    clients_stopped()
    with setup_lease(user):
        configure(user, source, expected, server, env)


def configure(user, source, expected, server, env):
    uvx = shutil.which("uvx")
    if uvx is None:
        local = user / ".local/bin/uvx"
        if not os.access(local, os.X_OK):
            print("Installing uv from astral.sh ...", flush=True)
            bootstrap = subprocess.check_output(["curl", "-LsSf", "https://astral.sh/uv/install.sh"])
            subprocess.run(["/bin/sh"], input=bootstrap, check=True)
        uvx = str(local)
    if not os.access(uvx, os.X_OK):
        raise RuntimeError(f"Cannot execute uvx at {uvx}")

    verify_wheel(source, expected)
    clients_stopped()
    claude = shutil.which("claude")
    desktop = user / "Library/Application Support/Claude/claude_desktop_config.json"
    code = user / ".claude.json"
    paths = ([desktop] if desktop.parent.is_dir() else []) + ([code] if claude else [])
    originals = {path: read_regular(path, lambda stream: stream.read(), missing=True) for path in paths}
    configurations = {path: json.loads(data) if data and data.strip() else {} for path, data in originals.items()}
    for path, config in configurations.items():
        if not isinstance(config, dict) or not isinstance(config.get("mcpServers", {}), dict):
            raise ValueError(f"Expected an MCP configuration object at {path}")
    command = [uvx, "--from", str(source), "vwmcp"]
    changed = []
    try:
        for path, data in originals.items():
            if data is not None:
                write_config(path.with_name(path.name + ".bak-vwmcp"), data)
        if desktop in originals:
            config = configurations[desktop]
            config.setdefault("mcpServers", {})[server] = {
                "command": uvx, "args": command[1:], "env": env,
            }
            changed.append(desktop)
            write_config(desktop, (json.dumps(config, indent=2) + "\n").encode("utf-8"))
        if claude:
            changed.append(code)
            if server in configurations[code].get("mcpServers", {}):
                subprocess.run([claude, "mcp", "remove", "--scope", "user", server], check=True)
            flags = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
            subprocess.run([claude, "mcp", "add", "--scope", "user", server, *flags, "--", *command],
                           check=True)
        verify_wheel(source, expected)
        clients_stopped()
        subprocess.run([*command, "install-plugin", "--vw-version", env["VWMCP_VW_VERSION"],
                        "--home", env["VWMCP_HOME"]], check=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        for path in reversed(changed):
            try:
                original = originals[path]
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    write_config(path, original)
            except OSError as exc:
                print(f"Could not restore {path}: {exc}. Use the matching backup.", file=sys.stderr)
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
