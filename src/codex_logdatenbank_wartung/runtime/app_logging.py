"""Standard-Logger fuer fensterlose Tray-Starts."""

from __future__ import annotations

import contextlib
import faulthandler
import logging
import logging.handlers
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import IO

from ..config import DEFAULT_DATA_DIR_NAME, local_root

DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3
LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def log_dir(app_slug: str = DEFAULT_DATA_DIR_NAME) -> Path:
    """Lege Logs ausserhalb des Projektordners und ausserhalb von OneDrive ab."""
    _ = app_slug
    return local_root() / "logs"


def log_file(app_slug: str = DEFAULT_DATA_DIR_NAME) -> Path:
    return log_dir(app_slug) / "app.log"


def _has_console() -> bool:
    stream = sys.stderr
    return stream is not None and hasattr(stream, "write")


def ensure_console_encoding() -> None:
    """Rekonfiguriere sys.stdout und sys.stderr defensiv auf UTF-8 mit Fehler-Ersetzung.

    Verhindert UnicodeEncodeError unter Windows (z. B. cp1252) bei der Ausgabe
    von CJK- (Chinesisch, Japanisch) und kyrillischen Zeichen.
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            with contextlib.suppress(AttributeError, ValueError, OSError):
                stream.reconfigure(encoding="utf-8", errors="replace")


def setup_logging(
    level: int = logging.INFO,
    app_slug: str = DEFAULT_DATA_DIR_NAME,
    console: bool | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT,
) -> Path:
    """Richte den fensterlosen Start-Logger idempotent ein."""
    target = log_file(app_slug)
    target.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)

    for handler in root.handlers:
        if getattr(handler, "_app_logging", False):
            return target

    formatter = logging.Formatter(LOG_FORMAT)

    file_handler = logging.handlers.RotatingFileHandler(
        target,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler._app_logging = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)

    use_console = _has_console() if console is None else console
    if use_console and _has_console():
        ensure_console_encoding()
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler._app_logging = True  # type: ignore[attr-defined]
        root.addHandler(stream_handler)

    return target


def install_crash_handler(app_slug: str = DEFAULT_DATA_DIR_NAME) -> None:
    """Leite unbehandelte Ausnahmen in die Logdatei um."""
    logger = logging.getLogger(app_slug)

    def _hook(exc_type, exc_value, exc_traceback):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_traceback)
            return
        logger.critical(
            "Unbehandelte Ausnahme - die App bricht ab.",
            exc_info=(exc_type, exc_value, exc_traceback),
        )

    sys.excepthook = _hook

    def _thread_hook(args: threading.ExceptHookArgs) -> None:
        if issubclass(args.exc_type, KeyboardInterrupt):
            return
        logger.critical(
            "Unbehandelte Ausnahme in Thread %r.",
            args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    threading.excepthook = _thread_hook


_crash_file: IO[str] | None = None  # faulthandler writes to the open file; it must outlive this call
# faulthandler also notes Windows exceptions that a library handles itself; only these end the process
_FATAL = ("Fatal Python error", "access violation", "stack overflow")


def watch_crashes(app_slug: str = DEFAULT_DATA_DIR_NAME) -> Path | None:
    """Let a hard abort (Qt, C++, out of memory) leave the Python stacks in ``crash.log``.

    Returns the report of the previous run if that one ended so. Call it once, after the single-instance check.
    """
    global _crash_file
    report = None
    try:
        current = log_dir(app_slug) / "crash.log"
        current.parent.mkdir(parents=True, exist_ok=True)
        if current.exists() and any(mark in current.read_text("utf-8", "replace") for mark in _FATAL):
            stamp = datetime.fromtimestamp(current.stat().st_mtime).strftime("%Y%m%d-%H%M%S")
            report = current.replace(current.with_name(f"crash-{stamp}.log"))
        _crash_file = current.open("w", encoding="utf-8")
        faulthandler.enable(_crash_file, all_threads=True)
    except OSError:  # no report is no reason not to start
        logging.getLogger(app_slug).exception("Absturzprotokoll nicht verfuegbar.")
    return report


def start(level: int = logging.INFO, app_slug: str = DEFAULT_DATA_DIR_NAME) -> Path:
    """Aktiviere Startup-Logging und Crash-Hooks fuer fensterlose Starts."""
    target = setup_logging(level=level, app_slug=app_slug)
    install_crash_handler(app_slug=app_slug)
    logging.getLogger(app_slug).info("Start. Log: %s", target)
    return target
