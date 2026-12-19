import ast
from pathlib import Path
import sys
import threading

import pytest
import vwmcp_bridge

from vwmcp import calls, cc_state, connectcad_workflow, vslint
from vwmcp.client import Bridge


class Runner:
    def __init__(self, root, vs):
        self.root, self.vs = root, vs

    def __call__(self):
        threading.Thread(
            target=vwmcp_bridge.run_pending, args=(self.root,), kwargs={"vs_module": self.vs}
        ).start()


@pytest.fixture
def bridge(root, fake_vs):
    return Bridge(root=root, trigger=Runner(root, fake_vs), poll_interval=0.01, timeout=2)


def test_vwlib_is_python39_compatible():
    # Vectorworks 2026 embeds Python 3.9; the prelude must parse there.
    ast.parse(calls.VWLIB_SOURCE, feature_version=(3, 9))


def test_call_runs_a_vwlib_function_with_json_args(bridge):
    assert calls.call(bridge, "_str", x=None) == ""


def test_call_passes_awkward_strings_safely(bridge):
    tricky = "O'Brien's \"FOH\" truss\n\\ end"
    assert calls.call(bridge, "_str", x=tricky) == tricky


def test_vw_side_exception_becomes_vwerror_with_traceback(bridge):
    with pytest.raises(calls.VWError) as e:
        calls.call(bridge, "handle", uuid="nope")
    assert "GetObjectByUuid" in e.value.traceback or "AttributeError" in str(e.value)


# ------------------------------------------------- libraries by reference, document

# tests/ has no __init__.py: sibling test modules import by bare name.
from test_client import FakeExecutor, make_bridge


def test_vwlib_goes_by_reference_once_the_bridge_version_is_known(root, fake_vs):
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    assert calls.call(b, "current_document") == "Plot.vwx"  # first call: inline source
    assert b.supports_libs()
    assert calls.call(b, "current_document") == "Plot.vwx"  # second: by reference
    libs = list((root / "lib").glob("*.py"))
    assert len(libs) == 1 and "def current_document" in libs[0].read_text()


def test_call_passes_the_document_to_the_job(root, fake_vs):
    from vwmcp.client import WrongDocument
    fake_vs.GetFPathName = lambda: "/x/Plot.vwx"
    b = make_bridge(root, FakeExecutor(root, fake_vs))
    with pytest.raises(WrongDocument):
        calls.call(b, "current_document", document={"name": "Other"})


EMBEDDED_SOURCES = (
    "src/vwmcp/vwlib.py",
    "vw-plugin/vwmcp/vwmcp_bridge.py",
    "src/vwmcp/queue_guard.py",
    "src/vwmcp/cc_state.py",
    "src/vwmcp/cc_drawing.py",
    "src/vwmcp/cc_runtime.py",
)


def _embedded_tree(source, label):
    tree = ast.parse(source, filename=label, feature_version=(3, 9))
    imports = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            imports.add(node.module.split(".")[0])
    assert imports <= sys.stdlib_module_names | {"vs", "vwmcp"}, (label, imports)
    return tree


def test_embedded_grammar():
    root = Path(__file__).resolve().parents[1]
    for rel in EMBEDDED_SOURCES:
        _embedded_tree((root / rel).read_bytes(), rel)
    ci = (root / ".github/workflows/tests.yml").read_text(encoding="utf-8")
    lint_command = ci.split("uv run vwmcp lint ", 1)[1].split("      - run:", 1)[0]
    assert lint_command.split() == list(EMBEDDED_SOURCES)


def test_generated_connectcad_grammar(tmp_path):
    captured = []

    class RecordingBridge:
        root = tmp_path

        def run(self, code, **kwargs):
            captured.append((code, kwargs))
            return {"ok": False, "error": "Test executor stopped the request"}

    sid = "84185203c9d34119b2114089bf62fa56"
    document = {"name": "Check 'quoted'.vwx"}
    pair = {
        end: {"device_uuid": "89ab03af-954e-4c75-b77d-257da8d5e995",
              "socket_uuid": "a6cbb2a7-58a2-4324-8271-44b9ec41e161"}
        for end in ("source", "destination")
    }
    result = connectcad_workflow._submit(RecordingBridge(), {"op": "stage", "pair": pair}, document)
    assert result["status"] == "uncertain"
    ((code, options),) = captured
    assert options == {"check": True, "document": document, "allow_dialogs": False, "circuit": True}
    tree = _embedded_tree(code, "generated stage job")
    call = tree.body[0].value
    assert call.func.id == "_cc_dispatch" and ast.literal_eval(call.args[-1])["pair"] == pair

    launcher = cc_state.script(tmp_path, sid, tmp_path / "Plug-ins" / "vwmcp")
    tree = _embedded_tree(launcher, "generated picker")
    call = tree.body[-1].value
    assert call.func.id == "_run" and ast.literal_eval(call.args[1]) == sid
    assert {node.attr for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "vs"} == {"AlrtDialog"}
    lint = vslint.lint(launcher, "generated picker", year="2026", allow_dialogs=True)
    assert lint["errors"] == [], vslint.format_report(lint, "generated picker")
    # The bundled 2027 fallback cannot establish the native 2026 dialog signature.
    assert all("AlrtDialog" in item["message"] for item in lint["warnings"]), lint
