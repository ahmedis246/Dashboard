"""End-to-end integration checks across S1 -> S2 -> S3 -> S4.

Run:  python -m soc.integration_check

Two views:
- health_report(): component states (Connected / Disconnected / Configured but not tested / Error / Not configured).
  "Connected" is only reported after a real check or a successful stored test - never just because settings exist.
- run_checks(): data-quality checks (PASS / WARN / FAIL) on the dashboard database.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from soc import ai_assistant, db
from soc import telegram_notifier as tg

CONNECTED, DISCONNECTED = "Connected", "Disconnected"
UNTESTED, ERROR, NOT_CONFIGURED = "Configured but not tested", "Error", "Not configured"

REQUIRED_COLUMNS = {
    "incidents": {"incident_id", "title", "risk_score", "severity", "alert_count", "status", "data_source"},
    "alerts": {"incident_id", "timestamp", "rule_id", "src_ip", "data_source"},
    "ai_outputs": {"incident_id", "summary", "suggested_steps", "is_fallback", "status"},
    "notification_log": {"incident_id", "status", "attempt", "created_at"},
}


def _item(component: str, state: str, detail: str) -> dict:
    return {"component": component, "state": state, "detail": detail}


def _schema_problems(path: Path) -> list[str]:
    problems = []
    with closing(sqlite3.connect(path)) as c:
        for table, cols in REQUIRED_COLUMNS.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if not have:
                problems.append(f"table {table} missing")
            elif cols - have:
                problems.append(f"{table}: missing {sorted(cols - have)}")
    return problems


def health_report(path: Path = db.DB_PATH, engine_path: Path | None = None) -> list[dict]:
    engine_path = Path(engine_path or db.ENGINE_DB_PATH)
    out: list[dict] = []

    # --- dashboard DB
    if not Path(path).exists():
        out.append(_item("Dashboard database", NOT_CONFIGURED, f"{path} not found"))
        return out
    ok, detail = db.integrity_check(path)
    problems = _schema_problems(path) if ok else []
    if not ok:
        out.append(_item("Dashboard database", ERROR, f"integrity_check failed: {detail}"))
    elif problems:
        out.append(_item("Dashboard database", ERROR, "; ".join(problems)))
    else:
        out.append(_item("Dashboard database", CONNECTED, f"{path.name}: integrity ok, schema ok"))
    incs = db.get_incidents(path) if ok else []

    # --- S1: evidence of real data flow (the dashboard does not poll Wazuh itself)
    real = [i for i in incs if i["data_source"] != "SYNTHETIC"]
    if real:
        last = max((i["last_seen"] or "" for i in real), default="")
        out.append(_item("S1 · Wazuh data flow", CONNECTED,
                         f"{len(real)} incidents from real source data (latest event {last or 'N/A'} UTC). "
                         "Inferred from stored data; the dashboard has no direct Wazuh connection."))
    else:
        out.append(_item("S1 · Wazuh data flow", NOT_CONFIGURED, "No real (non-SYNTHETIC) incidents received yet"))

    # --- S1 -> S2: live alert feed (the real-time engine writes its own heartbeat; nothing here is guessed)
    lv = db.engine_live_status(engine_path)
    if not lv["available"]:
        out.append(_item("Live alert feed (Wazuh to Engine)", NOT_CONFIGURED,
                         "Real-time engine not detected (start engine/run_engine.py)"))
    elif not lv["running"]:
        age = lv["heartbeat_age"]
        out.append(_item("Live alert feed (Wazuh to Engine)", DISCONNECTED,
                         "Engine is not running"
                         + (f" (last heartbeat {int(age)} s ago)" if age is not None else "") + "; stored data only"))
    elif not lv["last_alert_at"]:
        out.append(_item("Live alert feed (Wazuh to Engine)", UNTESTED,
                         "Engine online, waiting for the first Wazuh alert"))
    else:
        out.append(_item("Live alert feed (Wazuh to Engine)", CONNECTED,
                         f"engine online · {lv['accepted']} alerts accepted · last one {int(lv['last_alert_age'])} s ago"
                         f" ({lv['last_alert_src'] or 'n/a'}) · {lv['rejected']} rejected"))

    # --- S2: engine database
    if not engine_path.exists():
        out.append(_item("S2 · Engine database", NOT_CONFIGURED, f"{engine_path} not found"))
    else:
        try:
            with closing(sqlite3.connect(f"{engine_path.resolve().as_uri()}?mode=ro", uri=True)) as c:
                cols = {r[1] for r in c.execute("PRAGMA table_info(incidents)")}
                n = c.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] if cols else 0
            if not cols:
                out.append(_item("S2 · Engine database", ERROR, "table 'incidents' not found"))
            elif db.ENGINE_REQUIRED - cols:
                out.append(_item("S2 · Engine database", ERROR, f"missing columns {sorted(db.ENGINE_REQUIRED - cols)}"))
            else:
                mt = datetime.fromtimestamp(engine_path.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                out.append(_item("S2 · Engine database", CONNECTED, f"{n} incidents, file updated {mt} UTC"))
        except sqlite3.Error as e:
            out.append(_item("S2 · Engine database", ERROR, str(e)))

    # --- sync
    log = db.get_sync_log(1, path)
    if log and log[0]["status"] == "error":
        out.append(_item("Incident sync", ERROR, f"stage '{log[0]['stage']}': {log[0]['error']} ({log[0]['created_at']} UTC)"))
    elif log:
        last_ok = next((r for r in db.get_sync_log(50, path) if r["status"] == "ok"), None)
        out.append(_item("Incident sync", CONNECTED,
                         f"last import {last_ok['created_at']} UTC: +{last_ok['inserted']} new, {last_ok['updated']} updated"))
    elif engine_path.exists():
        out.append(_item("Incident sync", UNTESTED, "No import recorded yet (engine data already identical or not synced)"))
    else:
        out.append(_item("Incident sync", NOT_CONFIGURED, "No engine database to import from"))

    # --- S3 AI / Telegram (state comes from a stored real test)
    ai = ai_assistant.status(path)
    out.append(_item("S3 · AI service", ai["state"], f"{ai['provider']} / {ai['model']} · key {ai['key_masked']} · {ai['reason']}"))

    token, chat = tg._creds()
    t = tg.last_test(path)
    if not tg.is_enabled(path):
        state, why = DISCONNECTED, "Notifications are switched off in settings"
    elif not (token and chat):
        state, why = NOT_CONFIGURED, "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set"
    elif not t or not t.get("message"):
        state, why = UNTESTED, "Run the connection test"
    else:
        state, why = (CONNECTED if t["ok"] else ERROR), f"{t['message']} ({t['at']} UTC)"
    out.append(_item("Telegram", state, why))

    # --- freshness
    if incs:
        newest = max((i["updated_at"] or "" for i in incs), default="")
        out.append(_item("Latest data", CONNECTED, f"{len(incs)} incidents, newest update {newest or 'N/A'} UTC"))
    else:
        out.append(_item("Latest data", NOT_CONFIGURED, "The database has no incidents yet"))
    return out


def run_checks(path: Path = db.DB_PATH) -> list[tuple[str, str, str]]:
    """Returns list of (check, status PASS/WARN/FAIL, detail)."""
    out: list[tuple[str, str, str]] = []
    if not Path(path).exists():
        return [("Database file", "FAIL", f"{path} not found. Run the S2 engine import or the seed.")]
    out.append(("Database file", "PASS", str(path)))
    ok, detail = db.integrity_check(path)
    out.append(("SQLite integrity_check", "PASS" if ok else "FAIL", detail))
    problems = _schema_problems(path)
    out.append(("Schema", "FAIL" if problems else "PASS", "; ".join(problems) or "all required columns present"))
    if problems:
        return out

    incs = db.get_incidents(path)
    out.append(("incidents stored", "PASS" if incs else "WARN", f"{len(incs)} incidents"))
    bad = [i["incident_id"] for i in incs if not 0 <= i["risk_score"] <= 100]
    out.append(("Risk scores in 0-100", "FAIL" if bad else "PASS", ", ".join(bad) or "ok"))
    unknown = [i["incident_id"] for i in incs if db.normalize_severity(i["severity"]) == "Unknown"]
    out.append(("Known severity values", "WARN" if unknown else "PASS", ", ".join(unknown) or "ok"))
    mismatched = [i["incident_id"] for i in incs
                  if i["data_source"] == "SYNTHETIC" and len(db.get_alerts(i["incident_id"], path)) != i["alert_count"]]
    out.append(("Alert counts match alerts (synthetic)", "WARN" if mismatched else "PASS", ", ".join(mismatched) or "ok"))
    no_ai = [i["incident_id"] for i in incs if i["ai_status"] is None]
    out.append(("AI summaries", "WARN" if no_ai else "PASS",
                f"not analysed: {', '.join(no_ai[:8])}{'…' if len(no_ai) > 8 else ''}" if no_ai else "every incident has a summary"))
    synthetic = sum(1 for i in incs if i["data_source"] == "SYNTHETIC")
    out.append(("Real Wazuh data", "WARN" if synthetic == len(incs) else "PASS",
                f"{synthetic}/{len(incs)} incidents are SYNTHETIC"))
    q = sum(1 for i in incs if tg.qualifies(i, path=path))
    out.append(("Telegram configured", "PASS" if tg.configured() else "WARN", f"{q} incidents qualify for notification"))
    return out


if __name__ == "__main__":
    for item in health_report():
        print(f"[{item['state']:26}] {item['component']:24} {item['detail']}")
    print()
    for name, status, detail in run_checks():
        print(f"[{status:4}] {name:36} {detail}")
