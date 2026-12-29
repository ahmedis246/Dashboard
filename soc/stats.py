"""Pure-pandas statistics and filters for the dashboard (no Streamlit, fully unit-testable)."""
from __future__ import annotations

import pandas as pd

from soc import db

SEV_ORDER = ["Critical", "High", "Medium", "Low", "Unknown"]
OPEN_STATUSES = ["New", "Investigating", "Escalated"]
NOTIFY_LABELS = {"sent": "Sent", "failed": "Failed", "sending": "Sending"}
AI_LABELS = {"success": "Analyzed", "fallback": "Template", "failed": "Failed"}
COLUMNS = ["incident_id", "title", "event_type", "pattern", "src_ip", "target", "alert_count", "first_seen",
           "last_seen", "risk_score", "severity", "mitre_technique", "status", "analyst_notes", "assigned_to",
           "notified", "data_source", "updated_at", "ai_status", "notify_status"]


def to_df(incidents: list[dict]) -> pd.DataFrame:
    """Incident dicts -> a normalised DataFrame. Works for an empty list and for missing columns."""
    df = pd.DataFrame(incidents) if incidents else pd.DataFrame(columns=COLUMNS)
    for c in COLUMNS:
        if c not in df.columns:
            df[c] = None
    df = df.copy()
    df["severity"] = df["severity"].map(db.normalize_severity)
    df["status"] = df["status"].where(df["status"].isin(db.STATUSES), "New")
    df["risk_score"] = pd.to_numeric(df["risk_score"], errors="coerce").fillna(0).astype(int)
    df["alert_count"] = pd.to_numeric(df["alert_count"], errors="coerce").fillna(0).astype(int)
    df["notified"] = pd.to_numeric(df["notified"], errors="coerce").fillna(0).astype(int)
    df["detected_at"] = pd.to_datetime(df["first_seen"].fillna(df["last_seen"]), errors="coerce", utc=True)
    typ = df["event_type"].where(df["event_type"].notna() & (df["event_type"] != ""), df["mitre_technique"])
    df["type"] = typ.where(typ.notna() & (typ != ""), "N/A")
    df["source"] = df["data_source"].fillna("N/A")
    df["assignee"] = df["assigned_to"].where(df["assigned_to"].notna() & (df["assigned_to"] != ""), "N/A")
    df["notify_state"] = df["notify_status"].map(NOTIFY_LABELS).fillna("Not attempted")
    df["ai_state"] = df["ai_status"].map(AI_LABELS).fillna("Not analyzed")
    return df.reset_index(drop=True)


def severity_counts(df: pd.DataFrame) -> pd.Series:
    return df["severity"].value_counts().reindex(SEV_ORDER).fillna(0).astype(int)


def kpis(df: pd.DataFrame, notif_log: list[dict] | None = None) -> dict:
    sev = severity_counts(df)
    status = df["status"].value_counts()
    notif = pd.DataFrame(notif_log or [], columns=["status"])["status"].value_counts()
    k = {
        "total": int(len(df)),
        "raw_alerts": int(df["alert_count"].sum()),
        "avg_risk": float(df["risk_score"].mean()) if len(df) else 0.0,
        "critical": int(sev["Critical"]), "high": int(sev["High"]),
        "medium": int(sev["Medium"]), "low": int(sev["Low"]), "unknown": int(sev["Unknown"]),
        "open": int(df["status"].isin(OPEN_STATUSES).sum()),
        "new": int(status.get("New", 0)), "investigating": int(status.get("Investigating", 0)),
        "escalated": int(status.get("Escalated", 0)), "resolved": int(status.get("Resolved", 0)),
        "false_positive": int(status.get("False Positive", 0)),
        "notif_sent": int(notif.get("sent", 0)), "notif_failed": int(notif.get("failed", 0)),
        "ai_analyzed": int(df["ai_state"].isin(["Analyzed", "Template"]).sum()),
        "ai_failed": int((df["ai_state"] == "Failed").sum()),
    }
    k["ai_pending"] = k["total"] - k["ai_analyzed"]
    return k


def daily_counts(df: pd.DataFrame, days: int | None = None) -> pd.DataFrame:
    """Incidents detected per calendar day (UTC), zero-filled between first and last day."""
    d = df.dropna(subset=["detected_at"])
    if d.empty:
        return pd.DataFrame({"date": [], "incidents": []})
    s = d.groupby(d["detected_at"].dt.date).size()
    idx = pd.date_range(s.index.min(), s.index.max(), freq="D").date
    s = s.reindex(idx, fill_value=0)
    if days:
        s = s.iloc[-days:]
    return pd.DataFrame({"date": list(s.index), "incidents": s.values})


def type_counts(df: pd.DataFrame, top: int = 10) -> pd.DataFrame:
    s = df["type"].value_counts().head(top)
    return pd.DataFrame({"type": list(s.index), "incidents": s.values})


def detected_vs_resolved(df: pd.DataFrame, history: list[dict] | None = None) -> pd.DataFrame:
    det = daily_counts(df).rename(columns={"incidents": "detected"})
    h = pd.DataFrame(history or [], columns=["new_status", "changed_at"])
    h = h[h["new_status"] == "Resolved"]
    if h.empty:
        res = pd.DataFrame({"date": [], "resolved": []})
    else:
        ts = pd.to_datetime(h["changed_at"], errors="coerce", utc=True).dropna()
        s = ts.groupby(ts.dt.date).size()
        res = pd.DataFrame({"date": list(s.index), "resolved": s.values})
    out = det.merge(res, on="date", how="outer").fillna(0).sort_values("date")
    for c in ("detected", "resolved"):
        out[c] = out[c].astype(int) if c in out else 0
    return out.reset_index(drop=True)


def notification_outcomes(notif_log: list[dict] | None) -> pd.DataFrame:
    n = pd.DataFrame(notif_log or [], columns=["status"])["status"].value_counts()
    return pd.DataFrame({"result": ["Sent", "Failed"], "count": [int(n.get("sent", 0)), int(n.get("failed", 0))]})


def apply_filters(df: pd.DataFrame, *, severities=None, statuses=None, types=None, sources=None,
                  date_from=None, date_to=None, notify=None, ai=None, query: str = "") -> pd.DataFrame:
    """Combine all filters with AND. An empty/None list means 'no restriction'. `query` is a
    case-insensitive substring search over id, title, type, IPs, target, MITRE and engine reasons."""
    m = pd.Series(True, index=df.index)
    if severities:
        m &= df["severity"].isin(severities)
    if statuses:
        m &= df["status"].isin(statuses)
    if types:
        m &= df["type"].isin(types)
    if sources:
        m &= df["source"].isin(sources)
    if date_from is not None:
        m &= df["detected_at"] >= pd.Timestamp(date_from, tz="UTC")
    if date_to is not None:
        m &= df["detected_at"] < pd.Timestamp(date_to, tz="UTC") + pd.Timedelta(days=1)
    if notify and notify != "All":
        m &= df["notify_state"] == notify
    if ai and ai != "All":
        m &= df["ai_state"] == ai
    q = (query or "").strip().lower()
    if q:
        hay = pd.Series("", index=df.index)
        for col in ("incident_id", "title", "type", "src_ip", "target", "mitre_technique", "pattern"):
            hay = hay + " " + df[col].fillna("").astype(str)
        hay = hay.str.lower()
        m &= hay.str.contains(q, regex=False)
    return df[m]
