"""Direkter EXE-Einstieg für die Systemtray-App."""

from __future__ import annotations

import sys
import traceback
from datetime import datetime
from pathlib import Path


def main() -> int:
    try:
        if sys.argv[1:3] == ["--safe-start", "tray"]:
            from safe_start_for_codex.cli import main as safe_main
            return int(safe_main(sys.argv[2:]))

        import logging

        from codex_logdatenbank_wartung.build_info import describe_build
        from codex_logdatenbank_wartung.config import default_config_path
        from codex_logdatenbank_wartung.runtime.app_logging import start as start_app_logging

        from codex_logdatenbank_wartung.tray import run_tray

        if sys.argv[1:] == ["--diagnose"]:
            from codex_logdatenbank_wartung.config import MaintenanceConfig, local_root
            from codex_logdatenbank_wartung.health import diagnose

            path = default_config_path()
            config = MaintenanceConfig.load(path) if path.exists() else MaintenanceConfig()
            report = diagnose(config)
            directory = local_root() / "logs"
            directory.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            with (directory / f"diagnose-{stamp}.txt").open("x", encoding="utf-8") as log:
                from safe_start_for_codex import cli as safe_cli
                from zombie_killer_tray import killer
                log.write(describe_build() + "\n" + report.to_text())
                log.write(f"\nSafe Start native guard: {hasattr(safe_cli, 'native_profile')}"
                          f"\nZombie Killer desktop guard: {hasattr(killer, 'protected_desktop_runtime')}\n")
            return 2 if report.status == "critical" else 0

        start_app_logging()
        logging.getLogger("CareCenterForCodex").info(describe_build())
        return run_tray(default_config_path())
    except Exception:
        try:
            import logging

            from codex_logdatenbank_wartung.config import local_root

            log_dir = local_root() / "logs"
            logging.getLogger("CareCenterForCodex").exception("Tray-Start fehlgeschlagen.")
        except Exception:
            log_dir = Path.home() / "AppData" / "Local" / "CareCenterForCodex" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (log_dir / f"startup-error-{stamp}.txt").write_text(
            traceback.format_exc(),
            encoding="utf-8",
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
