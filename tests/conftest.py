import os
import sys
import tempfile
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
HOST_SOURCE = ROOT / "src"
BRIDGE_SOURCE = ROOT / "vw-plugin" / "vwmcp"
sys.path[:0] = [str(HOST_SOURCE), str(BRIDGE_SOURCE)]

# Set test defaults before importing modules that cache paths at import time.
_scratch = tempfile.TemporaryDirectory(prefix="vwmcp-tests-")
sandbox = Path(_scratch.name).resolve()
for key in list(os.environ):
    if key.startswith("VWMCP_"):
        del os.environ[key]
for key, name in (("HOME", "user"), ("VWMCP_HOME", "bridge")):
    path = sandbox / name
    path.mkdir()
    os.environ[key] = str(path)
if os.name == "nt":
    os.environ["USERPROFILE"] = os.environ["HOME"]
os.environ["VWMCP_TRIGGER"] = "manual"
os.environ["VWMCP_VW_VERSION"] = "2026"

import vwmcp_bridge

from vwmcp import client, documents

assert Path(client.__file__).resolve() == HOST_SOURCE / "vwmcp" / "client.py"
assert Path(vwmcp_bridge.__file__).resolve() == BRIDGE_SOURCE / "vwmcp_bridge.py"
assert Path.home().resolve() == sandbox / "user"
assert client.DEFAULT_ROOT.resolve() == documents.DEFAULT_ROOT.resolve() == sandbox / "bridge"
assert Path(vwmcp_bridge.DEFAULT_ROOT).resolve() == sandbox / "user" / ".vwmcp"


@pytest.fixture
def isolated_python(tmp_path):
    """Set process import roots explicitly for every new test Python process."""
    env = os.environ.copy()
    for key, name in (("HOME", "child-user"), ("VWMCP_HOME", "child-bridge")):
        path = (tmp_path / name).resolve()
        path.mkdir(exist_ok=True)
        env[key] = str(path)
    if os.name == "nt":
        env["USERPROFILE"] = env["HOME"]
    env["VWMCP_TRIGGER"] = "manual"
    # Retain the controller's offline process guard, when running through it.
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(HOST_SOURCE), str(BRIDGE_SOURCE), env.get("PYTHONPATH", "")
    )))
    return [str(HOST_SOURCE), str(BRIDGE_SOURCE)], env


@pytest.fixture
def fake_vs():
    """A stand-in for Vectorworks' built-in `vs` module."""
    vs = types.ModuleType("vs")
    vs.GetFName = lambda: "Plot.vwx"
    vs.calls = []
    return vs


@pytest.fixture
def root(tmp_path):
    return tmp_path / "vwmcp"


@pytest.fixture
def bridge_clock(monkeypatch):
    """Advance only the bridge client's clock at its polling boundary."""
    tick = 0
    wall_start = client.time.time()

    def sleep(seconds):
        nonlocal tick
        assert seconds > 0
        tick += seconds

    clock = types.SimpleNamespace(monotonic=lambda: tick, time=lambda: wall_start + tick,
                                  time_ns=lambda: int((wall_start + tick) * 10**9), sleep=sleep)
    monkeypatch.setattr(client, "time", clock)
    return clock
