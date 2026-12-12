import json
import os
import sys
import time

import pytest

from vwmcp import app, doctor, install, queue_guard


@pytest.fixture(autouse=True)
def mac_locks(monkeypatch):
    monkeypatch.setattr(queue_guard, "on_mac", lambda: True)


def setup_home(tmp_path, bridge_version=None, desktop=True, code=True):
    home = tmp_path / "home"
    if bridge_version:
        target = install.plugin_dir("2026", platform="darwin", home=home)
        install.install_plugin(target, platform="darwin")
        if bridge_version != app.EXPECTED_BRIDGE_VERSION:
            p = target / "vwmcp_bridge.py"
            p.write_text(p.read_text().replace(app.EXPECTED_BRIDGE_VERSION, bridge_version))
    # a command that exists on every platform: /bin/sh does not on Windows
    entry = {"mcpServers": {"vectorworks": {"command": sys.executable, "args": ["x"]}}}
    if desktop:
        cfg = doctor.claude_desktop_config(home, "darwin")
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps(entry))
    if code:
        (home / ".claude.json").write_text(json.dumps(entry))
    return home


def run(home, root, **kw):
    kw.setdefault("uptime", lambda: 600)
    kw.setdefault("platform", "darwin")
    kw.setdefault("apps", home / "Applications")  # no Vectorworks installed: no version complaint
    kw.setdefault("environ", {})
    return {c.name: c for c in doctor.run_checks(home=home, root=root, **kw)}


def test_all_good(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    checks = run(home, home / ".vwmcp")
    assert all(c.ok for c in checks.values()), {n: c.detail for n, c in checks.items()}
    assert f"{sys.executable} x" in checks["claude_desktop"].detail


def test_bridge_missing_and_outdated(tmp_path):
    home = setup_home(tmp_path)
    assert run(home, tmp_path / "r")["bridge"].ok is False
    home = setup_home(tmp_path / "b", bridge_version="0.0.1")
    c = run(home, tmp_path / "r")["bridge"]
    assert c.ok is False and "0.0.1" in c.detail and "vw_doctor(fix=True)" in c.fix


def test_claude_configs(tmp_path):
    home = setup_home(tmp_path, desktop=False, code=False)
    checks = run(home, tmp_path / "r")
    assert checks["claude_desktop"].ok is None
    assert checks["claude_code"].ok is None and "not set up" in checks["claude_code"].detail
    cfg = doctor.claude_desktop_config(home, "darwin")
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps({"mcpServers": {"other": {}}}))
    assert run(home, tmp_path / "r")["claude_desktop"].ok is False
    cfg.write_text(json.dumps({"mcpServers": {"vectorworks": {"command": "/nope/uvx"}}}))
    assert "does not exist" in run(home, tmp_path / "r")["claude_desktop"].detail


def test_vectorworks_process(tmp_path):
    home = setup_home(tmp_path)
    assert "not running" in run(home, tmp_path / "r", uptime=lambda: None)["vectorworks"].detail
    assert run(home, tmp_path / "r", uptime=lambda: 5)["vectorworks"].ok is False
    assert run(home, tmp_path / "r", platform="win32", uptime=lambda: None)["vectorworks"].ok is None


def test_runtime_stale_files_reported_and_fixed(tmp_path):
    home = setup_home(tmp_path)
    root = tmp_path / "vwmcp"
    (root / "results").mkdir(parents=True)
    (root / "jobs").mkdir()
    old = time.time() - 2 * 3600
    stale = root / "results" / "old.json"
    stale.write_text("{}")
    os.utime(stale, (old, old))
    fresh = root / "results" / "new.json"
    fresh.write_text("{}")
    job = root / "jobs" / "stuck.json"
    job.write_text("{}")
    os.utime(job, (old, old))
    c = run(home, root)["runtime"]
    assert c.ok and "1 stale results, 1 stale jobs" in c.detail and "after draining" in c.fix
    failed = run(home, root, fix=True)["repair"]
    assert failed.ok is False and "busy" in failed.detail
    assert stale.exists() and fresh.exists() and job.exists()
    c = run(home, root, fix=True, platform="win32")["runtime"]
    assert "removed 1 stale results, 1 stale jobs" in c.detail
    assert not stale.exists() and fresh.exists() and not job.exists()


def test_runtime_cleanup_preserves_exact_tracked_job_evidence(tmp_path, monkeypatch):
    from vwmcp import queue_guard
    from vwmcp.client import Bridge

    monkeypatch.setattr(queue_guard, "on_mac", lambda: False)
    root = tmp_path / "vwmcp"
    job_id = "00000000000000000001-1-000000"
    marker = root / "connectcad-stages" / "protected_jobs" / job_id
    marker.parent.mkdir(parents=True)
    marker.write_text("{}")
    names = [f"jobs/{job_id}.json", f"jobs/{job_id}.tmp", f"jobs/{job_id}.cancelled",
             f"results/{job_id}.json", f"results/{job_id}.json.tmp"]
    ordinary = ["jobs/ordinary.json", "results/ordinary.json", "results/ordinary.json.tmp"]
    now = time.time()
    for path in names + ordinary:
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("{}")
        os.utime(file, (now - 7200, now - 7200))
    Bridge(root, trigger=lambda: None).housekeep(now=now)
    doctor.check_runtime(root, now, fix=True, platform="win32")
    assert all((root / name).exists() for name in names)
    assert not any((root / name).exists() for name in ordinary)


def test_log_summary(tmp_path):
    home = setup_home(tmp_path)
    root = tmp_path / "vwmcp"
    root.mkdir()
    now = time.time()
    recent = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 60))
    (root / "vwmcp.log").write_text(
        f"2020-01-01T00:00:00 trigger failed for job 1: old\n{recent} timeout job 2: dialog open\n"
    )
    c = run(home, root, now=now)["log"]
    assert "1 errors in the last 24 h" in c.detail and "dialog open" in c.detail


def test_report_format(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    text = doctor.format_report(doctor.run_checks(home=home, root=home / ".vwmcp", uptime=lambda: None, platform="darwin"))
    assert "FAIL vectorworks" in text and "ok   bridge" in text and "MCP Run Job" in text


def test_bridge_home_file_must_match_server_root(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    root = tmp_path / "vwmcp-2027"
    c = run(home, root)["bridge"]  # bridge has no home file: it serves ~/.vwmcp, not this root
    assert c.ok is False and "runs jobs from" in c.detail and f"VWMCP_HOME={str(root)!r}" in c.fix
    target = install.plugin_dir("2026", platform="darwin", home=home)
    install.install_plugin(target, home=root, platform="darwin")
    c = run(home, root)["bridge"]
    assert c.ok is True and f"jobs from {root}" in c.detail
    assert run(home, home / ".vwmcp")["bridge"].ok is False


def test_config_entry_is_matched_by_version(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    assert run(home, home / ".vwmcp")["claude_code"].ok is True
    c = run(home, tmp_path / "x", vw_version="2027")["claude_code"]
    assert c.ok is False and "no server for Vectorworks 2027" in c.detail and "vectorworks-2027" in c.fix
    both = {"mcpServers": {
        "vectorworks": {"command": sys.executable, "args": ["x"]},
        "vectorworks-2027": {"command": sys.executable, "args": ["x"], "env": {"VWMCP_VW_VERSION": "2027"}}}}
    (home / ".claude.json").write_text(json.dumps(both))
    assert "'vectorworks-2027'" in run(home, tmp_path / "x", vw_version="2027")["claude_code"].detail
    assert "'vectorworks'" in run(home, home / ".vwmcp")["claude_code"].detail
    assert doctor.find_server(both["mcpServers"], "2025") is None


def test_bridge_check_wants_the_menu_command_file(tmp_path):
    from vwmcp import doctor, install
    home = tmp_path
    folder = install.plugin_dir("2026", platform="darwin", home=home)
    install.install_plugin(folder, platform="darwin")
    assert doctor.check_bridge(home, "2026", "darwin").ok
    (folder.parent / install.MENU_COMMAND_FILE).unlink()
    c = doctor.check_bridge(home, "2026", "darwin")
    assert c.ok is False and "MCP Run Job.vsm" in c.detail and "vw_doctor(fix=True)" in c.fix


def test_version_choice_check(tmp_path):
    from vwmcp import doctor
    root = tmp_path / "Applications"
    for y in ("2026", "2027"):
        (root / f"Vectorworks {y}" / f"Vectorworks {y}.app").mkdir(parents=True)
    c = doctor.check_version_choice("2026", environ={}, apps=root)
    assert c.ok is False and "2026, 2027" in c.detail and "VWMCP_VW_VERSION" in c.fix
    assert doctor.check_version_choice("2027", environ={"VWMCP_VW_VERSION": "2027"}, apps=root).ok
    assert doctor.check_version_choice("2026", environ={}, apps=root, configured={"2026", "2027"}).ok
    assert doctor.check_version_choice("2025", environ={"VWMCP_VW_VERSION": "2025"}, apps=root).ok is None


def test_bridge_check_reports_missing_or_outdated_tables(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    target = install.plugin_dir("2026", platform="darwin", home=home)
    (target / "vs_safety.json").unlink()
    c = run(home, home / ".vwmcp")["bridge"]
    assert c.ok is False and "vs_safety.json" in c.detail and "vw_doctor(fix=True)" in c.fix
    (target / "vs_safety.json").write_text("{}")  # present but not the bundled one
    c = run(home, home / ".vwmcp")["bridge"]
    assert c.ok is False and "outdated" in c.detail


def test_runtime_check_counts_cancelled_jobs_and_stale_libraries(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    root = home / ".vwmcp"
    (root / "jobs").mkdir(parents=True, exist_ok=True)
    (root / "lib").mkdir()
    old = time.time() - 8 * 86400
    for p in (root / "jobs" / "x.cancelled", root / "lib" / "abc.py"):
        p.write_text("{}")
        os.utime(p, (old, old))
    c = run(home, root)["runtime"]
    assert c.ok and "1 cancelled jobs" in c.detail and "1 stale libraries" in c.detail  # harmless
    run(home, root, fix=True)
    assert not (root / "jobs" / "x.cancelled").exists() and not (root / "lib" / "abc.py").exists()


def test_check_runtime_fix_has_no_unlocked_mac_path(tmp_path):
    folder = tmp_path / "results"
    folder.mkdir()
    old = folder / "stale.json"
    old.write_text("{}")
    os.utime(old, (1, 1))
    check = doctor.check_runtime(tmp_path, 10000, fix=True, platform="darwin")
    assert check.ok is False and old.exists()


def test_read_only_bridge_diagnoses_helper_and_same_version_drift(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    target = install.plugin_dir("2026", platform="darwin", home=home)
    helper = target / "cc_runtime.py"
    helper.unlink()
    check = run(home, home / ".vwmcp")["bridge"]
    assert check.ok is False and "cc_runtime.py is missing" in check.detail
    install.install_plugin(target, platform="darwin")
    bridge = target / "vwmcp_bridge.py"
    bridge.write_bytes(bridge.read_bytes() + b"\n# drift\n")
    check = run(home, home / ".vwmcp")["bridge"]
    assert check.ok is False and "vwmcp_bridge.py is outdated or has changed" in check.detail


def test_read_only_bridge_diagnoses_invalid_home_setting(tmp_path):
    home = setup_home(tmp_path, bridge_version=app.EXPECTED_BRIDGE_VERSION)
    folder = install.plugin_dir("2026", platform="darwin", home=home)
    setting = folder / install.HOME_FILE
    setting.write_bytes(b"bad\xff\n")
    check = run(home, home / ".vwmcp")["bridge"]
    assert check.ok is False and "UTF-8" in check.detail
    assert setting.read_bytes() == b"bad\xff\n"


def test_windows_doctor_keeps_appdata_and_listen_behavior(tmp_path, monkeypatch):
    user, appdata, root = tmp_path / "user", tmp_path / "appdata", tmp_path / "bridge"
    user.mkdir()
    root.mkdir()
    monkeypatch.setattr(queue_guard, "jobs", lambda *args, **kwargs: pytest.fail("Windows opened a Mac lease"))
    options = dict(home=user, vw_version="2027", platform="win32", apps=tmp_path / "apps",
                   environ={"APPDATA": str(appdata), "VWMCP_VW_VERSION": "2027"})
    checks, message = doctor.fix_and_check(root, **options)
    target = install.plugin_dir("2027", platform="win32", appdata=appdata)
    assert message and install.LISTEN_COMMAND_FILE in message
    assert (target.parent / install.LISTEN_COMMAND_FILE).is_file()
    assert (target / install.HOME_FILE).read_text().strip() == str(root)
    assert next(c for c in checks if c.name == "bridge").ok is True


def test_read_only_doctor_reports_malformed_client_config(tmp_path):
    home = setup_home(tmp_path)
    (home / ".claude.json").write_text("[]")
    checks = run(home, home / ".vwmcp")
    assert checks["claude_code"].ok is False and "invalid MCP server configuration" in checks["claude_code"].detail
