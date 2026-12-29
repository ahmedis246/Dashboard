"""Generate LABELLED SYNTHETIC data so the dashboard works before S1/S2/S3 deliver.
Every row is tagged data_source='SYNTHETIC' and must never be presented as real Wazuh telemetry.

Run:  python -m soc.seed_synthetic

Non-destructive: it only replaces previous SYNTHETIC rows (after taking a backup). Real incidents,
analyst edits and the notification log are never touched.
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

from soc import db

random.seed(42)

SCENARIOS = [
    # title, pattern, rule_id, level, mitre, count, user, score parts
    ("SSH brute force against lab Ubuntu VM", "Repeated SSH authentication failures", "5710", 10,
     "T1110.001 Password Guessing", 214, "root", {"volume": 35, "rule_level": 25, "privileged_target": 15, "burst_rate": 12}),
    ("SSH success after many failures", "Successful login after brute force", "5715", 12,
     "T1078 Valid Accounts", 37, "admin", {"volume": 15, "rule_level": 30, "success_after_fail": 35, "privileged_target": 12}),
    ("Sudo privilege escalation attempt", "Failed sudo by non-admin user", "5401", 8,
     "T1548.003 Sudo Abuse", 12, "student", {"volume": 8, "rule_level": 20, "privileged_target": 15, "burst_rate": 5}),
    ("Port scan from Kali host", "Multiple connection attempts to closed ports", "40101", 7,
     "T1046 Network Service Discovery", 96, "-", {"volume": 25, "rule_level": 18, "burst_rate": 10}),
    ("Invalid user enumeration via SSH", "Login attempts with non-existent users", "5712", 6,
     "T1087 Account Discovery", 58, "invalid", {"volume": 20, "rule_level": 15, "burst_rate": 6}),
    ("Web directory brute force", "Many 404 responses from one source", "31151", 6,
     "T1595.003 Wordlist Scanning", 143, "-", {"volume": 30, "rule_level": 12}),
    ("New user account created", "useradd executed on endpoint", "5902", 5,
     "T1136 Create Account", 1, "backup2", {"rule_level": 15, "privileged_target": 10}),
    ("File integrity change in /etc", "Syscheck: /etc/passwd modified", "550", 7,
     "T1098 Account Manipulation", 3, "root", {"volume": 2, "rule_level": 18, "privileged_target": 15}),
    ("Single SSH failure", "One failed SSH login", "5716", 3,
     "T1110 Brute Force", 2, "engy", {"volume": 1, "rule_level": 8}),
]


def severity(score: int) -> str:
    if score >= 80:
        return "Critical"
    if score >= 60:
        return "High"
    if score >= 35:
        return "Medium"
    return "Low"


def main() -> None:
    db.init_db()
    db.backup_db(db.DB_PATH, tag="pre-seed")
    db.delete_synthetic()          # replace only previous demo rows; never delete the database file
    base = datetime.now(timezone.utc) - timedelta(hours=36)
    statuses = ["New", "New", "Investigating", "Escalated", "New", "Resolved", "Investigating", "New", "False Positive"]

    for i, (title, pattern, rule, lvl, mitre, count, user, parts) in enumerate(SCENARIOS):
        inc_id = f"INC-{1001 + i}"
        existing = db.get_incident(inc_id)
        if existing and existing["data_source"] != "SYNTHETIC":
            continue                  # never overwrite a real incident that happens to share an id
        src = f"192.168.56.{random.randint(10, 250)}"
        start = base + timedelta(hours=i * 3.7, minutes=random.randint(0, 50))
        alerts = []
        for n in range(count):
            ts = start + timedelta(seconds=n * random.randint(1, 6))
            alerts.append({
                "incident_id": inc_id,
                "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
                "rule_id": rule,
                "rule_description": pattern,
                "rule_level": lvl,
                "agent_name": "ubuntu-lab-01",
                "src_ip": src,
                "dst_user": user,
                "raw_json": json.dumps({"SYNTHETIC": True, "rule": {"id": rule, "level": lvl}, "data": {"srcip": src, "dstuser": user}}),
                "data_source": "SYNTHETIC",
            })
        db.insert_alerts(alerts)
        score = min(100, sum(parts.values()))
        db.upsert_incident({
            "incident_id": inc_id,
            "title": title,
            "pattern": pattern,
            "src_ip": src,
            "target": "ubuntu-lab-01",
            "alert_count": count,
            "first_seen": alerts[0]["timestamp"],
            "last_seen": alerts[-1]["timestamp"],
            "risk_score": score,
            "severity": severity(score),
            "score_breakdown": parts,
            "mitre_technique": mitre,
            "status": statuses[i],
            "data_source": "SYNTHETIC",
        })
        if i != 4:  # leave one without AI output to show the "pending" state
            db.save_ai_output({
                "incident_id": inc_id,
                "summary": f"{count} alerts from {src} targeting ubuntu-lab-01 match the pattern '{pattern}'. "
                           f"Observed between {alerts[0]['timestamp']} and {alerts[-1]['timestamp']} UTC.",
                "explanation": f"The activity is consistent with MITRE ATT&CK {mitre}. "
                               f"The risk score of {score} comes from the deterministic engine rules, not from the AI.",
                "suggested_steps": [
                    f"Confirm whether {src} is an authorized lab host (Kali test run record).",
                    f"Review /var/log/auth.log on ubuntu-lab-01 for account '{user}'.",
                    "Check for any successful authentication from the same source.",
                    "Document findings and decide on response (human decision).",
                ],
                "report_draft": f"Incident {inc_id}: {title}. Source {src}. {count} correlated alerts. "
                                "Status pending analyst review.",
                "model": "fallback-template" if i % 3 == 2 else "gemini-1.5-flash (SYNTHETIC mock)",
                "is_fallback": 1 if i % 3 == 2 else 0,
                "validated": 1,
            })
    print(f"[SYNTHETIC] Seeded {len(SCENARIOS)} incidents into {db.DB_PATH}")


if __name__ == "__main__":
    main()
