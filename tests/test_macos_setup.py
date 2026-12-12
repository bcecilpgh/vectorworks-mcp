"""Exercise macOS setup with synthetic wheels and stubbed external commands."""

import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS setup script")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-macos.sh"

_STUB = """
import json, os, sys
from pathlib import Path
home = Path.home()
name, *args = sys.argv[1:]
with (home / "calls.jsonl").open("a") as log:
    print(json.dumps([name, *args]), file=log)
if name == "curl":
    sys.exit(94)
if name == "claude":
    config = home / ".claude.json"
    if args[:2] == ["mcp", "remove"]:
        config.write_text('{}')
    if args[:2] == ["mcp", "add"]:
        config.write_text('{"registered": true}')
        if os.environ.get("FAIL_REGISTRATION"):
            sys.exit(95)
        if os.environ.get("CHANGE_REGISTERED_WHEEL"):
            Path(os.environ["VWMCP_SOURCE"]).write_bytes(b"changed during registration")
if name == "uvx" and "install-plugin" in args:
    if os.environ.get("FAIL_INSTALL"):
        sys.exit(96)
    (home / "bridge-installed").touch()
"""


@pytest.fixture
def setup(tmp_path):
    root = tmp_path.resolve()
    home = root / "setup user"
    home.mkdir()
    desktop = home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    desktop.parent.mkdir(parents=True)
    desktop.write_bytes(b'{"mcpServers":{"other":{"command":"keep-me"}}}\n')
    code = home / ".claude.json"
    code.write_bytes(b'{"mcpServers":{"old":{"command":"restore-me"}}}\n')
    wheel = root / "qualified artifacts" / "vwmcp-0.2.1-py3-none-any.whl"
    wheel.parent.mkdir()
    wheel.write_bytes(b"synthetic qualified bytes")
    stubs = root / "bin"
    stubs.mkdir()
    stub = root / "stub.py"
    stub.write_text(_STUB)
    python = shlex.quote(sys.executable)
    for name in ("curl", "uvx", "claude", "python3", "pgrep"):
        cmd = stubs / name
        if name == "pgrep":
            cmd.write_text('#!/bin/bash\nexit 1\n')
            cmd.chmod(0o700)
            continue
        args = f"{shlex.quote(str(stub))} {name}" if name != "python3" else ""
        cmd.write_text(f'#!/bin/bash\nexec {python} -B {args} "$@"\n')
        cmd.chmod(0o700)
    env = {
        "PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(home), "TMPDIR": str(root),
        "VWMCP_TRIGGER": "manual", "VWMCP_SOURCE": str(wheel),
        "VWMCP_WHEEL_SHA256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        "VWMCP_HOME": str(root / 'bridge "private" home'), "VW_VERSION": "2027",
    }
    return root, home, desktop, code, wheel, stubs, env


def _run(setup):
    root, _, _, _, _, _, env = setup
    return subprocess.run(["/bin/bash", str(SCRIPT)], cwd=root, env=env, text=True,
                          capture_output=True, timeout=15)


def _calls(home):
    return [json.loads(line) for line in (home / "calls.jsonl").read_text().splitlines()]


@pytest.mark.parametrize(("key", "value"), [
    ("VWMCP_SOURCE", ""), ("VWMCP_SOURCE", None), ("VWMCP_WHEEL_SHA256", None),
    ("VWMCP_WHEEL_SHA256", "0" * 64), ("VWMCP_HOME", ""), ("VWMCP_HOME", "relative"),
    ("VWMCP_HOME", "/absolute/../ambiguous"), ("VWMCP_HOME", "/ends with LF\n"),
    ("VWMCP_HOME", "/embedded\rreturn"), ("VWMCP_HOME", "/invalid\udcff"),
    ("VW_VERSION", ""), ("SERVER_NAME", ""),
])
def test_setup_rejects_before_effects(setup, key, value):
    _, home, desktop, code, _, stubs, env = setup
    before = desktop.read_bytes(), code.read_bytes()
    if value is None:
        env.pop(key)
    else:
        env[key] = value
    (stubs / "uvx").unlink()  # invalid inputs must also fail before the bootstrap branch
    result = _run(setup)
    assert result.returncode != 0
    assert not (home / "calls.jsonl").exists()
    assert not (home / "bridge-installed").exists()
    assert (desktop.read_bytes(), code.read_bytes()) == before
    assert set(desktop.parent.iterdir()) == {desktop}
    assert set(home.iterdir()) == {home / "Library", code}


@pytest.mark.parametrize("change", ["changed", "missing"])
def test_setup_rejects_unqualified_wheel(setup, change):
    _, home, desktop, _, wheel, _, _ = setup
    original = desktop.read_bytes()
    if change == "changed":
        wheel.write_bytes(b"not the verified wheel")
    else:
        wheel.unlink()
    result = _run(setup)
    assert result.returncode != 0
    assert not (home / "calls.jsonl").exists()
    assert desktop.read_bytes() == original


def test_setup_passes_identical_qualified_inputs(setup):
    _, home, desktop, _, wheel, stubs, env = setup
    result = _run(setup)
    assert result.returncode == 0, result.stderr
    calls = _calls(home)
    bridge, = [call for call in calls if call[0] == "uvx"]
    assert bridge == ["uvx", "--refresh", "--from", str(wheel), "vwmcp", "install-plugin",
                      "--vw-version", "2027", "--home", env["VWMCP_HOME"]]
    registered = json.loads(desktop.read_bytes())["mcpServers"]["vectorworks-2027"]
    assert registered == {
        "command": str(stubs / "uvx"), "args": ["--from", str(wheel), "vwmcp"],
        "env": {"VWMCP_VW_VERSION": "2027", "VWMCP_HOME": env["VWMCP_HOME"]},
    }
    added, = [call for call in calls if call[:3] == ["claude", "mcp", "add"]]
    assert added == ["claude", "mcp", "add", "--scope", "user", "vectorworks-2027",
                     "-e", "VWMCP_VW_VERSION=2027", "-e", f'VWMCP_HOME={env["VWMCP_HOME"]}',
                     "--", str(stubs / "uvx"), "--from", str(wheel), "vwmcp"]
    assert (home / "bridge-installed").is_file()


@pytest.mark.parametrize("failure", ["FAIL_REGISTRATION", "FAIL_INSTALL"])
def test_setup_restores_configs_and_prohibits_restart_on_failure(setup, failure):
    _, home, desktop, code, _, _, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    env[failure] = "1"
    result = _run(setup)
    assert result.returncode != 0
    assert (desktop.read_bytes(), code.read_bytes()) == original
    assert not (home / "bridge-installed").exists()
    assert "Keep Claude" in result.stderr
    assert "Almost done" not in result.stdout


def test_setup_refuses_running_clients_before_effects(setup):
    _, home, desktop, code, _, stubs, _ = setup
    old = desktop.read_bytes(), code.read_bytes()
    (stubs / "pgrep").write_text("#!/bin/bash\nexit 0\n")
    result = _run(setup)
    assert result.returncode != 0 and "Quit Claude Desktop and Claude Code" in result.stderr
    assert not (home / "calls.jsonl").exists()
    assert (desktop.read_bytes(), code.read_bytes()) == old


def test_setup_detects_wheel_change_during_registration(setup):
    _, home, desktop, code, _, _, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    env["CHANGE_REGISTERED_WHEEL"] = "1"
    result = _run(setup)
    assert result.returncode != 0 and "differs from the qualified local wheel" in result.stderr
    assert _calls(home)[0][:3] == ["claude", "mcp", "add"]
    assert not (home / "bridge-installed").exists()
    assert (desktop.read_bytes(), code.read_bytes()) == original


def test_setup_requires_verifier_before_effects(setup):
    _, home, desktop, code, _, stubs, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    (stubs / "python3").unlink()
    env["PATH"] = str(stubs)
    result = _run(setup)
    assert result.returncode != 0 and "Python 3 is required to verify the wheel" in result.stderr
    assert not (home / "calls.jsonl").exists()
    assert (desktop.read_bytes(), code.read_bytes()) == original


def test_setup_rejects_malformed_config_before_changes(setup):
    _, home, desktop, code, _, _, _ = setup
    code.write_bytes(b"[]\n")
    before = desktop.read_bytes(), code.read_bytes()
    result = _run(setup)
    assert result.returncode != 0 and "Expected an MCP configuration object" in result.stderr
    assert not (home / "calls.jsonl").exists()
    assert set(desktop.parent.iterdir()) == {desktop}
    assert (desktop.read_bytes(), code.read_bytes()) == before
