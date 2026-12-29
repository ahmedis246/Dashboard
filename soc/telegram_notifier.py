"""Telegram notifications for incidents that meet the severity threshold.
Notification only: it never blocks, contains or fixes anything.

Secrets: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID come from the environment, .env or st.secrets
(see soc/config.py). They are never written to logs, the database or error messages.

Run:  python -m soc.telegram_notifier          (send for all qualifying, un-notified incidents)
      python -m soc.telegram_notifier --test   (verify token + chat and send one test message)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import requests

from soc import config, db

SEVERITY_RANK = db.SEVERITY_RANK
API = "https://api.telegram.org"
TIMEOUT = 10
HEADLINES = {
    "Critical": "🔴 CRITICAL SECURITY INCIDENT",
    "High": "🟠 High-risk incident",
    "Medium": "🟡 Medium-risk incident",
    "Low": "🟢 Low-risk incident",
}


# ------------------------------------------------------------------ configuration
def _creds() -> tuple[str, str]:
    return config.get("TELEGRAM_BOT_TOKEN"), config.get("TELEGRAM_CHAT_ID")


def configured() -> bool:
    token, chat = _creds()
    return bool(token and chat)


def is_enabled(path: Path = db.DB_PATH) -> bool:
    return db.get_setting("notify_enabled", "1", path) == "1"


def set_enabled(value: bool, path: Path = db.DB_PATH) -> None:
    db.set_setting("notify_enabled", "1" if value else "0", path)


def dedupe_enabled(path: Path = db.DB_PATH) -> bool:
    """When on (default) an incident that was already notified is never sent again automatically."""
    return db.get_setting("notify_dedupe", "1", path) == "1"


def threshold(path: Path = db.DB_PATH) -> str:
    v = db.get_setting("notify_min_severity", None, path) or config.get("NOTIFY_MIN_SEVERITY") or "High"
    n = db.normalize_severity(v)
    return n if n != "Unknown" else "High"


def qualifies(incident: dict, min_sev: str | None = None, path: Path = db.DB_PATH) -> bool:
    """True when the incident severity is >= the minimum. Unknown severities never qualify."""
    sev = db.normalize_severity(incident.get("severity"))
    if sev == "Unknown":
        return False
    need = db.normalize_severity(min_sev) if min_sev else threshold(path)
    if need == "Unknown":
        need = "High"
    return SEVERITY_RANK[sev] >= SEVERITY_RANK[need]


# ------------------------------------------------------------------ message
def _clean(text, limit: int) -> str:
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", " ", str(text or "")).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def format_message(inc: dict, ai: dict | None = None) -> str:
    sev = db.normalize_severity(inc.get("severity"))
    synthetic = " [SYNTHETIC]" if inc.get("data_source") == "SYNTHETIC" else ""
    itype = inc.get("event_type") or inc.get("title") or inc.get("mitre_technique") or "N/A"
    summary = (ai or {}).get("summary") or inc.get("pattern") or ""
    advice = "Analyst review required."
    if ai and ai.get("analysis_json"):
        try:
            recs = json.loads(ai["analysis_json"]).get("recommendations") or []
            if recs:
                advice = f"Next: {_clean(recs[0], 160)}"
        except (ValueError, AttributeError):
            pass
    lines = [
        f"🛡 SOC Dashboard{synthetic}",
        HEADLINES.get(sev, "⚪ Security incident"),
        "",
        f"ID: {_clean(inc.get('incident_id'), 40)}",
        f"Type: {_clean(itype, 120)}",
        f"Severity: {sev} · Risk {inc.get('risk_score', 'N/A')}/100",
        f"Detected: {_clean(inc.get('first_seen') or inc.get('last_seen') or 'N/A', 30)} UTC",
        f"Status: {_clean(inc.get('status') or 'New', 30)}",
        f"Source: {_clean(inc.get('src_ip') or '-', 60)} → {_clean(inc.get('target') or '-', 60)}",
        f"Alerts: {inc.get('alert_count', 'N/A')}",
    ]
    if summary:
        lines += ["", f"Summary: {_clean(summary, 240)}"]
    lines += ["", advice]
    return "\n".join(lines)[:4000]


# ------------------------------------------------------------------ transport
def _api(method: str, payload: dict | None = None, use_get: bool = False) -> tuple[bool, dict, str]:
    token, _ = _creds()
    url = f"{API}/bot{token}/{method}"
    try:
        r = (requests.get(url, params=payload, timeout=TIMEOUT) if use_get
             else requests.post(url, json=payload, timeout=TIMEOUT))
    except requests.RequestException as e:
        return False, {}, config.redact(f"Network error ({type(e).__name__}): {e}", token)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.ok and isinstance(data, dict) and data.get("ok") is True:
        return True, data, "ok"
    desc = data.get("description") if isinstance(data, dict) else None
    return False, data if isinstance(data, dict) else {}, config.redact(
        f"Telegram API error {r.status_code}: {desc or str(r.text)[:200]}", token)


def send(text: str) -> tuple[bool, str]:
    token, chat = _creds()
    if not token or not chat:
        return False, "Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env)"
    ok, _, msg = _api("sendMessage", {"chat_id": chat, "text": text})
    return ok, "sent" if ok else msg


def check_token() -> tuple[bool, str]:
    token, _ = _creds()
    if not token:
        return False, "TELEGRAM_BOT_TOKEN is not set"
    ok, data, msg = _api("getMe", use_get=True)
    if ok:
        return True, f"Bot reachable: @{data.get('result', {}).get('username', '?')}"
    return False, msg


def check_chat() -> tuple[bool, str]:
    _, chat = _creds()
    if not chat:
        return False, "TELEGRAM_CHAT_ID is not set"
    ok, data, msg = _api("getChat", {"chat_id": chat}, use_get=True)
    if ok:
        r = data.get("result", {})
        return True, f"Chat reachable: {r.get('title') or r.get('username') or r.get('first_name') or r.get('id')}"
    return False, msg


def record_test(ok: bool, message: str, path: Path = db.DB_PATH) -> None:
    db.set_setting("tg_last_test", json.dumps({"ok": ok, "message": message, "at": db.now()}), path)


def last_test(path: Path = db.DB_PATH) -> dict | None:
    raw = db.get_setting("tg_last_test", None, path)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def clear_test(path: Path = db.DB_PATH) -> None:
    db.set_setting("tg_last_test", "", path)


def test_connection(path: Path = db.DB_PATH) -> tuple[bool, str]:
    """Verify the token (getMe) and that the chat is reachable (getChat). Result is remembered so the
    Integration page only says 'Connected' after a real, successful test. Sends no message."""
    ok, msg = check_token()
    if ok:
        ok2, msg2 = check_chat()
        ok, msg = ok2, f"{msg}; {msg2}"
    record_test(ok, msg, path)
    return ok, msg


# ------------------------------------------------------------------ incident notifications
def _destination() -> str:
    _, chat = _creds()
    return "telegram:" + config.mask(chat)


def send_incident(inc: dict, path: Path = db.DB_PATH) -> tuple[bool, str]:
    """Send one incident, recording sending -> sent/failed in notification_log.
    The incident is marked notified only after Telegram confirms (ok=true)."""
    log_id = db.log_notification_start(inc["incident_id"], _destination(), path)
    try:
        ai = db.get_ai_output(inc["incident_id"], path)
        ai = ai if ai and ai.get("status") in ("success", "fallback") else None
        ok, msg = send(format_message(inc, ai))
    except Exception as e:                                # never let one failure break the dashboard
        token, _ = _creds()
        ok, msg = False, config.redact(f"{type(e).__name__}: {e}", token)
    db.log_notification_finish(log_id, ok, None if ok else msg, path)
    if ok:
        db.mark_notified(inc["incident_id"], path)
    return ok, msg


def notify_pending(path: Path = db.DB_PATH) -> list[tuple[str, bool, str]]:
    """Notify every qualifying incident that has not been notified (failed ones are retried)."""
    if not is_enabled(path):
        return []
    if not configured():
        return [("-", False, "Telegram not configured (set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID)")]
    results = []
    for inc in db.get_incidents(path):
        if not qualifies(inc, path=path):
            continue
        if inc["notified"] and dedupe_enabled(path):
            continue
        if db.has_inflight_notification(inc["incident_id"], path=path):
            continue
        ok, msg = send_incident(inc, path)
        results.append((inc["incident_id"], ok, msg))
    return results


if __name__ == "__main__":
    if "--test" in sys.argv:
        print(test_connection())
        print(send("✅ SOC Dashboard test message."))
    else:
        for r in notify_pending():
            print(r)
