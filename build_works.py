"""Build the works-based catalog.json from the flat editions.json.

Project Gutenberg entries are EDITIONS, not WORKS: the same novel exists as
separate ids per language/translation (e.g. Crime and Punishment is #2554 in
English and #61851 in Spanish). The app catalog must show one card per WORK,
with language editions selectable in the detail view.

This script reads editions.json (one Gutendex-shaped entry per Gutenberg id,
produced by generate_catalog.py), groups editions into works using the
explicit MERGES table below (curated by hand at this catalog size), and
writes catalog.json where each entry is a WORK:

  - top-level fields come from the PRIMARY edition (canonical id/title/
    formats), except:
      - "languages": union of all editions' languages
      - "subjects": union of all editions' subjects
      - "download_count": max across editions (work popularity)
  - "editions": [{id, title, languages, formats}] for every edition
  - "edition_ids": [all Gutenberg ids of the work]

The API (main.py) serves one entry per work from this file and promotes the
matching edition to the top-level view when the client filters by language
or requests a non-primary edition id, so old clients referencing edition ids
keep working.

Usage:  python3 build_works.py   (reads editions.json, writes catalog.json)
"""
import json
from pathlib import Path

BASE_DIR = Path(__file__).parent

# Explicit work grouping. Key: primary (representative) Gutenberg id.
# Value: all edition ids of the same work, primary first.
# Same author + different title entries are NOT merged unless they are the
# same canonical work (e.g. Stevenson's "Dr. Jekyll" en and "La isla del
# tesoro" es stay separate works).
MERGES: dict[int, list[int]] = {
    2554: [2554, 61851],   # Crime and Punishment (en) / El crimen y el castigo (es)
    1727: [1727, 58221],   # The Odyssey (en) / La Odisea (es)
}


def main() -> None:
    editions = json.loads((BASE_DIR / "editions.json").read_text(encoding="utf-8"))
    by_id = {e["id"]: e for e in editions}

    # Every edition must belong to exactly one work; unlisted ids are
    # singleton works.
    merged = {eid for ids in MERGES.values() for eid in ids}
    for ids in MERGES.values():
        for eid in ids:
            if eid not in by_id:
                raise SystemExit(f"MERGES references unknown edition id {eid}")
    works_ids = list(MERGES.values()) + [[e["id"]] for e in editions if e["id"] not in merged]

    works = []
    for ids in works_ids:
        eds = [by_id[i] for i in ids]
        primary = eds[0]
        work = dict(primary)
        work["languages"] = sorted({lang for e in eds for lang in e["languages"]})
        work["subjects"] = sorted({s for e in eds for s in e["subjects"]})
        work["download_count"] = max(e["download_count"] for e in eds)
        work["editions"] = [
            {
                "id": e["id"],
                "title": e["title"],
                "languages": e["languages"],
                "download_count": e["download_count"],
                "formats": e["formats"],
            }
            for e in eds
        ]
        work["edition_ids"] = ids
        works.append(work)

    works.sort(key=lambda w: -w["download_count"])
    out = BASE_DIR / "catalog.json"
    out.write_text(
        json.dumps(works, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    multi = [w for w in works if len(w["editions"]) > 1]
    print(f"wrote {out}: {len(works)} works from {len(editions)} editions, "
          f"{len(multi)} multi-edition works")
    for w in multi:
        print(f"  work {w['id']}: editions {w['edition_ids']} {w['languages']}")


if __name__ == "__main__":
    main()
