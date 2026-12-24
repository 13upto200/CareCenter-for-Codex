"""T-20261219-402132130: a run that fails must not end all later maintenance, and a hard abort must leave a trace.

Real Qt in a child process (offscreen): other test modules replace PySide6 with mocks in ``sys.modules``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("PySide6")
SRC = Path(__file__).resolve().parent.parent / "src"

TRAY = """
import sys
from pathlib import Path
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QSystemTrayIcon
from codex_logdatenbank_wartung import tray, tray_workers

def fail(*args, **kwargs):
    raise OSError("no process list")

app = QApplication([])
app.setQuitOnLastWindowClosed(False)
tray.TrayController._start_watchdog = lambda self: None
c = tray.TrayController(Path(sys.argv[1]) / "config.json", QSystemTrayIcon())

def until(done):
    limit = QTimer(); limit.setSingleShot(True); limit.start(15000)
    while not done() and limit.isActive():
        app.processEvents()
    assert done(), "timed out"
"""


def run(code: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ | {"QT_QPA_PLATFORM": "offscreen", "PYTHONPATH": str(SRC), "PYTHONIOENCODING": "utf-8",
                        "LOCALAPPDATA": str(tmp_path), "HOME": str(tmp_path), "XDG_DATA_HOME": str(tmp_path)}
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code), str(tmp_path)], env=env, text=True,
                          encoding="utf-8", capture_output=True, timeout=60)


def test_every_run_that_raises_still_finishes(tmp_path: Path) -> None:
    done = run(TRAY + """
from codex_logdatenbank_wartung import automation_control, config_audit, orchestrator, safe_start_integration, start_repair
for name in ("auto_maintain", "fast_maintenance_loop_cycle", "diagnose", "repair_start", "repair_store_codex"):
    setattr(tray_workers, name, fail)
automation_control.run_automation_action = fail
safe_start_integration.install_safe_start_package = fail
start_repair.codex_installed_for_user = fail
orchestrator.default_launcher = fail
c.window.show = lambda: None
starts = {
    "auto": lambda: c.run_auto("fast"), "loop": c.run_fast_loop_cycle, "start_repair": c.run_codex_repair,
    "store": c.run_store_repair, "safe_start_install": c.install_safe_start, "repair": c.repair_start_problems,
    "automation": lambda: c.run_automation_action("pause-active"), "diagnosis": c.show_diagnosis,
}
c.run_full_repair = lambda **k: None  # start_repair hands over to it when only the diagnosis fails
for name, start in starts.items():
    start()
    until(lambda: not c.running and all(getattr(c, a) is None for a in vars(c) if a.endswith("_thread")))
    print("done", name)
""", tmp_path)
    assert done.returncode == 0, done.stderr
    assert done.stdout.count("done ") == 8, done.stdout + done.stderr


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_the_loop_stays_scheduled_after_a_cycle_without_success(tmp_path: Path, status: str) -> None:
    done = run(TRAY + f"""
from codex_logdatenbank_wartung.orchestrator import FastLoopCycleResult
tray_workers.fast_maintenance_loop_cycle = lambda *a, **k: FastLoopCycleResult({status!r}, False)
c.config.fast_loop_enabled = True
c.fast_loop_timer.stop()  # as after it fired
c.run_fast_loop_cycle()
until(lambda: c.fast_loop_thread is None)
assert c.fast_loop_timer.isActive()
c.fast_loop_timer.stop()
c._manual_action_busy = lambda: True
c.run_fast_loop_cycle()
assert c.fast_loop_timer.isActive(), "a cycle that met a busy app was the last one"
c.stop_fast_loop()
assert not c.fast_loop_timer.isActive()  # negative control: switched off stays off
print("ok")
""", tmp_path)
    assert done.stdout.strip() == "ok", done.stderr


def test_a_hard_abort_is_reported_at_the_next_start(tmp_path: Path) -> None:
    watch = """
from codex_logdatenbank_wartung.runtime import app_logging
from pathlib import Path
import os, sys
app_logging.log_dir = lambda slug="": Path(sys.argv[1]) / "logs"
print(app_logging.watch_crashes())
"""
    clean = run(watch, tmp_path)
    assert clean.stdout.strip() == "None", clean.stderr
    assert run(watch, tmp_path).stdout.strip() == "None"  # negative control: a normal end is no crash
    assert run(watch + "import faulthandler; faulthandler._sigabrt()", tmp_path).returncode != 0
    report = Path(run(watch, tmp_path).stdout.strip())
    assert report.parent == tmp_path / "logs" and "Fatal Python error" in report.read_text("utf-8")
    assert run(watch, tmp_path).stdout.strip() == "None"  # said once
