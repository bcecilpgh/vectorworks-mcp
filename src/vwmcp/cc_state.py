"""One durable record per ConnectCAD stage, shared by the host and plug-in."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import stat
from typing import NamedTuple, Optional
from uuid import RFC_4122, UUID, uuid4

BRIDGE_VERSION = "0.3.0"
CIRCUIT_API = 1
RUNTIME_ID = "5ee9c7ac2ffd86f4306b1d24338ba45eda05b9fb2372c34e8d9ebdf53f11a318"

_ROOT = "connectcad-live"
_RECORD = "stage.json"
_PICKER = "picker.py"
_PACKAGE_LINE = b"# package: "
_PACKAGE_LIMIT = 4096
_SCRIPT_LIMIT = 16384
_LOCKS = ContextVar("connectcad_stage_locks", default=())
_TRANSITIONS = {
    "preparing": {"preparing", "ready", "cleaning"},
    "ready": {"invoking", "cleaning"},
    "invoking": {"returned", "checking"},
    "returned": {"checking"},
    "checking": {"checking", "verified", "no_change", "unresolved", "drift"},
    "verified": {"checking", "cleaning"},
    "no_change": {"checking", "cleaning"},
    "unresolved": {"checking"},
    "drift": {"checking"},
    "cleaning": set(),
}
_PINS = {"stage_id", "document", "layer", "layer_uuid", "source", "destination",
         "signal", "circuit_number", "worksheet_name", "baseline"}
_FIELDS = _PINS | {"worksheet_uuid", "phase", "returned", "error", "circuit_uuid"}
_END = {"device_uuid", "socket_uuid", "device", "socket", "device_type"}
_NEXT_STEP = {
    "preparing": "Inspect the worksheet in Vectorworks. Use cleanup only after ownership was captured.",
    "ready": "Use Tools → Plug-ins → Run Script. Confirm the exact worksheet name and cancel on mismatch.",
    "invoking": "Dismiss the picker if open, then verify the drawing.",
    "returned": "Verify the drawing.",
    "checking": "Verify the drawing again before cleanup.",
    "verified": "Use cleanup to remove the staging worksheet.",
    "no_change": "Use cleanup to remove the staging worksheet.",
    "unresolved": "Inspect the drawing and verify again.",
    "drift": "Inspect the drawing and verify again.",
    "cleaning": "Use cleanup again while this stage exists.",
}


class StateError(ValueError):
    """Missing, invalid or changed evidence cannot authorize an operation."""


class StateBusy(StateError):
    """A stage operation is in progress or changed the observed phase."""


class _SnapshotConflict(StateError):
    """An inconsistency also produced by an in-progress stage write."""


def _require(condition, problem):
    if not condition:
        raise StateError(problem)


def _sid(value):
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{32}", value),
             "Invalid ConnectCAD stage ID")
    token = UUID(value)
    _require(token.version == 4 and token.variant == RFC_4122, "Invalid ConnectCAD stage ID")
    return value


def valid_uuid(value):
    """Whether a Vectorworks UUID is a nonzero, canonical string."""
    if type(value) is not str:
        return False
    try:
        token = UUID(value)
    except ValueError:
        return False
    return token.int != 0 and str(token) == value


def _text(value, *, single_line=True):
    if (type(value) is not str or not value.strip() or "\0" in value
            or single_line and ("\r" in value or "\n" in value)):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _path(value):
    _require(_text(value) and value.startswith("/") and value != "/" and
             all(part and part not in (".", "..") for part in value[1:].split("/")),
             "Expected a canonical absolute path")
    return Path(value)


def _shape(obj, fields, label):
    _require(type(obj) is dict and obj.keys() == fields, "Invalid " + label + " fields")


def _endpoint(end):
    _shape(end, _END, "endpoint")
    for key in ("device", "socket"):
        name = end[key]
        _require(type(name) is str and re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,62}", name)
                 and not name.endswith(" "), "Unsupported worksheet literal")
    _require(type(end["device_type"]) is str and end["device_type"] in ("Generic", "VideoDA"),
             "Unsupported Device type")
    _require(all(valid_uuid(end[key]) for key in ("device_uuid", "socket_uuid")),
             "Invalid endpoint UUID")


def _validate(record, sid):
    _shape(record, _FIELDS, "stage")
    _require(_sid(record["stage_id"]) == sid, "Stage ID does not match its directory")
    document = record["document"]
    _shape(document, {"name", "path"}, "document")
    name = document["name"]
    _require(_text(name) and "/" not in name and name not in (".", ".."), "Invalid document name")
    path = _path(document["path"])
    _require(path.name == name, "Document name does not match the saved path basename")
    _require(_text(record["layer"]) and valid_uuid(record["layer_uuid"]), "Invalid layer pin")
    source, destination = record["source"], record["destination"]
    for end in (source, destination):
        _endpoint(end)
    same_device = source["device_uuid"] == destination["device_uuid"]
    if same_device:
        _require(source["device"] == destination["device"] and
                 source["device_type"] == destination["device_type"] and
                 source["socket"].casefold() != destination["socket"].casefold(),
                 "Inconsistent Device or socket pins")
    else:
        _require(source["device"].casefold() != destination["device"].casefold(),
                 "Ambiguous Device names")
    _require(type(record["signal"]) is str and record["signal"] in ("???", "HDMI", "LINE"),
             "Unsupported ConnectCAD signal")
    _require(type(record["circuit_number"]) is str and
             record["circuit_number"] == "MCP-" + sid[:16].upper() and
             type(record["worksheet_name"]) is str and
             record["worksheet_name"] == "MCP ConnectCAD " + sid, "Invalid reserved names")
    baseline = record["baseline"]
    _require(type(baseline) is list and all(valid_uuid(token) for token in baseline) and
             baseline == sorted(baseline), "Invalid baseline UUIDs")
    worksheet, circuit = record["worksheet_uuid"], record["circuit_uuid"]
    _require(all(value is None or valid_uuid(value) for value in (worksheet, circuit)),
             "Invalid worksheet or Circuit UUID")
    identities = [record["layer_uuid"], source["device_uuid"],
                  source["socket_uuid"], destination["socket_uuid"], *baseline]
    if not same_device:
        identities.append(destination["device_uuid"])
    identities.extend(value for value in (worksheet, circuit) if value is not None)
    _require(len(set(identities)) == len(identities), "Conflicting stage UUIDs")

    phase, returned, error = record["phase"], record["returned"], record["error"]
    _require(type(phase) is str and phase in _TRANSITIONS and type(returned) is bool,
             "Invalid phase or picker return flag")
    _require(phase == "preparing" or worksheet is not None, "Missing worksheet ownership")
    if phase in ("preparing", "ready", "invoking"):
        _require(not returned and circuit is None, "Picker has no recorded return or verdict")
    if phase in ("returned", "no_change"):
        _require(returned and circuit is None, "Expected a normal return without a Circuit UUID")
    if phase == "verified":
        _require(circuit is not None, "Missing verified Circuit UUID")
    if phase in ("unresolved", "drift"):
        _require(error is not None, "Missing verification reason")
        _require(_text(error, single_line=False), "Invalid stage reason")
    else:
        _require(error is None, "Unexpected stage reason")


def _transition(old, new):
    phase = new["phase"]
    _require(phase in _TRANSITIONS[old["phase"]], "Invalid stage transition")
    _require(all(old[key] == new[key] for key in _PINS), "Stage pins changed")
    if old["worksheet_uuid"] != new["worksheet_uuid"]:
        _require(old["phase"] == phase == "preparing" and old["worksheet_uuid"] is None,
                 "Worksheet ownership changed")
    if old["phase"] == phase == "preparing":
        _require(old["worksheet_uuid"] is None and new["worksheet_uuid"] is not None,
                 "Expected first worksheet ownership")
    if old["returned"] != new["returned"]:
        _require(old["phase"] == "invoking" and phase == "returned", "Picker return changed")
    if old["circuit_uuid"] != new["circuit_uuid"]:
        _require(old["circuit_uuid"] is None and phase == "verified", "Verified Circuit changed")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        _require(key not in result, "Duplicate stage JSON key: " + key)
        result[key] = value
    return result


def _private(info, mode):
    if mode:
        _require(info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode,
                 "ConnectCAD stage storage must be owner-private")


def _identity(info):
    return info.st_dev, info.st_ino


def _directory_entry(parent, name, fd, mode=0):
    opened = os.fstat(fd)
    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
    _require(stat.S_ISDIR(entry.st_mode) and _identity(entry) == _identity(opened),
             "ConnectCAD directory identity changed")
    _private(entry, mode)
    if parent is not None and name not in os.listdir(parent):
        # A missing spelling can also mean the directory disappeared.
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        raise StateError("Noncanonical ConnectCAD directory name")


@contextmanager
def _directory(parent, name, mode=0):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _directory_entry(parent, name, fd, mode)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _home(home):
    path = _path(os.fspath(home))
    with ExitStack() as stack:
        fd = stack.enter_context(_directory(None, "/"))
        for name in path.parts[1:]:
            fd = stack.enter_context(_directory(fd, name))
        yield fd


def _root_entry(root, parent, fd):
    _directory_entry(parent, _ROOT, fd, 0o700)
    with _home(root.parent) as current:
        _require(_identity(os.fstat(current)) == _identity(os.fstat(parent)),
                 "ConnectCAD home identity changed")


@contextmanager
def locked(home: Path, *, create=True):
    """Hold exclusive stage access. Idle repair can require an existing root."""
    from fcntl import LOCK_EX, LOCK_NB, flock

    root = _path(os.fspath(home)) / _ROOT
    with _home(home) as parent:
        if create:
            try:
                os.mkdir(_ROOT, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        with _directory(parent, _ROOT, 0o700) as fd:
            try:
                flock(fd, LOCK_EX | LOCK_NB)
            except BlockingIOError as exc:
                raise StateBusy("ConnectCAD stage storage is busy") from exc
            os.fsync(parent)
            _root_entry(root, parent, fd)
            lease = [root, parent, fd, os.getpid()]
            token = _LOCKS.set((*_LOCKS.get(), lease))
            try:
                yield root
            finally:
                lease.clear()
                _LOCKS.reset(token)


def _locked(root):
    for lease in _LOCKS.get():
        if lease and lease[0] == root and lease[3] == os.getpid():
            _, parent, fd, _ = lease
            _root_entry(root, parent, fd)
            return fd
    raise StateError("An exclusive ConnectCAD stage lock is required")


def _membership(fd, *, sync=False):
    members = {}
    for name in sorted(os.listdir(fd)):
        _sid(name)
        entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
        _require(stat.S_ISDIR(entry.st_mode), "Unexpected entry in ConnectCAD stage root")
        _private(entry, 0o700)
        members[name] = _identity(entry)
    if sync:
        os.fsync(fd)
        _require(_membership(fd) == members, "ConnectCAD stage membership changed")
    return members


def _leaf_entry(fd, name):
    entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
    _require(stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1, "Unsafe stage file: " + name)
    _private(entry, 0o600)
    return (*_identity(entry), entry.st_size, entry.st_mtime_ns, entry.st_ctime_ns)


def _read_leaf(fd, name, limit=None):
    identity = _leaf_entry(fd, name)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
        opened = os.fstat(stream.fileno())
        _require(stat.S_ISREG(opened.st_mode) and opened.st_nlink <= 1,
                 "Unsafe opened stage file: " + name)
        _private(opened, 0o600)
        if _identity(opened) != identity[:2] or opened.st_nlink == 0:
            raise _SnapshotConflict("Stage file changed while opening: " + name)
        data = stream.read() if limit is None else stream.read(limit + 1)
        _require(limit is None or len(data) <= limit, "Stage script is too large")
        if _leaf_entry(fd, name) != identity:
            raise _SnapshotConflict("Stage file changed while reading: " + name)
    return data, identity


def _write_temporary(name):
    return re.fullmatch(r"\.pending-[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", name) is not None


def _check_entries(fd, files):
    changed = set(os.listdir(fd)) ^ files.keys()
    if changed:
        problem = "Unexpected or changed files in ConnectCAD stage"
        if all(name in (_RECORD, _PICKER) or _write_temporary(name) for name in changed):
            raise _SnapshotConflict(problem)
        raise StateError(problem)
    for name, original in files.items():
        if _leaf_entry(fd, name) != original:
            raise _SnapshotConflict("ConnectCAD stage file changed: " + name)


class _Observation(NamedTuple):
    record: dict
    data: bytes
    picker: Optional[bytes]
    files: dict


def _read_stage(root, stage, sid, package=None, *, allow_empty=False, recover_pending=False):
    names = set(os.listdir(stage))
    if allow_empty and not names:
        return None
    extra = names - {_RECORD, _PICKER}
    files = {}
    if recover_pending:
        _require(len(extra) == 1 and all(_write_temporary(name) for name in extra),
                 "Expected one interrupted stage publication")
        pending, = extra
        files[pending] = _leaf_entry(stage, pending)
    elif extra:
        problem = "Unexpected files in ConnectCAD stage"
        if all(_write_temporary(name) for name in extra):
            raise _SnapshotConflict(problem)
        raise StateError(problem)
    _require(_RECORD in names, "Stage record is missing")
    data, record_id = _read_leaf(stage, _RECORD)
    try:
        record = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise StateError("Unreadable stage JSON") from exc
    _validate(record, sid)
    files[_RECORD] = record_id
    picker = None
    if _PICKER in names:
        picker, files[_PICKER] = _read_leaf(stage, _PICKER, _SCRIPT_LIMIT)
        if package is None:
            _check_launcher(root.parent, sid, picker)
        else:
            _require(picker == script(root.parent, sid, package).encode("utf-8"),
                     "Stage script does not match the installed package")
    _require(record["phase"] != "ready" or picker is not None, "Ready stage script is missing")
    _check_entries(stage, files)
    return _Observation(record, data, picker, files)


@contextmanager
def _observe(root, fd, sid, members, package=None, *, allow_empty=False):
    _require(sid in members, "Unknown stage")
    with _directory(fd, sid, 0o700) as stage:
        opened = os.fstat(stage)
        _require(_identity(opened) == members[sid], "ConnectCAD stage directory changed")
        first = _read_stage(root, stage, sid, package, allow_empty=allow_empty)
        os.fsync(stage)
        with _directory(fd, sid, 0o700) as reopened:
            _require(_identity(os.fstat(reopened)) == members[sid], "ConnectCAD stage directory changed")
            second = _read_stage(root, reopened, sid, package, allow_empty=allow_empty)
            _require(first == second and
                     (first is not None or _signature(opened) == _signature(os.fstat(reopened))),
                     "ConnectCAD stage changed between reads")
        _locked(root)
        _directory_entry(fd, sid, stage, 0o700)
        yield stage, second


def snapshot(home: Path, sid: str) -> Optional[dict]:
    """Read a single atomic record without creating files or granting authority."""
    _sid(sid)
    root = _path(os.fspath(home)) / _ROOT
    with ExitStack() as stack:
        try:
            parent = stack.enter_context(_home(home))
            fd = stack.enter_context(_directory(parent, _ROOT, 0o700))
            stage = stack.enter_context(_directory(fd, sid, 0o700))
        except FileNotFoundError:
            return None
        try:
            observed = _read_stage(root, stage, sid, allow_empty=True)
        except (FileNotFoundError, _SnapshotConflict) as exc:
            if _writer_active(root, parent, fd):
                raise StateBusy("ConnectCAD stage storage is busy") from exc
            # A writer can finish before the probe. Inspect this stage under
            # the shared lock so persistent damage still surfaces as invalid.
            try:
                _directory_entry(fd, sid, stage, 0o700)
            except FileNotFoundError:
                _root_entry(root, parent, fd)
                return None
            if _read_stage(root, stage, sid, allow_empty=True) is None:
                return None
            raise StateBusy("ConnectCAD stage changed during observation") from exc
        return None if observed is None else observed.record


def _writer_active(root, parent, fd):
    from fcntl import LOCK_NB, LOCK_SH, flock

    # Snapshot readers still accept a coherent view during the picker. Probe
    # only after a conflicting observation, using this read's root descriptor.
    _root_entry(root, parent, fd)
    try:
        flock(fd, LOCK_SH | LOCK_NB)
    except BlockingIOError:
        return True
    _root_entry(root, parent, fd)
    return False


def preparing_recovery(home: Path, sid: str) -> dict:
    """Read committed preparation metadata for manual inspection after a write failure."""
    _sid(sid)
    root = _path(os.fspath(home)) / _ROOT
    with _home(home) as parent, _directory(parent, _ROOT, 0o700) as fd:
        _require(not _writer_active(root, parent, fd), "ConnectCAD stage storage is busy")
        with _directory(fd, sid, 0o700) as stage:
            observed = _read_stage(root, stage, sid, recover_pending=True)
            _require(observed.record["phase"] == "preparing", "Expected a preparing stage")
            _directory_entry(fd, sid, stage, 0o700)
            _root_entry(root, parent, fd)
            return observed.record


def records(root: Path, *, package: Optional[Path] = None, drain_target: Optional[str] = None) -> list:
    """Read durable records. Verify and cleanup may pass an existing target ID to bypass empty siblings."""
    if drain_target is not None:
        _sid(drain_target)
    fd = _locked(root)
    members = _membership(fd, sync=True)
    result = []
    for sid in members:
        allow_empty = drain_target in members and sid != drain_target
        with _observe(root, fd, sid, members, package, allow_empty=allow_empty) as (_, current):
            if current is not None:
                result.append(current.record)
    _require(_membership(fd) == members, "ConnectCAD stage membership changed")
    _locked(root)
    return result


def _atomic(root, fd, sid, stage, name, data, files):
    temporary = ".pending-" + uuid4().hex
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(temporary, flags, mode=0o600, dir_fd=stage), "wb") as stream:
        opened = os.fstat(stream.fileno())
        _require(stat.S_ISREG(opened.st_mode) and opened.st_nlink == 1, "Unsafe stage temporary")
        _private(opened, 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temp_id = _leaf_entry(stage, temporary)
    _require(temp_id[:2] == _identity(opened), "Stage temporary changed")
    _locked(root)
    _directory_entry(fd, sid, stage, 0o700)
    _check_entries(stage, {**files, temporary: temp_id})
    os.replace(temporary, name, src_dir_fd=stage, dst_dir_fd=stage)
    os.fsync(stage)
    _directory_entry(fd, sid, stage, 0o700)
    _locked(root)


def save(root: Path, record: dict, *, package: Optional[Path] = None) -> None:
    """Publish one validated transition, or leave the visible evidence for recovery."""
    _shape(record, _FIELDS, "stage")
    sid = _sid(record["stage_id"])
    _validate(record, sid)
    fd = _locked(root)
    members = _membership(fd, sync=True)
    data = (json.dumps(record, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    if sid in members:
        with _observe(root, fd, sid, members, package) as (stage, current):
            _transition(current.record, record)
            _require(record["phase"] != "ready" or current.picker is not None,
                     "Ready stage script is missing")
            _atomic(root, fd, sid, stage, _RECORD, data, current.files)
    else:
        _require(record["phase"] == "preparing" and record["worksheet_uuid"] is None,
                 "A new stage must reserve an unowned worksheet name")
        path = Path(record["document"]["path"])
        _require(path.is_file() and path.resolve(strict=True) == path,
                 "A new stage requires a canonical saved drawing")
        _locked(root)
        os.mkdir(sid, mode=0o700, dir_fd=fd)
        with _directory(fd, sid, 0o700) as stage:
            os.fsync(fd)
            _directory_entry(fd, sid, stage, 0o700)
            _atomic(root, fd, sid, stage, _RECORD, data, {})


def publish_script(root: Path, sid: str, text: str) -> Path:
    """Publish the deterministic launcher after capturing worksheet ownership."""
    _sid(sid)
    _require(type(text) is str, "Invalid stage script")
    picker = text.encode("utf-8")
    _check_launcher(root.parent, sid, picker)
    fd = _locked(root)
    with _observe(root, fd, sid, _membership(fd, sync=True)) as (stage, current):
        _require(current.record["phase"] == "preparing" and
                 current.record["worksheet_uuid"] is not None and current.picker is None,
                 "Picker publication requires an owned preparing stage without a launcher")
        _atomic(root, fd, sid, stage, _PICKER, picker, current.files)
    return root / sid / _PICKER


def check_script(root: Path, sid: str, package: Path) -> Path:
    """Check the locked stage launcher against the actual embedded package."""
    _sid(sid)
    fd = _locked(root)
    with _observe(root, fd, sid, _membership(fd, sync=True), package) as (_, current):
        _require(current.picker is not None, "Stage script is missing")
    return root / sid / _PICKER


def _remove_directory(root, fd, sid, stage):
    _locked(root)
    _directory_entry(fd, sid, stage, 0o700)
    _require(not os.listdir(stage), "ConnectCAD stage directory is not empty")
    os.rmdir(sid, dir_fd=fd)
    os.fsync(fd)
    _locked(root)


def retire(root: Path, sid: str, *, package: Optional[Path] = None) -> None:
    """Retire a proven cleaning stage, leaving the record until the launcher is gone."""
    _sid(sid)
    fd = _locked(root)
    with _observe(root, fd, sid, _membership(fd, sync=True), package) as (stage, current):
        _require(current.record["phase"] == "cleaning", "Stage must be cleaning before retirement")
        files = current.files.copy()
        for name in (_PICKER, _RECORD):
            if name in files:
                _locked(root)
                _directory_entry(fd, sid, stage, 0o700)
                _check_entries(stage, files)
                os.unlink(name, dir_fd=stage)
                del files[name]
                os.fsync(stage)
        _remove_directory(root, fd, sid, stage)


def remove_empty(root: Path, sid: str) -> None:
    """Remove a verified empty stage directory during idle Doctor repair."""
    _sid(sid)
    fd = _locked(root)
    members = _membership(fd, sync=True)
    _require(sid in members, "Unknown stage")
    with _directory(fd, sid, 0o700) as stage:
        _require(_identity(os.fstat(stage)) == members[sid], "ConnectCAD stage directory changed")
        _require(not os.listdir(stage), "ConnectCAD stage directory is not empty")
        os.fsync(stage)
        _remove_directory(root, fd, sid, stage)


def view(home, record) -> dict:
    """Project a record for display. Any observed Circuit UUID is historical."""
    sid = _sid(record["stage_id"])
    _validate(record, sid)
    phase = record["phase"]
    result = {"status": phase, "phase": phase, "stage_id": sid,
              "document_name": record["document"]["name"], "document_path": record["document"]["path"],
              "next_step": _NEXT_STEP[phase]}
    for key in ("layer", "layer_uuid", "worksheet_uuid", "worksheet_name", "circuit_number", "signal"):
        result[key] = record[key]
    for key in ("source", "destination"):
        result[key] = dict(record[key])
    if record["error"] is not None:
        result["error"] = record["error"]
    if record["circuit_uuid"] is not None:
        result["historical_circuit_uuid"] = record["circuit_uuid"]
    if phase == "ready":
        current = snapshot(home, sid)
        if (current is None or (current["phase"] not in ("preparing", "ready")
                and all(current[key] == record[key] for key in _PINS | {"worksheet_uuid"}))):
            raise StateBusy("Ready stage changed before display")
        _require(current == record, "Ready stage changed before display")
        result["picker_script"] = str(Path(home) / _ROOT / sid / _PICKER)
    return result


def _check_launcher(home, sid, data):
    first, _, _ = data.partition(b"\n")
    _require(first.startswith(_PACKAGE_LINE) and len(first) <= _PACKAGE_LIMIT,
             "Invalid stage script package binding")
    try:
        package = json.loads(first[len(_PACKAGE_LINE):].decode("ascii"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise StateError("Unreadable stage script package binding") from exc
    _require(data == script(home, sid, _path(package)).encode("utf-8"),
             "Stage script does not match its home and ID")


def script(home: Path, sid: str, package: Path) -> str:
    """Generate the exact launcher bytes from canonical path data and a stage ID."""
    home = _path(os.fspath(home))
    package = _path(os.fspath(package))
    header = _PACKAGE_LINE.decode("ascii") + json.dumps(str(package))
    _require(len(header) <= _PACKAGE_LIMIT, "Stage script package path is too long")
    binding = "_run(%s, %r, %s, %r, %r, %d)\n" % (
        ascii(str(home)), _sid(sid), ascii(str(package)), RUNTIME_ID, BRIDGE_VERSION, CIRCUIT_API)
    result = header + "\n" + _NATIVE_GUARD + _RUNTIME_CHECKS + _LOAD_PICKER + binding
    _require(len(result.encode("utf-8")) <= _SCRIPT_LIMIT, "Stage script is too large")
    return result


# This code must run before any installed module is trusted. The installed
# runtime repeats the same checks while holding the picker locks.
_RUNTIME_CHECKS = r"""
import hashlib
import os
import re
import stat
import sys
from pathlib import Path

_RUNTIME_FILES = ("cc_drawing.py", "cc_runtime.py", "cc_state.py",
                  "queue_guard.py", "vwmcp_bridge.py")
_RUNTIME_BINDINGS = {"cc_runtime.py": {"drawing": "cc_drawing.py", "state": "cc_state.py",
                                       "queue_guard": "queue_guard.py"},
                     "cc_drawing.py": {"cc_state": "cc_state.py"}}
_INSTALL_ACTION = "Repair the Vectorworks MCP plug-in installation and restart Vectorworks."
_RESTART_ACTION = "Restart Vectorworks to clear the cached MCP plug-in."
_INITIALIZER = b'\x22\x22\x22vectorworks-mcp bridge package (see vwmcp_bridge.py).\x22\x22\x22\n'
_ID = re.compile(r'^RUNTIME_ID = "([0-9a-f]{64})"$', re.MULTILINE)

def _signature(info):
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

def runtime_file(path):
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise RuntimeError(str(path) + " must be a regular, non-link file")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if _signature(os.fstat(fd)) != _signature(before):
            raise RuntimeError(str(path) + " changed while opening")
        data = stream.read()
        if _signature(os.fstat(fd)) != _signature(before) or _signature(path.lstat()) != _signature(before):
            raise RuntimeError(str(path) + " changed while reading")
    return data

def runtime_sources(directory, expected):
    try:
        if (directory.resolve(strict=True) != directory or not directory.is_dir()
                or directory.name != "vwmcp"):
            raise RuntimeError("The ConnectCAD plug-in directory is not canonical")
        initializer = runtime_file(directory / "__init__.py")
        if initializer != _INITIALIZER:
            raise RuntimeError("The ConnectCAD package initializer has changed")
        sources = {}
        digest = hashlib.sha256()
        for name in sorted(_RUNTIME_FILES, key=str.encode):
            text = runtime_file(directory / name).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            match, = _ID.finditer(text)
            if match[1] != expected:
                raise RuntimeError(name + " has a different runtime ID")
            start, end = match.span(1)
            sources[name] = text
            for field in (name.encode("utf-8"), (text[:start] + "0" * 64 + text[end:]).encode("utf-8")):
                digest.update(len(field).to_bytes(8, "big"))
                digest.update(field)
        if digest.hexdigest() != expected:
            raise RuntimeError("The installed ConnectCAD source digest differs")
        return initializer, sources
    except (OSError, ValueError, RuntimeError) as exc:
        raise RuntimeError(_INSTALL_ACTION + " " + str(exc)) from exc

def check_loaded(module, directory, filename, expected, version, api, action):
    spec = getattr(module, "__spec__", None)
    if (getattr(module, "__file__", None) != str(directory / filename)
            or getattr(spec, "origin", None) != str(directory / filename)):
        raise RuntimeError(action + " Foreign origin for " + filename)
    if filename == "__init__.py":
        if list(getattr(module, "__path__", ())) != [str(directory)]:
            raise RuntimeError(action + " Foreign menu package search path")
    elif getattr(module, "RUNTIME_ID", None) != expected:
        raise RuntimeError(action + " Different loaded runtime ID for " + filename)
    if filename == "vwmcp_bridge.py":
        live_api = getattr(module, "CIRCUIT_API", None)
        if getattr(module, "BRIDGE_VERSION", None) != version or type(live_api) is not int or live_api != api:
            raise RuntimeError(action + " Missing live ConnectCAD bridge capability")
    for binding, dependency in _RUNTIME_BINDINGS.get(filename, {}).items():
        check_loaded(getattr(module, binding, None), directory, dependency, expected, version, api, action)

def check_menu_cache(directory, expected, version, api):
    package = sys.modules.get("vwmcp")
    if "vwmcp" in sys.modules:
        check_loaded(package, directory, "__init__.py", expected, version, api, _RESTART_ACTION)
    for filename in _RUNTIME_FILES:
        stem = filename[:-3]
        for name in ("vwmcp." + stem, stem):
            if name in sys.modules:
                check_loaded(sys.modules[name], directory, filename, expected, version, api, _RESTART_ACTION)
        if package is not None and stem in vars(package):
            check_loaded(vars(package)[stem], directory, filename, expected, version, api, _RESTART_ACTION)
"""
_checks = {}
exec(compile(_RUNTIME_CHECKS, "<ConnectCAD runtime checks>", "exec"), _checks)
runtime_sources = _checks["runtime_sources"]
runtime_file = _checks["runtime_file"]
check_loaded = _checks["check_loaded"]
check_menu_cache = _checks["check_menu_cache"]
_signature = _checks["_signature"]


_NATIVE_GUARD = """import sys

def _checked_proxy(value):
    return any(cls.__name__ == "CheckedVS" for cls in type(value).__mro__)

def _require_native():
    frame = sys._getframe()
    while frame is not None:
        if (frame.f_globals.get("__name__") in ("__vwmcp__", "__vwmcp_user__")
                or frame.f_locals.get("__name__") in ("__vwmcp__", "__vwmcp_user__")
                or _checked_proxy(frame.f_locals.get("vs"))
                or _checked_proxy(frame.f_globals.get("vs"))):
            raise RuntimeError("Use Vectorworks Run Script outside the MCP bridge.")
        frame = frame.f_back
    if (getattr(sys, "_vwmcp_bridge_execution", False)
            or _checked_proxy(sys.modules.get("vs"))):
        raise RuntimeError("Use Vectorworks Run Script outside the MCP bridge.")

_require_native()

"""


_LOAD_PICKER = """
def _run(home, sid, package, runtime_id, version, api):
    import importlib
    import importlib.util
    import vs

    name = "_vwmcp_picker_" + sid
    try:
        directory = Path(package)
        check_menu_cache(directory, runtime_id, version, api)
        initializer, sources = runtime_sources(directory, runtime_id)
        if any(key == name or key.startswith(name + ".") for key in sys.modules):
            raise RuntimeError("Close the picker before running this stage again.")
        try:
            spec = importlib.util.spec_from_file_location(
                name, directory / "__init__.py", submodule_search_locations=[str(directory)])
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            # Compile the validated bytes directly. An installed bytecode cache is not evidence.
            exec(compile(initializer, str(directory / "__init__.py"), "exec"), vars(module))
            for stem in ("cc_state", "cc_drawing", "queue_guard", "cc_runtime", "vwmcp_bridge"):
                filename = stem + ".py"
                origin = directory / filename
                spec = importlib.util.spec_from_file_location(name + "." + stem, origin)
                sibling = importlib.util.module_from_spec(spec)
                sys.modules[spec.name] = sibling
                exec(compile(sources[filename], str(origin), "exec"), vars(sibling))
                setattr(module, stem, sibling)
            bridge = importlib.import_module(".vwmcp_bridge", name)
            runtime = importlib.import_module(".cc_runtime", name)
            check_loaded(bridge, directory, "vwmcp_bridge.py", runtime_id, version, api, _INSTALL_ACTION)
            try:
                runtime.launch(vs, bridge, Path(home), sid)
            except runtime.PickerUncertain as exc:
                message = str(exc)
            else:
                return
        finally:
            for key in tuple(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]
    except Exception as exc:
        message = ("ConnectCAD picker refused: " + (str(exc) or type(exc).__name__)
                   + "\\nCheck the ConnectCAD stage status before proceeding.")
    vs.AlrtDialog(message)

"""
