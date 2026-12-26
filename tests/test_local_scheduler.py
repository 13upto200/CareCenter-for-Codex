"""Regression: Desktop's local TOML scheduler also has an SQLite cache."""
import json
import sqlite3
from contextlib import closing

import pytest

from codex_logdatenbank_wartung import automation_control as control
from codex_logdatenbank_wartung.config import MaintenanceConfig


@pytest.fixture
def local(tmp_path):
    cfg = MaintenanceConfig(database_path=str(tmp_path / "logs_2.sqlite"))
    db = control.native_registry(cfg)
    db.parent.mkdir()
    (tmp_path / ".codex-global-state.sqlite").touch()
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("""CREATE TABLE automations(
            id PRIMARY KEY, status, next_run_at, account_id, user_id, installation_id,
            legacy_automation_id, remote_host)""")
        for key, status in [("a", "ACTIVE"), ("b", "ACTIVE"), ("manual", "PAUSED")]:
            path = tmp_path / "automations" / key / "automation.toml"
            path.parent.mkdir(parents=True)
            path.write_text(f'id="{key}"\nstatus="{status}"\nupdated_at=1\n# retain me\n')
            conn.execute("INSERT INTO automations VALUES(?,?,?,NULL,NULL,NULL,NULL,NULL)",
                         (key, status, 123 if status == "ACTIVE" else None))
        conn.commit()
    return cfg


def sync(cfg):
    """Only the fake Desktop writes the disposable SQLite fixture."""
    with closing(sqlite3.connect(control.native_registry(cfg))) as conn:
        for record in control.load_automations(cfg):
            conn.execute("UPDATE automations SET status=?, next_run_at=? WHERE id=?",
                         (record.status, 321 if record.status == "ACTIVE" else None, record.id))
        conn.commit()


def test_local_sqlite_round_trip(local, monkeypatch):
    monkeypatch.setattr(control.time, "sleep", lambda _: sync(local))
    paused = control.run_automation_action(local, "pause-active")
    assert paused.changed_ids == ["a", "b"]
    assert paused.status == "ok"
    delays = []
    restored = control.run_automation_action(local, "restore-ccc-staggered", sleeper=delays.append)
    assert restored.status == "ok"
    assert restored.changed_ids == ["a", "b"]
    assert delays == [60]
    assert control.load_carecenter_paused_ids(local) == []
    assert control.load_automations(local)[2].status == "PAUSED"
    assert "# retain me" in control.load_automations(local)[0].path.read_text()
    assert control.run_automation_action(local, "activate-all").changed_ids == ["manual"]


@pytest.mark.parametrize("column", ["account_id", "user_id", "installation_id",
                                     "legacy_automation_id", "remote_host"])
def test_foreign_row_is_never_changed(local, monkeypatch, column):
    with closing(sqlite3.connect(control.native_registry(local))) as conn:
        conn.execute(f"UPDATE automations SET {column}='external' WHERE id='a'")
        conn.commit()
    monkeypatch.setattr(control.time, "sleep", lambda _: sync(local))
    result = control.pause_active_automations(local)
    assert result.status == "partial"
    assert result.changed_ids == ["b"]
    assert control.load_automations(local)[0].status == "ACTIVE"
    assert control.load_carecenter_paused_ids(local) == ["b"]


def test_timeout_keeps_restore_ownership_and_never_writes_sqlite(local, monkeypatch):
    monkeypatch.setattr(control, "_VERIFY_ATTEMPTS", 1)
    db = control.native_registry(local)
    original = db.read_bytes()
    pause = control.pause_active_automations(local)
    assert pause.status == "partial" and len(pause.errors) == 2
    assert db.read_bytes() == original
    assert control.load_carecenter_paused_ids(local) == ["a", "b"]
    sync(local)
    before = db.read_bytes()
    restored = control.run_automation_action(local, "restore-ccc")
    assert restored.status == "partial"
    assert db.read_bytes() == before
    assert control.load_carecenter_paused_ids(local) == ["a", "b"]
    sync(local)
    assert control.run_automation_action(local, "restore-ccc").status == "ok"
    assert not control.load_carecenter_paused_ids(local)


def test_native_readback_requires_due_time(local, monkeypatch):
    monkeypatch.setattr(control, "_VERIFY_ATTEMPTS", 1)
    with closing(sqlite3.connect(control.native_registry(local))) as conn:
        conn.execute("UPDATE automations SET next_run_at=NULL WHERE id='a'")
        conn.commit()
    assert control._verify_scheduler(local, ["a"], "ACTIVE")


def test_offline_pause_is_confirmed_only_after_desktop_starts(local):
    paused = control.pause_active_automations(local, defer_verify=True)
    assert paused.status == "pending"
    sync(local)
    control.verify_pause(local, paused)
    assert paused.status == "ok"


def test_shadowed_and_missing_definitions_are_not_edited(local):
    with closing(sqlite3.connect(control.native_registry(local))) as conn:
        conn.execute("UPDATE automations SET account_id='other', legacy_automation_id='a' WHERE id='b'")
        conn.execute("DELETE FROM automations WHERE id='manual'")
        conn.commit()
    assert control.pause_active_automations(local).status == "failed"
    assert not control.run_automation_action(local, "activate-all").changed_ids
    assert not control.load_carecenter_paused_ids(local)


def test_native_safe_start_only_restores_snapshot_target(local, monkeypatch):
    from codex_logdatenbank_wartung.safe_start_integration import restore_safe_start_latest

    monkeypatch.setattr(control.time, "sleep", lambda _: sync(local))
    local.safe_start_state_dir.mkdir(parents=True)
    job = control.load_automations(local)[2]
    snapshot = {"run_id": "test", "phase": "paused", "tool_paused_ids": [job.id],
                "items": [{"id": job.id, "original_status": "ACTIVE", "tool_paused": True,
                           "path": str(job.path)}]}
    (local.safe_start_state_dir / "latest.json").write_text(json.dumps(snapshot))
    assert restore_safe_start_latest(local).restored_ids == [job.id]
    assert control.load_automations(local)[2].status == "ACTIVE"



def test_disappearing_registry_does_not_downgrade_to_file_only(local):
    paused = control.pause_active_automations(local, defer_verify=True)
    control.native_registry(local).unlink()
    (local.codex_home / ".codex-global-state.sqlite").unlink()
    control.verify_pause(local, paused)
    assert paused.status == "partial"


def test_real_loop_waits_for_import_before_first_release(local, monkeypatch):
    from codex_logdatenbank_wartung.maintenance import MaintenanceResult
    from codex_logdatenbank_wartung.orchestrator import CodexActivity, fast_maintenance_loop_cycle

    started = False
    delays = []

    def launch():
        nonlocal started
        assert all(r.status == "PAUSED" for r in control.load_automations(local))
        started = True
        return True, "test"

    def desktop_tick(_):
        assert started
        sync(local)

    monkeypatch.setattr(control.time, "sleep", desktop_tick)
    result = fast_maintenance_loop_cycle(
        local, execute=True, interval_hours=3,
        observe_fn=lambda: CodexActivity(present=started, active=False, renderer_present=started),
        launcher=launch, sleeper=delays.append,
        maintain_fn=lambda: MaintenanceResult(status="ok", dry_run=False, started_at="t",
                                               ended_at="t", database_path="test"),
    )
    assert result.status == "ok" and result.loop_counter_reset_allowed
    assert result.paused_automations == result.restored_automations == 2
    assert delays.count(60) == 1
    assert control.load_automations(local)[2].status == "PAUSED"


@pytest.mark.parametrize("action", ["pause-active", "restore-ccc", "activate-all"])
def test_profile_cannot_change_during_scan(local, monkeypatch, action):
    with closing(sqlite3.connect(control.native_registry(local))) as conn:
        conn.execute("UPDATE automations SET account_id='nonlocal'")
        conn.commit()
    control._save_carecenter_paused_ids(local, {"manual"})
    scan = control.scan_automations
    before = scan(local)

    def lose_registry(config):
        control.native_registry(config).unlink()
        (config.codex_home / ".codex-global-state.sqlite").unlink()
        return before

    monkeypatch.setattr(control, "scan_automations", lose_registry)
    result = control.run_automation_action(local, action)
    assert result.status == "failed"
    assert not result.changed_ids
    assert scan(local) == before
    assert control.load_carecenter_paused_ids(local) == ["manual"]


def test_restore_inherits_sqlite_requirement_from_pause(local):
    paused = control.pause_active_automations(local, defer_verify=True)
    sync(local)
    control.verify_pause(local, paused)
    control.native_registry(local).unlink()
    (local.codex_home / ".codex-global-state.sqlite").unlink()
    restored = control.activate_carecenter_paused_automations(
        local, require_registry=paused.requires_registry
    )
    assert restored.status == "failed"
    assert control.load_carecenter_paused_ids(local) == ["a", "b"]
    assert all(r.status == "PAUSED" for r in control.load_automations(local))
