"""Trace recorded ConnectCAD circuits without inventing device-internal routing."""

from collections import defaultdict
from copy import deepcopy


def _validate_request(device_uuid, socket_uuid, direction, max_hops, max_circuits):
    for name, value in (("device_uuid", device_uuid), ("socket_uuid", socket_uuid)):
        if not isinstance(value, str) or not value:
            raise ValueError(f"{name} must be a nonempty string")
    if direction not in ("downstream", "upstream"):
        raise ValueError("direction must be downstream or upstream")
    for name, value, maximum in (("max_hops", max_hops, 100), ("max_circuits", max_circuits, 5000)):
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{name} must be an integer from 1 through {maximum}")


def _validate_identities(schematic):
    """Reject incomplete identities before any resolver/index can collapse them."""
    seen = {kind: set() for kind in ("Device", "Socket", "Circuit")}

    def check(row, kind):
        identity = row.get("uuid")
        if not isinstance(identity, str) or not identity:
            raise ValueError(f"{kind} UUID must be a nonempty string")
        if identity in seen[kind]:
            raise ValueError(f"Duplicate {kind} UUID: {identity}")
        seen[kind].add(identity)

    for device in schematic["devices"]:
        check(device, "Device")
        for socket in device["sockets"]:
            check(socket, "Socket")
    for circuit in schematic["circuits"]:
        check(circuit, "Circuit")


def _pair(device_uuid, socket_uuid):
    return {"device_uuid": device_uuid, "socket_uuid": socket_uuid}


def trace_signal(
    schematic: dict,
    device_uuid: str,
    socket_uuid: str,
    direction: str = "downstream",
    max_hops: int = 32,
    max_circuits: int = 500,
) -> dict:
    """Follow one snapshot's literal endpoints through the exact same IO socket.

    Scope uses ``excluded`` for the inventory omissions. Every stop has
    ``reason``, ``device_uuid``, ``socket_uuid`` and ``hop``; endpoint failures
    also identify ``circuit_uuid`` and ``endpoint`` (source or destination).
    Stop hops count circuits already traversed, except endpoint failures,
    whose hop is the emitted circuit's hop. No input records are changed.
    """
    _validate_request(device_uuid, socket_uuid, direction, max_hops, max_circuits)
    _validate_identities(schematic)

    devices = {row["uuid"]: row for row in schematic["devices"]}
    sockets = {}
    devices_by_name = defaultdict(list)
    sockets_by_name = defaultdict(list)
    for device in schematic["devices"]:
        devices_by_name[device.get("name", "")].append(device["uuid"])
        for socket in device["sockets"]:
            pair = (device["uuid"], socket["uuid"])
            sockets[socket["uuid"]] = (pair, socket)
            sockets_by_name[(device["uuid"], socket.get("name", ""))].append(pair)

    if device_uuid not in devices:
        raise ValueError(f"Starting Device UUID not found: {device_uuid}")
    if socket_uuid not in sockets:
        raise ValueError(f"Starting Socket UUID not found: {socket_uuid}")
    start, start_socket = sockets[socket_uuid]
    if start[0] != device_uuid:
        raise ValueError(f"Socket UUID {socket_uuid} does not belong to Device UUID {device_uuid}")

    result = {
        "document": schematic["document"],
        "direction": direction,
        "start": _pair(*start),
        "scope": {
            "excluded": ["referenced layers", "symbol definitions", "viewport contents", "nested adapters"],
            "routing": "recorded_circuits_same_io_socket_only",
        },
        "circuits": [],
        "stops": [],
        "truncated": False,
    }

    def stop(reason, pair, hop, **fields):
        result["stops"].append({"reason": reason, **_pair(*pair), "hop": hop, **fields})

    allowed_start = ("OUT", "IO") if direction == "downstream" else ("IN", "IO")
    if start_socket.get("type") not in allowed_start:
        stop("direction_mismatch", start, 0)
        return result

    resolution_cache = {}

    def resolve(endpoint):
        names = (endpoint.get("device", ""), endpoint.get("socket", ""))
        if names not in resolution_cache:
            device_name, socket_name = names
            owners = devices_by_name.get(device_name, []) if device_name and socket_name else []
            candidates = sorted(pair for owner in owners for pair in sockets_by_name.get((owner, socket_name), []))
            status = "ambiguous" if len(owners) > 1 or len(candidates) > 1 else (
                "unique" if candidates else "unresolved"
            )
            resolution_cache[names] = {"status": status, "candidates": [_pair(*pair) for pair in candidates]}
        return resolution_cache[names]

    current_side, opposite_side = (("source", "destination") if direction == "downstream"
                                   else ("destination", "source"))
    resolutions = {}
    circuits_by_socket = defaultdict(list)
    for circuit in schematic["circuits"]:
        resolved = {side: resolve(circuit.get(side, {})) for side in ("source", "destination")}
        resolutions[circuit["uuid"]] = resolved
        for candidate in resolved[current_side]["candidates"]:
            circuits_by_socket[(candidate["device_uuid"], candidate["socket_uuid"])].append(circuit)

    # A socket is reserved as soon as it enters the next breadth-first frontier,
    # so converging paths expand it once even before that frontier is processed.
    visited = {start}
    frontier = {start}
    emitted = set()
    hop = 0
    while frontier:
        work = []
        for current in sorted(frontier):
            eligible = circuits_by_socket.get(current, [])
            if not eligible:
                stop("no_recorded_circuit", current, hop)
            work.extend((circuit["uuid"], current, circuit) for circuit in eligible)
        next_frontier = set()
        budget_stops = set()
        for circuit_uuid, current, circuit in sorted(work, key=lambda row: (row[0], row[1])):
            if circuit_uuid in emitted:
                continue
            limit = "max_hops" if hop >= max_hops else (
                "max_circuits" if len(emitted) >= max_circuits else None
            )
            if limit:
                if current not in budget_stops:
                    stop(limit, current, hop)
                    budget_stops.add(current)
                result["truncated"] = True
                continue
            emitted.add(circuit_uuid)
            resolved = resolutions[circuit_uuid]
            result["circuits"].append({
                **deepcopy(circuit), "hop": hop + 1,
                "source_resolution": deepcopy(resolved["source"]),
                "destination_resolution": deepcopy(resolved["destination"]),
            })
            if resolved[current_side]["status"] != "unique":
                stop("ambiguous_endpoint", current, hop + 1, circuit_uuid=circuit_uuid, endpoint=current_side)
                continue
            opposite = resolved[opposite_side]
            if opposite["status"] != "unique":
                stop(opposite["status"] + "_endpoint", current, hop + 1,
                     circuit_uuid=circuit_uuid, endpoint=opposite_side)
                continue
            destination = opposite["candidates"][0]
            pair = (destination["device_uuid"], destination["socket_uuid"])
            if sockets[pair[1]][1].get("type") != "IO":
                stop("device_routing_unknown", pair, hop + 1)
            elif pair in visited:
                stop("already_visited", pair, hop + 1)
            else:
                visited.add(pair)
                next_frontier.add(pair)
        frontier = next_frontier
        hop += 1
    return result
