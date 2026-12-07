"""Stage 4 — enrich works: facts, own synopses, typographic covers.

- Facts from the work's Wikidata item: publication year (P577) and genre
  (P136); genre falls back to the app category matched by subjects. Page
  count is estimated from the primary edition's text.
- Descriptions: only Scrollia's own synopsis from the content store
  (`work.synopsis`, CC0, `descriptions.origin = 'scrollia'`), in every
  language it was written in (six UI languages via onboard paso 6). Wikipedia
  leads are not served: they read as encyclopedia copy, vary wildly by
  language, and are not jacket prose (docs/DESIGN.md, skill scrollia-synopsis).
  works.description is English when available among own texts.
- Covers: covers/work/{work_id}.jpg in brand typography (pipeline/covers.py).

Usage (from repos/scrollia-api):
  python3 -m pipeline.enrich [--only-whitelisted] [--force-covers]

Resumable: Wikidata answers are cached; a cover is re-rendered only when its
title/author/template changed. Wikipedia summary helpers remain for tooling
but are not written into `descriptions`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.parse
from pathlib import Path

from . import build, covers
from .common import (
    API_DIR, CACHE_DIR, WORK_COVERS_DIR, FetchError, cached_json, connect, http_get, now_iso,
    rel, setup_logging,
)

sys.path.insert(0, str(API_DIR))
from categories import CATEGORIES  # noqa: E402

log = setup_logging("enrich")

WBAPI = "https://www.wikidata.org/w/api.php"
ENTITY_CACHE = CACHE_DIR / "wikidata" / "entities"
LABEL_CACHE = CACHE_DIR / "wikidata" / "labels"
WIKIPEDIA_CACHE = CACHE_DIR / "wikipedia"
WIKIPEDIA_VARIANTS = {"zh": "zh-hans"}
LICENSE = "CC BY-SA 4.0"
OWN_LICENSE = "CC0-1.0"
# Most specific app categories first; broad ones only when nothing else matches.
GENRE_PRIORITY = [c for c in CATEGORIES if c not in ("fiction", "literature", "classics")] + [
    "fiction", "literature", "classics"
]


def fetch_entities(qids: list[str]) -> dict[str, dict]:
    """Trimmed Wikidata entities {qid: {year, genres, sitelinks}}, cached per qid."""
    ENTITY_CACHE.mkdir(parents=True, exist_ok=True)
    out, missing = {}, []
    for q in qids:
        path = ENTITY_CACHE / f"{q}.json"
        if path.exists():
            out[q] = json.loads(path.read_text(encoding="utf-8"))
        else:
            missing.append(q)
    for start in range(0, len(missing), 50):
        chunk = missing[start:start + 50]
        url = (f"{WBAPI}?action=wbgetentities&format=json&props=claims|sitelinks"
               f"&ids={'|'.join(chunk)}")
        data = json.loads(http_get(url, pause=1.0))
        for q in chunk:
            entity = data.get("entities", {}).get(q, {})
            claims = entity.get("claims", {})
            years = []
            for c in claims.get("P577", []):
                time = c.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("time")
                if time:
                    try:
                        years.append(int(time[:time.index("-", 1)]))
                    except ValueError:
                        pass
            genres = [
                c["mainsnak"]["datavalue"]["value"]["id"]
                for c in claims.get("P136", [])
                if c.get("mainsnak", {}).get("datavalue") and c.get("rank") != "deprecated"
            ]
            trimmed = {
                "year": min(years) if years else None,
                "genres": genres,
                "sitelinks": {k: v["title"] for k, v in entity.get("sitelinks", {}).items()
                              if k.endswith("wiki") and k not in ("commonswiki", "specieswiki")},
            }
            (ENTITY_CACHE / f"{q}.json").write_text(json.dumps(trimmed, ensure_ascii=False),
                                                    encoding="utf-8")
            out[q] = trimmed
    return out


def fetch_labels(qids: list[str]) -> dict[str, str]:
    """English labels for genre items, cached per qid."""
    LABEL_CACHE.mkdir(parents=True, exist_ok=True)
    out, missing = {}, []
    for q in qids:
        path = LABEL_CACHE / f"{q}.json"
        if path.exists():
            out[q] = json.loads(path.read_text(encoding="utf-8"))
        else:
            missing.append(q)
    for start in range(0, len(missing), 50):
        chunk = missing[start:start + 50]
        url = (f"{WBAPI}?action=wbgetentities&format=json&props=labels&languages=en"
               f"&ids={'|'.join(chunk)}")
        data = json.loads(http_get(url, pause=1.0))
        for q in chunk:
            label = data.get("entities", {}).get(q, {}).get("labels", {}).get("en", {}).get("value")
            (LABEL_CACHE / f"{q}.json").write_text(json.dumps(label), encoding="utf-8")
            out[q] = label
    return out


def wikipedia_summary(lang: str, title: str) -> dict | None:
    key = hashlib.sha1(title.encode()).hexdigest()
    url = (f"https://{lang}.wikipedia.org/api/rest_v1/page/summary/"
           f"{urllib.parse.quote(title.replace(' ', '_'), safe='')}")
    # zh.wikipedia serves each article in the script it was written in; the
    # web's Chinese UI and Scrollia's Chinese editions are Simplified.
    variant = WIKIPEDIA_VARIANTS.get(lang)
    try:
        data = cached_json(WIKIPEDIA_CACHE / (variant or lang) / f"{key}.json", url,
                           pause=1.0, accept_language=variant)
    except FetchError as e:
        log.warning("wikipedia %s:%s failed: %s", lang, title, e)
        return None
    if not data or data.get("type") == "disambiguation" or not data.get("extract"):
        return None
    return {
        "text": data["extract"].strip(),
        "url": data.get("content_urls", {}).get("desktop", {}).get("page")
        or f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}",
        "license": LICENSE,
        "origin": "wikipedia",
    }


def index_ids(work: dict) -> list[int]:
    """Service-index keys for a content-store work: its own id and every edition
    id. Dedup still uses the primary edition as works.id when the store work id
    is not itself an edition row (own Liber Liber works, etc.)."""
    ids = [int(work["id"])]
    for entry in work.get("languages", {}).values():
        eid = entry.get("edition")
        if eid is not None:
            ids.append(int(eid))
    return ids


def own_synopses() -> dict[int, dict[str, dict]]:
    """{index work id: {lang: description}} from work.synopsis in the content store."""
    from . import content
    found = {}
    for rev in content.all_current(content.connect(), "work").values():
        synopsis = rev["data"].get("synopsis")
        if synopsis:
            entry = {
                lang: {"text": text, "url": "", "license": OWN_LICENSE, "origin": "scrollia",
                       "process": synopsis["process"], "human_reviewed": synopsis["human_reviewed"]}
                for lang, text in synopsis["text"].items()
            }
            for key in index_ids(rev["data"]):
                found[key] = entry
    return found


def own_titles() -> dict[int, dict[str, str]]:
    """{index work id: {lang: title}} from work.titles in the content store."""
    from . import content
    found = {}
    for rev in content.all_current(content.connect(), "work").values():
        titles = rev["data"].get("titles")
        if titles:
            entry = {lang: title.strip() for lang, title in titles.items() if title.strip()}
            for key in index_ids(rev["data"]):
                found[key] = entry
    return found


def own_added() -> dict[int, str]:
    """{index work id: YYYY-MM-DD} from work.added in the content store."""
    from . import content
    found = {}
    for rev in content.all_current(content.connect(), "work").values():
        added = rev["data"].get("added")
        if isinstance(added, str) and added:
            for key in index_ids(rev["data"]):
                found[key] = added
    return found


def art_covers() -> dict[int, tuple[dict, Path]]:
    """{index work id: (cover art, thumbnail)} for works whose single cover pipeline.build rendered."""
    from . import build, content
    found = {}
    for slug, rev in content.all_current(content.connect(), "work").items():
        _, thumb = build.cover_paths(slug)
        if rev["data"].get("cover_art") and thumb.exists():
            entry = (rev["data"]["cover_art"], thumb)
            for key in index_ids(rev["data"]):
                found[key] = entry
    return found


def description_source(description: dict, lang: str) -> str:
    """Attribution line for works.description."""
    if description["origin"] == "scrollia":
        return f"Synopsis by Scrollia ({lang}), {OWN_LICENSE}"
    return f"Source: Wikipedia ({lang}), {LICENSE}"


def category_genre(editions: list) -> str | None:
    terms = [s.lower() for e in editions
             for s in json.loads(e["subjects_json"]) + json.loads(e["bookshelves_json"])]
    for cat in GENRE_PRIORITY:
        if any(cat in t for t in terms):
            return cat
    return None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--only-whitelisted", action="store_true")
    parser.add_argument("--force-covers", action="store_true")
    args = parser.parse_args(argv)
    if not covers.available():
        raise SystemExit("ImageMagick ('magick') and the brand fonts are required for covers")

    conn = connect()
    where = "WHERE whitelisted = 1" if args.only_whitelisted else ""
    works = conn.execute(f"SELECT * FROM works {where} ORDER BY id").fetchall()
    editions_by_work: dict[int, list] = {}
    for e in conn.execute("SELECT * FROM editions WHERE verified = 1 AND work_id IS NOT NULL"):
        editions_by_work.setdefault(e["work_id"], []).append(e)

    entities = fetch_entities(sorted({w["qid"] for w in works if w["qid"]}))
    genre_ids = sorted({g for ent in entities.values() for g in ent["genres"][:1]})
    labels = fetch_labels(genre_ids)

    art = art_covers()
    own = own_synopses()
    ui_titles = own_titles()
    added_dates = own_added()
    stats = {"covers": 0, "descriptions": 0, "titles": 0, "works": 0}
    for w in works:
        eds = editions_by_work.get(w["id"], [])
        if not eds:
            continue
        primary = next((e for e in eds if e["id"] == w["primary_edition_id"]), eds[0])
        entity = entities.get(w["qid"]) if w["qid"] else None

        genre = None
        if entity and entity["genres"]:
            genre = labels.get(entity["genres"][0])
        genre = genre or category_genre(eds)

        # Own jacket synopses only (onboard paso 6 → work.synopsis). No Wikipedia.
        found = dict(own.get(w["id"], {}))
        conn.execute("DELETE FROM descriptions WHERE work_id = ?", (w["id"],))
        for lang, summary in found.items():
            conn.execute(
                "INSERT OR REPLACE INTO descriptions(work_id, lang, text, source_url, license, origin, "
                "process, human_reviewed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (w["id"], lang, summary["text"], summary["url"], summary["license"], summary["origin"],
                 summary.get("process"),
                 None if "human_reviewed" not in summary else int(summary["human_reviewed"])),
            )
        main_lang = "en" if "en" in found else (primary["language"] if primary["language"] in found
                                                 else next(iter(sorted(found)), None))
        stats["descriptions"] += bool(found)

        work_titles = ui_titles.get(w["id"], {})
        conn.execute("DELETE FROM work_titles WHERE work_id = ?", (w["id"],))
        for lang, title in work_titles.items():
            conn.execute(
                "INSERT OR REPLACE INTO work_titles(work_id, lang, title) VALUES (?, ?, ?)",
                (w["id"], lang, title),
            )
        stats["titles"] += bool(work_titles)

        # The work's single art cover from the content store; typographic otherwise.
        if w["id"] in art:
            cover_art, dest = art[w["id"]]
            sig = covers.art_signature(cover_art)
        else:
            lang = primary["language"]
            author = w["canonical_author_display"] or ""
            if author == "Anonymous":
                author = build.ANONYMOUS.get(lang, author)
            sig = covers.signature(w["canonical_title"], author, lang)
            dest = WORK_COVERS_DIR / f"{w['id']}.jpg"
            if args.force_covers or w["cover_signature"] != sig or not dest.exists():
                covers.render(w["canonical_title"], author, dest, lang)
                stats["covers"] += 1

        conn.execute(
            """
            UPDATE works SET year = ?, genre = ?, page_count = ?,
                description = ?, description_lang = ?, description_source = ?,
                description_url = ?, cover_path = ?, cover_signature = ?, enriched_at = ?,
                added = ?
            WHERE id = ?
            """,
            (
                entity["year"] if entity else None,
                genre,
                primary["page_count"],
                found[main_lang]["text"] if main_lang else None,
                main_lang,
                description_source(found[main_lang], main_lang) if main_lang else None,
                found[main_lang]["url"] or None if main_lang else None,
                rel(dest),
                sig,
                now_iso(),
                added_dates.get(w["id"]) or w["added"],
                w["id"],
            ),
        )
        conn.commit()
        stats["works"] += 1
        if stats["works"] % 25 == 0:
            log.info("%d/%d works enriched", stats["works"], len(works))
    log.info("done: %s", stats)


if __name__ == "__main__":
    main()
