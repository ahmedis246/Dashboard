"""Import incidents from the S2 engine database (data/soc_incidents.db) into the dashboard database.

Run:  python -m soc.import_engine_db [path/to/soc_incidents.db]

Safe to run repeatedly: incidents are never duplicated and analyst edits are preserved.
"""
from __future__ import annotations

import sys

from soc import db


def main(argv: list[str]) -> int:
    db.init_db()
    res = db.sync_from_engine_detailed(argv[0] if argv else None)
    if res["ok"]:
        print(f"OK  source={res['source']}  engine incidents={res['total']}  "
              f"new={res['inserted']}  updated={res['updated']}")
        return 0
    print(f"FAILED at stage '{res['stage']}': {res['error']}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
