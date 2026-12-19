"""Independent drawing predicates shared by the checked job and native launcher."""

from functools import wraps
from pathlib import Path
import re
import sys

from . import cc_state

RUNTIME_ID = "05c1c3bc137135d99a0939e036d5765beb88319ee5412d518f22fbd7a060c7cc"


TESTED_BUILDS = {(31, 7, 0, 1, 879357)}
_SIGNALS = {"???", "HDMI", "LINE"}
_EXPANDED = "((ALL) & INOBJECT & INSYMBOL & INVIEWPORT)"
_ORDINARY = "(PON='Circuit')"
_ENDS = (("source", "Src", "OUT"), ("destination", "Dst", "IN"))
_ENDPOINT_FIELDS = ("Src_Dev_Name", "Src_Skt_Name", "Dst_Dev_Name", "Dst_Skt_Name")
_ALIAS_CANDIDATES = {"Device-External", "CC Adaptor", "PanelConnector", "PanelLayout"}
_UNRELATED_SIGNATURES = {"Lighting Device": {"UniverseAddress"}}
_HEADER = (
    ("Cable", "", "", "", "", "Source", "", "", "", "", "", "", "",
     "Destination", "", "", "", "", "", "", "", ""),
    ("Number", "Cable", "Signal", "Circuits", "Est. Length", "Room", "Rack", "U",
     "Slot", "Device Name", "Socket_Name", "Adapter", "Connector", "Room", "Rack",
     "U", "Slot", "Device Name", "Socket_Name", "Adapter", "Connector", "Route"),
    ("Number", "Cable", "Signal", "Circuits", "Est. Length", "Src_Room", "Src_Rack",
     "Src_RackU", "Src_Slot", "Src_Dev_Name", "Src_Skt_Name", "Src_Adapter",
     "Src_Skt_Conn", "Dst_Room", "Dst_Rack", "Dst_RackU", "Dst_Slot", "Dst_Dev_Name",
     "Dst_Skt_Name", "Dst_Adapter", "Dst_Skt_Conn", "Route"),
)


class Mismatch(ValueError):
    """A known drawing fact contradicts the stage or requested pair."""


class Unreadable(ValueError):
    """A required drawing fact cannot be established."""


def _read(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (Mismatch, Unreadable):
            raise
        except Exception as exc:
            raise Unreadable("Unable to read ConnectCAD drawing during " + fn.__name__) from exc
    return checked


def _nil(handle):
    return handle is None or str(handle) == "0"


def _same(left, right):
    return not _nil(left) and not _nil(right) and str(left) == str(right)


def _object_type(vs, handle):
    if _nil(handle):
        raise Unreadable("A required object handle is nil")
    kind = vs.GetTypeN(handle)
    if type(kind) is not int or kind <= 0:
        raise Unreadable("A drawing object handle is invalid")
    return kind


def _count(value, label):
    if type(value) is not int or value < 0:
        raise Unreadable("Invalid " + label + " count")
    return value


def _text(value, label, *, blank=True):
    if type(value) is not str or "\0" in value or (not blank and not value.strip()):
        raise Unreadable("Unreadable " + label)
    return value


def _uuid(vs, handle, label):
    value = vs.GetObjectUuid(handle)
    if not cc_state.valid_uuid(value) or not _same(vs.GetObjectByUuid(value), handle):
        raise Unreadable("Cannot establish an exact " + label + " UUID")
    return value


@_read
def same_document(left, right):
    """Compare saved document dictionaries by path and available file identity."""
    first, second = Path(left["path"]), Path(right["path"])
    if not first.is_absolute() or not second.is_absolute():
        raise Unreadable("Expected absolute saved drawing paths")
    if first == second:
        return True
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


@_read
def context(vs, document, pin=None):
    """Return record-ready document/layer pins, or recheck an existing record."""
    if sys.platform != "darwin":
        raise Unreadable("ConnectCAD requires a tested macOS build")
    build = tuple(vs.GetVersionEx())
    if any(type(part) is not int for part in build) or build not in TESTED_BUILDS:
        raise Unreadable("ConnectCAD requires a tested macOS build")
    if vs.GetPref(6756) is not False:
        raise Unreadable("ConnectCAD requires top-level editing")

    name = _text(vs.GetFName(), "active drawing name", blank=False)
    if Path(name).name != name or name in (".", "..") or name != document["name"]:
        raise Unreadable("The active drawing name differs from the requested name")
    path = Path(_text(vs.GetFPathName(), "active drawing path", blank=False))
    if not path.is_absolute():
        raise Unreadable("Open the drawing by its absolute saved path")
    if path.is_dir():
        path = path / name
    if path.name != name or not path.is_file():
        raise Unreadable("Cannot establish the active saved drawing path")
    path = path.resolve(strict=True)
    if path.name != name:
        raise Unreadable("The resolved drawing path differs from the active drawing name")
    actual = {"name": name, "path": str(path)}
    if pin is None:
        if not same_document(actual, document):
            raise Unreadable("The active saved drawing path differs from the requested path")
    elif actual != document or actual != pin["document"]:
        raise Unreadable("The active saved drawing path differs from the pinned path")

    layer = vs.ActLayer()
    if _object_type(vs, layer) != 31:
        raise Unreadable("An active design layer is required")
    selector = vs.GetObjectVariableInt(layer, 154)
    if type(selector) is not int or selector != 1:
        raise Unreadable("An active design layer is required")
    layer_name = _text(vs.GetLName(layer), "active layer name", blank=False)
    layer_uuid = _uuid(vs, layer, "active layer")
    if pin is not None and (layer_name != pin["layer"] or layer_uuid != pin["layer_uuid"]):
        raise Unreadable("The active design layer differs from the pinned layer")
    return {"document": actual, "layer": layer_name, "layer_uuid": layer_uuid}


def _walk(first, following, label):
    seen = set()
    member = first
    while not _nil(member):
        identity = str(member)
        if identity in seen:
            raise Unreadable("Repeated handle in " + label + " walk")
        seen.add(identity)
        yield member
        member = following(member)


def _layers(vs, active):
    count = _count(vs.NumLayers(), "layer")
    traversed = active_seen = 0
    for handle in _walk(vs.FLayer(), vs.NextLayer, "layer"):
        if _object_type(vs, handle) != 31:
            raise Unreadable("Invalid layer in layer walk")
        outcome = vs.IsLayerReferenced(handle)
        if not isinstance(outcome, (tuple, list)) or len(outcome) != 2 or outcome[0] is not False:
            raise Unreadable("Referenced or indeterminate layer in drawing coverage")
        traversed += 1
        active_seen += _same(handle, active)
    if traversed != count:
        raise Unreadable("Incomplete layer walk")
    if active_seen != 1:
        raise Unreadable("The active layer is missing from the layer walk")


def _plugin(vs, handle):
    if _object_type(vs, handle) != 86:
        return None, None
    parametric = vs.GetParametricRecord(handle)
    _object_type(vs, parametric)
    return _text(vs.GetName(parametric), "parametric record name", blank=False), parametric


def _objects(vs, criteria):
    members = []
    vs.ForEachObject(members.append, criteria)
    return members


def _circuit(vs, circuits, handle):
    uuid = _uuid(vs, handle, "Circuit")
    if uuid in circuits:
        raise Unreadable("Duplicate Circuit UUID in object walk")
    circuits[uuid] = handle


@_read
def scan(vs):
    """Collect the proved Circuit census and expanded plug-in handle domain."""
    active = vs.ActLayer()
    _layers(vs, active)
    expanded = _objects(vs, _EXPANDED)
    if not expanded:
        raise Unreadable("Expanded drawing coverage is empty")
    circuits = {}
    plugins = {}
    for handle in expanded:
        name, parametric = _plugin(vs, handle)
        if name == "Circuit":
            _circuit(vs, circuits, handle)
        elif name is not None:
            plugins[str(handle)] = (handle, name, parametric)
    ordinary = {}
    for handle in _objects(vs, _ORDINARY):
        name, _ = _plugin(vs, handle)
        if name != "Circuit":
            raise Unreadable("Ordinary Circuit walk returned another object type")
        _circuit(vs, ordinary, handle)
    if any(not _same(circuits.get(uuid), handle) for uuid, handle in ordinary.items()):
        raise Unreadable("Expanded drawing coverage misses an ordinary Circuit")
    return {"circuits": circuits, "plugins": plugins, "active": active}


def _signature(vs, parametric, name):
    count = _count(vs.NumFields(parametric), name + " record field")
    fields = [_text(vs.GetFldName(parametric, i), name + " field name", blank=False)
              for i in range(1, count + 1)]
    if len(set(fields)) != count:
        raise Unreadable("Duplicated field names in " + name + " record")
    return set(fields)


def _fields(vs, handle, parametric, name, fields):
    missing = set(fields) - _signature(vs, parametric, name)
    if missing:
        raise Unreadable("Missing " + name + " record fields: " + ", ".join(sorted(missing)))
    return {field: _text(vs.GetRField(handle, name, field), name + "." + field) for field in fields}


def _profile_members(vs, group):
    first = vs.FInGroup(group)
    members = []
    for member in _walk(first, vs.NextObj, "Device profile"):
        _object_type(vs, member)
        if not _same(vs.GetParent(member), group):
            raise Unreadable("Expected a direct member of the Device profile")
        if not members:
            try:
                has_previous = not _nil(vs.PrevObj(member))
            except Exception as exc:
                raise Unreadable("Cannot read the predecessor of the first Device profile member") from exc
            if has_previous:
                raise Unreadable("The first Device profile member has a preceding object")
        members.append(member)

    shallow_first = vs.FInGroup(group)
    if not _same(first, shallow_first):
        raise Unreadable("Cannot establish a stable first member of the Device profile")
    _object_type(vs, shallow_first)
    if not _same(vs.GetParent(shallow_first), group):
        raise Unreadable("The first member is no longer in the Device profile")
    shallow = []
    callback_error = None

    def collect(member):
        nonlocal callback_error
        try:
            shallow.append(str(member))
        except Exception as exc:
            callback_error = exc
        return False

    vs.ForEachObjectInList(collect, 0, 0, shallow_first)
    if callback_error is not None:
        raise Unreadable("Cannot read a Device profile callback handle") from callback_error
    if len(shallow) != len(members):
        raise Unreadable("Incomplete Device profile walk")
    if any(identity != str(member) for identity, member in zip(shallow, members)):
        raise Unreadable("Device profile walks disagree on member identity or order")
    return members


def _require_unrelated_pio(vs, name, parametric):
    if name in _ALIAS_CANDIDATES:
        raise Unreadable("Unqualified ConnectCAD alias candidate: " + name)
    signature = _UNRELATED_SIGNATURES.get(name)
    if not signature or not signature <= _signature(vs, parametric, name):
        raise Unreadable("Unclassified plug-in in ConnectCAD lookup: " + name)


def _sockets(vs, device, scope):
    group = vs.GetCustomObjectProfileGroup(device)
    if _nil(group):
        return []
    if _object_type(vs, group) != 11:
        raise Unreadable("Invalid Device profile group")
    sockets = []
    for member in _profile_members(vs, group):
        name, parametric = _plugin(vs, member)
        if name == "Socket":
            fields = _fields(vs, member, parametric, name, ("name", "type", "signal"))
            sockets.append((member, _uuid(vs, member, "profile Socket"), fields))
        elif name == "Device":
            reached = scope["plugins"].get(str(member))
            if reached is None or reached[1] != "Device":
                raise Unreadable("Expanded drawing coverage misses a profile Device")
        elif name == "Circuit":
            uuid = _uuid(vs, member, "profile Circuit")
            if not _same(scope["circuits"].get(uuid), member):
                raise Unreadable("Expanded drawing coverage misses a profile Circuit")
        elif name is not None:
            _require_unrelated_pio(vs, name, parametric)
    return sockets


def _key(value):
    return value.strip().casefold()


def _devices(vs, scope):
    devices = []
    for handle, name, parametric in scope["plugins"].values():
        if name == "Device":
            fields = _fields(vs, handle, parametric, name, ("name", "type"))
            if _key(fields["type"]) == "external":
                raise Unreadable("Unqualified ConnectCAD alias candidate: External Device type")
            if "<ext>" in _key(fields["name"]):
                raise Unreadable("Unqualified ConnectCAD alias candidate: Device name marker <EXT>")
            devices.append((handle, fields, _sockets(vs, handle, scope)))
        elif name != "Socket":
            _require_unrelated_pio(vs, name, parametric)
    return devices


def _selected_handle(vs, uuid, name):
    if not cc_state.valid_uuid(uuid):
        raise Unreadable("Invalid selected " + name + " UUID")
    handle = vs.GetObjectByUuid(uuid)
    if _nil(handle):
        raise Mismatch("The selected " + name + " is missing")
    if _uuid(vs, handle, name) != uuid:
        raise Unreadable("The selected " + name + " UUID lookup disagrees")
    return handle


def _selected_device(vs, plugins, uuid):
    handle = _selected_handle(vs, uuid, "Device")
    reached = plugins.get(str(handle))
    if reached is None:
        raise Unreadable("Expanded drawing coverage misses the selected Device")
    if reached[1] != "Device":
        raise Mismatch("The selected Device plug-in type changed")
    return handle


def _signal(signal):
    if type(signal) is not str or signal not in _SIGNALS:
        raise Mismatch("Unsupported ConnectCAD signal")
    return signal


def _literal(value):
    if (type(value) is not str or value.endswith(" ")
            or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,62}", value)):
        raise Mismatch("Unsupported ConnectCAD worksheet literal")
    return value


@_read
def pair(vs, scan, ids, signal):
    """Resolve exact Device and Socket pins for an ordered source/destination."""
    _signal(signal)
    plugins = scan["plugins"]
    devices = _devices(vs, scan)
    active = scan["active"]
    selected = {}
    for end, _, direction in _ENDS:
        device_uuid = ids[end]["device_uuid"]
        socket_uuid = ids[end]["socket_uuid"]
        device = _selected_device(vs, plugins, device_uuid)
        socket = _selected_handle(vs, socket_uuid, "Socket")
        if _plugin(vs, socket)[0] != "Socket":
            raise Mismatch("The selected Socket plug-in type changed")
        owners = [(handle, fields, sockets, socket_fields)
                  for handle, fields, sockets in devices
                  for member, uuid, socket_fields in sockets
                  if uuid == socket_uuid and _same(member, socket)]
        if len(owners) != 1:
            raise Mismatch("Expected exactly one Device profile owner for the " + end + " Socket")
        owner, fields, sockets, socket_fields = owners[0]
        if not _same(owner, device):
            raise Mismatch("The " + end + " Socket belongs to another Device")
        layer, parent = vs.GetLayer(owner), vs.GetParent(owner)
        if _object_type(vs, layer) != 31:
            raise Unreadable("Invalid layer handle for the " + end + " Device")
        _object_type(vs, parent)
        if not _same(layer, active) or not _same(parent, active):
            raise Mismatch("The " + end + " Device must be top-level on the active design layer")
        if fields["type"] not in ("Generic", "VideoDA"):
            raise Mismatch("Unsupported " + end + " Device type")
        name, socket_name = _literal(fields["name"]), _literal(socket_fields["name"])
        if sum(_key(other["name"]) == _key(name) for _, other, _ in devices) != 1:
            raise Mismatch("The " + end + " Device name is ambiguous")
        if sum(_key(other["name"]) == _key(socket_name) for _, _, other in sockets) != 1:
            raise Mismatch("The " + end + " Socket name is ambiguous")
        if socket_fields["type"] != direction or socket_fields["signal"] != signal:
            raise Mismatch("The " + end + " Socket must be " + direction + " with signal " + signal)
        selected[end] = {"device_uuid": device_uuid, "socket_uuid": socket_uuid,
                         "device": name, "socket": socket_name, "device_type": fields["type"]}
    return selected


def _circuit_fields(vs, handle, fields):
    name, parametric = _plugin(vs, handle)
    if name != "Circuit":
        raise Unreadable("The identified Circuit record is unreadable")
    return _fields(vs, handle, parametric, name, fields)


@_read
def unused(vs, scan, record):
    """Require both selected endpoints and the reserved number to be free."""
    selected = {(_key(record[end]["device"]), _key(record[end]["socket"])) for end, _, _ in _ENDS}
    number = _key(record["circuit_number"])
    for handle in scan["circuits"].values():
        fields = _circuit_fields(vs, handle, ("Number",) + _ENDPOINT_FIELDS)
        if _key(fields["Number"]) == number:
            raise Mismatch("The reserved Circuit number is already in use")
        for _, prefix, _ in _ENDS:
            endpoint = (_key(fields[prefix + "_Dev_Name"]), _key(fields[prefix + "_Skt_Name"]))
            if endpoint in selected:
                raise Mismatch("A selected endpoint already appears in a Circuit record")


@_read
def pinned_scan_layer(vs, census, pins):
    """Require the census to use the design layer established by context."""
    active = census["active"]
    if _uuid(vs, active, "active layer") != pins["layer_uuid"]:
        raise Unreadable("The Circuit scan does not use the pinned design layer")
    return active


def preflight_picker(vs, record):
    """Re-establish the exact drawing facts that made this stage ready."""
    context(vs, record["document"], record)
    census = scan(vs)
    pinned_scan_layer(vs, census, record)
    pins = pair(vs, census, record, record["signal"])
    if any(record[end] != pin for end, pin in pins.items()):
        raise Mismatch("The pinned ConnectCAD pair has changed")
    if set(census["circuits"]) != set(record["baseline"]):
        raise Mismatch("The Circuit UUID baseline has changed")
    unused(vs, census, record)
    matrix(vs, record)


def cells(record):
    """Build the exact four ordinary worksheet rows from stage literals."""
    row = [""] * 22
    for column, value in ((1, record["circuit_number"]),
                          (10, record["source"]["device"]), (11, record["source"]["socket"]),
                          (18, record["destination"]["device"]), (19, record["destination"]["socket"])):
        row[column - 1] = _literal(value)
    row[2] = _signal(record["signal"])
    row[3] = "1"
    return _HEADER + (tuple(row),)


@_read
def owned(vs, record):
    """Find the exact owned worksheet, or establish double absence."""
    uuid = record["worksheet_uuid"]
    if not cc_state.valid_uuid(uuid):
        raise Unreadable("No known worksheet UUID")
    name = _text(record["worksheet_name"], "worksheet name", blank=False)
    by_uuid, by_name = vs.GetObjectByUuid(uuid), vs.GetObject(name)
    if _nil(by_uuid) and _nil(by_name):
        return None
    if _nil(by_uuid) or _nil(by_name):
        raise Mismatch("The worksheet UUID and name disagree")
    if _object_type(vs, by_uuid) != 18 or _object_type(vs, by_name) != 18:
        raise Mismatch("The owned object is not a worksheet")
    if not _same(by_uuid, by_name):
        raise Mismatch("The worksheet UUID and name resolve to different objects")
    read_uuid = vs.GetObjectUuid(by_uuid)
    if not cc_state.valid_uuid(read_uuid):
        raise Unreadable("Unreadable worksheet UUID")
    if read_uuid != uuid or _text(vs.GetName(by_uuid), "worksheet name", blank=False) != name:
        raise Mismatch("The owned worksheet UUID or name changed")
    return by_uuid


@_read
def matrix(vs, record):
    """Require the complete stored and displayed pre-import worksheet matrix."""
    handle = owned(vs, record)
    if handle is None:
        raise Mismatch("The owned worksheet is missing")
    rows, columns = vs.GetWSRowColumnCount(handle)
    if (_count(rows, "worksheet row"), _count(columns, "worksheet column")) != (4, 22):
        raise Mismatch("Worksheet dimensions changed")
    for row, values in enumerate(cells(record), start=1):
        database = vs.IsWSDatabaseRow(handle, row)
        if type(database) is not bool:
            raise Unreadable("Cannot establish worksheet row type")
        if database:
            raise Mismatch("Worksheet database row at %d" % row)
        for column, expected in enumerate(values, start=1):
            stored = _text(vs.GetWSCellFormula(handle, row, column), "worksheet formula")
            displayed = _text(vs.GetWSCellString(handle, row, column), "worksheet display")
            if stored != expected or displayed != expected:
                raise Mismatch("Worksheet cell changed at row %d, column %d" % (row, column))


def _attachment(vs, record, handle, active):
    layer = vs.GetLayer(handle)
    if _object_type(vs, layer) != 31:
        raise Unreadable("Cannot read the new Circuit's layer")
    if not _same(layer, active):
        raise Mismatch("The new Circuit is on a different layer")
    expected = {"Number": record["circuit_number"], "Signal": record["signal"]}
    for end, prefix, _ in _ENDS:
        expected[prefix + "_Dev_Name"] = record[end]["device"]
        expected[prefix + "_Skt_Name"] = record[end]["socket"]
        expected[prefix + "_Skt_Circs"] = "1"
        expected["__" + prefix + "_ID"] = ""
    fields = _circuit_fields(vs, handle, expected)
    for name, value in expected.items():
        if fields[name] != value:
            raise Mismatch("Circuit record disagrees with stage at " + name)


@_read
def _observe_delta(vs, record, scan):
    active = pinned_scan_layer(vs, scan, record)
    current = pair(vs, scan, record, record["signal"])
    if any(current[end] != record[end] for end, _, _ in _ENDS):
        raise Mismatch("The selected ConnectCAD pair changed")
    circuits = scan["circuits"]
    baseline = set(record["baseline"])
    if baseline - circuits.keys():
        raise Mismatch("An original Circuit is missing")
    additions = circuits.keys() - baseline
    verified = record["circuit_uuid"]
    if verified is not None and verified not in additions:
        raise Mismatch("The first verified Circuit is missing or was replaced")
    if len(additions) > 1:
        raise Mismatch("More than one Circuit was added")
    if additions:
        uuid, = additions
        _attachment(vs, record, circuits[uuid], active)
        return "verified", uuid, None
    if record["returned"] is not True:
        raise Unreadable("The picker was interrupted and no new Circuit is observable")
    unused(vs, scan, record)
    matrix(vs, record)
    return "no_change", None, None


def delta(vs, record, scan):
    """Classify a fresh Circuit census against a validated stage record."""
    try:
        return _observe_delta(vs, record, scan)
    except Mismatch as exc:
        return "drift", None, str(exc)
    except Unreadable as exc:
        return "unresolved", None, str(exc)
