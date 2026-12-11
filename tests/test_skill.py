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


def test_connectcad_skill_explains_signal_receipts_and_drain_policy():
    text = (SKILLS / "vectorworks-connectcad" / "SKILL.md").read_text(encoding="utf-8")
    for signal in ("HDMI", "LINE"):
        assert f'signal="{signal}"' in text, signal
    for required in ("Both live", "exactly match",
                     "never changes sockets",
                     "missing key on a legacy stage", "null, empty or unsupported",
                     "version `1` and state `invoking`", "authorization includes `signal`",
                     "cancel on a missing or different value", "original receipt checks",
                     "upgrading or rolling back", "same bridge home", "older",
                     "settle all issued bridge jobs", "`cleaned` or `not_staged`",
                     "Vectorworks 2026 Update 7", "referenced layers", "viewports"):
        assert required.lower() in text.lower(), required
