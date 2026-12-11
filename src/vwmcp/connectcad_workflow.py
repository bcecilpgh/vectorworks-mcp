"""Coordinate recoverable ConnectCAD worksheet and native picker operations."""

from __future__ import annotations

from contextlib import ExitStack
from typing import Literal
from uuid import UUID, uuid4

from vwmcp import calls
from vwmcp.client import Bridge, BridgeError
from vwmcp.connectcad_stage import (
    PREPARATION_RECEIPT_VERSION,
    StageBusy,
    StageConflict,
    StageError,
    StageEvidenceConflict,
    StageStore,
    attempt_token,
    document_path,
    generation,
    stage_signal,
)


class DrawingRefusal(StageError):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def _response(stage: dict, status: str | None = None, **details) -> dict:
    document = stage["document"]
    phase = stage["phase"]
    if status is None:
        status = {"verified": "verified_receipt", "staging": "pending_result",
                  "cleaning": "pending_result", "authorizing": "pending_result"}.get(phase, phase)
    fields = ("layer", "layer_uuid", "worksheet_name", "worksheet_uuid", "circuit_number",
              "source", "destination", "signal")
    return {
        "status": status, "stage_id": stage["stage_id"],
        "document_path": document["path"], "document_name": document["name"],
        **{name: stage[name] for name in fields if name in stage},
        **details,
    }


def _selected_pair(pair: dict) -> dict:
    try:
        return {end: {key: str(UUID(pair[end][key])) for key in ("device_uuid", "socket_uuid")}
                for end in ("source", "destination")}
    except (KeyError, ValueError, AttributeError, TypeError) as exc:
        raise StageError("Provide the source and destination Device and Socket UUIDs") from exc


def _drawing_payload(stage: dict) -> dict:
    keys = (
        "stage_id", "operation_id", "revision", "layer", "layer_uuid", "pair", "source", "destination",
        "worksheet_name", "temporary_worksheet_name", "worksheet_uuid", "circuit_number",
        "staging_census", "authorization_census", "circuit_uuid", "ownership_operation_id",
        "ownership_job_id", "signal",
    )
    return {key: stage[key] for key in keys if key in stage}


def _has_layer_pin(payload: dict) -> bool:
    name, value = payload.get("layer"), payload.get("layer_uuid")
    if not isinstance(name, str) or not name or not isinstance(value, str):
        return False
    try:
        token = UUID(value)
    except ValueError:
        return False
    return token.int != 0 and str(token) == value


def _matches_drawing_context(stage: dict, result: dict) -> bool:
    return _has_layer_pin(stage) and all(result.get(key) == stage.get(key)
                                         for key in ("document", "layer", "layer_uuid"))


def _read(bridge: Bridge, operation: str, target: dict, stage: dict, receipt_path=None) -> dict:
    try:
        result = calls.call_result(
            bridge, "connectcad_workflow_read", document={"name": target["name"]},
            operation=operation, target_document=target, stage=_drawing_payload(stage),
            receipt_path=str(receipt_path) if receipt_path is not None else None,
        )["value"]
    except (BridgeError, calls.VWError, OSError) as exc:
        raise DrawingRefusal("context", str(exc)) from exc
    if not isinstance(result, dict):
        raise DrawingRefusal("context", "Vectorworks returned an unreadable drawing result")
    if "read_failure" in result:
        raise DrawingRefusal(result["read_failure"], result["error"])
    if result.get("document") != target:
        raise DrawingRefusal("context", "Vectorworks returned a different drawing identity")
    if operation == "identify":
        if not _has_layer_pin(result):
            raise DrawingRefusal("context", "Vectorworks returned an unreadable design layer identity")
    elif not _matches_drawing_context(dict(stage, document=target), result):
        raise DrawingRefusal("context", "Vectorworks returned a different design layer identity")
    return result


# Keys the native stage writer publishes only after it wrote the ownership receipt, whatever the status.
_WORKSHEET_CLAIM_KEYS = ("worksheet_uuid", "worksheet_name", "worksheet_cells", "staging_census", "cleanup_error")


def _owned_worksheet(stage: dict, owned: dict | None) -> str | None:
    """Return the raw worksheet UUID that a well-formed ownership receipt names."""
    if (not isinstance(owned, dict) or owned.get("worksheet_name") != stage["temporary_worksheet_name"]
            or owned.get("worksheet_final_name") != stage["worksheet_name"]):
        return None
    value = owned.get("worksheet_uuid")
    if not isinstance(value, str):
        return None
    try:
        token = UUID(value)
    except ValueError:
        return None
    # Vectorworks compares the exact GetObjectUuid string, which is canonical; UUID() also
    # parses braces, URNs, case, hyphen and int() spellings, so accept only the canonical text.
    return value if token.int and str(token) == value else None


def _owned_patch(stage: dict, owned: dict | None) -> dict:
    worksheet = _owned_worksheet(stage, owned)
    if worksheet is None:
        return {}
    return {
        "worksheet_uuid": worksheet,
        "ownership_operation_id": stage["operation_id"],
        "ownership_job_id": stage["job_id"],
    }


def _matches_historical_worksheet_result(stage: dict, outcome: dict, patch: dict) -> bool:
    """Recognize an exact result published before reservations recorded the layer UUID."""
    if "layer_uuid" in outcome or not isinstance(stage.get("layer"), str) or not stage["layer"]:
        return False
    if any(outcome.get(key) != stage[key] for key in ("document", "stage_id", "layer")):
        return False

    names = (stage["worksheet_name"],)
    if stage["verb"] == "stage":
        uuid = patch.get("worksheet_uuid")
        if outcome["status"] == "cleaned":
            names += (stage["temporary_worksheet_name"],)
        elif not isinstance(outcome.get("staging_census"), dict):
            return False
    else:
        if outcome["status"] != "cleaned":
            return False
        uuid = stage.get("worksheet_uuid")

    name = outcome.get("worksheet_name")
    return (isinstance(uuid, str) and bool(uuid) and outcome.get("worksheet_uuid") == uuid
            and isinstance(name, str) and bool(name) and name in names)


def _settle_mutation(store: StageStore, stage: dict) -> dict:
    evidence = store.observe(stage)
    verb = stage["verb"]
    if evidence.state == "unresolved":
        raise StageEvidenceConflict("The worksheet operation evidence could not be reconciled")
    if evidence.state == "never_ran":
        if stage["job_id"] is None:
            return stage
        phase = "not_staged" if verb == "stage" else stage["previous_phase"]
        return store.settle(stage, {"phase": phase}, expected_evidence=evidence)
    if evidence.state not in {"terminal", "quiescent"}:
        return stage

    outcome = evidence.outcome or {}
    declared = status = outcome.get("status")
    if verb == "stage" and evidence.state == "terminal" and (
            not isinstance(declared, str) or declared not in ("ready", "cleaned", "not_staged", "unresolved")):
        # A native stage terminal always declares one of these; anything else cannot consume ownership.
        raise StageEvidenceConflict("The worksheet result has no recognized stage status")
    patch = {"phase": "unresolved", "operation_error": outcome.get("error")}
    if verb == "stage":
        patch.update(_owned_patch(stage, evidence.owned))
    if status in ("ready", "cleaned"):
        if (("signal" in outcome) != ("signal" in stage)
                or outcome.get("signal") != stage.get("signal")):
            raise StageEvidenceConflict("The worksheet result signal differs from the durable reservation")
        if "layer_uuid" not in stage:
            if not _matches_historical_worksheet_result(stage, outcome, patch):
                raise StageEvidenceConflict(
                    "The historical worksheet result conflicts with the reserved drawing, layer, or worksheet"
                )
        elif not _matches_drawing_context(stage, outcome):
            patch["operation_error"] = "The worksheet result lacks the pinned drawing and layer identity"
            status = None
    if verb == "stage":
        # The bridge refuses with not_staged only before CreateWS, so before any receipt;
        # keep the binding for the genuine evidence.
        if declared == "not_staged" and evidence.owned is not None:
            raise StageEvidenceConflict("The not_staged result conflicts with an ownership receipt")
        owned = "worksheet_uuid" in patch
        # A stage outcome carries any of these keys only after the bridge wrote its ownership
        # receipt; judge the claim by the declared status, not the context downgrade, and by any key.
        claimed = (declared in ("ready", "cleaned")
                   or any(key in outcome for key in _WORKSHEET_CLAIM_KEYS))
        # Keep the binding so a restored receipt can settle this exact operation later.
        if not owned and status != "not_staged":
            raise StageEvidenceConflict("The worksheet result lacks exact ownership evidence")
        if claimed and (not owned or outcome.get("worksheet_uuid") != patch["worksheet_uuid"]):
            raise StageEvidenceConflict("The worksheet result and its ownership receipt disagree")
        if status == "not_staged":
            patch["phase"] = "not_staged"
        elif status == "ready" and owned:
            if (outcome.get("worksheet_uuid") == patch["worksheet_uuid"]
                    and outcome.get("worksheet_name") == stage["worksheet_name"]
                    and isinstance(outcome.get("staging_census"), dict)):
                patch.update(phase="ready", staging_census=outcome["staging_census"])
        elif status == "cleaned" and owned and outcome.get("worksheet_uuid") == patch["worksheet_uuid"]:
            patch["phase"] = "cleaned"
    elif (status == "cleaned" and outcome.get("worksheet_uuid") == stage.get("worksheet_uuid")
          and outcome.get("worksheet_name") == stage["worksheet_name"]):
        patch["phase"] = "cleaned"
    return store.settle(stage, patch, expected_evidence=evidence)


def _mutate(bridge: Bridge, store: StageStore, stage: dict) -> dict:
    operation = stage["operation_id"]
    intent = store.evidence_path(stage["stage_id"], operation, "intent")
    payload = _drawing_payload(stage)
    # Pinning the prepared job advances SQLite once before the bridge binds the execution intent.
    payload["revision"] += 1
    error = None
    try:
        calls.call_result(
            bridge, "connectcad_circuit_job", document={"name": stage["document"]["name"]},
            operation=stage["verb"], target_document=stage["document"], stage=payload,
            receipt_path=str(intent), retain_result=True, **store.publication_hooks(stage),
        )
    except (BridgeError, calls.VWError, StageError, OSError) as exc:
        error = str(exc)
    current = store.get(stage["stage_id"])
    if current["operation_id"] != operation:
        return _response(current)
    try:
        if current["job_id"] is None:
            released = store.revoke_unbound(current)
            if released is None:
                raise StageEvidenceConflict("The unbound worksheet operation evidence could not be reconciled")
            current = released
        else:
            current = _settle_mutation(store, current)
    except StageEvidenceConflict as exc:
        return _response(store.get(stage["stage_id"]), "unresolved", error=str(exc))
    except StageConflict as exc:
        return _response(store.get(stage["stage_id"]), "stage_busy", error=str(exc))
    if current["operation_id"] == operation:
        return _response(current, "unresolved", error=error or "The worksheet job is still unresolved")
    message = current.get("operation_error") or error
    return _response(current, **({"error": message} if message else {}))


def stage_circuit(bridge: Bridge, store: StageStore, requested_path: str, pair: dict,
                  signal: Literal["???", "HDMI", "LINE"] = "???") -> dict:
    """Prepare one exact worksheet for the saved drawing and resolved endpoints."""
    signal = stage_signal({"signal": signal})
    key = document_path(requested_path)
    selected = _selected_pair(pair)
    with ExitStack() as publishing:
        with store.admission_lock(key):
            active = store.active(key)
            if active:
                if active["pair"] != selected:
                    return _response(active, "stage_busy")
                if stage_signal(active) != signal:
                    return _response(active, "stage_busy", error="A different signal is already staged for this pair")
                return _response(active)

            target = {"path": key, "name": key.rsplit("/", 1)[-1]}
            try:
                context = _read(bridge, "identify", target, {})
                resolved = _read(bridge, "inspect_pair", target, dict(context, pair=selected, signal=signal))
            except DrawingRefusal as exc:
                return {"status": "invalid_request", "error": str(exc), "document_path": key}

            stage_id, operation = uuid4().hex, uuid4().hex
            publishing.enter_context(store.operation_lock(operation))
            reservation = store.reserve_stage(target, selected, {
                "stage_id": stage_id, "operation_id": operation, "verb": "stage", "signal": signal,
                "layer": context["layer"], "layer_uuid": context["layer_uuid"], "source": resolved["source"],
                "destination": resolved["destination"],
                "temporary_worksheet_name": "MCP Pending " + stage_id,
                "worksheet_name": "MCP ConnectCAD " + stage_id,
                "circuit_number": "MCP-" + stage_id[:16].upper(),
            })
        if not reservation["created"]:
            return _response(reservation["stage"])
        return _mutate(bridge, store, reservation["stage"])


def _reconcile(bridge: Bridge, store: StageStore, stage: dict) -> dict:
    if stage.get("verb") not in ("stage", "cleanup") or not stage["operation_id"]:
        return stage
    identifier = stage["stage_id"]
    operation = stage["operation_id"]
    if store.withdraw_abandoned(bridge, stage).state == "unresolved":
        raise StageEvidenceConflict("The worksheet operation evidence could not be reconciled")
    try:
        with store.operation_lock(operation):
            current = store.get(identifier)
            if current["operation_id"] == operation:
                return _settle_mutation(store, current)
            return current
    except StageBusy:
        return store.get(identifier)


def _retire_picker(store: StageStore, stage: dict, phase: str) -> dict:
    return store.transition(stage["stage_id"], generation(stage), {
        "phase": phase, "attempt_id": None, "operation_id": None, "picker_outcome": None,
    })


def _authorize(bridge: Bridge, store: StageStore, stage: dict, token: str | None) -> dict:
    from vwmcp.connectcad_native import prepare_picker_script

    if stage["phase"] != "ready":
        return _response(stage)
    if token is None:
        return _response(stage, "invalid_request", error="Authorization requires a new UUIDv4 attempt ID")

    identifier = stage["stage_id"]
    launch = uuid4().hex
    with store.operation_lock(launch):
        pending = store.transition(identifier, generation(stage), {
            "phase": "authorizing", "attempt_id": token, "operation_id": launch, "picker_outcome": None,
        })
        try:
            result = _read(bridge, "authorize", pending["document"], pending)
            census = result["authorization_census"]
            if not isinstance(census, dict):
                raise DrawingRefusal("context", "Vectorworks returned an unreadable circuit census")
            revision = pending["revision"] + 1
            file, receipt = prepare_picker_script(store, identifier, launch, revision)
        except DrawingRefusal as exc:
            released = _retire_picker(store, pending, "ready" if exc.kind == "context" else "invalid")
            return _response(released, "retry_ready" if exc.kind == "context" else None, error=str(exc))
        except (OSError, StageError) as exc:
            released = _retire_picker(store, pending, "ready")
            return _response(released, "retry_ready", error=str(exc))

        current = store.transition(identifier, generation(pending), {
            "phase": "authorized", "authorization_census": census, "launch_revision": revision,
        })
        return _response(current, attempt_id=token, picker_script=str(file), picker_receipt=str(receipt))


def _read_failed_picker(store: StageStore, stage: dict, exc: DrawingRefusal) -> dict:
    if stage["phase"] == "verified":
        return _response(stage, "unresolved" if exc.kind == "context" else "drift", error=str(exc))
    if exc.kind == "context" or (stage["picker_outcome"] == "submitted" and exc.kind == "drift"):
        return _response(stage, "unresolved", error=str(exc))
    invalid = _retire_picker(store, stage, "invalid")
    return _response(invalid, error=str(exc))


def _verify(bridge: Bridge, store: StageStore, stage: dict, token: str | None, outcome: str) -> dict:
    from vwmcp.connectcad_native import picker_evidence

    if stage["phase"] not in ("authorizing", "authorized", "verified"):
        return _response(stage)
    if token is None or token != stage["attempt_id"]:
        return _response(stage, "invalid_request", error="Verification requires this stage's exact attempt ID")

    if stage["phase"] == "verified":
        if outcome not in (stage["picker_outcome"], "unobserved"):
            return _response(stage, "invalid_request", error="The picker outcome was already recorded")
        try:
            answer = _read(bridge, "verify", stage["document"], stage)
        except DrawingRefusal as exc:
            return _read_failed_picker(store, stage, exc)
        latest = store.get(stage["stage_id"])
        if generation(latest) != generation(stage):
            return _response(latest)
        if answer.get("circuit_uuid") != stage["circuit_uuid"]:
            return _response(stage, "drift", error="The verified circuit changed")
        return _response(stage, "verified", circuit_uuid=stage["circuit_uuid"])

    try:
        with store.operation_lock(stage["operation_id"]):
            current = store.get(stage["stage_id"])
            if generation(current) != generation(stage):
                return _response(current)
            prior = current["picker_outcome"]
            if prior and outcome not in (prior, "unobserved"):
                return _response(current, "invalid_request", error="The picker outcome was already recorded")
            observed = prior or outcome
            if observed == "unobserved":
                return _response(current, "unresolved", error="Observe picker closure and report its outcome")
            if prior is None:
                native = "unlaunched" if current["phase"] == "authorizing" else picker_evidence(store, current)
                if native in ("invoking", "unresolved"):
                    return _response(current, "unresolved", error="The native picker is still unobservable")
                if observed == "submitted" and native not in ("returned", "orphaned"):
                    return _response(current, "invalid_request", error="No exact native invocation supports submission")
                current = store.transition(current["stage_id"], generation(current), {"picker_outcome": observed})

            # An interrupted, unissued authorization never acquired a new census.
            action = "authorize" if current["phase"] == "authorizing" else "verify"
            try:
                answer = _read(bridge, action, current["document"], current)
            except DrawingRefusal as exc:
                return _read_failed_picker(store, current, exc)

            circuit = answer.get("circuit_uuid")
            if circuit:
                verified = store.transition(current["stage_id"], generation(current), {
                    "phase": "verified", "circuit_uuid": circuit,
                })
                return _response(verified, "verified", circuit_uuid=circuit)
            if observed == "submitted":
                return _response(current, "unresolved", error="Submission has no verified circuit")
            ready = _retire_picker(store, current, "ready")
            return _response(ready, "retry_ready")
    except StageBusy:
        return _response(stage, "pending_result", error="The native handoff is still active")


def _cleanup(bridge: Bridge, store: StageStore, stage: dict) -> dict:
    if stage["phase"] not in ("ready", "verified", "invalid", "unresolved"):
        return _response(stage)
    if stage.get("verb") or "worksheet_uuid" not in stage:
        return _response(stage, "unresolved", error="Worksheet ownership or quiescence is unproven")
    if stage["phase"] == "unresolved":
        ownership = store.evidence_path(stage["stage_id"], stage["ownership_operation_id"], "owned")
        try:
            _read(bridge, "inspect_sheet", stage["document"], stage, ownership)
        except DrawingRefusal as exc:
            return _response(stage, "unresolved", error=str(exc))

    operation = uuid4().hex
    with store.operation_lock(operation):
        cleaning = store.transition(stage["stage_id"], generation(stage), {
            "phase": "cleaning", "verb": "cleanup", "operation_id": operation,
            "job_id": None, "previous_phase": stage["phase"],
            "preparation_receipt_version": PREPARATION_RECEIPT_VERSION, "prepared_job_id": None,
        })
        return _mutate(bridge, store, cleaning)


def circuit_stage_action(bridge: Bridge, store: StageStore, stage_id: str, action: str,
                         attempt_id: str | None = None, picker_outcome: str = "unobserved") -> dict:
    """Read status or advance a reserved ConnectCAD stage."""
    stage = store.get(stage_id)
    if stage is None:
        return {"status": "invalid_request", "error": "Unknown worksheet stage"}
    if action == "status":
        return _response(stage)
    if action not in ("authorize", "verify", "cleanup"):
        return _response(stage, "invalid_request", error="Unknown worksheet stage action")
    if picker_outcome not in ("unobserved", "cancelled_before_submit", "submitted"):
        return _response(stage, "invalid_request", error="Unknown native picker outcome")
    token = attempt_token(attempt_id) if attempt_id is not None else None
    try:
        if action != "verify" and (action == "cleanup" or stage.get("verb") == "stage"):
            stage = _reconcile(bridge, store, stage)
        if stage["phase"] not in ("cleaned", "not_staged") and not _has_layer_pin(stage):
            return _response(stage, "unresolved", error="The stage lacks a pinned design layer identity")
        if action == "verify":
            return _verify(bridge, store, stage, token, picker_outcome)
        if action == "authorize":
            return _authorize(bridge, store, stage, token)
        return _cleanup(bridge, store, stage)
    except StageEvidenceConflict as exc:
        return _response(store.get(stage_id), "unresolved", error=str(exc))
    except (StageBusy, StageConflict) as exc:
        return _response(store.get(stage_id), "stage_busy", error=str(exc))
