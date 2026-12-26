"""CareCenter-Steuerung fuer lokale Codex-Automatisierungen.

Die Codex-App speichert Automatisierungen unter ``CODEX_HOME/automations`` als
``automation.toml``. Dieses Modul kapselt Statusaenderungen und merkt sich nur die
Automatisierungen, die CareCenter selbst pausiert hat, damit bestehend pausierte
Automatisierungen nicht versehentlich wieder aktiviert werden.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal

import tomlkit

from .config import MaintenanceConfig

ACTIVE = "ACTIVE"
PAUSED = "PAUSED"

AutomationAction = Literal[
    "pause-active",
    "restore-ccc",
    "restore-ccc-staggered",
    "activate-all",
    "activate-all-staggered",
]
ProgressCallback = Callable[[int, int, str], None]
Sleeper = Callable[[float], None]



class AutomationDefinitionError(ValueError):
    """Die Datei ist gueltiges TOML, aber keine brauchbare Automations-Definition.

    Die Meldung beginnt mit ``empty``, ``missing id`` oder ``id mismatch``.
    """


# Was beim Lesen einer automation.toml schiefgehen kann: Ein-/Ausgabe, kein gueltiges UTF-8,
# ein TOML-Fehler (tomlkit meldet doppelte Schluessel als ParseError) oder eine leere bzw. id-lose Definition.
_UNREADABLE = (OSError, UnicodeDecodeError, tomlkit.exceptions.TOMLKitError, AutomationDefinitionError)


@dataclass(slots=True)
class AutomationRecord:
    id: str
    name: str
    path: Path
    status: str


@dataclass(slots=True)
class UnparseableAutomation:
    """Eine ``automation.toml``, die sich nicht lesen laesst.

    CareCenter kann sie weder sehen noch aendern. ``id`` ist der Ordnername, denn die
    ``id`` steht in der unlesbaren Datei selbst.
    """

    id: str
    path: Path
    error: str


@dataclass(slots=True)
class AutomationFinding:
    """Eine im Baum gefundene ``automation.toml`` mit Tiefe relativ zu ``automations/``."""

    id: str
    path: Path
    depth: int

    @property
    def nested(self) -> bool:
        return self.depth > 1


@dataclass(slots=True)
class NestedAutomation:
    id: str
    path: Path
    depth: int


@dataclass(slots=True)
class DuplicateAutomationId:
    id: str
    paths: list[Path]


@dataclass(slots=True)
class AutomationAnomalyReport:
    """Read-only Befund ueber verschachtelte, id-duplizierte und unlesbare Automationen."""

    nested: list[NestedAutomation] = field(default_factory=list)
    duplicate_ids: list[DuplicateAutomationId] = field(default_factory=list)
    unparseable: list[UnparseableAutomation] = field(default_factory=list)

    @property
    def has_anomalies(self) -> bool:
        return bool(self.nested) or bool(self.duplicate_ids) or bool(self.unparseable)


@dataclass(slots=True)
class AutomationControlResult:
    action: AutomationAction
    status: str
    target_count: int = 0
    requires_registry: bool = False
    changed_ids: list[str] = field(default_factory=list)
    skipped_ids: list[str] = field(default_factory=list)
    missing_ids: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    delay_seconds: int = 0
    # Ordnernamen der Definitionen, die nicht lesbar waren und daher NICHT verarbeitet wurden.
    # Jede steht zusaetzlich mit Pfad und Fehlertext in ``errors``, damit ``status`` nie "ok" ist.
    unparseable_ids: list[str] = field(default_factory=list)

    @property
    def changed_count(self) -> int:
        return len(self.changed_ids)

    @property
    def unparseable_count(self) -> int:
        return len(self.unparseable_ids)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def automations_dir(config: MaintenanceConfig) -> Path:
    return config.codex_home / "automations"


def control_state_dir(config: MaintenanceConfig) -> Path:
    return config.codex_home / "carecenter-automation-control"


def control_state_path(config: MaintenanceConfig) -> Path:
    return control_state_dir(config) / "paused-by-carecenter.json"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _now_ms() -> int:
    return int(time.time() * 1000)


def _read_toml(path: Path) -> tomlkit.TOMLDocument:
    # Bytes statt read_text: Zeilenenden (CRLF) bleiben erhalten, damit der Rueckschreibweg die
    # Datei nicht umformatiert. Strikt UTF-8: ersetzte Zeichen wuerden sonst beim Speichern
    # still in die Datei geschrieben.
    return tomlkit.parse(path.read_bytes().decode("utf-8"))


def _read_automation(path: Path, *, match_folder: bool = True) -> tomlkit.TOMLDocument:
    """Liest eine ``automation.toml`` und verlangt eine brauchbare Definition.

    Eine leere, abgeschnittene oder id-lose Datei parst als gueltiges TOML; ohne diese Pruefung galt sie
    als Datensatz mit Status UNKNOWN, und ``activate-all`` haette ``status = "ACTIVE"`` hineingeschrieben.
    ``match_folder=False`` laesst eine ``id`` zu, die vom Ordnernamen abweicht (die Doppel-id-Erkennung
    braucht genau diesen Fall); alles, was Dateien aendert, verlangt die Uebereinstimmung.
    """
    data = _read_toml(path)
    if not data:
        raise AutomationDefinitionError("empty: keine Schluessel (leere Datei, nur Kommentar oder nur Leerraum)")
    raw_id = data.get("id")
    automation_id = raw_id.strip() if isinstance(raw_id, str) else ""
    if not automation_id:
        raise AutomationDefinitionError("missing id: 'id' fehlt, ist leer oder keine Zeichenkette")
    if match_folder and automation_id.casefold() != path.parent.name.casefold():
        raise AutomationDefinitionError(
            f"id mismatch: id '{automation_id}' weicht vom Ordnernamen '{path.parent.name}' ab"
        )
    return data


def _atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    retries: int = 5,
    retry_delay: float = 0.05,
) -> None:
    """Schreibt atomar: erst vollstaendig kodieren, dann tmp im selben Ordner, fsync, ``os.replace``.

    Bricht der Vorgang ab, bleibt die Originaldatei unveraendert und die tmp-Datei wird entfernt (auch eine
    schreibgeschuetzte); der urspruengliche Fehler wird nicht durch einen Aufraeumfehler ersetzt.
    ``mkstemp`` legt die Datei mit 0600 an: die Rechte des Originals kommen vor dem Austausch auf die tmp-Datei,
    sofern das Original bereits existiert.
    Ist ``path`` ein Link, wird sein Ziel ersetzt und der Link bleibt bestehen.
    Unter Windows kann ``os.replace`` bei transienten Dateisperren (z. B. Virenscanner, Backup, Indexer) einen
    ``PermissionError`` werfen. Dieser wird mit kurzem Retry und exponentiellem Backoff abgefangen.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    target = Path(os.path.realpath(path))
    try:
        mode: int | None = stat.S_IMODE(target.stat().st_mode)
    except OSError:
        mode = None
    descriptor, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=".tmp")
    temporary = Path(tmp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        for attempt in range(max(1, retries)):
            try:
                os.replace(temporary, target)
                break
            except PermissionError:
                if attempt >= retries - 1:
                    raise
                time.sleep(retry_delay * (2 ** attempt))
    except BaseException:
        # Die tmp-Datei kann das Nur-Lesen-Attribut des Originals tragen (Windows): ohne chmod scheitert unlink,
        # laesst die Datei liegen und ueberdeckt den eigentlichen Fehler. Dessen Text bleibt der, der zaehlt.
        try:
            os.chmod(temporary, stat.S_IWRITE | stat.S_IREAD)
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(
    path: Path,
    data: object,
    *,
    indent: int | None = 2,
    retries: int = 5,
    retry_delay: float = 0.05,
) -> None:
    """Schreibt ein JSON-Objekt atomar via ``_atomic_write_bytes``."""
    payload = (json.dumps(data, ensure_ascii=False, indent=indent) + "\n").encode("utf-8")
    _atomic_write_bytes(path, payload, retries=retries, retry_delay=retry_delay)


def _append_jsonl_line(
    path: Path,
    payload: object,
    *,
    retries: int = 5,
    retry_delay: float = 0.05,
) -> None:
    """Haengt eine JSONL-Zeile geflusht an; faengt transiente Windows-Sperren ab."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False) + "\n"
    for attempt in range(max(1, retries)):
        try:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
            return
        except PermissionError:
            if attempt >= retries - 1:
                raise
            time.sleep(retry_delay * (2 ** attempt))


def _write_toml(path: Path, document: tomlkit.TOMLDocument) -> None:
    """Schreibt atomar: erst vollstaendig kodieren, dann tmp im selben Ordner, fsync, ``os.replace``."""
    payload = tomlkit.dumps(document).encode("utf-8")
    _atomic_write_bytes(path, payload)


def _quoted_string(value: object) -> str:
    return str(value or "")


def _unreadable_text(exc: Exception) -> str:
    if isinstance(exc, AutomationDefinitionError):
        return " ".join(str(exc).split())[:300]  # beginnt mit empty / missing id / id mismatch
    return f"{type(exc).__name__}: {' '.join(str(exc).split())}"[:300]


def scan_automations(
    config: MaintenanceConfig,
) -> tuple[list[AutomationRecord], list[UnparseableAutomation]]:
    """Liest alle Tiefe-1-Automationen; unlesbare Dateien kommen als eigene Liste zurueck.

    Eine ``automation.toml`` mit TOML-Fehler (etwa doppelten ``model``-Schluesseln) darf
    nicht still aus der Verwaltung fallen: Pausieren und Wiederherstellen wuerden sie sonst
    nie sehen und trotzdem Erfolg melden.
    """
    root = automations_dir(config)
    if not root.exists():
        return [], []

    records: list[AutomationRecord] = []
    unparseable: list[UnparseableAutomation] = []
    for toml_path in sorted(root.glob("*/automation.toml")):
        try:
            data = _read_automation(toml_path)
        except _UNREADABLE as exc:
            unparseable.append(
                UnparseableAutomation(
                    id=toml_path.parent.name, path=toml_path, error=_unreadable_text(exc)
                )
            )
            continue
        automation_id = _quoted_string(data.get("id")).strip()
        records.append(
            AutomationRecord(
                id=automation_id,
                name=_quoted_string(data.get("name")) or automation_id,
                path=toml_path,
                status=_quoted_string(data.get("status")).strip().upper() or "UNKNOWN",
            )
        )
    return records, unparseable


def load_automations(config: MaintenanceConfig) -> list[AutomationRecord]:
    """Nur die lesbaren Definitionen; die unlesbaren liefert ``scan_automations``."""
    return scan_automations(config)[0]


def find_automation_anomalies(config: MaintenanceConfig) -> AutomationAnomalyReport:
    """Read-only Detektor fuer verschachtelte, id-duplizierte und unlesbare Automationen.

    Sucht ALLE ``automation.toml`` unter ``automations/`` (rekursiv, robust gegen
    beliebige Verschachtelung), bestimmt ihre Tiefe und gruppiert die ``id``-Werte:

    * **verschachtelt** = Tiefe > 1 (ein verwaister Duplikat-Ordner wie
      ``automations/sync-check/sync-check/automation.toml``). Solche Ordner werden
      vom Tiefe-1-Scan (``load_automations``) nicht verwaltet, laufen also unsichtbar.
    * **doppelte id** = derselbe ``id``-Wert in mehreren ``automation.toml`` (ueber
      alle Tiefenebenen). Ein rekursiver Scan in der Codex-App zaehlt die Automation
      dadurch doppelt.
    * **unlesbar** = ``automation.toml`` mit TOML- oder Kodierungsfehler oder ohne brauchbare
      Definition (leer, nur Kommentar, ``id`` fehlt oder leer; Pfad und Fehlertext im Befund). Sie
      zaehlt weder bei Verschachtelung noch bei Duplikaten mit. Eine ``id``, die vom Ordnernamen
      abweicht, ist hier ein normaler Befund (Doppel-id), kein Lesefehler.

    Aendert nichts auf der Platte und laesst ``load_automations`` (Tiefe 1) unberuehrt.
    """
    report = AutomationAnomalyReport()
    root = automations_dir(config)
    if not root.exists():
        return report

    findings: list[AutomationFinding] = []
    for toml_path in sorted(root.rglob("automation.toml")):
        try:
            data = _read_automation(toml_path, match_folder=False)
        except _UNREADABLE as exc:
            report.unparseable.append(
                UnparseableAutomation(
                    id=toml_path.parent.name, path=toml_path, error=_unreadable_text(exc)
                )
            )
            continue
        try:
            depth = len(toml_path.parent.relative_to(root).parts)
        except ValueError:
            continue
        automation_id = _quoted_string(data.get("id")).strip()
        findings.append(AutomationFinding(id=automation_id, path=toml_path, depth=depth))

    report.nested = [
        NestedAutomation(id=finding.id, path=finding.path, depth=finding.depth)
        for finding in findings
        if finding.nested
    ]

    by_id: dict[str, list[Path]] = {}
    for finding in findings:
        by_id.setdefault(finding.id, []).append(finding.path)
    report.duplicate_ids = [
        DuplicateAutomationId(id=automation_id, paths=sorted(paths))
        for automation_id, paths in sorted(by_id.items())
        if len(paths) > 1
    ]
    return report


def load_carecenter_paused_ids(config: MaintenanceConfig) -> list[str]:
    path = control_state_path(config)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    ids = data.get("paused_by_carecenter_ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return []
    return sorted({str(item) for item in ids if item})


def _save_carecenter_paused_ids(config: MaintenanceConfig, ids: set[str]) -> None:
    path = control_state_path(config)
    payload = {
        "tool": "CareCenter for Codex",
        "updated_at": _now_iso(),
        "paused_by_carecenter_ids": sorted(ids),
    }
    _atomic_write_json(path, payload, indent=2)


def _append_event(config: MaintenanceConfig, result: AutomationControlResult) -> None:
    path = control_state_dir(config) / "events.jsonl"
    payload = {
        "ts": _now_iso(),
        **result.to_dict(),
    }
    _append_jsonl_line(path, payload)


def _set_status(record: AutomationRecord, status: str) -> bool:
    data = _read_automation(record.path)  # erneut pruefen: die Datei kann seit dem Scan abgeschnitten worden sein
    current = _quoted_string(data.get("status")).strip().upper()
    if data["id"] != record.id or current != record.status:
        raise AutomationDefinitionError("Definition wurde während des Vorgangs geändert.")
    if current == status.strip().upper():
        return False
    data["status"] = status
    if "updated_at" in data:
        data["updated_at"] = _now_ms()
    _write_toml(record.path, data)
    return True


def _record_unparseable(
    result: AutomationControlResult, unparseable: list[UnparseableAutomation]
) -> None:
    """Unlesbare Definitionen sind unverarbeitet: als Fehler mit Pfad und Text ausweisen.

    Der Fehlereintrag beginnt mit dem Ordnernamen, so wie ``activate_carecenter_paused_automations``
    ihn fuer die noch offenen IDs erwartet; ``result.status`` wird dadurch nie "ok".
    """
    result.unparseable_ids = [item.id for item in unparseable]
    result.errors.extend(
        f"{item.id}: nicht lesbar ({item.path}): {item.error}" for item in unparseable
    )


def _activate_records(
    config: MaintenanceConfig,
    records: list[AutomationRecord],
    *,
    result: AutomationControlResult,
    staggered: bool,
    delay_seconds: int,
    sleeper: Sleeper,
    progress: ProgressCallback | None,
    unparseable: list[UnparseableAutomation] | None = None,
) -> AutomationControlResult:
    result.target_count = len(records)
    result.delay_seconds = delay_seconds if staggered else 0
    targets = [record for record in records if record.status != ACTIVE]
    total = len(targets)
    for index, record in enumerate(targets, start=1):
        try:
            _check_local(config, record, required=result.requires_registry)
            changed = _set_status(record, ACTIVE)
        except _UNREADABLE as exc:
            result.errors.append(f"{record.id}: {exc}")
            continue
        if changed:
            result.changed_ids.append(record.id)
            if progress is not None:
                progress(index, total, record.id)
            if staggered and index < total:
                sleeper(float(delay_seconds))
        else:
            result.skipped_ids.append(record.id)

    already_active = [record.id for record in records if record.status == ACTIVE]
    result.skipped_ids.extend(already_active)
    result.errors.extend(_verify_scheduler(
        config, result.changed_ids + already_active, ACTIVE, required=result.requires_registry
    ))
    _record_unparseable(result, unparseable or [])
    if result.errors:
        result.status = "partial" if result.changed_ids else "failed"
    return result


def native_registry(config: MaintenanceConfig) -> Path:
    return config.codex_home / "sqlite" / "codex.db"


def native_summary(config: MaintenanceConfig) -> tuple[str, bool]:
    """Compare local definitions to the native scheduler, without exporting any user data."""
    path = native_registry(config)
    if not path.exists():
        return "", False
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                "SELECT id, status, next_run_at, kind, target_thread_id FROM automations"
            ).fetchall()
            unread = db.execute(
                "SELECT count(*) FROM automation_runs WHERE status='PENDING_REVIEW' AND read_at IS NULL"
            ).fetchone()[0]
        files, invalid = scan_automations(config)
    except (OSError, sqlite3.Error):
        return "Codex-Register nicht lesbar oder unbekanntes Schema. Keine Änderung.", True

    live = {row[0]: row[1] for row in rows}
    local = {item.id: item.status for item in files}
    mismatch = sum(live.get(key) != local.get(key) for key in live.keys() | local.keys())
    active = sum(row[1] == ACTIVE for row in rows)
    paused = sum(row[1] == PAUSED for row in rows)
    missing = sum(status == ACTIVE and (due is None or (kind == "heartbeat" and not thread))
                  for _, status, due, kind, thread in rows)
    return (
        f"Codex-Register im gewählten Datenordner: {active} aktiv, {paused} pausiert, "
        f"{unread} ungelesene Ergebnisse zur Prüfung. Abweichungen: {mismatch}. "
        f"Unvollständige aktive Aufträge: {missing}.",
        bool(mismatch or missing or invalid or len(files) != len(local)
             or len(rows) != len(live) or active + paused != len(rows)),
    )


# Desktop 26.1218 keeps LOCAL automation.toml definitions alongside its SQLite
# scheduler. Presence of codex.db is NOT an ownership signal (regression 1c16102).
# See docs/local-automation-control.md and tests/test_local_scheduler.py.
# Codex alone computes next_run_at and writes SQLite. Never emulate that here.
_VERIFY_ATTEMPTS = 11


def _local_rows(config: MaintenanceConfig) -> dict[str, tuple[str, int | None]] | None:
    """None means TOML-only. An unreadable or ambiguous profile is never TOML-only."""
    path = native_registry(config)
    try:
        if not path.exists():
            if (config.codex_home / ".codex-global-state.sqlite").exists():
                raise AutomationDefinitionError("Codex-Register fehlt. Profil nicht eindeutig.")
            return None
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            rows = db.execute(
                "SELECT id, status, next_run_at, account_id, user_id, installation_id, "
                "legacy_automation_id, remote_host FROM automations"
            ).fetchall()
    except (OSError, sqlite3.Error) as exc:
        raise AutomationDefinitionError("Codex-Register nicht lesbar oder unbekanntes Schema.") from exc

    # A migrated row may shadow a local file under its old ID.
    shadowed = {row[6] for row in rows if row[6] is not None}
    if len({row[0] for row in rows}) != len(rows):
        raise AutomationDefinitionError("Mehrdeutige IDs im Codex-Register.")
    return {
        key: (status, due)
        for key, status, due, *owner in rows
        if key not in shadowed and all(value is None for value in owner)
        and status in (ACTIVE, PAUSED)
    }


def _check_local(config: MaintenanceConfig, record: AutomationRecord, *, required: bool) -> None:
    # Recheck just before each write. A staggered restore may take hours.
    rows = _local_rows(config)
    if rows is None:
        if required:
            raise AutomationDefinitionError("Codex-Register nicht mehr verfügbar.")
        return
    if record.id not in rows or record.status not in (ACTIVE, PAUSED):
        raise AutomationDefinitionError("Keine eindeutige lokale Codex-Automation.")
    if rows[record.id][0] != record.status:
        raise AutomationDefinitionError("TOML und Codex-Status weichen ab. Erneut synchronisieren.")


def _verify_scheduler(
    config: MaintenanceConfig, ids: list[str], expected: str, *, required: bool = True
) -> list[str]:
    """Bounded batch readback. A file change alone cannot confirm scheduler state."""
    if not ids:
        return []
    for attempt in range(_VERIFY_ATTEMPTS):
        try:
            rows = _local_rows(config)
        except AutomationDefinitionError as exc:
            return [f"{key}: {exc}" for key in ids]
        if rows is None:
            return [f"{key}: Codex-Register fehlt." for key in ids] if required else []
        pending = []
        for key in ids:
            status, due = rows.get(key, ("", None))
            if status != expected or (expected == ACTIVE) != (due is not None):
                pending.append(key)
        if not pending:
            return []
        if attempt + 1 < _VERIFY_ATTEMPTS:
            time.sleep(0.5)
    return [f"{key}: Codex hat {expected} und den Zeitplan noch nicht bestätigt." for key in pending]


def _begin_action(
    config: MaintenanceConfig, action: AutomationAction, *, require_registry: bool = False
) -> AutomationControlResult:
    # Remember the FIRST observation. A missing registry after a scan or restart
    # is loss of ownership evidence, never permission to fall back to TOML-only.
    result = AutomationControlResult(action=action, status="ok", requires_registry=require_registry)
    try:
        if _local_rows(config) is not None:
            result.requires_registry = True
        elif require_registry:
            raise AutomationDefinitionError("Codex-Register nach Neustart nicht verfügbar.")
    except AutomationDefinitionError as exc:
        result.status = "failed"
        result.errors.append(str(exc))
    return result


def pause_active_automations(config: MaintenanceConfig, *, defer_verify: bool = False) -> AutomationControlResult:
    result = _begin_action(config, "pause-active")
    if result.errors:
        return result
    records, unparseable = scan_automations(config)
    active_records = [record for record in records if record.status == ACTIVE]
    result.target_count = len(active_records)
    initial_ids = set(load_carecenter_paused_ids(config))
    carecenter_ids = set(initial_ids)
    for record in active_records:
        try:
            _check_local(config, record, required=result.requires_registry)
            if _set_status(record, PAUSED):
                result.changed_ids.append(record.id)
                carecenter_ids.add(record.id)
            else:
                result.skipped_ids.append(record.id)
        except _UNREADABLE as exc:
            result.errors.append(f"{record.id}: {exc}")
    _record_unparseable(result, unparseable)
    if result.errors:
        result.status = "partial" if result.changed_ids else "failed"
    if result.changed_ids or carecenter_ids != initial_ids:
        _save_carecenter_paused_ids(config, carecenter_ids)
    if defer_verify and result.changed_ids and result.requires_registry:
        result.status = "pending" if not result.errors else "partial"
    else:
        verify_pause(config, result)
    _append_event(config, result)
    return result


def verify_pause(config: MaintenanceConfig, result: AutomationControlResult) -> None:
    result.errors.extend(_verify_scheduler(
        config, result.changed_ids, PAUSED, required=result.requires_registry
    ))
    if result.errors:
        result.status = "partial" if result.changed_ids else "failed"
    elif result.status == "pending":
        result.status = "ok"


def activate_carecenter_paused_automations(
    config: MaintenanceConfig,
    *,
    staggered: bool = False,
    delay_seconds: int = 60,
    sleeper: Sleeper = time.sleep,
    progress: ProgressCallback | None = None,
    require_registry: bool = False,
) -> AutomationControlResult:
    action: AutomationAction = "restore-ccc-staggered" if staggered else "restore-ccc"
    result = _begin_action(config, action, require_registry=require_registry)
    if result.errors:
        return result
    records, unparseable = scan_automations(config)
    by_id = {record.id: record for record in records}
    carecenter_ids = set(load_carecenter_paused_ids(config))
    target_ids = sorted(carecenter_ids)
    # Eine unlesbare Definition ist nicht "fehlend": ihre ID bleibt gemerkt (siehe ``failed`` unten).
    missing_ids = sorted(carecenter_ids - set(by_id) - {item.id for item in unparseable})
    target_records = [by_id[item] for item in target_ids if item in by_id]
    result = _activate_records(
        config,
        target_records,
        result=result,
        staggered=staggered,
        delay_seconds=delay_seconds,
        sleeper=sleeper,
        progress=progress,
        unparseable=unparseable,
    )
    result.missing_ids = missing_ids
    if missing_ids and result.requires_registry:
        result.errors.extend(f"{key}: Lokale Definition fehlt." for key in missing_ids)
        result.status = "partial" if result.changed_ids else "failed"
    completed = set(result.changed_ids) | set(result.skipped_ids) | set(missing_ids)
    failed = {
        error.split(":", 1)[0]
        for error in result.errors
        if ":" in error
    }
    # Eine unlesbare Definition, die CareCenter nie pausiert hat, wird NICHT vorgemerkt: sonst
    # wuerde ein spaeterer Restore sie nach der Reparatur aktivieren, obwohl der Nutzer sie pausiert hatte.
    failed -= {item.id for item in unparseable} - carecenter_ids
    _save_carecenter_paused_ids(config, failed | (carecenter_ids - completed))
    _append_event(config, result)
    return result


def activate_all_automations(
    config: MaintenanceConfig,
    *,
    staggered: bool = False,
    delay_seconds: int = 60,
    sleeper: Sleeper = time.sleep,
    progress: ProgressCallback | None = None,
) -> AutomationControlResult:
    action: AutomationAction = "activate-all-staggered" if staggered else "activate-all"
    result = _begin_action(config, action)
    if result.errors:
        return result
    records, unparseable = scan_automations(config)
    result = _activate_records(
        config,
        records,
        result=result,
        staggered=staggered,
        delay_seconds=delay_seconds,
        sleeper=sleeper,
        progress=progress,
        unparseable=unparseable,
    )
    if not result.errors:
        _save_carecenter_paused_ids(config, set())
    _append_event(config, result)
    return result


def run_automation_action(
    config: MaintenanceConfig,
    action: AutomationAction,
    *,
    sleeper: Sleeper = time.sleep,
    progress: ProgressCallback | None = None,
    stagger_delay_seconds: int = 60,
) -> AutomationControlResult:
    if action == "pause-active":
        return pause_active_automations(config)
    if action == "restore-ccc":
        return activate_carecenter_paused_automations(config)
    if action == "restore-ccc-staggered":
        return activate_carecenter_paused_automations(
            config,
            staggered=True,
            delay_seconds=stagger_delay_seconds,
            sleeper=sleeper,
            progress=progress,
        )
    if action == "activate-all":
        return activate_all_automations(config)
    if action == "activate-all-staggered":
        return activate_all_automations(
            config,
            staggered=True,
            delay_seconds=stagger_delay_seconds,
            sleeper=sleeper,
            progress=progress,
        )
    raise ValueError(f"Unbekannte Automationsaktion: {action}")
