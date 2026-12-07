"""Check that the PoC catalog (catalog.json: 40 editions -> 38 works) is
reproduced by the pipeline: same work ids, same edition groups, all served.
Editions the PoC didn't have (newly ingested translations/transcriptions that
dedup joined to a PoC work) are allowed and listed.

Usage (from repos/scrollia-api):  python3 -m pipeline.check_poc
"""
from __future__ import annotations

import json
import sqlite3
import sys

from .common import API_DIR, DB_PATH


def main() -> int:
    poc = json.loads((API_DIR / "catalog.json").read_text(encoding="utf-8"))
    conn = sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    served = {r["id"] for r in conn.execute("SELECT id FROM catalog_works")}
    groups: dict[int, set[int]] = {}
    for r in conn.execute("SELECT id, work_id FROM catalog_editions"):
        groups.setdefault(r["work_id"], set()).add(r["id"])

    poc_ids = {i for w in poc for i in w["edition_ids"]}
    problems, added = [], []
    for work in poc:
        wid, expected = work["id"], set(work["edition_ids"])
        if wid not in served:
            problems.append(f"work {wid} ({work['title']}) is not served")
            continue
        poc_part = groups[wid] & poc_ids
        if poc_part != expected:
            problems.append(f"work {wid}: editions {sorted(poc_part)} != PoC {sorted(expected)}")
        if groups[wid] - poc_ids:
            added.append(f"work {wid} ({work['title']}): + {sorted(groups[wid] - poc_ids)}")
    if problems:
        print("PoC NOT reproduced:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(f"PoC reproduced: {len(poc)} works with identical edition groups, all served")
    if added:
        print(f"New editions joined to PoC works ({len(added)}):")
        for a in added:
            print(f"  - {a}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
