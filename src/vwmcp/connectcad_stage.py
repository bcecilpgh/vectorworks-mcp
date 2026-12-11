"""Durable state for the ConnectCAD worksheet handoff."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from vwmcp.client import Bridge, protected_job_marker, sync_directory

log = logging.getLogger(__name__)


class StageError(RuntimeError):
    """The worksheet stage cannot safely perform the requested operation."""


class StageBusy(StageError):
    """The drawing or operation already has an owner."""


class StageConflict(StageError):
    """The supplied operation no longer owns the stage."""


class StageEvidenceConflict(StageConflict):
    """Worksheet operation evidence changed during settlement."""


_GENERATION = ("revision", "phase", "attempt_id", "operation_id")
_BRIDGE_JOB_ID = re.compile(r"\d{20}-\d+-\d{6,}\Z")
PREPARATION_RECEIPT_VERSION = 2
_PHASES = frozenset({"staging", "ready", "authorizing", "authorized", "verified",
                     "invalid", "cleaning", "cleaned", "not_staged", "unresolved"})
_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS stages (
           stage_id TEXT PRIMARY KEY, file_key TEXT NOT NULL, phase TEXT NOT NULL,
           revision INTEGER NOT NULL, payload TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS active_drawing ON stages(file_key)
       WHERE phase NOT IN ('cleaned', 'not_staged')""",
    """CREATE TABLE IF NOT EXISTS attempts (
           attempt_id TEXT PRIMARY KEY, stage_id TEXT NOT NULL)""",
)


def generation(stage: dict) -> dict:
    return {key: stage[key] for key in _GENERATION}


def stage_signal(stage: dict) -> str:
    """Only a missing legacy key defaults to the unknown signal."""
    value = stage.get("signal", "???")
    if not isinstance(value, str) or value not in ("???", "HDMI", "LINE"):
        raise StageError("Unsupported ConnectCAD stage signal; expected ???, HDMI or LINE")
    return value


def evidence_identity(stage: dict) -> dict:
    return {"version": 1, **{key: stage[key] for key in (
        "stage_id", "operation_id", "verb", "job_id", "document",
    )}}


@dataclass(frozen=True)
class JobEvidence:
    state: str
    owned: dict | None = None
    outcome: dict | None = None


def attempt_token(value: str) -> str:
    try:
        token = UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise StageError("An attempt ID must be a UUIDv4") from exc
    if token.version != 4:
        raise StageError("An attempt ID must be a UUIDv4")
    return str(token)


def document_path(value: str) -> str:
    path = Path(value)
    if not value or not path.is_absolute():
        raise StageError("Give the full path of a saved Vectorworks drawing")
    try:
        path = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise StageError("The saved drawing path cannot be resolved") from exc
    if not path.is_file():
        raise StageError("The saved drawing path must be a file")
    return str(path)


def _storage_id(value: str) -> str:
    if attempt_token(value).replace("-", "") != value:
        raise StageError("Invalid worksheet stage or operation ID")
    return value


def _private_directory(path: Path, root: Path) -> None:
    if not path.resolve().is_relative_to(root):
        raise StageError("The worksheet stage directory is outside the bridge home")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        stat = path.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise StageError("The worksheet stage directory must be private to the current user")


def write_evidence(path: Path, value: dict) -> None:
    """Publish a complete, owner-only receipt before releasing its guard."""
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _read_evidence(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, OSError) as exc:
        raise StageError("Worksheet operation evidence is unreadable") from exc
    if not isinstance(value, dict):
        raise StageError("Worksheet operation evidence is malformed")
    return value


def _artifact_exists(*paths: Path) -> bool:
    for path in paths:
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


@contextmanager
def _exclusive_lock(path: Path, *, wait: bool):
    # The ConnectCAD write path is macOS-only; Windows can still import the server.
    from fcntl import LOCK_EX, LOCK_NB, LOCK_UN, flock

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            flock(fd, LOCK_EX if wait else LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise StageBusy("A worksheet operation is still active") from exc
        try:
            yield
        finally:
            flock(fd, LOCK_UN)
    finally:
        os.close(fd)


class StageStore:
    """An owner-only, cross-process reservation store within one bridge home."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self.directory = self.root / "connectcad-stages"
        self.database = self.directory / "stages.sqlite3"

    @contextmanager
    def _connection(self, *, write: bool = False):
        if not self.database.resolve().is_relative_to(self.directory.resolve()):
            raise StageError("The worksheet stage database is outside its directory")
        if not self.directory.resolve().is_relative_to(self.root):
            raise StageError("The worksheet stage directory is outside the bridge home")
        try:
            if write:
                _private_directory(self.directory, self.root)
                fd = os.open(self.database, os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd)
            elif not self.database.is_file():
                yield None
                return
            with closing(sqlite3.connect(self.database, timeout=5, isolation_level=None)) as db:
                db.row_factory = sqlite3.Row
                if write:
                    db.execute("BEGIN IMMEDIATE")
                    for statement in _SCHEMA:
                        db.execute(statement)
                yield db
                if write:
                    db.commit()
        except (sqlite3.Error, OSError) as exc:
            raise StageError("The worksheet stage store is unavailable") from exc

    @staticmethod
    def _decode(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        try:
            stage = json.loads(row["payload"])
        except json.JSONDecodeError as exc:
            raise StageError("The worksheet stage record is unreadable") from exc
        stage_signal(stage)
        return {**stage, "stage_id": row["stage_id"], "phase": row["phase"],
                "revision": row["revision"]}

    @staticmethod
    def _active(db: sqlite3.Connection, path: str) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM stages WHERE file_key=? AND "
                          "phase NOT IN ('cleaned', 'not_staged')", (path,)).fetchone()

    @staticmethod
    def _has_schema(db: sqlite3.Connection | None) -> bool:
        return db is not None and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stages'"
        ).fetchone() is not None

    def get(self, stage_id: str) -> dict | None:
        with self._connection() as db:
            if self._has_schema(db):
                return self._decode(db.execute("SELECT * FROM stages WHERE stage_id=?",
                                               (stage_id,)).fetchone())
        return None

    def active(self, path: str) -> dict | None:
        with self._connection() as db:
            if self._has_schema(db):
                return self._decode(self._active(db, path))
        return None

    def reserve_stage(self, document: dict, pair: dict, intent: dict) -> dict:
        stage_id = _storage_id(intent["stage_id"])
        _storage_id(intent["operation_id"])
        signal = stage_signal(intent)
        payload = {**intent, "signal": signal, "document": document, "pair": pair,
                   "attempt_id": None, "job_id": None, "picker_outcome": None,
                   "preparation_receipt_version": PREPARATION_RECEIPT_VERSION, "prepared_job_id": None}
        with self._connection(write=True) as db:
            existing = self._decode(self._active(db, document["path"]))
            if existing is not None:
                if existing["pair"] != pair:
                    raise StageBusy("A different ConnectCAD pair is already staged in this drawing")
                if stage_signal(existing) != signal:
                    raise StageBusy("A different ConnectCAD signal is already staged for this pair")
                return {"created": False, "stage": existing}
            db.execute("INSERT INTO stages VALUES (?, ?, 'staging', 0, ?)",
                       (stage_id, document["path"], json.dumps(payload)))
            return {"created": True, "stage": {**payload, "phase": "staging", "revision": 0}}

    def transition(self, stage_id: str, expected: dict, patch: dict) -> dict:
        if {"stage_id", "document", "pair", "signal", "revision"} & patch.keys():
            raise StageError("The worksheet stage identity cannot be changed")
        with self._connection(write=True) as db:
            current = self._decode(db.execute("SELECT * FROM stages WHERE stage_id=?",
                                              (stage_id,)).fetchone())
            if current is None or generation(current) != expected:
                raise StageConflict("The worksheet stage changed before this action completed")
            updated = {**current, **patch}
            if updated["phase"] not in _PHASES:
                raise StageError("Unknown worksheet stage phase")
            if updated["attempt_id"] is not None:
                updated["attempt_id"] = attempt_token(updated["attempt_id"])
                if updated["attempt_id"] != current["attempt_id"]:
                    accepted = db.execute("INSERT OR IGNORE INTO attempts VALUES (?, ?)",
                                          (updated["attempt_id"], stage_id))
                    if accepted.rowcount != 1:
                        raise StageConflict("This worksheet picker attempt ID was already used")
            updated["revision"] = current["revision"] + 1
            db.execute("UPDATE stages SET phase=?, revision=?, payload=? WHERE stage_id=?",
                       (updated["phase"], updated["revision"], json.dumps(updated), stage_id))
            return updated

    def evidence_path(self, stage_id: str, operation_id: str, kind: str) -> Path:
        if kind not in ("prepared", "intent", "executing", "owned", "terminal"):
            raise StageError("Unknown worksheet stage evidence kind")
        return self.directory / _storage_id(stage_id) / f"{_storage_id(operation_id)}.{kind}.json"

    def prepare_evidence(self, stage_id: str) -> None:
        _private_directory(self.directory, self.root)
        _private_directory(self.directory / _storage_id(stage_id), self.root)
        _private_directory(self.directory / "protected_jobs", self.root)

    @staticmethod
    def _prepared_job_id(stage: dict) -> str | None:
        if "prepared_job_id" in stage:
            job_id = stage["prepared_job_id"]
            if job_id is None or (isinstance(job_id, str) and _BRIDGE_JOB_ID.fullmatch(job_id)):
                return job_id
        raise StageEvidenceConflict("The worksheet operation has no valid preparation job identity")

    def publication_hooks(self, stage: dict) -> dict:
        """Protect the queue files before preparation and bind before publishing."""
        self.prepare_evidence(stage["stage_id"])
        path = self.evidence_path(stage["stage_id"], stage["operation_id"], "prepared")

        def before_prepare(job_id: str) -> None:
            if not _BRIDGE_JOB_ID.fullmatch(job_id):
                raise StageError("Invalid tracked bridge job ID")
            current = self.get(stage["stage_id"])
            if current is None or generation(current) != generation(stage) or current["job_id"] is not None:
                raise StageConflict("The worksheet operation changed before preparation")
            if current.get("preparation_receipt_version") != PREPARATION_RECEIPT_VERSION:
                raise StageEvidenceConflict("The worksheet operation requires its original preparation protocol")
            if self._prepared_job_id(current) is not None or _artifact_exists(path):
                raise StageConflict("A worksheet bridge job was already prepared")
            prepared = self.transition(current["stage_id"], generation(current), {"prepared_job_id": job_id})
            identity = evidence_identity({**prepared, "job_id": job_id})
            write_evidence(path, {**identity, "revision": prepared["revision"]})
            # Make the stage receipt directory durable before publishing the shared marker.
            sync_directory(self.directory)
            write_evidence(protected_job_marker(self.root, job_id), identity)

        def before_publish(job_id: str) -> None:
            if not _BRIDGE_JOB_ID.fullmatch(job_id):
                raise StageError("Invalid tracked bridge job ID")
            current = self.get(stage["stage_id"])
            if current is None or current["job_id"] is not None:
                raise StageConflict("The worksheet operation changed before binding")
            expected = generation(stage)
            version = current.get("preparation_receipt_version", 0)
            if version == PREPARATION_RECEIPT_VERSION:
                if generation(current) == expected:
                    raise StageEvidenceConflict("The worksheet job is missing its exact preparation receipt")
                expected["revision"] += 1
            elif type(version) is not int or version != 0:
                raise StageEvidenceConflict("The worksheet operation requires its original preparation protocol")
            if generation(current) != expected:
                raise StageConflict("The worksheet operation changed before binding")
            identity = evidence_identity({**stage, "job_id": job_id})
            if version == PREPARATION_RECEIPT_VERSION and (
                self._prepared_job_id(current) != job_id
                or _read_evidence(path) != {**identity, "revision": current["revision"]}
            ):
                raise StageEvidenceConflict("The worksheet job is missing its exact preparation receipt")
            marker = _read_evidence(protected_job_marker(self.root, job_id))
            if marker != identity:
                raise StageConflict("The worksheet job is missing its exact protection marker")
            bound = self.transition(stage["stage_id"], expected, {"job_id": job_id})
            intent_path = self.evidence_path(bound["stage_id"], bound["operation_id"], "intent")
            write_evidence(intent_path, {**evidence_identity(bound), "revision": bound["revision"]})

        return {"before_prepare": before_prepare, "before_publish": before_publish}

    def observe(self, stage: dict) -> JobEvidence:
        """Inspect retained evidence without triggering, withdrawing, or settling a job."""
        job_id = stage.get("job_id")
        if job_id is None:
            return JobEvidence("pending")
        if not _BRIDGE_JOB_ID.fullmatch(job_id):
            return JobEvidence("unresolved")
        stage_id, operation_id = stage["stage_id"], stage["operation_id"]
        identity = evidence_identity(stage)
        try:
            # Read in reverse publication order so a later receipt cannot hide its predecessors.
            raw = _read_evidence(self.root / "results" / f"{job_id}.json")
            terminal = _read_evidence(self.evidence_path(stage_id, operation_id, "terminal"))
            owned = _read_evidence(self.evidence_path(stage_id, operation_id, "owned"))
            cancelled = _read_evidence(self.root / "jobs" / f"{job_id}.cancelled")
            executing = _artifact_exists(self.evidence_path(stage_id, operation_id, "executing"))
        except (StageError, OSError):
            return JobEvidence("unresolved")
        for receipt in (owned, terminal):
            if receipt is not None and any(receipt.get(k) != v for k, v in identity.items()):
                return JobEvidence("unresolved")
        if raw is not None and (raw.get("id") != job_id or not isinstance(raw.get("ok"), bool)):
            return JobEvidence("unresolved")
        if cancelled is not None:
            if executing or cancelled.get("id") != job_id or any(x is not None for x in (raw, owned, terminal)):
                return JobEvidence("unresolved")
            return JobEvidence("never_ran")
        if raw is not None and raw.get("never_ran") is True:
            if executing or raw["ok"] is not False or any(x is not None for x in (raw.get("value"), owned, terminal)):
                return JobEvidence("unresolved")
            return JobEvidence("never_ran")
        if terminal is not None:
            outcome = terminal.get("outcome")
            if not isinstance(outcome, dict) or (
                raw is not None and (not raw["ok"] or raw.get("value") != outcome)
            ):
                return JobEvidence("unresolved")
            return JobEvidence("terminal", owned, outcome)
        if raw is not None:
            # A terminal bridge result establishes quiescence, not ownership or a mutation outcome.
            return JobEvidence("quiescent", owned)
        return JobEvidence("pending", owned)

    def revoke_unbound(self, stage: dict) -> dict | None:
        """Release the exact unbound generation while holding its operation lock."""
        current = self.get(stage["stage_id"])
        if (current is None or generation(current) != generation(stage)
                or current["job_id"] is not None or current["operation_id"] is None):
            raise StageConflict("The worksheet operation is no longer provably unbound")
        phase = "not_staged" if current["verb"] == "stage" else current.get("previous_phase")
        if phase not in {"not_staged", "ready", "verified", "invalid", "unresolved"}:
            return None
        # Keep the reservation recoverable if the process stops during marker retirement.
        if not self._retire_preparation_markers(current):
            return None
        return self.transition(current["stage_id"], generation(current), {
            "phase": phase, "operation_id": None, "verb": None, "last_mutation": "never_ran",
            "prepared_job_id": None,
        })

    def _retire_preparation_markers(self, stage: dict) -> bool:
        directory = self.directory / "protected_jobs"
        try:
            version = stage.get("preparation_receipt_version", 0)
            prepared_job = None
            artifacts = ()
            if version == PREPARATION_RECEIPT_VERSION:
                prepared_job = self._prepared_job_id(stage)
                path = self.evidence_path(stage["stage_id"], stage["operation_id"], "prepared")
                artifacts = tuple(self.evidence_path(stage["stage_id"], stage["operation_id"], kind)
                                  for kind in ("intent", "executing", "owned", "terminal"))
                receipt = _read_evidence(path)
                if prepared_job is None:
                    return receipt is None and not _artifact_exists(path, *artifacts)
                marker = protected_job_marker(self.root, prepared_job)
                if receipt is None:
                    temporary = self.root / "jobs" / f"{prepared_job}.tmp"
                    return not self._job_left_preparation(prepared_job, path, marker, temporary, *artifacts)
                expected = evidence_identity({**stage, "job_id": prepared_job})
                if receipt != {**expected, "revision": stage["revision"]}:
                    raise StageEvidenceConflict("The worksheet preparation receipt does not match the reserved job")
                markers = [marker]
            elif type(version) is int and version == 0:
                # Historical unbound operations only had the shared protection marker.
                try:
                    markers = list(directory.iterdir())
                except FileNotFoundError:
                    return True
            else:
                raise StageEvidenceConflict("The worksheet operation requires its original preparation protocol")
            exact_markers = []
            for marker in markers:
                job_id = marker.name
                if not _BRIDGE_JOB_ID.fullmatch(job_id):
                    continue
                actual = _read_evidence(marker)
                expected = evidence_identity({**stage, "job_id": job_id})
                if prepared_job is None and actual != expected:
                    continue
                if actual is not None and actual != expected:
                    raise StageEvidenceConflict("The worksheet preparation marker does not match its receipt")
                if self._job_left_preparation(job_id, *artifacts):
                    log.warning("Found publication evidence for unbound worksheet job %s", job_id)
                    return False
                if actual is not None:
                    exact_markers.append(marker)
            for marker in exact_markers:
                marker.unlink()
            # Sync even when a previous recovery stopped after unlinking the last marker.
            sync_directory(directory)
        except (OSError, StageError):
            log.warning("Could not retire preparation markers for worksheet operation %s", stage["operation_id"])
            return False
        return True

    def _job_left_preparation(self, job_id: str, *extra_artifacts: Path) -> bool:
        jobs, results = self.root / "jobs", self.root / "results"
        artifacts = (jobs / f"{job_id}.json", jobs / f"{job_id}.running", jobs / f"{job_id}.cancelled",
                     results / f"{job_id}.json", results / f"{job_id}.json.tmp")
        return _artifact_exists(*artifacts, *extra_artifacts)

    def withdraw_abandoned(self, bridge: Bridge, stage: dict) -> JobEvidence:
        """Withdraw an exact unclaimed job only after the publisher releases its lock."""
        try:
            with self.operation_lock(stage["operation_id"]):
                current = self.get(stage["stage_id"])
                if current is None or generation(current) != generation(stage):
                    raise StageConflict("The worksheet operation was superseded")
                evidence = self.observe(current)
                if evidence.state != "pending":
                    return evidence
                job_id = current["job_id"]
                if job_id is None:
                    return JobEvidence("never_ran" if self.revoke_unbound(current) else "unresolved")
                if bridge.jobs.resolve() != self.root / "jobs":
                    raise StageError("The worksheet job belongs to a different bridge home")
                for suffix in (".tmp", ".json"):
                    if bridge._cancel(bridge.jobs / f"{job_id}{suffix}", durable=True):
                        return self.observe(current)
                return self.observe(current)
        except StageBusy:
            return JobEvidence("pending")

    def settle(self, stage: dict, patch: dict, *, expected_evidence: JobEvidence) -> dict:
        """Commit against the evidence that produced the patch before retiring queue protection."""
        evidence = self.observe(stage)
        if evidence != expected_evidence:
            raise StageEvidenceConflict("The worksheet outcome evidence changed before settlement")
        if evidence.state not in {"never_ran", "quiescent", "terminal"}:
            raise StageConflict("The worksheet operation has no proven terminal outcome")
        settled = self.transition(stage["stage_id"], generation(stage), {
            **patch, "operation_id": None, "job_id": None, "verb": None,
            "last_mutation": evidence.state, "prepared_job_id": None,
        })
        marker = protected_job_marker(self.root, stage["job_id"])
        try:
            if _read_evidence(marker) == evidence_identity(stage):
                marker.unlink()
                sync_directory(marker.parent)
        except (OSError, StageError):
            log.warning("Retained the protection marker for settled worksheet job %s", stage["job_id"])
        return settled

    def admission_lock(self, path: str):
        return self._lock(hashlib.sha256(path.encode()).hexdigest(), wait=True)

    def operation_lock(self, operation_id: str, *, wait: bool = False):
        return self._lock(_storage_id(operation_id), wait=wait)

    def _lock(self, name: str, *, wait: bool):
        _private_directory(self.directory, self.root)
        locks = self.directory / "locks"
        _private_directory(locks, self.root)
        return _exclusive_lock(locks / name, wait=wait)
