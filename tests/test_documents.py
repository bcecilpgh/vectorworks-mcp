"""vw_list_documents / vw_switch_document (AppleScript mocked)."""

import os

import pytest

from vwmcp import documents


@pytest.fixture
def fake_vw(monkeypatch, tmp_path):
    monkeypatch.setattr(documents, "DEFAULT_ROOT", tmp_path / "paths")
    saved = tmp_path / "plan.vwx"
    saved.write_text("x")
    state = {"windows": ["Ohne Titel 3", "", "Window", "plan.vwx", "Ohne Titel 3"]}

    def fake(script, *args, root=None):
        if args:  # open <path>: an open document comes to the front, a closed file opens
            name = os.path.basename(args[0])  # Windows paths use backslashes
            if name in state["windows"]:
                state["windows"].remove(name)
            state["windows"].insert(0, name)
            return "ok"
        return "\n".join(state["windows"])

    monkeypatch.setattr(documents, "_osascript", fake)
    return saved


def test_parse_windows_skips_helpers_and_duplicates():
    out = documents.parse_windows("A.vwx\n\nWindow\nB\nA.vwx\n")
    assert out == {"documents": ["A.vwx", "B"], "active": "A.vwx"}
    # Vectorworks 2027 lists a window named after the app before the documents
    out = documents.parse_windows("Vectorworks\nplan.vwx\nWindow\n")
    assert out == {"documents": ["plan.vwx"], "active": "plan.vwx"}
    # Live 2026-11-20: non-modal dialogs are windows too and are not documents
    out = documents.parse_windows("Vectorworks Preferences\nAbout Vectorworks\nplan.vwx\n")
    assert out == {"documents": ["plan.vwx"], "active": "plan.vwx"}


def test_parse_windows_lists_hidden_document_tabs_and_picks_the_visible_one():
    # Live 2026-11-25 (VW 2027, two document tabs): the front tab is the only
    # visible window; the other tab and the helpers are invisible.
    text = ("front_v2027.vwx\ttrue\n\tfalse\nVectorworks\tfalse\n\tfalse\nWindow\tfalse\n"
            "test_mcp 2027.vwx\tfalse\nfront_v2027.vwx\tfalse\nMigration Progress\tfalse\n")
    out = documents.parse_windows(text)
    assert out == {"documents": ["front_v2027.vwx", "test_mcp 2027.vwx"], "active": "front_v2027.vwx"}
    # a hidden unsaved document cannot be told from a helper window: skipped
    assert documents.parse_windows("plan.vwx\ttrue\nUntitled 1\tfalse\n")["documents"] == ["plan.vwx"]


def test_open_document_accepts_the_converted_copy_of_an_older_file(fake_vw, tmp_path, monkeypatch):
    old = tmp_path / "show.vwx"
    old.write_text("x")
    state = {"windows": ["plan.vwx"]}

    def fake(script, *args, root=None):
        if args:
            state["windows"].insert(0, "show_v2027.vwx")  # Vectorworks converts and renames
            return "ok"
        return "\n".join(state["windows"])

    monkeypatch.setattr(documents, "_osascript", fake)
    out = documents.open_document(str(old), wait=2, poll=0)
    assert out["active"] == "show_v2027.vwx" and out["converted"] is True
    assert "show_v2027.vwx" not in documents.load_paths()


def test_switch_by_remembered_path(fake_vw):
    documents.remember("plan.vwx", str(fake_vw))
    listed = documents.list_documents()
    assert listed["documents"] == ["Ohne Titel 3", "plan.vwx"] and listed["paths"] == {"plan.vwx": str(fake_vw)}
    out = documents.switch_document("plan")
    assert out["switched"] and out["active"] == "plan.vwx" and out["previous"] == "Ohne Titel 3"
    assert documents.switch_document("plan.vwx")["switched"] is False


def test_switch_by_path_and_errors(fake_vw):
    assert documents.switch_document(str(fake_vw))["active"] == "plan.vwx"
    with pytest.raises(documents.DocumentsError, match="unsaved"):
        documents.switch_document("Ohne Titel 3")
    with pytest.raises(documents.DocumentsError, match="not open"):
        documents.switch_document("nope")


def test_open_document_opens_a_closed_file_and_remembers_its_path(fake_vw, tmp_path):
    other = tmp_path / "show.vwx"
    other.write_text("x")
    out = documents.open_document(str(other), wait=2, poll=0)
    assert out["opened"] is True and out["active"] == "show.vwx"
    assert documents.list_documents()["paths"]["show.vwx"] == str(other)
    # already open: just brought to the front
    out = documents.open_document(str(fake_vw), wait=2, poll=0)
    assert out["opened"] is False and out["active"] == "plan.vwx"


def test_open_document_rejects_bad_paths(fake_vw, tmp_path):
    with pytest.raises(documents.DocumentsError, match="does not exist"):
        documents.open_document(str(tmp_path / "missing.vwx"))
    with pytest.raises(documents.DocumentsError, match="absolute path"):
        documents.open_document("show.vwx")


def test_write_tools_refuse_wrong_document(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from vwmcp import app
    from vwmcp.tools import generic

    monkeypatch.setattr(app, "vw", lambda fn, **kw: "zg_testfile.vwx" if fn == "current_document" else None)
    app.require_document(None)
    app.require_document("zg_testfile")          # extension optional
    app.require_document("ZG_TESTFILE.vwx")
    with pytest.raises(ToolError, match="active document is 'zg_testfile.vwx'"):
        generic.vw_exec_python("x = 1", document="uh_vorprojekt.vwx")


def test_drawing_and_spotlight_writes_refuse_wrong_document(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from vwmcp import app
    from vwmcp.tools import drawing, spotlight

    calls = []

    def fake(fn, **kw):
        calls.append(fn)
        return "zg_testfile.vwx" if fn == "current_document" else None

    monkeypatch.setattr(app, "vw", fake)
    with pytest.raises(ToolError, match="active document"):
        drawing.vw_create_layer("New", document="other.vwx")
    with pytest.raises(ToolError, match="active document"):
        spotlight.vw_set_lighting_device_fields([{"uuid": "u", "fields": {"Channel": "1"}}],
                                                document="other.vwx")
    assert calls == ["current_document", "current_document"]  # nothing else ran
