"""The bundled Spotlight and ConnectCAD skills must stay truthful."""

import re
from pathlib import Path

import pytest

from vwmcp import mvr
from vwmcp.app import mcp
from vwmcp.tools import connectcad, drawing, generic, spotlight  # noqa: F401  (registers the tools)

SKILLS = Path(__file__).resolve().parents[1] / "skills"
SKILL_NAMES = ("vectorworks-spotlight", "vectorworks-connectcad")
SPOTLIGHT_SKILL = SKILLS / "vectorworks-spotlight" / "SKILL.md"


@pytest.mark.parametrize("skill_name", SKILL_NAMES)
def test_skill_has_frontmatter(skill_name):
    text = (SKILLS / skill_name / "SKILL.md").read_text(encoding="utf-8")
    head = text.split("---")[1]
    assert re.search(rf"^name: {re.escape(skill_name)}$", head, re.M)
    assert re.search(r"^description: .{40,}", head, re.M)


@pytest.mark.parametrize("skill_name", SKILL_NAMES)
def test_every_tool_named_in_the_skill_exists(skill_name):
    text = (SKILLS / skill_name / "SKILL.md").read_text(encoding="utf-8")
    registered = {t.name for t in mcp._tool_manager.list_tools()}
    named = set(re.findall(r"\bvw_[a-z0-9_]+", text))
    assert named, "skill names no tools"
    assert named - registered == set()


def test_skill_covers_the_session_start_and_safety_rules():
    text = SPOTLIGHT_SKILL.read_text(encoding="utf-8")
    for must in ("vw_list_documents", "document=", "vw_revert_last", "vw_screenshot",
                 "vw_mvr_check", "vw_import_hookup", "vw_doctor", "Script Errors"):
        assert must in text, must


def test_skill_uses_the_real_mvr_check_names():
    text = SPOTLIGHT_SKILL.read_text(encoding="utf-8")
    mentioned = set(re.findall(r"`([a-z_0-9]+)`", text))
    for check in ("no_gdtf", "no_fixture_id", "unpatched", "address_overlap"):
        assert check in mentioned, check
    assert mentioned & set(mvr.NEEDS) <= set(mvr.NEEDS)


def test_connectcad_skill_explains_signal_and_drain_policy():
    text = (SKILLS / "vectorworks-connectcad" / "SKILL.md").read_text(encoding="utf-8")
    text = " ".join(text.split())
    for signal in ("HDMI", "LINE"):
        assert f'signal="{signal}"' in text, signal
    for required in ("Both live sockets must exactly match", "never changes sockets", "referenced layers",
                     "historical_circuit_uuid", "tell the user", "private offline snapshot",
                     "generating build", "one bridge home", "Roll back", "verified empty stage folders",
                     "Vectorworks 2026 Update 7", "native qualification of this workflow is pending"):
        assert required.lower() in text.lower(), required


ROOT = SKILLS.parent


@pytest.mark.parametrize("path", ("README.md", "docs/claude-config.md",
                                  "skills/vectorworks-connectcad/SKILL.md"))
def test_current_recipe(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    start = "## ConnectCAD bridge home" if path.endswith("claude-config.md") else "## Create"
    current_steps = text.split(start, 1)[1].split("\n## ", 1)[0]
    assert "Run Script" in current_steps and "picker_receipt" not in current_steps
    assert "stage_id" in current_steps and "picker_script" in current_steps
    steps = current_steps.split("1. Call `vw_stage_connectcad_circuit`", 1)[1]
    script = steps.index("Run Script")
    selection = steps.index("exact worksheet", script)
    cancel = steps.index("Cancel", selection)
    verify = steps.index('action="verify"', cancel)
    cleanup = steps.index('action="cleanup"', verify)
    assert script < selection < cancel < verify < cleanup


@pytest.mark.parametrize("path", ("README.md", "docs/claude-config.md"))
def test_macos_setup_uses_a_matched_wheel(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "VWMCP_SOURCE" in text and "VWMCP_WHEEL_SHA256" in text
    assert "install-macos.sh | bash" not in text


def test_macos_extension_uses_a_qualified_fork_bundle():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    extension = text.split("### Alternative: Claude Desktop extension", 1)[1].split("\n## ", 1)[0]
    assert "/releases" not in extension
    assert "qualified fork" in extension and "${HOME}/.vwmcp" in extension


def test_shipped_readme_has_the_complete_cutover():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## Upgrade or roll back ConnectCAD" in readme
    cutover = readme.split("## Upgrade or roll back ConnectCAD", 1)[1].split("\n## ", 1)[0]
    upgrade, rollback = (" ".join(section.split()) for section in cutover.split("### Roll back", 1))
    assert "#upgrade-or-roll-back-connectcad" in readme.split("## Tools", 1)[0]
    assert "Before any recovery call" in upgrade and "private offline snapshot outside the bridge home" in upgrade
    assert upgrade.index("Compare paths and SHA-256 hashes") < upgrade.index("use the generating build")
    assert "database and sidecars" in upgrade and "stale and protected results" in upgrade
    assert "protection markers" in upgrade and "archive the settled state separately" in upgrade
    assert "Disable old clients and launchers" in upgrade and "${HOME}/.vwmcp" in upgrade
    assert "drain the new queue and stages" in rollback and "server, bridge and home together" in rollback
    assert "restart Vectorworks and the clients" in rollback
