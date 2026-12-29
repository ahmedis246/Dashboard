"""Shared SQLite interface (S4 owns the shared structure; S2/S3 write through these functions).

Databases
- data/soc.db            -> the DASHBOARD database (this module's DB_PATH). Single source of truth for the UI.
- data/soc_incidents.db  -> the S2 ENGINE output (ENGINE_DB_PATH). Read-only here; see sync_from_engine().
Override locations with SOC_DB_PATH / SOC_ENGINE_DB_PATH environment variables.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name)
    if not value:
        return default
    p = Path(value)
    return p if p.is_absolute() else ROOT / p


DB_PATH = _env_path("SOC_DB_PATH", ROOT / "data" / "soc.db")
ENGINE_DB_PATH = _env_path("SOC_ENGINE_DB_PATH", ROOT / "data" / "soc_incidents.db")
BACKUP_DIR = DB_PATH.parent / "backups"

STATUSES = ["New", "Investigating", "Escalated", "Resolved", "False Positive"]
SEVERITIES = ["Critical", "High", "Medium", "Low"]
SEVERITY_RANK = {"Low": 1, "Medium": 2, "High": 3, "Critical": 4}
AI_STATUSES = ["success", "failed", "fallback"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT,
    timestamp TEXT NOT NULL,
    rule_id TEXT,
    rule_description TEXT,
    rule_level INTEGER,
    agent_name TEXT,
    src_ip TEXT,
    dst_user TEXT,
    raw_json TEXT,
    data_source TEXT NOT NULL DEFAULT 'SYNTHETIC'
);
CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    pattern TEXT,
    src_ip TEXT,
    target TEXT,
    alert_count INTEGER NOT NULL DEFAULT 0,
    first_seen TEXT,
    last_seen TEXT,
    risk_score INTEGER NOT NULL,
    severity TEXT NOT NULL,
    score_breakdown TEXT,
    mitre_technique TEXT,
    status TEXT NOT NULL DEFAULT 'New',
    analyst_notes TEXT DEFAULT '',
    assigned_to TEXT DEFAULT '',
    notified INTEGER NOT NULL DEFAULT 0,
    data_source TEXT NOT NULL DEFAULT 'SYNTHETIC',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS ai_outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL,
    summary TEXT,
    explanation TEXT,
    suggested_steps TEXT,
    report_draft TEXT,
    model TEXT,
    is_fallback INTEGER NOT NULL DEFAULT 0,
    validated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS status_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT,
    analyst TEXT,
    note TEXT,
    changed_at TEXT
);
CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id TEXT NOT NULL,
    destination TEXT,
    status TEXT NOT NULL,              -- sending | sent | failed
    attempt INTEGER NOT NULL DEFAULT 1,
    error TEXT,
    created_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT,
    status TEXT NOT NULL,              -- ok | error
    stage TEXT,                        -- open | schema | read | write
    inserted INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT
);
"""

# Columns added after the first release. Added with ALTER TABLE, so existing databases upgrade in place.
MIGRATION_COLUMNS = [
    ("incidents", "event_type", "TEXT"),
    ("ai_outputs", "status", "TEXT NOT NULL DEFAULT 'success'"),
    ("ai_outputs", "error", "TEXT"),
    ("ai_outputs", "provider", "TEXT"),
    ("ai_outputs", "analysis_json", "TEXT"),
]
REQUIRED_TABLES = {"alerts", "incidents", "ai_outputs", "status_history",
                   "notification_log", "app_settings", "sync_log"}

INDEXES = """
CREATE INDEX IF NOT EXISTS idx_incidents_severity ON incidents(severity);
CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);
CREATE INDEX IF NOT EXISTS idx_incidents_last_seen ON incidents(last_seen);
CREATE INDEX IF NOT EXISTS idx_alerts_incident_ts ON alerts(incident_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_ai_incident ON ai_outputs(incident_id);
CREATE INDEX IF NOT EXISTS idx_notif_incident ON notification_log(incident_id);
CREATE INDEX IF NOT EXISTS idx_history_incident ON status_history(incident_id);
"""

INCIDENT_COLS = {"incident_id", "title", "pattern", "src_ip", "target", "alert_count", "first_seen",
                 "last_seen", "risk_score", "severity", "score_breakdown", "mitre_technique", "status",
                 "analyst_notes", "assigned_to", "notified", "data_source", "updated_at", "event_type"}
# Fields owned by the human analyst: engine syncs/upserts never overwrite them on existing incidents.
ANALYST_COLS = {"status", "analyst_notes", "assigned_to", "notified"}


# ---------------------------------------------------------------- helpers
def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


_SEV_LOOKUP = {s.lower(): s for s in SEVERITIES}


def normalize_severity(value) -> str:
    """'HIGH', ' high ', 'High' -> 'High'. Anything unrecognised -> 'Unknown'."""
    if value is None:
        return "Unknown"
    return _SEV_LOOKUP.get(str(value).strip().lower(), "Unknown")


def _severity_from_score(score: int) -> str:
    return "Critical" if score >= 80 else "High" if score >= 60 else "Medium" if score >= 35 else "Low"


def _clamp_score(value) -> int:
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return 0


def _parse_dt(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    s = str(value).strip().replace("Z", "+00:00")
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)          # +0000 -> +00:00
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if dt.tzinfo is None:                                      # naive timestamps are treated as UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _norm_ts(value) -> str | None:
    """Any ISO-like timestamp -> 'YYYY-MM-DD HH:MM:SS' (UTC). Unparseable text is kept as-is."""
    if value is None or value == "":
        return None
    dt = _parse_dt(value)
    return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else str(value)


@contextmanager
def connect(path: Path = DB_PATH):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def rows(sql: str, params: tuple = (), path: Path = DB_PATH) -> list[dict]:
    with connect(path) as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


# ---------------------------------------------------------------- backup / migration / integrity
def backup_db(path: Path = DB_PATH, tag: str = "manual", keep: int = 10) -> Path | None:
    """Consistent copy of the database (SQLite online-backup API) into data/backups/."""
    path = Path(path)
    if not path.exists():
        return None
    dest_dir = path.parent / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{path.stem}_{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.db"
    src = sqlite3.connect(path)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    old = sorted(dest_dir.glob(f"{path.stem}_{tag}_*.db"))[:-keep]
    for f in old:
        f.unlink(missing_ok=True)
    return dest


def _columns(c: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in c.execute(f"PRAGMA table_info({table})")}


def _needs_migration(path: Path) -> bool:
    c = sqlite3.connect(path)
    try:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not REQUIRED_TABLES <= tables:
            return True
        return any(col not in _columns(c, t) for t, col, _ in MIGRATION_COLUMNS)
    finally:
        c.close()


def _migrate(c: sqlite3.Connection) -> None:
    for table, col, ddl in MIGRATION_COLUMNS:
        if col not in _columns(c, table):
            c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            if (table, col) == ("ai_outputs", "status"):
                c.execute("UPDATE ai_outputs SET status = CASE WHEN is_fallback=1 THEN 'fallback' ELSE 'success' END")


def init_db(path: Path = DB_PATH) -> None:
    """Create tables / upgrade an older database in place. A backup is taken first when an
    existing database needs structural changes. Safe to call on every start."""
    path = Path(path)
    if path.exists() and path.stat().st_size > 0 and _needs_migration(path):
        backup_db(path, tag="pre-migration")
    with connect(path) as c:
        c.executescript(SCHEMA)
        _migrate(c)
        c.executescript(INDEXES)


def integrity_check(path: Path = DB_PATH) -> tuple[bool, str]:
    """PRAGMA integrity_check. Returns (ok, detail)."""
    try:
        with connect(path) as c:
            res = [r[0] for r in c.execute("PRAGMA integrity_check").fetchall()]
    except sqlite3.Error as e:
        return False, f"{type(e).__name__}: {e}"
    return res == ["ok"], "ok" if res == ["ok"] else "; ".join(res[:5])


# ---------------------------------------------------------------- settings
def get_setting(key: str, default: str | None = None, path: Path = DB_PATH) -> str | None:
    try:
        r = rows("SELECT value FROM app_settings WHERE key=?", (key,), path)
    except sqlite3.Error:
        return default
    return r[0]["value"] if r and r[0]["value"] is not None else default


def set_setting(key: str, value: str, path: Path = DB_PATH) -> None:
    with connect(path) as c:
        c.execute("INSERT INTO app_settings (key, value, updated_at) VALUES (?,?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                  (key, str(value), now()))


# ---------------------------------------------------------------- writers (used by S2 engine / S3 assistant)
def upsert_incident(inc: dict, path: Path = DB_PATH) -> None:
    """Insert or update an incident. On update, analyst-owned fields (status, notes, assignee,
    notified) are preserved; everything else is refreshed."""
    inc = dict(inc)
    unknown = set(inc) - INCIDENT_COLS
    if unknown:
        raise ValueError(f"Unknown incident fields: {sorted(unknown)}")
    inc["incident_id"] = str(inc.get("incident_id") or "").strip()
    if not inc["incident_id"]:
        raise ValueError("incident_id is required")
    if not str(inc.get("title") or "").strip():
        raise ValueError("title is required")
    if "risk_score" not in inc:
        raise ValueError("risk_score is required")
    inc["risk_score"] = _clamp_score(inc["risk_score"])
    sev = normalize_severity(inc.get("severity"))
    inc["severity"] = sev if sev != "Unknown" else _severity_from_score(inc["risk_score"])
    if "status" in inc and inc["status"] not in STATUSES:
        inc["status"] = "New"
    inc["updated_at"] = now()
    if isinstance(inc.get("score_breakdown"), (dict, list)):
        inc["score_breakdown"] = json.dumps(inc["score_breakdown"])
    cols = ", ".join(inc.keys())
    ph = ", ".join("?" for _ in inc)
    upd = ", ".join(f"{k}=excluded.{k}" for k in inc if k != "incident_id" and k not in ANALYST_COLS)
    with connect(path) as c:
        c.execute(f"INSERT INTO incidents ({cols}) VALUES ({ph}) ON CONFLICT(incident_id) DO UPDATE SET {upd}",
                  tuple(inc.values()))


_ALERT_KEY = ("incident_id", "timestamp", "rule_id", "src_ip", "dst_user", "raw_json")


def insert_alerts(alerts: list[dict], path: Path = DB_PATH) -> int:
    """Insert raw alerts, skipping exact duplicates (so re-running an engine never duplicates).
    Returns the number of rows actually inserted."""
    if not alerts:
        return 0
    cols = list(alerts[0].keys())
    for a in alerts:
        if not a.get("timestamp"):
            raise ValueError("every alert needs a timestamp")
    sql = (f"INSERT INTO alerts ({', '.join(cols)}) SELECT {', '.join('?' for _ in cols)} "
           "WHERE NOT EXISTS (SELECT 1 FROM alerts WHERE "
           + " AND ".join(f"{k} IS ?" for k in _ALERT_KEY) + ")")
    inserted = 0
    with connect(path) as c:
        for a in alerts:
            params = tuple(a.get(k) for k in cols) + tuple(a.get(k) for k in _ALERT_KEY)
            inserted += c.execute(sql, params).rowcount
    return inserted


def save_ai_output(out: dict, path: Path = DB_PATH) -> None:
    out = {**out, "created_at": now()}
    out.setdefault("status", "success")
    if out["status"] not in AI_STATUSES:
        raise ValueError(f"Unknown AI status: {out['status']}")
    if isinstance(out.get("suggested_steps"), list):
        out["suggested_steps"] = json.dumps(out["suggested_steps"])
    if isinstance(out.get("analysis_json"), (dict, list)):
        out["analysis_json"] = json.dumps(out["analysis_json"])
    cols = list(out.keys())
    with connect(path) as c:
        c.execute(f"INSERT INTO ai_outputs ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                  tuple(out.values()))


# ---------------------------------------------------------------- readers
_ENRICHED = """
SELECT i.*,
  CASE
    WHEN EXISTS (SELECT 1 FROM ai_outputs a WHERE a.incident_id=i.incident_id AND a.status='success') THEN 'success'
    WHEN EXISTS (SELECT 1 FROM ai_outputs a WHERE a.incident_id=i.incident_id AND a.status='fallback') THEN 'fallback'
    WHEN EXISTS (SELECT 1 FROM ai_outputs a WHERE a.incident_id=i.incident_id AND a.status='failed') THEN 'failed'
  END AS ai_status,
  COALESCE((SELECT n.status FROM notification_log n WHERE n.incident_id=i.incident_id
            ORDER BY n.id DESC LIMIT 1),
           CASE WHEN i.notified=1 THEN 'sent' END) AS notify_status
FROM incidents i
"""


def get_incidents(path: Path = DB_PATH) -> list[dict]:
    return rows(_ENRICHED + " ORDER BY i.risk_score DESC, i.last_seen DESC", path=path)


def get_incident(incident_id: str, path: Path = DB_PATH) -> dict | None:
    r = rows(_ENRICHED + " WHERE i.incident_id=?", (incident_id,), path)
    return r[0] if r else None


def get_alerts(incident_id: str, path: Path = DB_PATH) -> list[dict]:
    return rows("SELECT * FROM alerts WHERE incident_id=? ORDER BY timestamp", (incident_id,), path)


def get_ai_output(incident_id: str, path: Path = DB_PATH) -> dict | None:
    """Best available analysis: latest success/fallback, else the latest failed attempt."""
    r = rows("SELECT * FROM ai_outputs WHERE incident_id=? ORDER BY (status='failed'), id DESC LIMIT 1",
             (incident_id,), path)
    return r[0] if r else None


def get_last_ai_attempt(incident_id: str, path: Path = DB_PATH) -> dict | None:
    r = rows("SELECT * FROM ai_outputs WHERE incident_id=? ORDER BY id DESC LIMIT 1", (incident_id,), path)
    return r[0] if r else None


def get_history(incident_id: str, path: Path = DB_PATH) -> list[dict]:
    return rows("SELECT * FROM status_history WHERE incident_id=? ORDER BY id DESC", (incident_id,), path)


def get_all_history(path: Path = DB_PATH) -> list[dict]:
    return rows("SELECT * FROM status_history ORDER BY id", path=path)


def update_status(incident_id: str, new_status: str, analyst: str, note: str = "",
                  path: Path = DB_PATH) -> None:
    if new_status not in STATUSES:
        raise ValueError(f"Unknown status: {new_status}")
    with connect(path) as c:
        old = c.execute("SELECT status FROM incidents WHERE incident_id=?", (incident_id,)).fetchone()
        if old is None:
            raise KeyError(incident_id)
        c.execute("UPDATE incidents SET status=?, assigned_to=?, analyst_notes=?, updated_at=? WHERE incident_id=?",
                  (new_status, analyst, note, now(), incident_id))
        c.execute("INSERT INTO status_history (incident_id, old_status, new_status, analyst, note, changed_at) "
                  "VALUES (?,?,?,?,?,?)", (incident_id, old["status"], new_status, analyst, note, now()))


def mark_notified(incident_id: str, path: Path = DB_PATH) -> None:
    with connect(path) as c:
        c.execute("UPDATE incidents SET notified=1 WHERE incident_id=?", (incident_id,))


# ---------------------------------------------------------------- notification log
def log_notification_start(incident_id: str, destination: str, path: Path = DB_PATH) -> int:
    with connect(path) as c:
        n = c.execute("SELECT COUNT(*) FROM notification_log WHERE incident_id=?", (incident_id,)).fetchone()[0]
        cur = c.execute("INSERT INTO notification_log (incident_id, destination, status, attempt, created_at) "
                        "VALUES (?,?,?,?,?)", (incident_id, destination, "sending", n + 1, now()))
        return cur.lastrowid


def log_notification_finish(log_id: int, ok: bool, error: str | None = None, path: Path = DB_PATH) -> None:
    with connect(path) as c:
        c.execute("UPDATE notification_log SET status=?, error=?, finished_at=? WHERE id=?",
                  ("sent" if ok else "failed", None if ok else (error or "unknown error")[:500], now(), log_id))


def has_inflight_notification(incident_id: str, seconds: int = 120, path: Path = DB_PATH) -> bool:
    r = rows("SELECT created_at FROM notification_log WHERE incident_id=? AND status='sending' "
             "ORDER BY id DESC LIMIT 1", (incident_id,), path)
    if not r:
        return False
    started = _parse_dt(r[0]["created_at"])
    return bool(started and (datetime.now(timezone.utc) - started).total_seconds() < seconds)


def get_notification_log(incident_id: str | None = None, limit: int = 500, path: Path = DB_PATH) -> list[dict]:
    if incident_id:
        return rows("SELECT * FROM notification_log WHERE incident_id=? ORDER BY id DESC LIMIT ?",
                    (incident_id, limit), path)
    return rows("SELECT * FROM notification_log ORDER BY id DESC LIMIT ?", (limit,), path)


# ---------------------------------------------------------------- S2 engine -> dashboard bridge
ENGINE_REQUIRED = {"incident_id", "source_ip", "target", "event_type", "risk_score"}
_COMPARE = ["title", "event_type", "pattern", "src_ip", "target", "alert_count", "first_seen", "last_seen",
            "risk_score", "severity", "mitre_technique", "data_source", "score_breakdown"]


def _parse_reasons(raw) -> list[str]:
    if raw in (None, ""):
        return []
    try:
        val = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return [str(raw)]
    if isinstance(val, list):
        return [str(x) for x in val if x not in (None, "")]
    if isinstance(val, dict):
        return [f"{k}: {v}" for k, v in val.items()]
    return [str(val)]


def map_engine_row(r: dict) -> dict:
    """Translate one S2 engine row into the dashboard incident layout (tolerates NULLs / odd values)."""
    score = _clamp_score(r.get("risk_score"))
    sev = normalize_severity(r.get("risk_level"))
    if sev == "Unknown":
        sev = _severity_from_score(score)
    event_type = str(r.get("event_type") or "").strip()
    return {
        "incident_id": str(r["incident_id"]).strip(),
        "title": event_type or "Unknown event",
        "event_type": event_type or None,
        "pattern": "; ".join(_parse_reasons(r.get("reasons"))),
        "src_ip": r.get("source_ip") or "-",
        "target": r.get("target") or "-",
        "alert_count": int(r.get("alert_count") or 0),
        "first_seen": _norm_ts(r.get("first_seen")),
        "last_seen": _norm_ts(r.get("last_seen")),
        "risk_score": score,
        "severity": sev,
        "score_breakdown": "{}",
        "mitre_technique": r.get("mitre_tactic") or "-",
        "data_source": "SYNTHETIC" if str(r.get("data_source") or "").upper() == "SYNTHETIC" else "WAZUH",
    }


def map_engine_alert(r: dict) -> dict:
    """Translate one raw-alert row of the real-time engine into the dashboard's alerts layout."""
    return {
        "incident_id": str(r["incident_id"]),
        "timestamp": _norm_ts(r.get("timestamp")) or str(r.get("timestamp")),
        "rule_id": r.get("rule_id"),
        "rule_description": r.get("rule_description"),
        "rule_level": r.get("rule_level"),
        "agent_name": r.get("agent_name"),
        "src_ip": r.get("src_ip"),
        "dst_user": r.get("dst_user"),
        "raw_json": r.get("raw_json"),
        "data_source": "SYNTHETIC" if str(r.get("data_source") or "").upper() == "SYNTHETIC" else "WAZUH",
    }


def _read_engine_alerts(src: sqlite3.Connection, watermark: int) -> tuple[list[dict], int]:
    """New raw alerts (id > watermark) from the real-time engine. Old batch-style engines have no such table."""
    cols = {r[1] for r in src.execute("PRAGMA table_info(alerts)")}
    if not {"id", "incident_id", "timestamp"} <= cols:
        return [], watermark
    top = src.execute("SELECT MAX(id) FROM alerts").fetchone()[0] or 0
    if top < watermark:                                        # the engine database was replaced or reset
        watermark = 0
    found = [dict(r) for r in src.execute("SELECT * FROM alerts WHERE id > ? ORDER BY id LIMIT 20000", (watermark,))]
    return found, watermark


ENGINE_ONLINE_SECONDS = 15           # the engine writes a heartbeat every ~5 s; older than this = not running


def _engine_kv(engine_path: Path) -> dict | None:
    """engine_status key/value pairs, or None when the file/table does not exist (not a real-time engine)."""
    if not Path(engine_path).exists():
        return None
    try:
        conn = sqlite3.connect(f"{Path(engine_path).resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        return {k: v for k, v in conn.execute("SELECT key, value FROM engine_status")}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _age(value) -> float | None:
    dt = _parse_dt(value)
    return max(0.0, (datetime.now(timezone.utc) - dt).total_seconds()) if dt else None


def engine_live_status(engine_path: Path | None = None) -> dict:
    """Is the real-time engine running, and when did the last Wazuh alert arrive? (read-only, cheap)"""
    kv = _engine_kv(Path(engine_path or ENGINE_DB_PATH))
    out = {"available": kv is not None, "running": False, "heartbeat_age": None, "last_alert_at": None,
           "last_alert_age": None, "last_alert_src": None, "received": 0, "accepted": 0, "duplicate": 0,
           "ignored": 0, "rejected": 0, "data_version": None, "last_error": None}
    if not kv:
        return out
    hb = _age(kv.get("heartbeat_at"))
    out.update(heartbeat_age=hb, running=hb is not None and hb <= ENGINE_ONLINE_SECONDS,
               last_alert_at=kv.get("last_alert_at"), last_alert_age=_age(kv.get("last_alert_at")),
               last_alert_src=kv.get("last_alert_src"), data_version=kv.get("data_version"),
               last_error=kv.get("last_error"))
    for name in ("received", "accepted", "duplicate", "ignored", "rejected"):
        try:
            out[name] = int(kv.get(f"alerts_{name}") or 0)
        except ValueError:
            pass
    return out


def engine_signature(engine_path: Path | None = None) -> tuple:
    """Changes whenever the engine stored a new/updated alert OR went online/offline. The dashboard polls it."""
    kv = _engine_kv(Path(engine_path or ENGINE_DB_PATH))
    if kv is None:
        return ("none",)
    hb = _age(kv.get("heartbeat_at"))
    return (kv.get("data_version"), hb is not None and hb <= ENGINE_ONLINE_SECONDS)


def log_sync(res: dict, path: Path = DB_PATH) -> None:
    with connect(path) as c:
        c.execute("INSERT INTO sync_log (source, status, stage, inserted, updated, total, error, created_at) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (res.get("source"), "ok" if res.get("ok") else "error", res.get("stage"),
                   res.get("inserted", 0), res.get("updated", 0), res.get("total", 0), res.get("error"), now()))


def get_sync_log(limit: int = 20, path: Path = DB_PATH) -> list[dict]:
    try:
        return rows("SELECT * FROM sync_log ORDER BY id DESC LIMIT ?", (limit,), path)
    except sqlite3.Error:
        return []


def sync_from_engine_detailed(engine_path: Path | None = None, path: Path = DB_PATH) -> dict:
    """Copy incidents from the engine DB into the dashboard DB.

    - Idempotent: the same incident is never duplicated; unchanged rows are not rewritten.
    - Engine-owned fields refresh; analyst fields (status/notes/assignee/notified) are preserved.
    - Failures are reported with the stage that failed (open | schema | read | write), never hidden.
    """
    engine_path = Path(engine_path or ENGINE_DB_PATH)
    res = {"ok": True, "stage": None, "error": None, "inserted": 0, "updated": 0, "total": 0,
           "source": str(engine_path), "missing": False, "alerts_inserted": 0}
    if not engine_path.exists():
        res.update(ok=False, stage="open", missing=True, error=f"Engine database not found: {engine_path}")
        return res                                   # not an error worth logging: nothing configured yet

    engine_rows: list[dict] = []
    engine_alerts: list[dict] = []
    try:
        watermark = int(get_setting("engine_alert_watermark", "0", path) or 0)
    except (TypeError, ValueError):
        watermark = 0
    try:
        src = sqlite3.connect(f"{engine_path.resolve().as_uri()}?mode=ro", uri=True, timeout=15)
        src.isolation_level = None                       # explicit BEGIN below: incidents and alerts from ONE snapshot
    except sqlite3.Error as e:
        res.update(ok=False, stage="open", error=f"Cannot open engine database: {e}")
    else:
        src.row_factory = sqlite3.Row
        try:
            cols = {r[1] for r in src.execute("PRAGMA table_info(incidents)")}
            if not cols:
                res.update(ok=False, stage="schema", error="Engine database has no 'incidents' table")
            elif ENGINE_REQUIRED - cols:
                res.update(ok=False, stage="schema",
                           error=f"Engine 'incidents' table is missing columns {sorted(ENGINE_REQUIRED - cols)}")
            else:
                src.execute("BEGIN")
                engine_rows = [dict(r) for r in src.execute("SELECT * FROM incidents")]
                engine_alerts, watermark = _read_engine_alerts(src, watermark)
                src.execute("COMMIT")
        except sqlite3.Error as e:
            res.update(ok=False, stage="read", error=f"Cannot read engine incidents: {e}")
        finally:
            src.close()

    if res["ok"]:
        res["total"] = len(engine_rows)
        try:
            with connect(path) as c:
                existing = {r["incident_id"]: dict(r) for r in c.execute("SELECT * FROM incidents")}
                for raw in engine_rows:
                    if raw.get("incident_id") in (None, ""):
                        continue
                    m = map_engine_row(raw)
                    old = existing.get(m["incident_id"])
                    if old is None:
                        cols = list(m) + ["updated_at"]
                        c.execute(f"INSERT INTO incidents ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                                  tuple(m.values()) + (now(),))
                        res["inserted"] += 1
                    elif any(old.get(k) != m[k] for k in _COMPARE):
                        sets = ", ".join(f"{k}=?" for k in _COMPARE)
                        c.execute(f"UPDATE incidents SET {sets}, updated_at=? WHERE incident_id=?",
                                  tuple(m[k] for k in _COMPARE) + (now(), m["incident_id"]))
                        res["updated"] += 1
            if engine_alerts:
                mapped = [map_engine_alert(a) for a in engine_alerts if a.get("incident_id")]
                res["alerts_inserted"] = insert_alerts(mapped, path) if mapped else 0
                set_setting("engine_alert_watermark", str(max(a["id"] for a in engine_alerts)), path)
            elif watermark == 0 and get_setting("engine_alert_watermark", "0", path) != "0":
                set_setting("engine_alert_watermark", "0", path)      # engine file was reset: start over
        except sqlite3.Error as e:
            res.update(ok=False, stage="write", error=f"Cannot write to dashboard database: {e}",
                       inserted=0, updated=0, alerts_inserted=0)

    # record real events only (changes or errors), and don't repeat an identical consecutive error
    if res["inserted"] or res["updated"] or res["alerts_inserted"] or not res["ok"]:
        last = get_sync_log(1, path)
        same_error = (last and last[0]["status"] == "error" and not res["ok"]
                      and last[0]["stage"] == res["stage"] and last[0]["error"] == res["error"])
        if not same_error:
            try:
                log_sync(res, path)
            except sqlite3.Error:
                pass
    return res


def sync_from_engine(engine_path: Path | None = None, path: Path = DB_PATH) -> int:
    """Backward-compatible wrapper: returns the number of engine incidents seen (0 on failure)."""
    res = sync_from_engine_detailed(engine_path, path)
    return res["total"] if res["ok"] else 0


def delete_synthetic(path: Path = DB_PATH) -> None:
    """Remove all SYNTHETIC demo rows (incidents, alerts, AI outputs, history, notification log)."""
    with connect(path) as c:
        ids = "(SELECT incident_id FROM incidents WHERE data_source='SYNTHETIC')"
        for t in ("alerts", "ai_outputs", "status_history", "notification_log"):
            c.execute(f"DELETE FROM {t} WHERE incident_id IN {ids}")
        c.execute("DELETE FROM incidents WHERE data_source='SYNTHETIC'")
