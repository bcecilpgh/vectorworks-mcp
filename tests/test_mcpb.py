"""Claude Desktop extension bundle (.mcpb): manifest and contents."""

import json
import subprocess
import sys
import tomllib
import zipfile
from collections import Counter
from pathlib import Path

from vwmcp.app import mcp
from vwmcp.tools import connectcad, drawing, generic, spotlight  # noqa: F401

import importlib.util

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("build_mcpb", ROOT / "scripts" / "build-mcpb.py")
build_mcpb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_mcpb)


def test_manifest_matches_pyproject_and_spec():
    m = build_mcpb.manifest()
    assert m["manifest_version"] == "0.4"
    assert m["name"] == "vectorworks-mcp"
    assert m["version"] == build_mcpb.project_version()
    assert m["server"]["type"] == "uv"
    assert m["server"]["entry_point"] == "mcpb_main.py"
    assert m["server"]["mcp_config"]["command"] == "uv"
    assert "${__dirname}" in m["server"]["mcp_config"]["args"]
    assert m["server"]["mcp_config"]["env"]["VWMCP_VW_VERSION"] == "${user_config.vw_version}"
    assert m["server"]["mcp_config"]["env"]["VWMCP_TRIGGER"] == "${user_config.trigger_mode}"
    assert m["user_config"]["vw_version"]["default"] == "2026"
    assert m["user_config"]["trigger_mode"]["default"] == "automatic"
    assert m["compatibility"]["platforms"] == ["darwin"]
    assert "journaled edits" in m["long_description"]
    assert "vw_connectcad_circuit_stage with action=cleanup" in m["long_description"]
    for key in ("description", "author", "license", "repository"):
        assert key in m


def test_manifest_lists_every_registered_tool_once():
    tools = build_mcpb.manifest()["tools"]
    names = Counter(t["name"] for t in tools)
    assert names == {t.name: 1 for t in mcp._tool_manager.list_tools()}
    for t in tools:
        assert t["description"] and len(t["description"]) < 300


def test_standalone_manifest_lists_connectcad(isolated_python):
    _, env = isolated_python
    env.pop("VWMCP_TOOLS_OFF", None)
    output = subprocess.check_output(
        [sys.executable, "-B", "-c", "import json, runpy, sys; "
         "builder = runpy.run_path(sys.argv[1]); print(json.dumps(builder['manifest']()))",
         str(ROOT / "scripts" / "build-mcpb.py")],
        env=env,
        text=True,
    )
    names = Counter(tool["name"] for tool in json.loads(output)["tools"])
    assert names["vw_get_connectcad_schematic"] == 1
    assert names["vw_trace_connectcad_signal"] == 1
    assert names["vw_stage_connectcad_circuit"] == 1
    assert names["vw_connectcad_circuit_stage"] == 1


def test_bundle_contains_server_and_bridge_but_no_tests(tmp_path):
    out = build_mcpb.build(out_dir=tmp_path)
    assert out.name == f"vectorworks-mcp-{build_mcpb.project_version()}.mcpb"
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
        manifest = json.loads(z.read("manifest.json"))
        for skill_name in ("vectorworks-spotlight", "vectorworks-connectcad"):
            path = f"skills/{skill_name}/SKILL.md"
            assert z.read(path) == (ROOT / path).read_bytes()
    assert {"manifest.json", "pyproject.toml", "README.md", "LICENSE", "mcpb_main.py",
            "src/vwmcp/server.py", "src/vwmcp/vwlib.py", "src/vwmcp/menu/MCP Run Job.vsm",
            "src/vwmcp/data/vs_api_2027.json", "vw-plugin/vwmcp/vwmcp_bridge.py",
            "src/vwmcp/tools/connectcad.py", "src/vwmcp/connectcad_workflow.py",
            "src/vwmcp/cc_runtime.py", "src/vwmcp/cc_state.py", "src/vwmcp/cc_drawing.py", "src/vwmcp/queue_guard.py",
            "src/vwmcp/connectcad_trace.py", "skills/vectorworks-spotlight/SKILL.md",
            "skills/vectorworks-connectcad/SKILL.md"} <= names
    assert not {"src/vwmcp/connectcad_stage.py", "src/vwmcp/connectcad_native.py",
                "src/vwmcp/connectcad_native_job.py"} & names
    assert not any(n.startswith(("tests/", "docs/", "scripts/", ".github/")) for n in names)
    assert not any("__pycache__" in n or n.endswith(".pyc") for n in names)
    assert manifest["version"] == build_mcpb.project_version()


def test_wheel_force_includes_connectcad_skill_at_the_public_package_path():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    includes = config["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    assert includes["skills/vectorworks-connectcad/SKILL.md"] == "vwmcp/skills/vectorworks-connectcad/SKILL.md"
    assert (ROOT / "skills/vectorworks-connectcad/SKILL.md").is_file()


def test_entry_point_runs_the_server_main():
    text = (ROOT / "mcpb_main.py").read_text(encoding="utf-8")
    assert "from vwmcp.server import main" in text
    assert "3, 11" in text  # friendly message on an old Python


def test_first_sentence_does_not_stop_at_abbreviations():
    first = build_mcpb._first_sentence
    assert first('Create a class (use "-" for hierarchy, e.g. "Lighting-Truss"). Returns the name.') \
        == 'Create a class (use "-" for hierarchy, e.g. "Lighting-Truss").'
    assert first("Move objects, i.e. shift them by an offset. Revertible.") == "Move objects, i.e. shift them by an offset."
    assert first("Values are mm strings such as 1.5 m or 48 in. Second sentence.") == "Values are mm strings such as 1.5 m or 48 in."


def test_manifest_describes_the_current_picker_workflow():
    manifest = build_mcpb.manifest()
    config = manifest["server"]["mcp_config"]
    assert config["env"]["VWMCP_HOME"] == "${HOME}/.vwmcp"
    recipe = manifest["long_description"]
    assert "Run Script" in recipe and "separate receipts" not in recipe
    assert "worksheet" in recipe and "verify" in recipe and "restart Vectorworks" in recipe


def test_package_parity(tmp_path):
    out = build_mcpb.build(tmp_path)
    expected_sources = {
        path.relative_to(ROOT).as_posix(): path.read_bytes()
        for folder in ("src/vwmcp", "vw-plugin/vwmcp", "skills")
        for path in (ROOT / folder).rglob("*")
        if path.is_file() and path.suffix != ".pyc"
        and path.name != ".DS_Store" and "__pycache__" not in path.parts
    }
    expected_sources.update({name: (ROOT / name).read_bytes()
                             for name in ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "mcpb_main.py")})
    removed_members = {"src/vwmcp/" + module + ".py" for module in
                       ("connectcad_stage", "connectcad_native", "connectcad_native_job")}
    with zipfile.ZipFile(out) as archive:
        members = archive.namelist()
        assert len(members) == len(set(members))
        assert removed_members.isdisjoint(members)
        assert set(members) == expected_sources.keys() | {"manifest.json"}
        for name, expected in expected_sources.items():
            assert archive.read(name) == expected, name


def test_bundled_upgrade_instructions_preserve_evidence_first(tmp_path):
    out = build_mcpb.build(tmp_path)
    with zipfile.ZipFile(out) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        summary = manifest["long_description"]
        before_repair, _, _ = summary.partition("check the Vectorworks MCP setup")
        assert "Before any recovery call" in before_repair and "private offline snapshot" in before_repair
        assert "this bundle's README.md" in summary
        assert "documentation" not in manifest
        readme = archive.read("README.md").decode("utf-8")
        assert "## Upgrade or roll back ConnectCAD" in readme
        assert "Before any recovery call" in readme
