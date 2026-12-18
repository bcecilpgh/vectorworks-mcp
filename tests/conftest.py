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


@pytest.fixture(autouse=True)
def offline_syslog(monkeypatch):
    """Capture any macOS menu diagnostics without using the system log."""
    logger = types.ModuleType("syslog")
    logger.LOG_NOTICE = 5
    logger.messages = []
    logger.syslog = lambda priority, message: logger.messages.append((priority, message))
    monkeypatch.setitem(sys.modules, "syslog", logger)
    return logger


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
    # Child Python processes also need a local substitute for the system log.
    offline_modules = tmp_path / "offline-modules"
    offline_modules.mkdir()
    (offline_modules / "syslog.py").write_text(
        "LOG_NOTICE = 5\ndef syslog(priority, message):\n    pass\n",
        encoding="utf-8",
    )
    # Retain the controller's offline process guard, when running through it.
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (
        str(offline_modules), str(HOST_SOURCE), str(BRIDGE_SOURCE), env.get("PYTHONPATH", "")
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


class FakeConnectCADDrawing:
    """Mutable fake handles and independent readback surfaces for ConnectCAD tests."""

    def __init__(self, path):
        self.path = path
        self.reported_path = str(path)
        self.name = path.name
        self.version = (31, 7, 0, 1, 879357)
        self.nested = False
        self.objects = {}
        self.expanded = []
        self.ordinary = []
        self.layers = []
        self.references = {}
        self.layer_next = {}
        self.member_next = {}
        self.uuid_lookup = {}
        self.name_lookup = {}
        self.profile_members = {}
        self.generated_sockets = {}
        self.field_reads = []
        self.layer_reads = []
        self.positions = {"formula": set(), "display": set()}
        self.dimensions = (4, 22)
        self.database_rows = {}
        self.formula = []
        self.display = []
        self.active = self.add_layer("Design")
        self.design_type = 1

    def obj(self, kind, name="", fields=None, *, layer=None, parent=None, expanded=True):
        h = len(self.objects) + 1
        self.objects[h] = dict(kind=kind, name=name, layer=layer, parent=parent, uuid=None)
        if fields is not None:
            self.objects[h]["record"] = self.obj(47, name, expanded=False)
            self.objects[h]["fields"] = fields
            self.objects[self.objects[h]["record"]]["signature"] = list(fields)
        if expanded:
            self.expanded.append(h)
        return h

    def identify(self, h):
        value = f"aabbccdd-0000-4000-8000-{h:012d}"
        self.objects[h]["uuid"] = value
        self.uuid_lookup[value] = h
        return value

    def add_layer(self, name, *, reference=False):
        h = self.obj(31, name, expanded=False)
        self.layers.append(h)
        self.references[h] = (reference, "")
        self.identify(h)
        return h

    def device(self, name, socket, direction, *, device_type="Generic", signal="LINE",
               layer=None, parent=None):
        layer = self.active if layer is None else layer
        parent = layer if parent is None else parent
        device = self.obj(86, "Device", dict(name=name, type=device_type), layer=layer, parent=parent)
        group = self.obj(11, expanded=False)
        self.objects[device]["profile"] = group
        self.profile_members[group] = [self.obj(kind, parent=group, expanded=False)
                                       for kind in (2, 15, 15)]
        member = self.socket(group, socket, direction, signal)
        generated = self.obj(86, "Socket", self.fields(member).copy(), layer=layer, parent=device)
        self.identify(generated)
        self.generated_sockets[member] = generated
        self.identify(device)
        return device, member

    def socket(self, profile, name, direction, signal):
        h = self.obj(86, "Socket", dict(name=name, type=direction, signal=signal),
                     parent=profile, expanded=False)
        self.profile_members.setdefault(profile, []).append(h)
        self.identify(h)
        return h

    def circuit(self, fields=None, *, layer=None, ordinary=True):
        h = self.obj(86, "Circuit", fields if fields is not None else {}, layer=layer)
        if ordinary:
            self.ordinary.append(h)
        self.identify(h)
        return h

    def worksheet(self, name, rows):
        h = self.obj(18, name, expanded=False)
        self.identify(h)
        self.name_lookup[name] = h
        self.formula = list(map(list, rows))
        self.display = list(map(list, rows))
        return h

    def fields(self, h):
        return self.objects[h]["fields"]

    def profile(self, h):
        return self.objects[h]["profile"]

    def signature(self, h):
        return self.objects[self.GetParametricRecord(h)]["signature"]

    def GetVersionEx(self):
        return self.version

    def GetPref(self, selector):
        assert selector == 6756
        return self.nested

    def GetFName(self):
        return self.name

    def GetFPathName(self):
        return self.reported_path

    def ActLayer(self):
        return self.active

    def GetObjectVariableInt(self, h, selector):
        assert h == self.active and selector == 154
        return self.design_type

    def GetLName(self, h):
        return self.GetName(h)

    def GetObjectUuid(self, h):
        return self.objects[h]["uuid"]

    def GetObjectByUuid(self, uuid):
        return self.uuid_lookup.get(uuid, 0)

    def GetObject(self, name):
        return self.name_lookup.get(name, 0)

    def GetName(self, h):
        return self.objects[h]["name"]

    def GetTypeN(self, h):
        return self.objects.get(h, {}).get("kind", 0)

    def GetParametricRecord(self, h):
        return self.objects[h].get("record", 0)

    def IsLayerReferenced(self, h):
        return self.references[h]

    def FLayer(self):
        return next(iter(self.layers), 0)

    def NextLayer(self, h):
        return self.layer_next.get(h, self._following(self.layers, h))

    def NumLayers(self):
        return len(self.layers)

    def ForEachObject(self, collect, criteria):
        nodes = {"((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)": self.expanded,
                 "(PON='Circuit')": self.ordinary}[criteria]
        for h in nodes:
            collect(h)

    def GetLayer(self, h):
        self.layer_reads.append(h)
        return self.objects[h]["layer"]

    def GetParent(self, h):
        return self.objects[h]["parent"]

    def GetCustomObjectProfileGroup(self, h):
        return self.objects[h].get("profile", 0)

    def FInGroup(self, h):
        return next(iter(self.profile_members.get(h, ())), 0)

    def PrevObj(self, h):
        members = self.profile_members[self.GetParent(h)]
        index = members.index(h)
        return members[index - 1] if index else 0

    def NextObj(self, h):
        if h in self.member_next:
            return self.member_next[h]
        return self._following(self.profile_members[self.GetParent(h)], h)

    def ForEachObjectInList(self, collect, obj_options, trav_options, first):
        assert (obj_options, trav_options) == (0, 0)
        assert first
        members = self.profile_members[self.GetParent(first)]
        for handle in members[members.index(first):]:
            assert collect(handle) is False

    @staticmethod
    def _following(handles, h):
        index = handles.index(h) + 1
        return handles[index] if index < len(handles) else 0

    def NumFields(self, h):
        return len(self.objects[h]["signature"])

    def GetFldName(self, h, index):
        return self.objects[h]["signature"][index - 1]

    def GetRField(self, h, record, field):
        assert self.objects[h]["name"] == record
        self.field_reads.append((h, field))
        return self.fields(h).get(field, "")

    def GetWSRowColumnCount(self, h):
        return self.dimensions

    def IsWSDatabaseRow(self, h, row):
        return self.database_rows.get(row, False)

    def GetWSCellFormula(self, h, row, column):
        self.positions["formula"].add((row - 1) * 22 + column - 1)
        return self.formula[row - 1][column - 1]

    def GetWSCellString(self, h, row, column):
        self.positions["display"].add((row - 1) * 22 + column - 1)
        return self.display[row - 1][column - 1]


@pytest.fixture
def fake_cc_vs(tmp_path):
    path = tmp_path / "Résumé.vwx"
    path.touch()
    return FakeConnectCADDrawing(path)
