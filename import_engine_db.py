import sqlite3
from pathlib import Path

from soc import db


PROJECT_DIR = Path(__file__).resolve().parent
SOURCE_DB = PROJECT_DIR / "data" / "soc_incidents.db"


def normalize_severity(value):
    value = str(value or "Medium").strip().lower()

    mapping = {
        "critical": "Critical",
        "high": "High",
        "medium": "Medium",
        "moderate": "Medium",
        "low": "Low",
    }

    return mapping.get(value, "Medium")


def safe_int(value, default=0):
    try:
        return int(float(value or default))
    except (ValueError, TypeError):
        return default


def main():
    if not SOURCE_DB.exists():
        print(f"ERROR: Database not found: {SOURCE_DB}")
        return

    db.init_db()

    with sqlite3.connect(SOURCE_DB) as conn:
        conn.row_factory = sqlite3.Row

        rows = conn.execute(
            "SELECT * FROM incidents"
        ).fetchall()

    imported = 0
    skipped = 0

    for row in rows:
        source = dict(row)

        incident_id = source.get("incident_id")

        if not incident_id:
            skipped += 1
            continue

        reasons = source.get("reasons") or ""
        event_type = source.get("event_type") or "Engine Incident"

        incident = {
            "incident_id": str(incident_id),
            "title": str(event_type),
            "pattern": str(reasons or event_type),
            "src_ip": str(source.get("source_ip") or ""),
            "target": str(source.get("target") or ""),
            "alert_count": safe_int(source.get("alert_count")),
            "first_seen": str(
                source.get("first_seen")
                or source.get("created_at")
                or ""
            ),
            "last_seen": str(
                source.get("last_seen")
                or source.get("created_at")
                or ""
            ),
            "risk_score": safe_int(source.get("risk_score")),
            "severity": normalize_severity(source.get("risk_level")),
            "score_breakdown": str(reasons),
            "mitre_technique": str(source.get("mitre_tactic") or ""),
            "status": "New",
            "data_source": "ENGINE_DB",
        }

        try:
            db.upsert_incident(incident)
            imported += 1
            print(f"IMPORTED: {incident_id}")

        except Exception as error:
            skipped += 1
            print(f"ERROR importing {incident_id}: {error}")

    print("\n========== IMPORT SUMMARY ==========")
    print(f"Incidents imported: {imported}")
    print(f"Incidents skipped: {skipped}")
    print(f"Source database: {SOURCE_DB}")
    print(f"Dashboard database: {db.DB_PATH}")
    print("====================================")


if __name__ == "__main__":
    main()