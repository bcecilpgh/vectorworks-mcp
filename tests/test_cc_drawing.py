import os
from types import SimpleNamespace
import unicodedata

import pytest

from vwmcp import cc_drawing as drawing


# Recorded worksheet rows from docs/vs-notes.md, with the LINE fixture's data row.
MEASURED_ROWS = tuple(tuple(row.split("|")) for row in (
    "Cable|||||Source||||||||Destination||||||||",
    "Number|Cable|Signal|Circuits|Est. Length|Room|Rack|U|Slot|Device Name|Socket_Name|Adapter|Connector|Room|Rack|U|Slot|Device Name|Socket_Name|Adapter|Connector|Route",
    "Number|Cable|Signal|Circuits|Est. Length|Src_Room|Src_Rack|Src_RackU|Src_Slot|Src_Dev_Name|Src_Skt_Name|Src_Adapter|Src_Skt_Conn|Dst_Room|Dst_Rack|Dst_RackU|Dst_Slot|Dst_Dev_Name|Dst_Skt_Name|Dst_Adapter|Dst_Skt_Conn|Route",
    "MCP-003||LINE|1||||||VDA2|OUT 1|||||||VDA1|IN|||",
))
FREE_FIELDS = dict(Number="", Src_Dev_Name="", Src_Skt_Name="", Dst_Dev_Name="", Dst_Skt_Name="")
ATTACHED_FIELDS = dict(Number="MCP-003", Signal="LINE", Src_Dev_Name="VDA2", Src_Skt_Name="OUT 1",
                       Dst_Dev_Name="VDA1", Dst_Skt_Name="IN", Src_Skt_Circs="1", Dst_Skt_Circs="1",
                       __Src_ID="", __Dst_ID="")


@pytest.fixture
def fixture(fake_cc_vs, monkeypatch):
    monkeypatch.setattr(drawing, "sys", SimpleNamespace(platform="darwin"))
    vs = fake_cc_vs
    src, out = vs.device("VDA2", "OUT 1", "OUT", device_type="VideoDA")
    dst, inp = vs.device("VDA1", "IN", "IN")
    old = vs.circuit(FREE_FIELDS.copy())
    doc = {"name": vs.name, "path": str(vs.path.resolve())}
    pair = {"source": {"device_uuid": vs.GetObjectUuid(src), "socket_uuid": vs.GetObjectUuid(out)},
            "destination": {"device_uuid": vs.GetObjectUuid(dst), "socket_uuid": vs.GetObjectUuid(inp)}}
    record = dict(document=doc, layer="Design", layer_uuid=vs.GetObjectUuid(vs.active),
                  source=dict(pair["source"], device="VDA2", socket="OUT 1", device_type="VideoDA"),
                  destination=dict(pair["destination"], device="VDA1", socket="IN", device_type="Generic"),
                  signal="LINE", circuit_number="MCP-003", worksheet_name="MCP ConnectCAD example",
                  baseline=[vs.GetObjectUuid(old)], circuit_uuid=None, returned=True)
    ws = vs.worksheet(record["worksheet_name"], MEASURED_ROWS)
    record["worksheet_uuid"] = vs.GetObjectUuid(ws)
    return vs, record, pair, (src, out, dst, inp, old, ws)


def test_context_and_coverage(fixture, tmp_path):
    vs, record, _, (_, _, _, _, old, _) = fixture
    pin = {key: record[key] for key in ("document", "layer", "layer_uuid")}
    assert drawing.context(vs, record["document"]) == pin
    vs.reported_path = str(vs.path.parent)
    assert drawing.context(vs, record["document"], record) == pin
    other = tmp_path / "other" / vs.name
    other.parent.mkdir()
    other.touch()
    with pytest.raises(drawing.Unreadable, match="path"):
        drawing.context(vs, dict(record["document"], path=str(other)))
    for i, alias in enumerate((vs.name.swapcase(), unicodedata.normalize("NFD", vs.name))):
        alias_dir = tmp_path / f"alias-{i}"
        alias_dir.mkdir()
        alias_path = alias_dir / alias
        os.link(vs.path, alias_path)
        assert drawing.same_document(record["document"], {"name": alias, "path": str(alias_path)})
        assert drawing.context(vs, {"name": vs.name, "path": str(alias_path)}) == pin
        with pytest.raises(drawing.Unreadable, match="path"):
            drawing.context(vs, {"name": vs.name, "path": str(alias_path)}, record)
    assert not drawing.same_document(record["document"], dict(record["document"], path=str(other)))
    hidden_layer = vs.add_layer("Invisible")
    hidden = vs.circuit(layer=hidden_layer)
    parent = vs.obj(11, layer=vs.active, parent=vs.active)
    grouped = vs.circuit(layer=vs.active)
    vs.objects[grouped]["parent"] = parent
    annotation = vs.circuit(ordinary=False)
    vs.obj(86, "Lighting Device", {"UniverseAddress": ""})
    vs.obj(122)
    ordinary = {vs.GetObjectUuid(h) for h in (old, hidden, grouped)}
    annotation_id = vs.GetObjectUuid(annotation)
    ids = set(drawing.scan(vs)["circuits"])
    original_layer_reads = vs.layer_reads
    assert ids == ordinary | {annotation_id} and original_layer_reads == []
    vs.expanded.remove(old)
    with pytest.raises(drawing.Unreadable, match="coverage"):
        drawing.scan(vs)
    vs.expanded = [h for h in vs.expanded if h not in (hidden, grouped, annotation)]
    vs.ordinary.clear()
    assert drawing.scan(vs)["circuits"] == {}


@pytest.mark.parametrize("damage", ["platform", "build", "build-bool", "build-float", "nested", "pref-unknown", "different-name",
                                    "relative-path", "missing-path", "not-design", "not-int-design",
                                    "rename", "replacement", "zero-layer-uuid", "layer-roundtrip", "active-type"])
def test_context_refusals(fixture, monkeypatch, damage):
    vs, record, _, _ = fixture
    if damage == "platform":
        monkeypatch.setattr(drawing.sys, "platform", "win32")
    elif damage == "build":
        vs.version = (31, 7, 0, 1, 879358)
    elif damage == "build-bool":
        vs.version = (31, 7, 0, True, 879357)
    elif damage == "build-float":
        vs.version = (31, 7, 0, 1.0, 879357)
    elif damage == "nested":
        vs.nested = True
    elif damage == "pref-unknown":
        vs.nested = 0
    elif damage == "different-name":
        vs.name = "other.vwx"
    elif damage == "relative-path":
        vs.reported_path = os.path.relpath(vs.path)
    elif damage == "missing-path":
        vs.reported_path = str(vs.path.parent / "missing" / vs.name)
    elif damage == "not-design":
        vs.design_type = 2
    elif damage == "not-int-design":
        vs.design_type = True
    elif damage == "rename":
        vs.objects[vs.active]["name"] = "Other"
    elif damage == "replacement":
        vs.active = vs.add_layer("Design")
    elif damage == "zero-layer-uuid":
        uuid = "00000000-0000-0000-0000-000000000000"
        vs.objects[vs.active]["uuid"] = record["layer_uuid"] = uuid
        vs.uuid_lookup[uuid] = vs.active
    elif damage == "layer-roundtrip":
        vs.uuid_lookup[record["layer_uuid"]] = vs.add_layer("Other")
    elif damage == "active-type":
        vs.objects[vs.active]["kind"] = 11
    with pytest.raises(drawing.Unreadable):
        drawing.context(vs, record["document"], record)


def test_requested_drawing_title(fixture):
    vs, record, _, _ = fixture
    with pytest.raises(drawing.Unreadable, match="name differs"):
        drawing.context(vs, dict(record["document"], name="Other.vwx"))


def test_reported_path_must_be_file(fixture, tmp_path):
    vs, _, _, _ = fixture
    reported = tmp_path / "second" / vs.name
    (reported / vs.name).mkdir(parents=True)
    vs.reported_path = str(reported)
    with pytest.raises(drawing.Unreadable, match="saved drawing path"):
        drawing.context(vs, {"name": vs.name, "path": str(reported / vs.name)})


def test_resolved_path_has_pinned_basename(fixture, tmp_path):
    vs, record, _, _ = fixture
    link = tmp_path / "other" / vs.name
    link.parent.mkdir()
    target = tmp_path / "Other.vwx"
    target.touch()
    link.symlink_to(target)
    vs.reported_path = str(link)
    with pytest.raises(drawing.Unreadable, match="resolved drawing path"):
        drawing.context(vs, dict(record["document"], path=str(link)))


@pytest.mark.parametrize("damage", ["nil-first-layer", "before-active", "after-active", "layer-repeat",
                                    "reference", "indeterminate-reference", "invalid-layer", "active-absent",
                                    "invalid-count", "empty-walk", "invalid-object", "pio-record", "pio-name",
                                    "invalid-circuit-id", "circuit-roundtrip", "duplicated-expanded",
                                    "duplicated-ordinary", "ordinary-noncircuit"])
def test_scan_refusals(fixture, monkeypatch, damage):
    vs, record, _, (src, _, _, _, old, _) = fixture
    if damage == "nil-first-layer":
        monkeypatch.setattr(vs, "FLayer", lambda: 0)
    elif damage == "before-active":
        vs.active = vs.add_layer("Other")
        vs.layer_next[vs.layers[0]] = 0
    elif damage == "after-active":
        vs.add_layer("Hidden reference", reference=True)
        vs.layer_next[vs.active] = 0
    elif damage == "layer-repeat":
        other = vs.add_layer("Other")
        third = vs.add_layer("Third")
        next_handles = iter([other, other, 0])
        monkeypatch.setattr(vs, "NextLayer", lambda h: next(next_handles))
        assert vs.NumLayers() == 3 and third != other
    elif damage == "reference":
        vs.add_layer("Other", reference=True)
    elif damage == "indeterminate-reference":
        vs.references[vs.active] = (None, "")
    elif damage == "invalid-layer":
        malformed = vs.obj(11, expanded=False)
        vs.layers.append(malformed)
        vs.references[malformed] = (False, "")
    elif damage == "active-absent":
        vs.layers.remove(vs.active)
        vs.add_layer("Other")
    elif damage == "invalid-count":
        monkeypatch.setattr(vs, "NumLayers", lambda: True)
    elif damage == "empty-walk":
        vs.expanded.clear()
        vs.ordinary.clear()
    elif damage == "invalid-object":
        vs.expanded.append(0)
    elif damage == "pio-record":
        vs.objects[vs.GetParametricRecord(src)]["kind"] = 0
    elif damage == "pio-name":
        vs.objects[vs.GetParametricRecord(src)]["name"] = None
    elif damage == "invalid-circuit-id":
        vs.objects[old]["uuid"] = "00000000-0000-0000-0000-000000000000"
    elif damage == "circuit-roundtrip":
        vs.uuid_lookup[record["baseline"][0]] = src
    elif damage == "duplicated-expanded":
        vs.expanded.append(old)
    elif damage == "duplicated-ordinary":
        vs.ordinary.append(old)
    elif damage == "ordinary-noncircuit":
        vs.ordinary.append(src)
    with pytest.raises(drawing.Unreadable):
        drawing.scan(vs)


def test_ordinary_handle_must_match(fixture, monkeypatch):
    vs, record, _, (_, _, _, _, old, _) = fixture
    other = vs.obj(86, "Circuit", {}, expanded=False)
    uuid = record["baseline"][0]
    vs.objects[other]["uuid"] = uuid
    vs.ordinary = [other]
    roundtrips = iter((old, other))
    monkeypatch.setattr(vs, "GetObjectByUuid", lambda value: next(roundtrips))
    with pytest.raises(drawing.Unreadable, match="coverage"):
        drawing.scan(vs)


def test_ordinary_record_must_match(fixture, monkeypatch):
    vs, _, _, (_, _, _, _, old, _) = fixture
    parametric = vs.GetParametricRecord(old)
    names = iter(("Circuit", "Device"))
    original = vs.GetName
    monkeypatch.setattr(vs, "GetName", lambda handle: next(names) if handle == parametric else original(handle))
    with pytest.raises(drawing.Unreadable, match="Ordinary Circuit"):
        drawing.scan(vs)


def test_nil_handle_never_reaches_type_api(fixture, monkeypatch):
    vs, _, _, _ = fixture
    api_calls = []
    original = vs.GetTypeN

    def get_type(handle):
        api_calls.append(handle)
        return original(handle)

    monkeypatch.setattr(vs, "GetTypeN", get_type)
    vs.expanded.append(0)
    with pytest.raises(drawing.Unreadable):
        drawing.scan(vs)
    assert 0 not in api_calls


def test_lookup_domain(fixture):
    vs, record, ids, (src, _, _, _, _, _) = fixture
    vs.obj(86, "Lighting Device", {"UniverseAddress": ""})
    invisible = vs.add_layer("Hidden")
    group = vs.obj(11, layer=invisible, parent=invisible)
    other, _ = vs.device("Other", "Spare", "IO", device_type="CustomPanel", layer=invisible, parent=group)
    profile = vs.profile(src)
    nested_group = vs.obj(11, parent=profile, expanded=False)
    vs.profile_members[profile].append(nested_group)
    vs.socket(nested_group, "OUT 1", "OUT", "LINE")
    vs.fields(other)["name"] = ""
    assert drawing.pair(vs, drawing.scan(vs), ids, "LINE") == {side: record[side] for side in ids}
    vs.fields(other)["name"] = " vda2 "
    with pytest.raises(drawing.Mismatch, match="ambiguous") as normalized:
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    vs.fields(other)["name"] = "Other"
    alias = vs.obj(86, "Device-External", {"name": "Other"})
    with pytest.raises(drawing.Unreadable, match="alias candidate: Device-External") as unreadable:
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    normalized_alias_result = "ambiguous" if "ambiguous" in str(normalized.value) else "wrong"
    unreadable_alias_result = "unresolved" if "Device-External" in str(unreadable.value) else "wrong"
    assert normalized_alias_result == "ambiguous" and unreadable_alias_result == "unresolved"
    vs.expanded.remove(alias)
    vs.obj(86, "CC Adaptor", {})
    with pytest.raises(drawing.Unreadable, match="alias candidate: CC Adaptor"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")


@pytest.mark.parametrize("damage,error", [
    ("hidden-profile-duplicate", "Unreadable"), ("profile-cycle", "Unreadable"),
    ("profile-invalid-handle", "Unreadable"), ("unknown-plugin", "Unreadable"),
    ("unrelated-signature", "Unreadable"), ("name-missing", "Unreadable"),
    ("name-unreadable", "Unreadable"), ("signal-missing", "Unreadable"),
    ("socket-uuid-zero", "Unreadable"), ("profile-owner-duplicate", "Mismatch"),
    ("device-unreachable", "Unreadable"), ("socket-missing", "Mismatch"),
    ("socket-other-owner", "Mismatch"), ("device-roundtrip", "Unreadable"),
    ("wrong-parent", "Mismatch"), ("wrong-layer", "Mismatch"), ("subtype", "Mismatch"),
    ("direction", "Mismatch"), ("destination-direction", "Mismatch"), ("signal", "Mismatch"),
    ("destination-signal", "Mismatch"), ("duplicate-socket", "Mismatch"),
    ("nested-profile", "Unreadable"),
])
def test_lookup_refusals(fixture, damage, error):
    vs, _, ids, (src, out, dst, inp, _, _) = fixture
    group = vs.profile(src)
    if damage == "hidden-profile-duplicate":
        vs.socket(group, " out 1 ", "OUT", "LINE")
        vs.member_next[out] = 0
    elif damage == "profile-cycle":
        shape = vs.profile_members[group][1]
        reads = iter((shape, vs.NextObj(shape)))
        next_obj, enumerate_members = vs.NextObj, vs.ForEachObjectInList

        def next_with_repeat(member):
            return next(reads) if member == shape else next_obj(member)

        def shallow_with_repeat(collect, options, traversal, first):
            def collect_with_repeat(member):
                if member == shape:
                    collect(member)
                return collect(member)

            enumerate_members(collect_with_repeat, options, traversal, first)

        vs.NextObj = next_with_repeat
        vs.ForEachObjectInList = shallow_with_repeat
    elif damage == "profile-invalid-handle":
        invalid = vs.obj(0, parent=group, expanded=False)
        vs.profile_members[group].append(invalid)
    elif damage == "unknown-plugin":
        vs.obj(86, "Device-Something", {})
    elif damage == "unrelated-signature":
        vs.obj(86, "Lighting Device", {})
    elif damage == "name-missing":
        vs.signature(src).remove("name")
    elif damage == "name-unreadable":
        vs.fields(src)["name"] = None
    elif damage == "signal-missing":
        vs.signature(out).remove("signal")
    elif damage == "socket-uuid-zero":
        vs.objects[out]["uuid"] = "00000000-0000-0000-0000-000000000000"
    elif damage == "profile-owner-duplicate":
        other, _ = vs.device("Spare", "IN", "IN")
        vs.objects[other]["profile"] = group
    elif damage == "device-unreachable":
        vs.expanded.remove(src)
    elif damage == "socket-missing":
        del vs.uuid_lookup[ids["source"]["socket_uuid"]]
        vs.profile_members[group].remove(out)
    elif damage == "socket-other-owner":
        vs.profile_members[group].remove(out)
        destination_group = vs.profile(dst)
        vs.profile_members[destination_group].append(out)
        vs.objects[out]["parent"] = destination_group
    elif damage == "device-roundtrip":
        vs.uuid_lookup[ids["source"]["device_uuid"]] = vs.obj(86, "Device", {}, expanded=False)
    elif damage == "wrong-parent":
        vs.objects[src]["parent"] = vs.obj(11)
    elif damage == "wrong-layer":
        vs.objects[src]["layer"] = vs.add_layer("Other")
    elif damage == "subtype":
        vs.fields(src)["type"] = "CustomPanel"
    elif damage == "direction":
        vs.fields(out)["type"] = "IO"
    elif damage == "destination-direction":
        vs.fields(inp)["type"] = "OUT"
    elif damage == "signal":
        vs.fields(out)["signal"] = "line"
    elif damage == "destination-signal":
        vs.fields(inp)["signal"] = "HDMI"
    elif damage == "duplicate-socket":
        vs.socket(group, " out 1 ", "OUT", "LINE")
    elif damage == "nested-profile":
        vs.objects[group]["kind"] = 15
    with pytest.raises(getattr(drawing, error)) as refused:
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    if damage == "profile-owner-duplicate":
        assert str(refused.value) == "Expected exactly one Device profile owner for the source Socket"


def test_model_socket_identity(fixture):
    vs, record, ids, (src, out, dst, inp, _, _) = fixture
    for device, model in ((src, out), (dst, inp)):
        generated = vs.generated_sockets[model]
        assert vs.GetParent(generated) == device and vs.GetParent(model) == vs.profile(device)
        assert generated in vs.expanded and model not in vs.expanded
        assert vs.fields(generated) == vs.fields(model)
        assert vs.GetObjectUuid(generated) != vs.GetObjectUuid(model)
    scope = drawing.scan(vs)
    assert drawing.pair(vs, scope, ids, "LINE") == {side: record[side] for side in ids}

    generated = vs.generated_sockets[out]
    vs.expanded.remove(generated)
    del vs.uuid_lookup[vs.GetObjectUuid(generated)]
    replacement = vs.obj(86, "Socket", vs.fields(out).copy(), layer=vs.active, parent=src)
    assert vs.identify(replacement) != vs.GetObjectUuid(generated)
    assert drawing.pair(vs, drawing.scan(vs), ids, "LINE") == {side: record[side] for side in ids}


def test_generated_socket_is_not_a_model_socket(fixture):
    vs, record, ids, (_, out, _, _, _, _) = fixture
    generated = vs.generated_sockets[out]
    ids["source"]["socket_uuid"] = vs.GetObjectUuid(generated)
    record["source"]["socket_uuid"] = ids["source"]["socket_uuid"]
    scope = drawing.scan(vs)
    with pytest.raises(drawing.Mismatch, match="exactly one Device profile owner"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "drift"


def test_missing_profile_is_distinct_from_unreadable_members(fixture, monkeypatch):
    vs, record, ids, (src, _, _, _, _, _) = fixture
    group = vs.objects[src].pop("profile")
    scope = drawing.scan(vs)
    assert drawing.delta(vs, record, scope)[0] == "drift"

    vs.objects[src]["profile"] = group
    vs.profile_members[group].clear()
    list_starts = []
    def capture_start(collect, options, traversal, first):
        list_starts.append(first)

    monkeypatch.setattr(vs, "ForEachObjectInList", capture_start)
    with pytest.raises(drawing.Unreadable, match="first member"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "unresolved"
    assert list_starts == []


@pytest.mark.parametrize("changed", ["nil", "different", "invalid", "reparented"])
def test_changed_profile_start_refuses_before_list_api(fixture, monkeypatch, changed):
    vs, _, ids, (src, out, _, _, _, _) = fixture
    group = vs.profile(src)
    members = vs.profile_members[group]
    first = members[0]
    calls, list_starts = [], []

    def first_member(handle):
        assert handle == group
        calls.append(handle)
        if len(calls) == 1:
            return first
        if changed == "invalid":
            vs.objects[first]["kind"] = 0
        elif changed == "reparented":
            vs.objects[first]["parent"] = vs.active
        return {"nil": 0, "different": out, "invalid": first, "reparented": first}[changed]

    def shallow(collect, options, traversal, first):
        list_starts.append(first)
        for member in members:
            collect(member)

    monkeypatch.setattr(vs, "FInGroup", first_member)
    monkeypatch.setattr(vs, "ForEachObjectInList", shallow)
    with pytest.raises(drawing.Unreadable):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    assert calls == [group, group]
    assert list_starts == []


def test_stable_profile_start_cannot_hide_a_duplicate_socket(fixture, monkeypatch):
    vs, record, ids, (src, _, _, _, _, _) = fixture
    group = vs.profile(src)
    members = vs.profile_members[group]
    first = members[0]
    duplicate = vs.socket(group, " out 1 ", "OUT", "LINE")
    members.insert(0, members.pop())
    assert vs.PrevObj(first) == duplicate
    scope = drawing.scan(vs)

    with pytest.raises(drawing.Mismatch, match="source Socket name is ambiguous"):
        drawing.pair(vs, scope, ids, "LINE")

    original = vs.FInGroup

    def first_member(handle):
        return first if handle == group else original(handle)

    monkeypatch.setattr(vs, "FInGroup", first_member)
    with pytest.raises(drawing.Unreadable, match="first Device profile member has a preceding object"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "unresolved"


@pytest.mark.parametrize("failure", ["raised", "missing"])
def test_profile_start_requires_readable_predecessor(fixture, monkeypatch, failure):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    first = vs.FInGroup(vs.profile(src))
    read_error = ValueError("profile predecessor read failed")

    def previous(handle):
        assert handle == first
        raise read_error

    if failure == "raised":
        monkeypatch.setattr(vs, "PrevObj", previous)
    else:
        monkeypatch.delattr(type(vs), "PrevObj")
    with pytest.raises(drawing.Unreadable, match="Cannot read the predecessor of the first Device profile member") as refused:
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    if failure == "raised":
        assert refused.value.__cause__ is read_error
    else:
        assert isinstance(refused.value.__cause__, AttributeError)


@pytest.mark.parametrize("change", [
    "unchanged", "empty", "truncated", "extra", "substituted", "reordered", "repeated", "raised",
])
def test_shallow_profile_disagreement(fixture, monkeypatch, change):
    vs, record, ids, (src, _, dst, _, _, _) = fixture
    group = vs.profile(src)
    members = vs.profile_members[group]
    source_first = members[0]
    substitute = vs.obj(2, parent=group, expanded=False)
    count_error = "Incomplete Device profile walk"
    identity_error = "Device profile walks disagree on member identity or order"
    traversal_error = ValueError("shallow callback traversal failed")
    output, reason = {
        "unchanged": (members, None),
        "empty": ([], count_error),
        "truncated": (members[:-1], count_error),
        "extra": (members + [substitute], count_error),
        "substituted": (members[:-2] + [substitute, members[-1]], identity_error),
        "reordered": (members[:1] + members[1:3][::-1] + members[3:], identity_error),
        "repeated": (members[:-2] + [source_first, members[-1]], identity_error),
        "raised": (members, "Unable to read ConnectCAD drawing during pair"),
    }[change]
    original = vs.ForEachObjectInList
    starts = set()

    def shallow(collect, options, traversal, first):
        starts.add(first)
        if first != source_first:
            return original(collect, options, traversal, first)
        assert (options, traversal) == (0, 0)
        for member in output:
            collect(member)
        if change == "raised":
            raise traversal_error

    monkeypatch.setattr(vs, "ForEachObjectInList", shallow)
    scope = drawing.scan(vs)
    if reason is None:
        assert drawing.pair(vs, scope, ids, "LINE") == {side: record[side] for side in ids}
        assert starts == {source_first, vs.FInGroup(vs.profile(dst))}
        return

    with pytest.raises(drawing.Unreadable) as refused:
        drawing.pair(vs, scope, ids, "LINE")
    assert str(refused.value) == reason
    assert refused.value.__cause__ is (traversal_error if change == "raised" else None)
    assert drawing.delta(vs, record, scope)[0] == "unresolved"


def test_native_callback_failure_cannot_hide_in_complete_profile(fixture, monkeypatch):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    members = vs.profile_members[vs.profile(src)]

    class UnreadableHandle:
        def __str__(self):
            raise ValueError("callback handle unreadable")

    swallowed = []

    def shallow(collect, options, traversal, first):
        original(collect, options, traversal, first)
        if first == members[0]:
            try:
                collect(UnreadableHandle())
            except ValueError:
                swallowed.append(True)

    original = vs.ForEachObjectInList
    monkeypatch.setattr(vs, "ForEachObjectInList", shallow)
    with pytest.raises(drawing.Unreadable, match="callback"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    assert swallowed == []


def test_invalid_profile_handle_never_reaches_next_obj(fixture, monkeypatch):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    group = vs.profile(src)
    invalid = vs.obj(0, parent=group, expanded=False)
    vs.profile_members[group].append(invalid)
    original, reads = vs.NextObj, []

    def next_obj(member):
        reads.append(member)
        return original(member)

    monkeypatch.setattr(vs, "NextObj", next_obj)
    with pytest.raises(drawing.Unreadable, match="handle is invalid"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")
    assert invalid not in reads


def test_profile_walk_rejects_non_direct_member(fixture):
    vs, record, ids, (src, _, _, _, _, _) = fixture
    group = vs.profile(src)
    nested = vs.obj(11, parent=group, expanded=False)
    shape = vs.obj(2, parent=nested, expanded=False)
    vs.profile_members[nested] = [shape]
    vs.profile_members[group].append(shape)
    vs.member_next[shape] = 0
    scope = drawing.scan(vs)
    with pytest.raises(drawing.Unreadable, match="direct member"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "unresolved"


def test_selected_socket_type_changed(fixture):
    vs, record, ids, (_, out, _, _, _, _) = fixture
    vs.objects[out]["kind"] = 2
    scope = drawing.scan(vs)
    with pytest.raises(drawing.Mismatch, match="Socket plug-in type changed"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "drift"


def test_model_socket_uuid_roundtrip(fixture):
    vs, record, ids, (_, out, _, _, _, _) = fixture
    vs.uuid_lookup[ids["source"]["socket_uuid"]] = vs.generated_sockets[out]
    scope = drawing.scan(vs)
    with pytest.raises(drawing.Unreadable, match="profile Socket UUID"):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "unresolved"


def test_duplicate_field_names(fixture):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    vs.signature(src).append("name")
    with pytest.raises(drawing.Unreadable, match="Duplicated"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")


def test_selected_uuid_disagreement(fixture):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    impostor, _ = vs.device("Impostor", "Other", "OUT")
    vs.uuid_lookup[vs.GetObjectUuid(src)] = impostor
    with pytest.raises(drawing.Unreadable, match="lookup disagrees"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")


def test_selected_plugin_type(fixture):
    vs, _, ids, (_, out, _, _, _, _) = fixture
    ids["source"]["device_uuid"] = vs.GetObjectUuid(vs.generated_sockets[out])
    with pytest.raises(drawing.Mismatch, match="Device plug-in type changed"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")


@pytest.mark.parametrize("kind,name,reason", [
    ("External", "Other", "External Device"),
    ("Generic", "VDA2 <EXT>", "Device name marker"),
])
def test_unqualified_device_alias(fixture, kind, name, reason):
    vs, record, ids, _ = fixture
    added = vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    assert drawing.delta(vs, record, drawing.scan(vs)) == ("verified", vs.GetObjectUuid(added), None)
    vs.device(name, "Spare", "OUT", device_type=kind)
    scope = drawing.scan(vs)
    with pytest.raises(drawing.Unreadable, match=reason):
        drawing.pair(vs, scope, ids, "LINE")
    assert drawing.delta(vs, record, scope)[0] == "unresolved"


@pytest.mark.parametrize("name,fields,expanded,reason", [
    ("CC Adaptor", {}, False, "alias candidate: CC Adaptor"),
    ("Unrecognized", {}, False, "Unclassified plug-in.*Unrecognized"),
    ("Lighting Device", {}, False, "Unclassified plug-in.*Lighting Device"),
    ("Lighting Device", {"UniverseAddress": ""}, False, None),
    ("Device", {"name": " VDA2 ", "type": "CustomPanel"}, False, "coverage.*profile Device"),
    ("Circuit", FREE_FIELDS, False, "coverage.*profile Circuit"),
    ("Device", {"name": "Spare", "type": "CustomPanel"}, True, None),
    ("Circuit", FREE_FIELDS, True, None),
], ids=["alias", "unknown", "unsupported-signature", "unrelated", "hidden-device", "hidden-circuit",
        "covered-device", "covered-circuit"])
def test_profile_pio_lookup_domain(fixture, name, fields, expanded, reason):
    vs, record, ids, (src, _, _, _, _, _) = fixture
    group = vs.profile(src)
    plug_in = vs.obj(86, name, fields.copy(), parent=group, expanded=expanded)
    vs.identify(plug_in)
    vs.profile_members[group].append(plug_in)
    assert (plug_in in vs.expanded) == expanded
    scope = drawing.scan(vs)
    if reason is None:
        assert drawing.pair(vs, scope, ids, "LINE") == {end: record[end] for end in ids}
    else:
        with pytest.raises(drawing.Unreadable, match=reason):
            drawing.pair(vs, scope, ids, "LINE")
        assert drawing.delta(vs, record, scope)[0] == "unresolved"


def test_alias_refusal_precedes_unrelated_signature(fixture, monkeypatch):
    vs, _, ids, (src, _, _, _, _, _) = fixture
    name = "CC Adaptor"
    group = vs.profile(src)
    plug_in = vs.obj(86, name, {"name": "Other"}, parent=group, expanded=False)
    vs.profile_members[group].append(plug_in)
    monkeypatch.setitem(drawing._UNRELATED_SIGNATURES, name, {"name"})
    with pytest.raises(drawing.Unreadable, match="alias candidate: CC Adaptor"):
        drawing.pair(vs, drawing.scan(vs), ids, "LINE")


@pytest.mark.parametrize("end,field,value,phase", [
    ("source", "layer", "nil", "unresolved"),
    ("source", "layer", "invalid", "unresolved"),
    ("source", "layer", "group", "unresolved"),
    ("destination", "parent", "nil", "unresolved"),
    ("destination", "parent", "invalid", "unresolved"),
    ("source", "layer", "other-layer", "drift"),
    ("destination", "parent", "group", "drift"),
])
def test_delta_device_placement(fixture, end, field, value, phase):
    vs, record, _, (src, _, dst, _, _, _) = fixture
    added = vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    assert drawing.delta(vs, record, drawing.scan(vs)) == ("verified", vs.GetObjectUuid(added), None)
    placement = {"nil": 0, "invalid": 9999, "group": vs.obj(11), "other-layer": vs.add_layer("Other")}
    vs.objects[src if end == "source" else dst][field] = placement[value]
    observed, candidate, reason = drawing.delta(vs, record, drawing.scan(vs))
    assert observed == phase and candidate is None and reason


def test_unknown_signal(fixture):
    vs, record, _, _ = fixture
    record["signal"] = "hdmi"
    with pytest.raises(drawing.Mismatch, match="signal"):
        drawing.cells(record)


def test_matrix_both_surfaces(fixture):
    vs, record, _, (_, _, _, _, _, ws) = fixture
    values = drawing.cells(record)
    assert values == MEASURED_ROWS
    assert drawing.owned(vs, record) == ws
    drawing.matrix(vs, record)
    for checked_positions in vs.positions.values():
        assert values[3][2:4] == ("LINE", "1") and checked_positions == set(range(88))


@pytest.mark.parametrize("surface,row,col", [("formula", 0, 0), ("display", 0, 1),
                                            ("formula", 3, 2), ("display", 3, 2)])
def test_cell_edits(fixture, surface, row, col):
    vs, record, _, _ = fixture
    getattr(vs, surface)[row][col] = "edit"
    with pytest.raises(drawing.Mismatch, match="cell"):
        drawing.matrix(vs, record)


@pytest.mark.parametrize("damage,error", [("width", "Mismatch"), ("negative-dimensions", "Unreadable"),
                                          ("database", "Mismatch"),
                                          ("database-indeterminate", "Unreadable"),
                                          ("unreadable", "Unreadable"), ("dimensions", "Unreadable")])
def test_matrix_shape(fixture, damage, error):
    vs, record, _, _ = fixture
    if damage == "width":
        vs.dimensions = (4, 23)
    elif damage == "negative-dimensions":
        vs.dimensions = (4, -1)
    elif damage == "database":
        vs.database_rows[3] = True
    elif damage == "database-indeterminate":
        vs.database_rows[3] = 0
    elif damage == "unreadable":
        vs.formula[0][1] = None
    elif damage == "dimensions":
        vs.dimensions = (4, "22")
    with pytest.raises(getattr(drawing, error)):
        drawing.matrix(vs, record)


@pytest.mark.parametrize("bad", ["X ", "1Foo", "A!", "A\n", "A" * 64, "", None])
def test_literal(fixture, bad):
    _, record, _, _ = fixture
    record["source"]["socket"] = bad
    with pytest.raises(drawing.Mismatch, match="literal"):
        drawing.cells(record)


@pytest.mark.parametrize("damage,error", [("no-uuid", "Unreadable"), ("only-name", "Mismatch"),
                                          ("only-uuid", "Mismatch"), ("type", "Mismatch"),
                                          ("name", "Mismatch"), ("uuid", "Mismatch"),
                                          ("unreadable-uuid", "Unreadable"),
                                          ("different-handles", "Mismatch"), ("bad-handle", "Unreadable")])
def test_owned_refusals(fixture, damage, error):
    vs, record, _, (_, _, _, _, _, ws) = fixture
    if damage == "no-uuid":
        record["worksheet_uuid"] = None
    elif damage == "only-name":
        del vs.uuid_lookup[record["worksheet_uuid"]]
    elif damage == "only-uuid":
        del vs.name_lookup[record["worksheet_name"]]
    elif damage == "type":
        vs.objects[ws]["kind"] = 2
    elif damage == "name":
        vs.objects[ws]["name"] = "Other"
    elif damage == "uuid":
        vs.objects[ws]["uuid"] = "aabbccdd-0000-4000-8000-999999999999"
    elif damage == "unreadable-uuid":
        vs.objects[ws]["uuid"] = None
    elif damage == "different-handles":
        vs.name_lookup[record["worksheet_name"]] = vs.obj(18, record["worksheet_name"], expanded=False)
    elif damage == "bad-handle":
        vs.name_lookup[record["worksheet_name"]] = 9999
    with pytest.raises(getattr(drawing, error)):
        drawing.owned(vs, record)


def test_owned_absence(fixture):
    vs, record, _, _ = fixture
    del vs.uuid_lookup[record["worksheet_uuid"]]
    del vs.name_lookup[record["worksheet_name"]]
    assert drawing.owned(vs, record) is None
    with pytest.raises(drawing.Mismatch, match="missing"):
        drawing.matrix(vs, record)


@pytest.mark.parametrize("which", ["source-on-source", "source-on-destination",
                                  "destination-on-source", "destination-on-destination"])
def test_unused_checks_both_directions(fixture, which):
    vs, record, _, (_, _, _, _, old, _) = fixture
    end, _, occupied = which.partition("-on-")
    prefix = {"source": "Src", "destination": "Dst"}[occupied]
    vs.fields(old)[prefix + "_Dev_Name"] = " " + record[end]["device"].lower()
    vs.fields(old)[prefix + "_Skt_Name"] = record[end]["socket"].lower() + " "
    with pytest.raises(drawing.Mismatch, match="endpoint"):
        drawing.unused(vs, drawing.scan(vs), record)


def test_delta_wrong_layer_context(fixture):
    vs, record, _, (src, _, dst, _, _, _) = fixture
    vs.active = vs.add_layer("Design")
    for dev in (src, dst):
        vs.objects[dev].update(layer=vs.active, parent=vs.active)
    vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    phase, _, reason = drawing.delta(vs, record, drawing.scan(vs))
    assert phase == "unresolved" and "pinned" in reason


def test_delta_truth_table(fixture):
    vs, record, _, (_, _, _, _, old, _) = fixture
    observe = lambda: drawing.delta(vs, record, drawing.scan(vs))
    assert observe() == ("no_change", None, None)
    assert {field for handle, field in vs.field_reads if handle == old} == set(FREE_FIELDS)
    vs.fields(old)["Number"] = " mcp-003 "
    no_add_number_conflict = observe()[0]
    vs.fields(old).update(Number="", Dst_Dev_Name=" vda2 ", Dst_Skt_Name=" out 1 ")
    no_add_busy_socket = observe()[0]
    vs.field_reads.clear()
    added = vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    added_id = vs.GetObjectUuid(added)
    edited_original_result = observe()
    assert edited_original_result == ("verified", added_id, None)
    assert old not in vs.layer_reads and not any(h == old for h, _ in vs.field_reads)
    record["circuit_uuid"] = added_id
    assert observe() == ("verified", added_id, None)
    vs.expanded.remove(added)
    vs.ordinary.remove(added)
    assert observe()[0] == "drift"
    vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    replaced_verified = observe()[0]
    assert no_add_number_conflict == no_add_busy_socket == replaced_verified == "drift"


@pytest.mark.parametrize("field", list(ATTACHED_FIELDS))
def test_delta_added_field(fixture, field):
    vs, record, _, _ = fixture
    vs.circuit(dict(ATTACHED_FIELDS, **{field: "wrong"}), layer=vs.active)
    phase, uuid, reason = drawing.delta(vs, record, drawing.scan(vs))
    assert phase == "drift" and uuid is None and field in reason


@pytest.mark.parametrize("case,phase", [
    ("lost-original", "drift"), ("extra-addition", "drift"), ("other-layer", "drift"),
    ("layerless-addition", "unresolved"), ("disconnected-shape", "drift"), ("added-unreadable", "unresolved"),
    ("pair-changed", "drift"), ("socket-changed", "drift"), ("type-changed", "drift"),
    ("selected-device-missing", "drift"),
    ("pair-unreadable", "unresolved"), ("no-add-unreadable", "unresolved"),
    ("no-add-matrix-edit", "drift"), ("missing-verified", "drift"), ("interrupted-no-add", "unresolved"),
    ("interrupted-edited-sheet", "unresolved"), ("interrupted-add", "verified"),
])
def test_delta_controls(fixture, case, phase):
    vs, record, _, (src, out, _, _, old, _) = fixture
    if case == "lost-original":
        vs.expanded.remove(old)
        vs.ordinary.remove(old)
    elif case == "extra-addition":
        for _ in range(2):
            vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    elif case == "other-layer":
        vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.add_layer("Design"))
    elif case == "layerless-addition":
        vs.circuit(ATTACHED_FIELDS.copy())
    elif case == "disconnected-shape":
        vs.circuit(dict(ATTACHED_FIELDS, Src_Skt_Circs="0", Dst_Skt_Circs="0"), layer=vs.active)
    elif case == "added-unreadable":
        vs.circuit(dict(ATTACHED_FIELDS, __Dst_ID=None), layer=vs.active)
    elif case == "pair-changed":
        vs.fields(src)["name"] = "Changed"
    elif case == "socket-changed":
        vs.fields(out)["name"] = "Changed"
    elif case == "type-changed":
        vs.fields(src)["type"] = "Generic"
    elif case == "selected-device-missing":
        del vs.uuid_lookup[vs.GetObjectUuid(src)]
    elif case == "pair-unreadable":
        vs.fields(out)["signal"] = None
    elif case == "no-add-unreadable":
        vs.signature(old).remove("Number")
    elif case == "no-add-matrix-edit":
        vs.display[0][1] = "edit"
    elif case == "missing-verified":
        record["circuit_uuid"] = "aabbccdd-0000-4000-8000-999999999999"
    elif case.startswith("interrupted"):
        record["returned"] = False
        if case == "interrupted-edited-sheet":
            vs.display[0][1] = "edit"
        elif case == "interrupted-add":
            vs.circuit(ATTACHED_FIELDS.copy(), layer=vs.active)
    result = drawing.delta(vs, record, drawing.scan(vs))
    assert result[0] == phase
    if phase != "verified":
        assert result[1] is None and result[2]
