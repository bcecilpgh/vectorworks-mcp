"""macOS job-directory leases shared by the host and the embedded bridge."""

import os
import stat
import sys
from contextlib import contextmanager
from pathlib import Path

RUNTIME_ID = "26363df8c71dd101bc23f944683040400befe8d574a9227506ebba8ba21e863b"


class QueueError(RuntimeError):
    """The queue could not be safely accessed."""


class QueueBusy(QueueError):
    """The picker, repair, or a job prevents access."""


class JobsAbsent(QueueError):
    """An existing-only claimant has no jobs directory."""


REQUIRE_CURRENT_HOME = True


def on_mac():
    return sys.platform == "darwin"


def _identity(info):
    return info.st_dev, info.st_ino


def _same_directory(path, fd):
    opened = os.fstat(fd)
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or _identity(entry) != _identity(opened):
        raise QueueError("Queue directory identity changed: %s" % path)


@contextmanager
def _lock_directory(path, exclusive, *, missing=QueueError):
    from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, flock

    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        raise missing("Queue directory is absent: %s" % path) from exc
    except OSError as exc:
        raise QueueError("Cannot open queue directory %s: %s" % (path, exc)) from exc
    try:
        try:
            flock(fd, (LOCK_EX if exclusive else LOCK_SH) | LOCK_NB)
            _same_directory(path, fd)
        except BlockingIOError as exc:
            raise QueueBusy("Vectorworks queue is busy") from exc
        except OSError as exc:
            raise QueueError("Cannot lock queue directory %s: %s" % (path, exc)) from exc
        yield fd
    finally:
        # A sender child may still hold this open file description.
        os.close(fd)


@contextmanager
def jobs(home: Path, exclusive=False, create=True):
    """Hold a nonblocking lock on the stable jobs directory."""
    if not on_mac():
        yield None
        return
    path = Path(home) / "jobs"
    if create:
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise QueueError("Cannot create queue directory %s: %s" % (path, exc)) from exc
    with _lock_directory(path, exclusive, missing=JobsAbsent) as fd:
        yield fd


@contextmanager
def admission(home: Path, *, exclusive=True, canonical=False):
    """Exclude ordinary publishes and menu claims during circuit admission."""
    if not on_mac():
        yield
        return
    if exclusive or canonical:
        path = _canonical_home(home)
    else:
        try:
            path = Path(home).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise QueueError("Cannot resolve queue home %s: %s" % (home, exc)) from exc
    with _lock_directory(path, exclusive):
        yield


def require_current(home: Path) -> None:
    marker = Path(home) / "connectcad-stages"
    try:
        marker.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise QueueError("Cannot check for legacy ConnectCAD state: %s" % exc) from exc
    raise QueueError("Bridge home contains legacy ConnectCAD state: %s" % marker)


@contextmanager
def sender(home: Path, *, current=False, create=True):
    """Check the home before creating queue paths and again under a shared lease."""
    if not on_mac():
        yield None
        return
    check = current or REQUIRE_CURRENT_HOME
    if check:
        require_current(home)
    with jobs(home, create=create) as fd:
        if check:
            require_current(home)
        yield fd


def require_idle(home: Path, *, jobs_fd=None) -> None:
    """Require no outstanding or ambiguous job or result publication."""
    home = Path(home)
    for directory, terminal in ((home / "jobs", ".cancelled"), (home / "results", ".json")):
        try:
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                if directory.name == "results":
                    continue
                raise
            try:
                if directory.name == "jobs" and jobs_fd is not None:
                    if _identity(os.fstat(fd)) != _identity(os.fstat(jobs_fd)):
                        raise QueueError("The locked jobs directory has changed")
                with os.scandir(fd) as entries:
                    for entry in entries:
                        if not entry.name.endswith(terminal) or not entry.is_file(follow_symlinks=False):
                            raise QueueBusy("Vectorworks queue is busy: %s" % (directory / entry.name))
                _same_directory(directory, fd)
            finally:
                os.close(fd)
        except OSError as exc:
            raise QueueError("Cannot inspect queue directory %s: %s" % (directory, exc)) from exc


def _canonical_home(home):
    path = Path(home)
    if path.anchor != "/" or ".." in path.parts:
        raise QueueError("Expected an unambiguous absolute queue home: %s" % path)
    candidate = Path("/")
    try:
        for name in path.parts[1:]:
            candidate = candidate / name
            try:
                candidate.lstat()
            except FileNotFoundError:
                continue
            candidate = candidate.resolve(strict=True)
            if not stat.S_ISDIR(candidate.stat().st_mode):
                raise QueueError("Queue home contains a nondirectory: %s" % candidate)
    except QueueError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise QueueError("Cannot resolve queue home %s: %s" % (path, exc)) from exc
    return candidate


def parse_home(raw: bytes) -> Path:
    """Parse the same absolute setting payload used by the installer."""
    try:
        value = raw.decode("utf-8").removesuffix("\n")
    except UnicodeError as exc:
        raise QueueError("Queue home setting must be UTF-8") from exc
    if not value or not value.isprintable():
        raise QueueError("Queue home setting must contain one absolute path")
    return _canonical_home(value)


def _snapshot(info):
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns


def setting(target: Path, default: Path) -> tuple:
    """Return presence, bytes and canonical home from one opened snapshot."""
    target = Path(target)
    try:
        try:
            before = target.lstat()
        except FileNotFoundError:
            return False, b"", _canonical_home(default)
        if not stat.S_ISREG(before.st_mode):
            raise QueueError("Queue home setting is not a regular file: %s" % target)
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or _snapshot(opened) != _snapshot(before):
                raise QueueError("Queue home setting changed while opening: %s" % target)
            raw = stream.read()
            if _snapshot(os.fstat(stream.fileno())) != _snapshot(opened):
                raise QueueError("Queue home setting changed while reading: %s" % target)
            home = parse_home(raw)
            current = target.lstat()
            if not stat.S_ISREG(current.st_mode) or _snapshot(current) != _snapshot(opened):
                raise QueueError("Queue home setting changed while reading: %s" % target)
    except OSError as exc:
        raise QueueError("Cannot read queue home setting %s: %s" % (target, exc)) from exc
    return True, raw, home
