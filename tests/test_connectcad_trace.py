"""Recorded circuit evidence only: never infer a route inside a Device."""

from copy import deepcopy
from unittest.mock import Mock

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from vwmcp.connectcad_trace import trace_signal


def socket(uuid, name="port", kind="IO", **fields):
    return {"uuid": uuid, "name": name, "type": kind, "signal": "SDI", "connector": "BNC", **fields}


def device(uuid, *sockets, name=None, **fields):
    return {"uuid": uuid, "name": name or uuid, "tag": "display " + uuid, "layer": "Schematic", "sockets": list(sockets), **fields}


def circuit(uuid, source, destination, **fields):
    return {"uuid": uuid, "source": {"device": source[0], "socket": source[1]},
            "destination": {"device": destination[0], "socket": destination[1]},
            "number": "001", "signal": "???", "cable": "", "layer": "Schematic", **fields}


def drawing(devices, circuits=()):
    return {"document": "Example.vwx", "devices": devices, "circuits": list(circuits)}


@pytest.fixture
def chain():
    return drawing([
        device("A", socket("a", kind="OUT")), device("B", socket("b")), device("C", socket("c", kind="IN")),
    ], [circuit("first", ("A", "port"), ("B", "port")), circuit("second", ("B", "port"), ("C", "port"))])


def ids(result):
    return [(row["uuid"], row["hop"]) for row in result["circuits"]]


def reasons(result):
    return [stop["reason"] for stop in result["stops"]]


def test_chain_both_directions_and_original_records_unchanged(chain):
    before = deepcopy(chain)
    for direction, owner, start, expected in (
        ("downstream", "A", "a", [("first", 1), ("second", 2)]),
        ("upstream", "C", "c", [("second", 1), ("first", 2)]),
    ):
        result = trace_signal(chain, owner, start, direction)
        assert ids(result) == expected
        assert result["document"] == "Example.vwx"
        assert result["direction"] == direction
        assert result["start"] == {"device_uuid": owner, "socket_uuid": start}
        assert result["scope"] == {
            "excluded": ["referenced layers", "symbol definitions", "viewport contents", "nested adapters"],
            "routing": "recorded_circuits_same_io_socket_only",
        }
        assert reasons(result) == ["device_routing_unknown"]
        assert result["truncated"] is False
        for row in result["circuits"]:
            original = next(c for c in before["circuits"] if c["uuid"] == row["uuid"])
            assert {k: row[k] for k in original} == original
            for side in ("source", "destination"):
                assert row[side + "_resolution"]["status"] == "unique"
        assert all({"device_uuid", "socket_uuid", "hop", "reason"} <= stop.keys() for stop in result["stops"])
    assert chain == before


@pytest.mark.parametrize("kind", ["IN", "OUT", "io", "", None])
def test_received_non_io_socket_stops_without_internal_device_route(chain, kind):
    chain["devices"][1]["sockets"] = [socket("b", "input", kind), socket("b-out", "output", "OUT")]
    chain["circuits"][0]["destination"]["socket"] = "input"
    chain["circuits"][1]["source"]["socket"] = "output"
    result = trace_signal(chain, "A", "a")
    assert ids(result) == [("first", 1)]
    assert result["stops"] == [{"reason": "device_routing_unknown", "device_uuid": "B", "socket_uuid": "b", "hop": 1}]


def test_distinct_io_sockets_on_same_device_never_bridge(chain):
    chain["devices"][1]["sockets"].append(socket("b2", "other"))
    chain["circuits"][1]["source"]["socket"] = "other"
    result = trace_signal(chain, "A", "a")
    assert ids(result) == [("first", 1)]
    assert result["stops"] == [{"reason": "no_recorded_circuit", "device_uuid": "B", "socket_uuid": "b", "hop": 1}]


@pytest.mark.parametrize(("side", "field", "value"), [
    ("source", "device", "a"), ("source", "device", "display A"),
    ("source", "device", " A"), ("source", "socket", "PORT"),
    ("destination", "device", "b"), ("destination", "socket", "Port"),
])
def test_resolution_uses_only_exact_names_not_tags_case_or_normalization(chain, side, field, value):
    chain["circuits"][0][side][field] = value
    result = trace_signal(chain, "A", "a")
    assert ids(result) == ([] if side == "source" else [("first", 1)])
    assert reasons(result) == (["no_recorded_circuit"] if side == "source" else ["unresolved_endpoint"])


def test_fanout_cycle_and_reconvergence_are_breadth_first_and_deterministic():
    graph = drawing([device(name, socket(name.lower())) for name in "ABCD"], [
        circuit("z", ("A", "port"), ("B", "port")), circuit("a", ("A", "port"), ("C", "port")),
        circuit("d", ("B", "port"), ("D", "port")), circuit("b", ("C", "port"), ("D", "port")),
        circuit("cycle", ("D", "port"), ("A", "port")),
    ])
    result = trace_signal(graph, "A", "a")
    assert ids(result) == [("a", 1), ("z", 1), ("b", 2), ("d", 2), ("cycle", 3)]
    assert reasons(result).count("already_visited") == 2
    assert result["truncated"] is False
    graph["devices"].reverse()
    graph["circuits"].reverse()
    assert trace_signal(graph, "A", "a") == result


@pytest.mark.parametrize("side", ["source", "destination"])
@pytest.mark.parametrize("matching_socket", [False, True])
def test_duplicate_device_names_ambiguous_globally_even_one_matching_socket(chain, side, matching_socket):
    owner = "A" if side == "source" else "B"
    chain["devices"].append(device("duplicate", *( [socket("duplicate-socket")] if matching_socket else []), name=owner, layer="Other"))
    result = trace_signal(chain, "A", "a")
    assert ids(result) == [("first", 1)]
    row = result["circuits"][0]
    resolution = row[side + "_resolution"]
    assert resolution["status"] == "ambiguous"
    assert len(resolution["candidates"]) == (2 if matching_socket else 1)
    assert result["stops"] == [{"reason": "ambiguous_endpoint", "device_uuid": "A", "socket_uuid": "a",
                                "hop": 1, "circuit_uuid": "first", "endpoint": side}]


@pytest.mark.parametrize("side", ["source", "destination"])
def test_duplicate_socket_names_never_choose_first(chain, side):
    index = 0 if side == "source" else 1
    chain["devices"][index]["sockets"].append(socket("duplicate", kind="OUT"))
    result = trace_signal(chain, "A", "a")
    assert ids(result) == [("first", 1)]
    assert result["circuits"][0][side + "_resolution"]["status"] == "ambiguous"
    assert len(result["circuits"][0][side + "_resolution"]["candidates"]) == 2
    assert reasons(result) == ["ambiguous_endpoint"]


@pytest.mark.parametrize(("side", "endpoint"), [
    ("source", {"device": "", "socket": "port"}), ("source", {"device": "A", "socket": ""}),
    ("destination", {"device": "", "socket": "port"}),
    ("destination", {"device": "B", "socket": ""}),
    ("destination", {"device": "missing", "socket": "port"}), ("destination", {}),
])
def test_empty_unknown_endpoint_is_evidence_only_if_current_side_resolves(chain, side, endpoint):
    chain["circuits"][0][side] = endpoint
    result = trace_signal(chain, "A", "a")
    assert ids(result) == ([] if side == "source" else [("first", 1)])
    if side == "destination":
        assert result["circuits"][0]["destination_resolution"] == {"status": "unresolved", "candidates": []}
        assert result["stops"][0]["endpoint"] == side


@pytest.mark.parametrize(("owner", "start", "message"), [
    ("", "a", "device_uuid"), (None, "a", "device_uuid"), (12, "a", "device_uuid"),
    ("A", "", "socket_uuid"), ("A", None, "socket_uuid"),
    ("missing", "a", "Device"), ("A", "missing", "Socket"), ("A", "b", "belong"),
])
def test_invalid_start_or_wrong_owner_raises(chain, owner, start, message):
    with pytest.raises(ValueError, match=message):
        trace_signal(chain, owner, start)


@pytest.mark.parametrize(("argument", "value"), [
    ("direction", "both"), ("direction", None), ("direction", "Downstream"),
    ("max_hops", 0), ("max_hops", 101), ("max_hops", True), ("max_hops", 1.5),
    ("max_circuits", 0), ("max_circuits", 5001), ("max_circuits", "2"), ("max_circuits", False),
])
def test_invalid_direction_and_limits_raise(chain, argument, value):
    with pytest.raises(ValueError, match=argument):
        trace_signal(chain, "A", "a", **{argument: value})


@pytest.mark.parametrize(("direction", "owner", "start"), [("upstream", "A", "a"), ("downstream", "C", "c")])
def test_start_direction_mismatch_is_normal_stop(chain, direction, owner, start):
    result = trace_signal(chain, owner, start, direction)
    assert result["circuits"] == []
    assert result["stops"] == [{"reason": "direction_mismatch", "device_uuid": owner, "socket_uuid": start, "hop": 0}]
    assert not result["truncated"]


@pytest.mark.parametrize("kind", ["Device", "Socket", "Circuit"])
@pytest.mark.parametrize("bad_id", [None, "", 1])
def test_all_inventory_identities_required_including_unreached(chain, kind, bad_id):
    rows = {"Device": chain["devices"], "Socket": chain["devices"][2]["sockets"], "Circuit": chain["circuits"]}[kind]
    rows[-1]["uuid"] = bad_id
    with pytest.raises(ValueError, match=kind + " UUID"):
        trace_signal(chain, "A", "a")


@pytest.mark.parametrize("kind", ["Device", "Socket", "Circuit"])
def test_missing_identity_key_rejects_entire_snapshot(chain, kind):
    row = {"Device": chain["devices"][-1], "Socket": chain["devices"][-1]["sockets"][0], "Circuit": chain["circuits"][-1]}[kind]
    del row["uuid"]
    with pytest.raises(ValueError, match=kind + " UUID"):
        trace_signal(chain, "A", "a")


@pytest.mark.parametrize("kind", ["Device", "Socket", "Circuit"])
def test_duplicate_identities_including_cross_device_socket_collision(chain, kind):
    if kind == "Device":
        chain["devices"][2]["uuid"] = "B"
    elif kind == "Socket":
        chain["devices"][2]["sockets"][0]["uuid"] = "b"
    else:
        chain["circuits"][1]["uuid"] = "first"
    with pytest.raises(ValueError, match="Duplicate " + kind + " UUID"):
        trace_signal(chain, "A", "a")


def test_duplicate_socket_identity_on_same_device_rejects(chain):
    chain["devices"][2]["sockets"].append(socket("c", "other"))
    with pytest.raises(ValueError, match="Duplicate Socket UUID"):
        trace_signal(chain, "A", "a")


@pytest.mark.parametrize(("limits", "expected", "truncated", "reason"), [
    ({"max_hops": 1}, [("first", 1)], True, "max_hops"),
    ({"max_hops": 2}, [("first", 1), ("second", 2)], False, "device_routing_unknown"),
    ({"max_circuits": 1}, [("first", 1)], True, "max_circuits"),
    ({"max_circuits": 2}, [("first", 1), ("second", 2)], False, "device_routing_unknown"),
    ({"max_hops": 100, "max_circuits": 5000}, [("first", 1), ("second", 2)], False, "device_routing_unknown"),
])
def test_exact_budget_vs_omitted_evidence(chain, limits, expected, truncated, reason):
    result = trace_signal(chain, "A", "a", **limits)
    assert ids(result) == expected
    assert result["truncated"] is truncated
    assert reason in reasons(result)


def test_at_exact_hop_and_circuit_limit_dead_end_and_cycle_are_complete(chain):
    chain["devices"][1]["sockets"][0]["type"] = "IO"
    chain["circuits"] = chain["circuits"][:1]
    result = trace_signal(chain, "A", "a", max_hops=1, max_circuits=1)
    assert reasons(result) == ["no_recorded_circuit"]
    assert not result["truncated"]
    chain["devices"][0]["sockets"][0]["type"] = "IO"
    chain["circuits"].append(circuit("back", ("B", "port"), ("A", "port")))
    result = trace_signal(chain, "A", "a", max_hops=2, max_circuits=2)
    assert ids(result) == [("first", 1), ("back", 2)]
    assert reasons(result) == ["already_visited"]
    assert not result["truncated"]


def test_circuit_limit_preserves_deterministic_fanout_prefix(chain):
    chain["circuits"].append(circuit("aaa", ("A", "port"), ("C", "port")))
    result = trace_signal(chain, "A", "a", max_circuits=1)
    assert ids(result) == [("aaa", 1)]
    assert result["truncated"]
    assert "max_circuits" in reasons(result)


def test_long_chain_is_iterative():
    graph = drawing([device(str(i), socket("s" + str(i))) for i in range(102)], [
        circuit(str(i), (str(i), "port"), (str(i + 1), "port")) for i in range(101)
    ])
    result = trace_signal(graph, "0", "s0", max_hops=100)
    assert len(result["circuits"]) == 100
    assert result["truncated"]
    assert reasons(result) == ["max_hops"]


def test_read_tool_uses_one_snapshot_and_returns_pure_response(chain, monkeypatch):
    from vwmcp.tools import connectcad

    vw = Mock(return_value=chain)
    monkeypatch.setattr(connectcad, "vw", vw)
    assert connectcad.vw_trace_connectcad_signal("A", "a") == trace_signal(chain, "A", "a")
    vw.assert_called_once_with("get_connectcad_schematic")


@pytest.mark.parametrize("arguments", [{"device_uuid": ""}, {"socket_uuid": ""}, {"max_hops": 0},
                                        {"max_circuits": 5001}, {"direction": "both"}])
def test_read_tool_rejects_request_before_bridge(arguments, monkeypatch):
    from vwmcp.tools import connectcad

    vw = Mock()
    monkeypatch.setattr(connectcad, "vw", vw)
    with pytest.raises(ToolError, match=next(iter(arguments))):
        connectcad.vw_trace_connectcad_signal(**({"device_uuid": "A", "socket_uuid": "a"} | arguments))
    vw.assert_not_called()


def test_read_tool_turns_snapshot_errors_into_tool_errors(chain, monkeypatch):
    from vwmcp.tools import connectcad

    vw = Mock(return_value=chain)
    monkeypatch.setattr(connectcad, "vw", vw)
    with pytest.raises(ToolError, match="belong"):
        connectcad.vw_trace_connectcad_signal("A", "b")
    vw.assert_called_once_with("get_connectcad_schematic")


@pytest.mark.parametrize(("change", "endpoint", "reason"), [
    ("duplicate current device", "destination", "ambiguous_endpoint"),
    ("duplicate opposite socket", "source", "ambiguous_endpoint"),
    ("unknown opposite", "source", "unresolved_endpoint"),
])
def test_upstream_endpoint_stops_are_symmetric(chain, change, endpoint, reason):
    if change == "duplicate current device":
        chain["devices"].append(device("copy", name="C"))
    elif change == "duplicate opposite socket":
        chain["devices"][1]["sockets"].append(socket("copy"))
    else:
        chain["circuits"][1]["source"]["device"] = ""
    result = trace_signal(chain, "C", "c", "upstream")
    assert ids(result) == [("second", 1)]
    assert result["stops"] == [{"reason": reason, "device_uuid": "C", "socket_uuid": "c",
                                "hop": 1, "circuit_uuid": "second", "endpoint": endpoint}]


def test_read_tool_rejects_invalid_identity_elsewhere_in_snapshot(chain, monkeypatch):
    from vwmcp.tools import connectcad

    del chain["devices"][2]["uuid"]
    vw = Mock(return_value=chain)
    monkeypatch.setattr(connectcad, "vw", vw)
    with pytest.raises(ToolError, match="Device UUID"):
        connectcad.vw_trace_connectcad_signal("A", "a")
    vw.assert_called_once_with("get_connectcad_schematic")
