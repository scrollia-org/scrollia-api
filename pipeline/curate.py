"""Stage 5 — curate: the public catalog is a whitelist, not everything ingested.

curation.json (repos/scrollia-api) lists whitelisted work ids with optional notes:
  {"works": [{"id": 2554, "note": "PoC"}, ...], "pending": [...]}
A work is served only when whitelisted AND verified AND enriched (SQL view
catalog_works). pending holds chosen works that are not served until they go
through pipeline.onboard; only onboard reads it. The final apply also replaces
source covers shared by different works with each work's own cover.

Usage (from repos/scrollia-api):
  python3 -m pipeline.curate apply             # sync works.whitelisted with curation.json
  python3 -m pipeline.curate propose [--limit N] [--add]
        candidates not yet whitelisted: must-have canon (pipeline/canon.json)
        first, then by downloads; --add appends them to curation.json
  python3 -m pipeline.curate status            # what is served and what is blocked, and why
"""
from __future__ import annotations

import argparse
import hashlib
import json

from .common import API_DIR, CANON_FILE, CURATION_FILE, connect, set_meta, now_iso, setup_logging, \
    surname_key, title_key

log = setup_logging("curate")


def load_curation() -> dict:
    if not CURATION_FILE.exists():
        return {"works": []}
    return json.loads(CURATION_FILE.read_text(encoding="utf-8"))


def save_curation(data: dict) -> None:
    data["works"].sort(key=lambda w: w["id"])
    CURATION_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")


def canon_keys() -> set[tuple[str, str]]:
    if not CANON_FILE.exists():
        return set()
    entries = json.loads(CANON_FILE.read_text(encoding="utf-8"))["works"]
    return {(title_key(e["title"]), surname_key(e["author"])) for e in entries}


def dedupe_edition_covers(conn) -> int:
    rows = conn.execute(
        """
        SELECT e.id, e.work_id, e.cover_path, w.cover_path AS work_cover
        FROM catalog_editions e JOIN works w ON w.id = e.work_id
        WHERE e.source != 'scrollia' AND e.cover_path IS NOT NULL AND w.cover_path IS NOT NULL
        """
    ).fetchall()
    by_hash = {}
    for row in rows:
        path = API_DIR / row["cover_path"]
        if path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            by_hash.setdefault(digest, []).append(row)
    replaced = 0
    for digest, group in by_hash.items():
        if len({row["work_id"] for row in group}) < 2:
            continue
        ids = [row["id"] for row in group]
        log.warning("source cover %s is shared across works; using work covers for editions %s",
                    digest[:12], ", ".join(map(str, ids)))
        for row in group:
            fallback = API_DIR / row["work_cover"]
            if row["cover_path"] != row["work_cover"] and fallback.is_file():
                conn.execute("UPDATE editions SET cover_path = ? WHERE id = ?", (row["work_cover"], row["id"]))
                replaced += 1
    if replaced:
        conn.commit()
    return replaced


def apply(conn) -> None:
    curation = load_curation()
    wanted = {w["id"]: w.get("note") for w in curation["works"]}
    known = {r[0] for r in conn.execute("SELECT id FROM works")}
    for wid in sorted(set(wanted) - known):
        log.warning("curation.json lists work %s, which the pipeline does not have", wid)
    conn.execute("UPDATE works SET whitelisted = 0, curation_note = NULL")
    conn.executemany(
        "UPDATE works SET whitelisted = 1, curation_note = ? WHERE id = ?",
        [(note, wid) for wid, note in wanted.items()],
    )
    set_meta(conn, "curated_at", now_iso())
    conn.commit()
    dedupe_edition_covers(conn)
    status(conn)


def status(conn) -> None:
    served = conn.execute("SELECT COUNT(*) FROM catalog_works").fetchone()[0]
    editions = conn.execute("SELECT COUNT(*) FROM catalog_editions").fetchone()[0]
    log.info("served catalog: %d works, %d editions", served, editions)
    blocked = conn.execute(
        """
        SELECT w.id, w.canonical_title, w.enriched_at, w.cover_path,
               (SELECT COUNT(*) FROM editions e WHERE e.work_id = w.id AND e.verified = 1) AS ok
        FROM works w WHERE w.whitelisted = 1 AND w.id NOT IN (SELECT id FROM catalog_works)
        """
    ).fetchall()
    for b in blocked:
        why = []
        if not b["ok"]:
            why.append("no verified edition")
        if not b["enriched_at"] or not b["cover_path"]:
            why.append("not enriched (run pipeline.enrich)")
        log.warning("whitelisted but not served: %s %s — %s", b["id"], b["canonical_title"],
                    ", ".join(why))
    total = conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
    excluded = conn.execute("SELECT COUNT(*) FROM exclusions").fetchone()[0]
    log.info("pipeline totals: %d works, %d excluded editions", total, excluded)


def propose(conn, limit: int, add: bool) -> None:
    canon = canon_keys()
    rows = conn.execute(
        """
        SELECT w.*, (SELECT GROUP_CONCAT(DISTINCT e.language) FROM editions e
                     WHERE e.work_id = w.id AND e.verified = 1) AS langs
        FROM works w WHERE w.whitelisted = 0
          AND EXISTS (SELECT 1 FROM editions e WHERE e.work_id = w.id AND e.verified = 1)
        """
    ).fetchall()

    def is_canon(w) -> bool:
        return (title_key(w["canonical_title"]), surname_key(w["canonical_author"] or "")) in canon

    ranked = sorted(rows, key=lambda w: (not is_canon(w), -w["download_count"]))[:limit]
    print(f"{'work':>7}  {'downloads':>9}  canon  langs  title — author")
    for w in ranked:
        print(f"{w['id']:>7}  {w['download_count']:>9}  {'  ✓  ' if is_canon(w) else '     '}  "
              f"{w['langs'] or '':5}  {w['canonical_title']} — {w['canonical_author_display']}")
    if add and ranked:
        curation = load_curation()
        present = {w["id"] for w in curation["works"]}
        for w in ranked:
            if w["id"] not in present:
                reason = "canon" if is_canon(w) else f"downloads {w['download_count']}"
                curation["works"].append({"id": w["id"], "note": f"proposed: {reason}"})
        save_curation(curation)
        log.info("added %d works to %s; run 'apply' to take effect", len(ranked), CURATION_FILE.name)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("apply")
    sub.add_parser("status")
    p = sub.add_parser("propose")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--add", action="store_true")
    args = parser.parse_args(argv)

    conn = connect()
    if args.cmd == "apply":
        apply(conn)
    elif args.cmd == "status":
        status(conn)
    else:
        propose(conn, args.limit, args.add)


if __name__ == "__main__":
    main()
