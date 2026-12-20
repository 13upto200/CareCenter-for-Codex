"""Regression coverage for Codex Desktop 26.1215 (Store, SQLite profiles)."""
import sqlite3

import pytest

from codex_logdatenbank_wartung.automation_control import native_summary, run_automation_action
from codex_logdatenbank_wartung.config import MaintenanceConfig
from codex_logdatenbank_wartung.health import diagnose
from codex_logdatenbank_wartung.mark_runs_read import mark_all_automation_runs_read
from codex_logdatenbank_wartung.processes import ProcessInfo, process_type, runtime_orphan_kind
from codex_logdatenbank_wartung.thread_hygiene import maintain_threads


@pytest.fixture
def config(tmp_path):
    return MaintenanceConfig(database_path=str(tmp_path / "logs_2.sqlite"))


@pytest.mark.parametrize("command", ["-c features.code_mode_host=true exec-server", "", "future-worker"])
def test_embedded_runtime_is_never_an_electron_main(config, tmp_path, command):
    root = tmp_path / "WindowsApps" / "OpenAI.Codex_26.1215" / "app"
    root.mkdir(parents=True)
    (root / "ChatGPT.exe").touch()
    exe = str(root / "resources" / "codex.exe")
    runtime = ProcessInfo(22, "codex.exe", exe, f'"{exe}" {command}', parent_pid=10,
                          created_at="2026-01-01T00:00:00")
    processes = [
        ProcessInfo(10, "ChatGPT.exe", str(root / "ChatGPT.exe")),
        ProcessInfo(11, "ChatGPT.exe", str(root / "ChatGPT.exe"), "--type=renderer", parent_pid=10),
        runtime,
    ]
    report = diagnose(config, lambda: processes)
    assert report.main_pids == [10]
    assert report.codex_exe_present and report.renderer_present
    assert report.zombie_main_pids == []
    assert process_type(runtime) == ("exec-server" if "exec-server" in command else "runtime-helper")
    assert runtime_orphan_kind(runtime) is None


def test_no_executable_path():
    assert process_type(ProcessInfo(1, "codex.exe", "", '"C:/test/app/resources/codex.exe" exec-server')) == "exec-server"


def test_modern_profile_preserves_legacy_files(config, tmp_path):
    (tmp_path / ".codex-global-state.sqlite").touch()
    legacy = tmp_path / ".codex-global-state.json"
    legacy.write_text('{"legacy":true}')
    for action in ("pause-active", "restore-ccc", "activate-all", "restore-ccc-staggered", "activate-all-staggered"):
        assert run_automation_action(config, action).status == "failed"
    assert maintain_threads(config, process_provider=lambda: [], mark_all_read=True).status == "blocked"
    assert mark_all_automation_runs_read(config, process_provider=lambda: []).status == "blocked"
    assert legacy.read_text() == '{"legacy":true}'
    assert not config.state_db_path.exists()


def test_native_registry_is_read_only(config, tmp_path):
    path = tmp_path / "sqlite" / "codex.db"
    path.parent.mkdir()
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE automations(id, status, next_run_at, kind, target_thread_id);
        CREATE TABLE automation_runs(status, read_at);
        INSERT INTO automations VALUES('example','ACTIVE',123,'cron',NULL);
        INSERT INTO automation_runs VALUES('PENDING_REVIEW',NULL);
    """)
    con.close()
    original = path.read_bytes()
    assert native_summary(config)[1]
    definition = tmp_path / "automations" / "example" / "automation.toml"
    definition.parent.mkdir(parents=True)
    definition.write_text('id="example"\nname="Example"\nstatus="ACTIVE"\n')
    summary, issue = native_summary(config)
    assert not issue and "1 aktiv" in summary and "1 ungelesene" in summary
    assert run_automation_action(config, "pause-active").errors
    assert 'status="ACTIVE"' in definition.read_text()
    assert path.read_bytes() == original


def test_unknown_registry_is_not_rewritten(config, tmp_path):
    path = tmp_path / "sqlite" / "codex.db"
    path.parent.mkdir()
    path.write_bytes(b"unknown")
    assert native_summary(config)[1]
    assert path.read_bytes() == b"unknown"
