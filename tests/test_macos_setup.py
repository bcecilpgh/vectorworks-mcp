"""Exercise macOS setup with synthetic wheels and stubbed external commands."""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS setup script")
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "install-macos.sh"

_STUB = """
import json, os, sys, time
from pathlib import Path
home = Path.home()
name, *args = sys.argv[1:]
with (home / "calls.jsonl").open("a") as log:
    print(json.dumps([name, *args]), file=log)
if name == "curl":
    if not os.environ.get("MOCK_BOOTSTRAP"):
        sys.exit(94)
    uvx = home / ".local/bin/uvx"
    uvx.parent.mkdir(parents=True)
    uvx.write_bytes(Path(os.environ["MOCK_BOOTSTRAP_UVX"]).read_bytes())
    uvx.chmod(0o700)
    if os.environ["MOCK_BOOTSTRAP"] == "wheel":
        Path(os.environ["VWMCP_SOURCE"]).write_bytes(b"changed during bootstrap")
    else:
        (home / "client-started").touch()
    print("exit 0")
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
    if os.environ.get("UV_OFFLINE") == "1" and "--refresh" in args:
        sys.exit(97)
    if os.environ.get("SETUP_BARRIER"):
        (home / "setup-entered").touch()
        until = time.monotonic() + 12
        while not (home / "setup-release").exists():
            if time.monotonic() >= until:
                sys.exit(98)
            time.sleep(.025)
    if os.environ.get("FAIL_INSTALL"):
        if os.environ.get("LINK_DURING_ROLLBACK"):
            config = home / os.environ["LINK_DURING_ROLLBACK"]
            config.unlink()
            config.symlink_to(home / "preserved")
        if os.environ.get("EXCHANGE_DURING_ROLLBACK"):
            alternate = home / "independent"
            alternate.write_bytes(b"independent update")
            alternate.replace(home / os.environ["EXCHANGE_DURING_ROLLBACK"])
            (home / "exchanged").touch()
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


@pytest.mark.parametrize("linked", [False, True])
def test_setup_refuses_resolved_filesystem_root(setup, linked):
    root, home, desktop, code, _, stubs, env = setup
    selected = Path("/")
    if linked:
        selected = root / "root-link"
        selected.symlink_to("/", target_is_directory=True)
    env["VWMCP_HOME"] = str(selected)
    # If the preflight fails open, stop before setup can take the lease.
    (stubs / "pgrep").write_text("#!/bin/bash\nexit 0\n")
    before = desktop.read_bytes(), code.read_bytes()

    result = _run(setup)

    assert result.returncode != 0 and "filesystem root" in result.stderr, result.stderr
    assert (desktop.read_bytes(), code.read_bytes()) == before
    assert set(home.iterdir()) == {home / "Library", code}
    assert set(desktop.parent.iterdir()) == {desktop}


def test_setup_requires_exact_resolved_home_spelling(setup):
    root, home, desktop, code, _, stubs, env = setup
    parent = root / "Bridge Workspace"
    parent.mkdir()
    alias = root / "bridge workspace"
    if not alias.exists():
        pytest.skip("case-sensitive filesystem")
    assert alias.samefile(parent)
    selected = parent / "missing home"
    env["VWMCP_HOME"] = str(alias / selected.name)
    previous = desktop.read_bytes(), code.read_bytes()
    uvx = stubs / "uvx"
    saved_uvx = uvx.rename(stubs / "saved-uvx")

    result = _run(setup)
    assert result.returncode != 0, (result.stdout, result.stderr)
    assert "Noncanonical" in result.stderr and str(selected) in result.stderr
    assert (desktop.read_bytes(), code.read_bytes()) == previous
    assert set(desktop.parent.iterdir()) == {desktop}
    assert set(home.iterdir()) == {home / "Library", code}
    assert not list(parent.iterdir())

    saved_uvx.rename(uvx)
    env["VWMCP_HOME"] = str(selected)
    result = _run(setup)
    assert result.returncode == 0, result.stderr
    assert json.loads(desktop.read_bytes())["mcpServers"]["vectorworks-2027"]["env"]["VWMCP_HOME"] == str(selected)
    assert _calls(home)[-1][-1] == str(selected)
    assert (home / "bridge-installed").is_file()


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
    _, home, desktop, code, wheel, stubs, env = setup
    backups = {path.with_name(path.name + ".bak-vwmcp"): path.read_bytes()
               for path in (desktop, code)}
    for backup in backups:
        backup.write_bytes(b"backup from previous setup")
    env["UV_OFFLINE"] = "1"
    result = _run(setup)
    assert result.returncode == 0, result.stderr
    assert {backup: backup.read_bytes() for backup in backups} == backups
    calls = _calls(home)
    bridge, = [call for call in calls if call[0] == "uvx"]
    assert bridge == ["uvx", "--from", str(wheel), "vwmcp", "install-plugin",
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


_ROLLBACK_GATE = """
import os, sys, time
from pathlib import Path

replace = os.replace
home = Path.home()
desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"

def paused(source, destination, **kwargs):
    if (os.environ.get("PAUSE_ROLLBACK") and Path(destination).name == desktop.name
            and "first" not in (desktop.parent / source).read_text()):
        (home / "setup-entered").touch()
        until = time.monotonic() + 12
        while not (home / "setup-release").exists():
            if time.monotonic() >= until:
                sys.exit(98)
            time.sleep(.025)
    return replace(source, destination, **kwargs)

os.replace = paused
exec(sys.argv[-1])
"""


@pytest.mark.parametrize("phase", ["install", "rollback"])
def test_concurrent_setups_do_not_change_configuration_inside_another_transaction(setup, phase):
    root, home, desktop, code, _, stubs, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    if phase == "install":
        pause = {"SETUP_BARRIER": "1"}
    else:
        gate = root / "rollback.py"
        gate.write_text(_ROLLBACK_GATE)
        python, source = map(shlex.quote, (sys.executable, str(gate)))
        (stubs / "python3").write_text(f'#!/bin/bash\nexec {python} -B {source} "$@"\n')
        pause = {"PAUSE_ROLLBACK": "1", "FAIL_INSTALL": "1"}
    first_env = {**env, **pause, "SERVER_NAME": "first"}
    contender_env = {**env, "SERVER_NAME": "contender", "FAIL_INSTALL": "1"}
    command = ["/bin/bash", str(SCRIPT)]
    first = subprocess.Popen(command, cwd=root, env=first_env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        until = time.monotonic() + 10
        while not (home / "setup-entered").exists() and first.poll() is None and time.monotonic() < until:
            time.sleep(.025)
        assert (home / "setup-entered").is_file()
        current = desktop.read_bytes()
        called = _calls(home)
        contender = subprocess.run(command, cwd=root, env=contender_env, text=True,
                                   capture_output=True, timeout=8)
        assert contender.returncode != 0
        assert "setup is already running" in contender.stderr
        assert desktop.read_bytes() == current and _calls(home) == called
    finally:
        (home / "setup-release").touch()
        first_out, first_err = first.communicate(timeout=10)
    if phase == "install":
        assert first.returncode == 0, (first_out, first_err)
        assert "first" in json.loads(desktop.read_bytes())["mcpServers"]
        assert (home / "bridge-installed").exists()
    else:
        assert first.returncode != 0, (first_out, first_err)
        assert (desktop.read_bytes(), code.read_bytes()) == original
        assert not (home / "bridge-installed").exists()


def test_setup_lease_refuses_exchanged_user_directory(setup):
    root, home, desktop, code, _, stubs, _ = setup
    original = desktop.read_bytes(), code.read_bytes()
    exchanged = home.with_name("original user")
    gate = root / "exchange.py"
    gate.write_text("""
import fcntl, sys
from pathlib import Path

flock = fcntl.flock
home = Path.home()

def exchange(fd, operation):
    flock(fd, operation)
    home.rename(home.with_name("original user"))
    home.mkdir()

fcntl.flock = exchange
exec(sys.argv[-1])
""")
    python, source = map(shlex.quote, (sys.executable, str(gate)))
    (stubs / "python3").write_text(f'#!/bin/bash\nexec {python} -B {source} "$@"\n')
    result = _run(setup)
    assert result.returncode != 0 and "setup user directory changed" in result.stderr
    assert list(home.iterdir()) == []
    assert ((exchanged / desktop.relative_to(home)).read_bytes(),
            (exchanged / code.relative_to(home)).read_bytes()) == original


@pytest.mark.parametrize(("client", "kind"), [("desktop", "symlink"), ("code", "hardlink"),
                                             ("code", "directory")])
def test_setup_refuses_unsafe_backup_before_any_config_effect(setup, client, kind):
    _, home, desktop, code, _, _, _ = setup
    original = desktop.read_bytes(), code.read_bytes()
    target = home / "preserved"
    target.write_bytes(b"preserve this")
    path = desktop if client == "desktop" else code
    backup = path.with_name(path.name + ".bak-vwmcp")
    if kind == "symlink":
        backup.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, backup)
    else:
        backup.mkdir()
    original_entry = backup.lstat()
    result = _run(setup)
    assert result.returncode != 0 and str(backup) in result.stderr
    assert backup.lstat().st_ino == original_entry.st_ino
    assert target.read_bytes() == b"preserve this"
    assert (desktop.read_bytes(), code.read_bytes()) == original
    assert not (home / "calls.jsonl").exists()
    other = desktop if path == code else code
    assert not other.with_name(other.name + ".bak-vwmcp").exists()


@pytest.mark.parametrize("original_code", [True, False])
def test_setup_rollback_preserves_link_and_restores_other_client(setup, original_code):
    _, home, desktop, code, _, _, env = setup
    original_desktop = desktop.read_bytes()
    if not original_code:
        code.unlink()
    target = home / "preserved"
    target.write_bytes(b"preserve this")
    env.update(FAIL_INSTALL="1", LINK_DURING_ROLLBACK=code.name)
    result = _run(setup)
    assert result.returncode != 0 and f"Could not restore {code}" in result.stderr
    assert code.is_symlink() and code.readlink() == target
    assert target.read_bytes() == b"preserve this"
    assert desktop.read_bytes() == original_desktop
    assert "Keep Claude" in result.stderr and "Almost done" not in result.stdout


def _wrap_setup_python(setup, program):
    root, _, _, _, _, stubs, _ = setup
    hook = root / "setup-check.py"
    hook.write_text(program)
    python, source = map(shlex.quote, (sys.executable, str(hook)))
    (stubs / "python3").write_text(f'#!/bin/bash\nexec {python} -B {source} "$@"\n')


_CLI_OBSERVATION_CUT = """
import os, signal, subprocess, sys
from pathlib import Path

home = Path.home()
code = home / ".claude.json"
cut = os.environ["CLI_CUT"]
verb = os.environ["CLI_VERB"]
armed = False
attempt = 0
seen = home / "cli-observation-events"

def record(event):
    with seen.open("a") as log:
        print(event, file=log)

def exchange():
    independent = home / "independent"
    independent.write_bytes(b'{"mcpServers":{"edited":{"command":"preserve-this"}}}')
    independent.replace(code)
    (home / "independent-inode").write_text(str(code.stat().st_ino))

source = sys.argv[-1]
startup = "for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):"
assert source.count(startup) == 1
body, tail = source.split(startup)
exec(body)
real_run = subprocess.run
real_entry = config_entry
real_interrupted = interrupted
prior_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1}) | {signal.SIGUSR1}

def run(args, *rest, **kwargs):
    global armed
    if Path(args[0]).name != "claude" or args[1:3] != ["mcp", verb] or armed:
        return real_run(args, *rest, **kwargs)
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == prior_mask
    try:
        return real_run(args, *rest, **kwargs)
    finally:
        if os.environ.get("CLI_EFFECT") == "absent":
            code.unlink()
        armed = True

def observe(path):
    global attempt
    if not armed or path != code:
        return real_entry(path)
    attempt += 1
    record(f"observation {attempt}")
    if attempt == 1 and cut in ("independent", "io-error"):
        assert code.read_bytes() == (b"{}" if verb == "remove" else b'{"registered": true}')
        exchange()
        if cut == "io-error":
            raise PermissionError("CLI observation unavailable")
        raise InterruptedError("CLI observation interrupted")
    if attempt == 2 and cut in ("before-add", "before-add-edit"):
        if cut == "before-add-edit":
            exchange()
        raise InterruptedError("CLI observation interrupted")
    result = real_entry(path)
    if attempt == 1 and cut.startswith("SIG"):
        signal.raise_signal(signal.Signals[cut])
        record("capture returned")
    return result

def handle_interrupt(signum, frame):
    assert signal.pthread_sigmask(signal.SIG_BLOCK, set()) == prior_mask
    record("handled " + signal.Signals(signum).name)
    real_interrupted(signum, frame)

subprocess.run = run
config_entry = observe
interrupted = handle_interrupt
exec(startup + tail)
"""


def _cut_cli_observation(setup, *, verb, cut, effect="regular"):
    _, _, _, _, _, _, env = setup
    env.update(CLI_VERB=verb, CLI_CUT=cut, CLI_EFFECT=effect)
    _wrap_setup_python(setup, _CLI_OBSERVATION_CUT)


def _assert_setup_aborted(setup, result, verbs, diagnostic="CLI observation interrupted"):
    _, home, _, _, _, _, _ = setup
    assert result.returncode == 1 and diagnostic in result.stderr, result.stderr
    assert "Keep Claude Desktop and Claude Code closed" in result.stderr
    assert "Almost done" not in result.stdout
    assert not (home / "bridge-installed").exists()
    assert [call[:3] for call in _calls(home)] == [["claude", "mcp", verb] for verb in verbs]
    return (home / "cli-observation-events").read_text().splitlines()


@pytest.mark.parametrize(("verbs", "missing", "command_fails", "cut"), [
    pytest.param(("remove",), False, False, "independent", id="remove"),
    pytest.param(("remove", "add"), False, False, "independent", id="add-after-remove"),
    pytest.param(("add",), False, False, "independent", id="add-existing"),
    pytest.param(("add",), True, False, "independent", id="add-to-absent"),
    pytest.param(("add",), False, True, "independent", id="add-failed-with-backup"),
    pytest.param(("add",), True, True, "independent", id="add-failed-without-backup"),
    pytest.param(("add",), False, False, "io-error", id="unreadable-observation"),
])
def test_setup_preserves_code_when_cli_observation_fails(setup, verbs, missing, command_fails, cut):
    _, home, desktop, code, _, _, env = setup
    if verbs[0] == "remove":
        code.write_bytes(b'{"mcpServers":{"vectorworks-2027":{"command":"restore-me"}}}')
    if missing:
        code.unlink()
    if command_fails:
        env["FAIL_REGISTRATION"] = "1"
    original_code = None if missing else code.read_bytes()
    original_desktop = desktop.read_bytes()
    _cut_cli_observation(setup, verb=verbs[-1], cut=cut)

    result = _run(setup)

    diagnostic = "CLI observation unavailable" if cut == "io-error" else "CLI observation interrupted"
    events = _assert_setup_aborted(setup, result, verbs, diagnostic)
    assert code.read_bytes() == b'{"mcpServers":{"edited":{"command":"preserve-this"}}}'
    assert code.stat().st_ino == int((home / "independent-inode").read_text())
    assert desktop.read_bytes() == original_desktop
    warning, = [line for line in result.stderr.splitlines() if line.startswith("Could not restore")]
    assert str(code) in warning and "Manual recovery may be needed" in warning
    assert "Preserve the current configuration" in warning
    backup = code.with_name(code.name + ".bak-vwmcp")
    if missing:
        assert not backup.exists() and "Review its contents" in warning
    else:
        assert backup.read_bytes() == original_code and str(backup) in warning
        assert "compare it with the matching backup" in warning
    assert events == ["observation 1"]


@pytest.mark.parametrize(("verb", "cut", "effect", "missing", "command_fails"), [
    pytest.param("add", "SIGHUP", "regular", False, False, id="hangup"),
    pytest.param("add", "SIGINT", "regular", True, True, id="interrupt"),
    pytest.param("remove", "SIGTERM", "absent", False, False, id="terminate"),
])
def test_setup_completes_cli_observation_before_handling_signal(setup, verb, cut, effect, missing, command_fails):
    _, _, desktop, code, _, _, env = setup
    if verb == "remove":
        code.write_bytes(b'{"mcpServers":{"vectorworks-2027":{"command":"restore-me"}}}')
    if missing:
        code.unlink()
    if command_fails:
        env["FAIL_REGISTRATION"] = "1"
    original_code = None if missing else code.read_bytes()
    original_desktop = desktop.read_bytes()
    _cut_cli_observation(setup, verb=verb, cut=cut, effect=effect)

    result = _run(setup)

    events = _assert_setup_aborted(setup, result, (verb,), f"Setup interrupted ({cut})")
    assert (code.read_bytes() if code.exists() else None) == original_code
    assert desktop.read_bytes() == original_desktop
    assert "Could not restore" not in result.stderr
    assert events == ["observation 1", "capture returned", f"handled {cut}"]


@pytest.mark.parametrize("cut", ["before-add", "before-add-edit"])
def test_setup_keeps_observed_absence_when_pre_add_check_is_interrupted(setup, cut):
    _, home, desktop, code, _, _, _ = setup
    original = b'{"mcpServers":{"vectorworks-2027":{"command":"restore-me"}}}'
    code.write_bytes(original)
    original_desktop = desktop.read_bytes()
    _cut_cli_observation(setup, verb="remove", cut=cut, effect="absent")

    result = _run(setup)

    events = _assert_setup_aborted(setup, result, ("remove",))
    assert events == ["observation 1", "observation 2"]
    assert desktop.read_bytes() == original_desktop
    if cut == "before-add-edit":
        assert code.read_bytes() == b'{"mcpServers":{"edited":{"command":"preserve-this"}}}'
        assert code.stat().st_ino == int((home / "independent-inode").read_text())
        assert f"Could not restore {code}" in result.stderr
    else:
        assert code.read_bytes() == original
        assert "Could not restore" not in result.stderr


def test_setup_refuses_config_exchanged_after_temp_sync(setup):
    _, home, desktop, code, _, _, _ = setup
    original_code = code.read_bytes()
    _wrap_setup_python(setup, """
import os, stat, sys
from pathlib import Path

fsync = os.fsync
desktop = Path.home() / "Library/Application Support/Claude/claude_desktop_config.json"

def exchange(fd):
    fsync(fd)
    if stat.S_ISREG(os.fstat(fd).st_mode) and any(
            p.name.startswith("." + desktop.name + ".") and ".bak-vwmcp." not in p.name
            for p in desktop.parent.iterdir()):
        alternate = desktop.with_name("replacement")
        alternate.write_bytes(b"keep this replacement")
        os.replace(alternate, desktop)
        (Path.home() / "exchanged").touch()

os.fsync = exchange
exec(sys.argv[-1])
""")
    result = _run(setup)
    assert (home / "exchanged").is_file()
    assert result.returncode != 0 and str(desktop) in result.stderr
    assert desktop.read_bytes() == b"keep this replacement"
    assert code.read_bytes() == original_code
    assert not (home / "calls.jsonl").exists()


def test_setup_syncs_parent_after_config_publication_and_restore(setup):
    _, home, desktop, code, _, _, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    env["FAIL_INSTALL"] = "1"
    _wrap_setup_python(setup, """
import json, os, stat, sys
from pathlib import Path

fsync = os.fsync
home = Path.home()
desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"
code = home / ".claude.json"
paths = (desktop, code, *(p.with_name(p.name + ".bak-vwmcp") for p in (desktop, code)))

def record(fd):
    fsync(fd)
    if stat.S_ISDIR(os.fstat(fd).st_mode):
        with (home / "config-syncs.jsonl").open("a") as log:
            print(json.dumps([p.read_text() if p.exists() else None for p in paths]), file=log)

os.fsync = record
exec(sys.argv[-1])
""")
    result = _run(setup)
    assert result.returncode != 0 and "exit status 96" in result.stderr
    assert (desktop.read_bytes(), code.read_bytes()) == original
    syncs = [json.loads(line) for line in (home / "config-syncs.jsonl").read_text().splitlines()]
    desktop_original, code_original = (content.decode("utf-8") for content in original)
    assert len(syncs) == 5
    assert syncs[0] == [desktop_original, code_original, desktop_original, None]
    assert syncs[1] == [desktop_original, code_original, desktop_original, code_original]
    assert "vectorworks-2027" in syncs[2][0]
    assert syncs[2] == syncs[3]
    assert syncs[4] == syncs[1]


@pytest.mark.parametrize("original_desktop", [True, False])
@pytest.mark.parametrize("edit", [None, "in-place", "replace"])
def test_setup_rolls_back_unobserved_desktop_publication(setup, original_desktop, edit):
    _, home, desktop, code, _, _, env = setup
    original_code = code.read_bytes()
    original = desktop.read_bytes() if original_desktop else None
    if original is None:
        desktop.unlink()
    if edit:
        env["EDIT_AFTER_PUBLICATION"] = edit
    _wrap_setup_python(setup, """
import os, sys
from pathlib import Path

replace = os.replace
original_stat = os.stat
home = Path.home()
desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"
armed = False

def publish(source, target, **options):
    global armed
    replace(source, target, **options)
    if target == desktop.name and not (home / "interrupted").exists():
        armed = True

def inspect(name, *args, **options):
    global armed
    if armed and name == desktop.name:
        armed = False
        (home / "interrupted").touch()
        edit = os.environ.get("EDIT_AFTER_PUBLICATION")
        if edit:
            entry = original_stat(desktop)
            data = desktop.read_bytes()
            if edit == "in-place":
                desktop.write_bytes(b" " + data[1:])
                os.utime(desktop, ns=(entry.st_atime_ns, entry.st_mtime_ns))
            else:
                alternate = desktop.with_name("independent")
                alternate.write_bytes(data)
                alternate.chmod(entry.st_mode & 0o777)
                os.utime(alternate, ns=(entry.st_atime_ns, entry.st_mtime_ns))
                replace(alternate, desktop)
                (home / "independent-inode").write_text(str(original_stat(desktop).st_ino))
        raise InterruptedError("Desktop publication inspection interrupted")
    return original_stat(name, *args, **options)

os.replace = publish
os.stat = inspect
exec(sys.argv[-1])
""")
    result = _run(setup)
    assert (home / "interrupted").is_file(), result.stderr
    assert result.returncode != 0 and "Desktop publication inspection interrupted" in result.stderr
    assert code.read_bytes() == original_code
    assert not (home / "calls.jsonl").exists()
    if edit:
        if edit == "in-place":
            assert desktop.read_bytes().startswith(b" ")
        else:
            assert desktop.stat().st_ino == int((home / "independent-inode").read_text())
        assert f"Could not restore {desktop}" in result.stderr
    else:
        after = desktop.read_bytes() if desktop.exists() else None
        assert after == original
        assert "Could not restore" not in result.stderr


def test_setup_checks_backup_before_uv_bootstrap(setup):
    _, home, desktop, _, _, stubs, _ = setup
    (stubs / "uvx").unlink()
    backup = desktop.with_name(desktop.name + ".bak-vwmcp")
    backup.symlink_to(home / "missing target")
    result = _run(setup)
    assert result.returncode != 0 and str(backup) in result.stderr
    assert backup.is_symlink()
    assert not (home / "calls.jsonl").exists()


def test_setup_preserves_temp_exchanged_for_link(setup):
    _, home, desktop, code, _, _, _ = setup
    before = desktop.read_bytes(), code.read_bytes()
    target = home / "preserved"
    target.write_bytes(b"preserve this")
    _wrap_setup_python(setup, """
import os, stat, sys
from pathlib import Path

fsync = os.fsync
home = Path.home()
desktop = home / "Library/Application Support/Claude/claude_desktop_config.json"

def exchange(fd):
    fsync(fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return
    for path in desktop.parent.glob("." + desktop.name + ".bak-vwmcp.*"):
        if path.stat().st_ino == os.fstat(fd).st_ino:
            path.unlink()
            path.symlink_to(home / "preserved")
            (home / "exchanged").touch()

os.fsync = exchange
exec(sys.argv[-1])
""")
    result = _run(setup)
    assert (home / "exchanged").is_file()
    assert result.returncode != 0 and "non-link file" in result.stderr
    leftover, = desktop.parent.glob("." + desktop.name + ".bak-vwmcp.*")
    assert leftover.readlink() == target
    assert target.read_bytes() == b"preserve this"
    assert not desktop.with_name(desktop.name + ".bak-vwmcp").exists()
    assert (desktop.read_bytes(), code.read_bytes()) == before
    assert not (home / "calls.jsonl").exists()


def test_setup_removes_new_regular_config_on_install_failure(setup):
    _, home, desktop, code, _, _, env = setup
    original_desktop = desktop.read_bytes()
    code.unlink()
    env["FAIL_INSTALL"] = "1"
    result = _run(setup)
    assert result.returncode != 0 and "exit status 96" in result.stderr
    assert not code.exists()
    assert desktop.read_bytes() == original_desktop
    assert not (home / "bridge-installed").exists()


@pytest.mark.parametrize(("client", "initial_registration"), [
    ("desktop", "unrelated"), ("code", "unrelated"), ("code", "absent"), ("code", "matching"),
])
def test_setup_rollback_preserves_independent_regular_update(setup, client, initial_registration):
    _, home, desktop, code, _, _, env = setup
    if initial_registration == "absent":
        code.unlink()
    if initial_registration == "matching":
        code.write_bytes(b'{"mcpServers":{"vectorworks-2027":{"command":"restore-me"}}}')
    path, other = (desktop, code) if client == "desktop" else (code, desktop)
    original_other = other.read_bytes()
    env.update(FAIL_INSTALL="1", EXCHANGE_DURING_ROLLBACK=str(path.relative_to(home)))
    result = _run(setup)
    assert (home / "exchanged").is_file()
    assert result.returncode != 0 and "exit status 96" in result.stderr
    assert path.read_bytes() == b"independent update"
    assert f"Could not restore {path}" in result.stderr
    assert other.read_bytes() == original_other
    verbs = ["remove", "add"] if initial_registration == "matching" else ["add"]
    assert [call[2] for call in _calls(home) if call[:2] == ["claude", "mcp"]] == verbs


@pytest.mark.parametrize(("change", "diagnostic"), [
    ("wheel", "differs from the qualified local wheel"),
    ("clients", "Quit Claude Desktop and Claude Code"),
])
def test_setup_revalidates_after_uv_bootstrap_before_config_changes(setup, change, diagnostic):
    _, home, desktop, code, _, stubs, env = setup
    original = desktop.read_bytes(), code.read_bytes()
    fixture_uvx = stubs / "uvx-fixture"
    (stubs / "uvx").rename(fixture_uvx)
    (stubs / "pgrep").write_text('#!/bin/bash\nif [ -e "$HOME/client-started" ]; then exit 0; fi\nexit 1\n')
    env.update(MOCK_BOOTSTRAP=change, MOCK_BOOTSTRAP_UVX=str(fixture_uvx))
    result = _run(setup)
    assert result.returncode != 0 and diagnostic in result.stderr
    assert _calls(home) == [["curl", "-LsSf", "https://astral.sh/uv/install.sh"]]
    assert (desktop.read_bytes(), code.read_bytes()) == original
    assert not any(path.with_name(path.name + ".bak-vwmcp").exists() for path in (desktop, code))
    assert not (home / "bridge-installed").exists()
