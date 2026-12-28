"""Scrollia API v2 — works-based catalog served from SQLite.

Serves a curated catalog of public-domain classics (a SQLite database, see
schema.sql, with its books/ and covers/ beside it) with the JSON shape the Android app
expects (Gutendex-compatible BookSet), plus the EPUBs and covers as static
files. See README.md for the API overview.

Catalog model: Gutenberg ids are EDITIONS; /books returns one entry per WORK,
with its `editions` ({id, title, languages, download_count, formats}) and
`edition_ids`. Filtering by `languages` matches works that HAVE an edition in
that language and promotes that edition to the top-level view; requesting
`/books?ids=<edition_id>` likewise promotes the requested edition, so clients
referencing edition ids keep working.

Data access: scrollia.db is built and replaced out-of-band; the API only reads the catalog_works / catalog_editions views
(whitelisted + verified + enriched) through a read-only connection
(mode=ro, PRAGMA query_only). The catalog is small (a few thousand works) and
every /books filter scans it, so it is loaded into memory as a snapshot and
re-loaded when the database file (or its WAL) changes on disk — no restart
needed after a catalog update.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import sqlite3
import threading
import unicodedata
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

import accounts
import ratings
import report_alerts
from donations import store as donation_store
from donations.watch import load_config as donation_config
from categories import book_matches_topic, category_counts
from geo import (
    cover_class,
    edition_free_in_country,
    is_universal,
    prefer_editions_for_country,
    request_country,
)
from stats import (
    POPULAR_DAYS,
    POPULAR_DAYS_WEEK,
    init as init_stats,
    reads_since,
    record_read,
)

BASE_DIR = Path(__file__).parent
DB_PATH = Path(os.environ.get("SCROLLIA_DB", BASE_DIR / "scrollia.db")).resolve()
DATA_DIR = DB_PATH.parent  # the catalog names books/ and covers/ relative to itself
PUBLIC_BASE = os.environ.get("SCROLLIA_PUBLIC_BASE", "https://api.scrollia.org").rstrip("/")
SITE_BASE = os.environ.get("SCROLLIA_SITE_BASE", "https://scrollia.org").rstrip("/")
PAGE_SIZE = 10  # Gutendex's shape; the app relies on it
MAX_PAGE_SIZE = 50
# Local review only: comma-separated work ids; the API serves just those works.
ONLY_WORKS = {int(i) for i in os.environ.get("SCROLLIA_ONLY_WORKS", "").split(",") if i.strip()}

CACHE_HEADERS = {"Cache-Control": "public, max-age=86400"}
PRIVATE_CACHE = {"Cache-Control": "private, max-age=3600", "Vary": "CF-IPCountry"}
NO_STORE = {"Cache-Control": "no-store", "Vary": "CF-IPCountry"}

init_stats()
ratings.init()
accounts.init()

# Top-level work fields replaced by the promoted edition's values.
EDITION_FIELDS = ("id", "title", "formats", "download_count")

ATTRIBUTION = {
    "en": "Source: Wikipedia ({lang}), CC BY-SA 4.0.",
    "es": "Fuente: Wikipedia ({lang}), CC BY-SA 4.0.",
}
ATTRIBUTION_OWN_AI = {
    "en": "Synopsis written with AI.",
    "es": "Sinopsis redactada con IA.",
}

app = FastAPI(title="Scrollia API", version="0.5.0")

# Public catalog without cookies: any origin may read it. Ratings accept a
# pseudonymous bearer token created by the browser; accounts, their key.
# The web reader asks for byte ranges and needs the total size (Content-Range).
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Range", "Authorization", "Content-Type"],
    expose_headers=["Content-Range"],
)


@app.middleware("http")
async def country_vary(request: Request, call_next):
    """Catalog responses depend on CF-IPCountry; tell shared caches to vary."""
    response = await call_next(request)
    if "vary" in response.headers:
        vary = response.headers["vary"]
        if "CF-IPCountry" not in vary:
            response.headers["vary"] = f"{vary}, CF-IPCountry"
    else:
        response.headers["vary"] = "CF-IPCountry"
    return response


# --- Catalog snapshot ----------------------------------------------------------

class Catalog:
    """In-memory snapshot of the served catalog, rebuilt when the DB changes."""

    def __init__(self, works: list[dict], records: dict[int, dict],
                 editions: dict[int, dict], work_covers: dict[int, str]):
        self.works = works          # Gutendex-shaped work entries, by popularity
        self.records = records      # work id -> full work record (/works/{id})
        self.editions = editions    # edition id -> served edition row (files, work)
        self.work_covers = work_covers  # work id -> cover file, relative to DATA_DIR


_lock = threading.Lock()
_snapshot: tuple[tuple, Catalog] | None = None


def _db_stamp() -> tuple:
    parts = []
    for suffix in ("", "-wal"):
        path = DB_PATH.with_name(DB_PATH.name + suffix)
        st = path.stat() if path.exists() else None
        parts.append((st.st_mtime_ns, st.st_size) if st else None)
    return tuple(parts)


def catalog() -> Catalog:
    global _snapshot
    if not DB_PATH.exists():
        raise HTTPException(status_code=503, detail="catalog database not available")
    stamp = _db_stamp()
    with _lock:
        if _snapshot is None or _snapshot[0] != stamp:
            _snapshot = (stamp, load_catalog(DB_PATH))
        return _snapshot[1]


def cover_rank(path: str) -> tuple:
    """Lower is better: the kind of cover first, then the larger file."""
    served = _served_file(path)
    return (cover_class(path), -served.stat().st_size if served else 0)


def work_cover_path(work_cover: str | None, edition_covers: list[str | None],
                    work_id: int) -> str | None:
    """One cover file for the work card/ficha: real art when we have it.

    `works.cover_path` is often the typographic fallback even when an edition
    already has Gutenberg/SE/Scrollia JPEG. Prefer the best edition art (SE over
    thin PG when both exist for the same work) so `/works/{id}/cover.jpg` and
    `work.cover` are not a blank brand plate or a 200px Gutenberg stub.
    """
    candidates = [p for p in [work_cover, *edition_covers] if p and _served_file(p)]
    if candidates:
        return min(candidates, key=cover_rank)
    fallback = f"covers/work/{work_id}.jpg"
    return fallback if _served_file(fallback) else None


def cover_file(relative: str | None, work_id: int) -> Path | None:
    """That cover, or the work's generated one when it is missing."""
    return _served_file(relative) or _served_file(f"covers/work/{work_id}.jpg")


def versioned(url: str, path: Path | None) -> str:
    """The URL with a ?v= that changes when the file does: covers are cached for a
    day by browsers and forever by the web's service worker."""
    if path is None:
        return url
    stat = path.stat()
    return f"{url}?v={hashlib.sha1(f'{stat.st_size}:{stat.st_mtime_ns}'.encode()).hexdigest()[:10]}"


def cover_url(work_id: int, relative: str | None) -> str:
    """Public /works/{id}/cover.jpg URL."""
    return versioned(f"{PUBLIC_BASE}/works/{work_id}/cover.jpg", _served_file(relative))


def formats(edition: sqlite3.Row) -> dict:
    path = cover_file(edition["cover_path"], edition["work_id"])
    return {
        "application/epub+zip": f"{PUBLIC_BASE}/download/{edition['id']}.epub",
        "image/jpeg": versioned(f"{PUBLIC_BASE}/covers/{edition['id']}.jpg", path),
    }


def people(raw: str) -> list[dict]:
    return [
        {"name": p["name"], "birth_year": p.get("birth_year"), "death_year": p.get("death_year")}
        for p in json.loads(raw)
    ]


def load_catalog(path: Path) -> Catalog:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON")
        works = conn.execute("SELECT * FROM catalog_works").fetchall()
        rows = conn.execute("SELECT * FROM catalog_editions ORDER BY id").fetchall()
        descriptions = conn.execute(
            "SELECT d.* FROM descriptions d JOIN catalog_works w ON w.id = d.work_id "
            "ORDER BY d.work_id, d.lang"
        ).fetchall()
        try:
            title_rows = conn.execute(
                "SELECT t.* FROM work_titles t JOIN catalog_works w ON w.id = t.work_id "
                "ORDER BY t.work_id, t.lang"
            ).fetchall()
        except sqlite3.OperationalError:
            title_rows = []
    finally:
        conn.close()

    by_work: dict[int, list[sqlite3.Row]] = {}
    for e in rows:
        by_work.setdefault(e["work_id"], []).append(e)
    descs: dict[int, list[sqlite3.Row]] = {}
    for d in descriptions:
        descs.setdefault(d["work_id"], []).append(d)
    ui_titles: dict[int, dict[str, str]] = {}
    for t in title_rows:
        ui_titles.setdefault(t["work_id"], {})[t["lang"]] = t["title"]

    entries, records, editions, work_covers = [], {}, {}, {}
    for w in works:
        members = by_work.get(w["id"], [])
        if not members or (ONLY_WORKS and w["id"] not in ONLY_WORKS):
            continue
        primary = next((e for e in members if e["id"] == w["primary_edition_id"]), members[0])
        work_covers[w["id"]] = work_cover_path(
            w["cover_path"], [e["cover_path"] for e in members], w["id"],
        )
        ordered = [primary] + [e for e in members if e["id"] != primary["id"]]
        for e in ordered:
            rights_meta = edition_rights(e)
            editions[e["id"]] = {
                "id": e["id"],
                "work_id": w["id"],
                "title": e["raw_title"] or e["title"],
                "language": e["language"],
                "epub_path": e["epub_path"],
                "cover_path": e["cover_path"],
                "page_count": e["page_count"],
                **rights_meta,
            }
        edition_entries = [
            {
                "id": e["id"],
                "title": e["raw_title"] or e["title"],
                "languages": json.loads(e["languages_json"]),
                "download_count": e["download_count"],
                "formats": formats(e),
                "translators": people(e["translators_json"]),
                "source": e["source"],
                "source_url": e["source_url"],
                **store_fields(e),
            }
            for e in ordered
        ]
        titles = merge_titles(ui_titles.get(w["id"], {}), ordered, w["canonical_title"])
        added = w["added"] if "added" in w.keys() else None
        entries.append({
            "id": primary["id"],
            "title": primary["raw_title"] or primary["title"],
            "titles": titles,
            "authors": people(primary["authors_json"]),
            "translators": people(primary["translators_json"]),
            "subjects": sorted({s for e in ordered for s in json.loads(e["subjects_json"])}),
            "bookshelves": json.loads(primary["bookshelves_json"]),
            "languages": sorted({lang for e in ordered for lang in json.loads(e["languages_json"])}),
            "copyright": bool(primary["copyright"]),
            "media_type": primary["media_type"],
            "download_count": max(e["download_count"] for e in ordered),
            "added": added,
            "formats": formats(primary),
            "editions": edition_entries,
            "edition_ids": [e["id"] for e in ordered],
        })
        records[w["id"]] = work_record(
            w, ordered, descs.get(w["id"], []), ui_titles.get(w["id"], {}),
            cover_relative=work_covers[w["id"]],
        )

    entries.sort(key=lambda x: (-x["download_count"], x["id"]))
    return Catalog(entries, records, editions, work_covers)


def synopsis(d: sqlite3.Row) -> dict:
    out = {"lang": d["lang"], "text": d["text"], "url": d["source_url"] or None,
           "license": d["license"], "origin": d["origin"]}
    if d["origin"] == "scrollia":
        out |= {"process": d["process"], "human_reviewed": bool(d["human_reviewed"])}
    return out


def short_title(title: str) -> str:
    """Drop Gutenberg-style subtitles after '; ' or ': ' for UI labels."""
    return title.split("; ")[0].split(": ")[0].strip() or title


def merge_titles(stored: dict[str, str], editions: list[sqlite3.Row], canonical: str) -> dict[str, str]:
    """UI labels: work.titles first, then each edition's short title, then canonical."""
    titles = {lang: short_title(title) for lang, title in stored.items()}
    for e in editions:
        lang = e["language"]
        titles.setdefault(lang, short_title(e["raw_title"] or e["title"]))
    if canonical and not titles:
        titles[editions[0]["language"]] = short_title(canonical)
    return titles


def work_record(w: sqlite3.Row, editions: list[sqlite3.Row], descs: list[sqlite3.Row],
                stored_titles: dict[str, str] | None = None,
                cover_relative: str | None = None) -> dict:
    synopses = [synopsis(d) for d in descs]
    description = None
    if w["description"]:
        lead = next((s for s in synopses if s["lang"] == w["description_lang"]), None)
        description = {
            **(lead or {"license": "CC BY-SA 4.0", "origin": "wikipedia"}),
            "text": w["description"],
            "lang": w["description_lang"],
            "source": w["description_source"],
            "url": w["description_url"],
        }
    titles = merge_titles(stored_titles or {}, editions, w["canonical_title"])
    added = w["added"] if "added" in w.keys() else None
    if cover_relative is None:
        cover_relative = work_cover_path(
            w["cover_path"] if "cover_path" in w.keys() else None,
            [e["cover_path"] for e in editions],
            w["id"],
        )
    return {
        "id": w["id"],
        "title": w["canonical_title"],
        "titles": titles,
        "author": w["canonical_author_display"],
        "author_sort": w["canonical_author"],
        "year": w["year"],
        "genre": w["genre"],
        "page_count": w["page_count"],
        "download_count": w["download_count"],
        "added": added,
        "wikidata": w["qid"],
        "cover": cover_url(w["id"], cover_relative),
        "description": description,
        "descriptions": synopses,
        "editions": [
            {
                "id": e["id"],
                "title": e["title"],
                "subtitle": e["subtitle"],
                "full_title": e["raw_title"] or e["title"],
                "language": e["language"],
                "languages": json.loads(e["languages_json"]),
                "authors": people(e["authors_json"]),
                "translators": people(e["translators_json"]),
                "source": e["source"],
                "source_url": e["source_url"],
                "download_count": e["download_count"],
                "page_count": e["page_count"],
                # Kept so geo can prefer SE/Scrollia art over a thin Gutenberg twin.
                "cover_path": e["cover_path"],
                "formats": formats(e),
                **store_fields(e),
            }
            for e in editions
        ],
    }


def edition_rights(e: sqlite3.Row | dict) -> dict:
    """Rights fields used for country filtering (safe when columns are missing)."""
    def get(key, default=None):
        if isinstance(e, dict):
            return e.get(key, default)
        return e[key] if key in e.keys() else default

    available = {}
    raw = get("available_since_json")
    if raw:
        available = json.loads(raw) if isinstance(raw, str) else (raw or {})
    fields = {
        "origin": get("origin"),
        "universal_since": get("universal_since"),
        "available_since": available,
    }
    return {k: v for k, v in fields.items() if v is not None and v != {}}


def store_fields(e: sqlite3.Row) -> dict:
    """Origin, process, revision and rights date of editions built from the content store."""
    if "origin" not in e.keys() or e["origin"] is None:
        return edition_rights(e)
    fields = {
        "origin": e["origin"],
        "revision": e["revision"],
        "universal_since": e["universal_since"],
        **edition_rights(e),
    }
    if e["process"]:
        fields["process"] = e["process"]
        fields["human_reviewed"] = bool(e["human_reviewed"])
    if e["status"] != "published":
        fields["status"] = e["status"]
    return fields


def work_for_country(work: dict, country: str) -> dict | None:
    """Copy of a Gutendex-shaped work with editions filtered for `country`, or None."""
    chosen = prefer_editions_for_country(work["editions"], country)
    if not chosen:
        return None
    # Preserve catalog order preference: primary if still present, else first chosen.
    primary = next((e for e in chosen if e["id"] == work["id"]), chosen[0])
    ordered = [primary] + [e for e in chosen if e["id"] != primary["id"]]
    out = dict(work)
    out["editions"] = ordered
    out["edition_ids"] = [e["id"] for e in ordered]
    out["languages"] = sorted({lang for e in ordered for lang in e["languages"]})
    for field in EDITION_FIELDS:
        out[field] = primary[field]
    out["formats"] = primary["formats"]
    return out


def record_for_country(record: dict, country: str) -> dict | None:
    """Full /works record with editions filtered for `country`, or None."""
    chosen = prefer_editions_for_country(record["editions"], country)
    if not chosen:
        return None
    out = dict(record)
    # cover_path only ranks editions above; it is a server path, not public data.
    out["editions"] = [{k: v for k, v in e.items() if k != "cover_path"} for e in chosen]
    return out


def deny_unavailable():
    """HTTP 451 body for downloads blocked in the visitor's country."""
    return Response(
        status_code=451,
        content=(
            "Unavailable For Legal Reasons: this edition is not offered in your "
            f"country. See {SITE_BASE}/faq/ and {SITE_BASE}/privacy/.\n"
        ),
        media_type="text/plain; charset=utf-8",
        headers={**NO_STORE, "Link": f'<{SITE_BASE}/faq/>; rel="help"'},
    )


# --- Gutendex-compatible surface (PoC semantics, unchanged) --------------------

def promote_edition(work: dict, edition_id: int) -> dict:
    """Return a copy of the work with the given edition's fields promoted
    to the top level (id, title, formats, download_count), so clients see
    that edition as the book. No-op if the edition is not part of the work
    or is already the primary one."""
    if edition_id == work["id"]:
        return work
    edition = next((e for e in work["editions"] if e["id"] == edition_id), None)
    if edition is None:
        return work
    out = dict(work)
    for field in EDITION_FIELDS:
        out[field] = edition[field]
    return out


def work_matches_language(work: dict, langs: set[str]) -> bool:
    return bool(langs & {lang.lower() for lang in work["languages"]})


def fold(text: str) -> str:
    """Case- and accent-insensitive form: "Ilíada" and "iliada" match."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def work_matches_search(work: dict, query: str) -> bool:
    # Every word must appear in some author, UI title or edition title, so
    # "viaje al oeste" finds 西遊記 and "jane austen" finds "Austen, Jane".
    haystack = " ".join(
        [a["name"] for a in work["authors"]]
        + list(work.get("titles", {}).values())
        + [e["title"] for e in work["editions"]]
    )
    haystack = fold(haystack)
    return all(word in haystack for word in fold(query).split())


def bookset(request: Request, books: list, page: int, size: int = PAGE_SIZE) -> dict:
    total = len(books)
    start = (page - 1) * size
    chunk = books[start:start + size]
    base = str(request.base_url).rstrip("/")

    def page_url(p: int) -> str:
        query = urllib.parse.urlencode(
            [(k, v) for k, v in request.query_params.multi_items() if k != "page"]
        )
        return f"{base}/books?page={p}" + (f"&{query}" if query else "")

    return {
        "count": total,
        "next": page_url(page + 1) if start + size < total else None,
        "previous": page_url(page - 1) if page > 1 else None,
        "results": chunk,
    }


def sort_key(order: str):
    if order == "title":
        return lambda w: fold(w["title"])
    if order == "added":
        # Newest catalog additions first; works without a date sink to the end.
        return lambda w: (w.get("added") or "", w["id"])
    # names come as 'Austen, Jane', so this is by surname; anonymous works go last
    return lambda w: (not w["authors"] or w["authors"][0]["name"] == "Anonymous",
                      fold(w["authors"][0]["name"]) if w["authors"] else "", fold(w["title"]))


def annotate_reads(works: list[dict], days: int = POPULAR_DAYS) -> list[dict]:
    """Attach Scrollia `reads` (opens/downloads in `days`) to works/editions.

    Separate from Gutenberg `download_count` so the UI can show only our
    anonymous totals and never mistake PG popularity for Scrollia reads.
    """
    by_edition = reads_since(days)
    out = []
    for w in works:
        editions = [
            {**e, "reads": by_edition.get(e["id"], 0)}
            for e in w["editions"]
        ]
        out.append({
            **w,
            "reads": sum(e["reads"] for e in editions),
            "editions": editions,
        })
    return out


def rank_by_popularity(works: list[dict], days: int = POPULAR_DAYS) -> list[dict]:
    """Order by Scrollia opens/downloads in the last `days`.

    Counts are anonymous aggregates (stats.db). Until the first Scrollia read
    exists, keep Gutenberg's download_count and the catalog's frozen order so
    the shelf is not all zeros. When Scrollia data exists, download_count in the
    response matches `reads` for sorting clients; unread works fall back to
    Gutenberg as a tiebreaker so the rest of the shelf stays sensible while
    traffic is low.
    """
    annotated = annotate_reads(works, days=days)
    if not any(w["reads"] for w in annotated):
        return annotated
    ranked = []
    for w in annotated:
        gutenberg = w["download_count"]
        editions = [
            {**e, "download_count": e["reads"]}
            for e in w["editions"]
        ]
        ranked.append({
            **w,
            "download_count": w["reads"],
            "editions": editions,
            "_gutenberg": gutenberg,
        })
    ranked.sort(key=lambda w: (-w["reads"], -w["_gutenberg"], w["id"]))
    for w in ranked:
        del w["_gutenberg"]
    return ranked


@app.get("/books")
def get_books(
    request: Request,
    page: int = Query(1, ge=1),
    page_size: int = Query(PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    languages: str | None = None,
    search: str | None = None,
    ids: str | None = Query(None, pattern=r"^\d+(?:,\d+)*$", max_length=1000),
    topic: str | None = None,
    sort: str = Query(
        "popular",
        pattern="^(popular|popular7|title|author|added)$",
    ),
):
    country = request_country(request)
    works = filtered_works(languages, search, ids, country=country)
    if topic:
        works = [w for w in works if book_matches_topic(w, topic)]
    if ids and "," not in ids and not works:
        raise HTTPException(status_code=404, detail="book not found")
    if sort == "popular":
        works = rank_by_popularity(works)
    elif sort == "popular7":
        works = rank_by_popularity(works, days=POPULAR_DAYS_WEEK)
    elif sort == "added":
        works = annotate_reads(sorted(works, key=sort_key("added"), reverse=True))
    else:
        works = annotate_reads(sorted(works, key=sort_key(sort)))
    return bookset(request, works, page, page_size)


def filtered_works(languages: str | None, search: str | None, ids: str | None = None,
                   country: str = "XX") -> list:
    works = []
    for w in catalog().works:
        filtered = work_for_country(w, country)
        if filtered:
            works.append(filtered)

    if ids:
        wanted = [int(i) for i in ids.split(",") if i.strip()]
        wanted_set = set(wanted)
        matched = []
        for w in works:
            hit = next(
                (i for i in wanted if i in w["edition_ids"]), None
            )
            if hit is not None or w["id"] in wanted_set:
                matched.append(promote_edition(w, hit or w["id"]))
        works = matched

    if languages:
        langs = {l.strip().lower() for l in languages.split(",") if l.strip()}
        promoted = []
        for w in works:
            if not work_matches_language(w, langs):
                continue
            # Prefer an edition in a requested language as the visible one.
            edition = next(
                (
                    e
                    for e in w["editions"]
                    if langs & {l.lower() for l in e["languages"]}
                ),
                None,
            )
            promoted.append(promote_edition(w, edition["id"]) if edition else w)
        works = promoted

    if search:
        works = [w for w in works if work_matches_search(w, search)]
    return works


@app.get("/categories")
def get_categories(request: Request, languages: str | None = None, search: str | None = None):
    # with the catalog's language and search, the counts are what each genre would show
    return category_counts(filtered_works(languages, search, country=request_country(request)))


def _served_file(relative: str | None) -> Path | None:
    if not relative:
        return None
    path = (DATA_DIR / relative).resolve()
    if DATA_DIR not in path.parents or not path.is_file():
        return None
    return path


def edition_cache(edition: dict) -> dict:
    """Shared caches may keep only the files of editions free in every country."""
    return CACHE_HEADERS if is_universal(edition) else PRIVATE_CACHE


@app.get("/covers/{book_id}.jpg")
def get_cover(book_id: int, request: Request):
    cat = catalog()
    edition = cat.editions.get(book_id)
    if edition is None:
        raise HTTPException(status_code=404, detail="cover not found")
    if not edition_free_in_country(edition, request_country(request)):
        raise HTTPException(status_code=404, detail="cover not found")
    path = cover_file(edition["cover_path"], edition["work_id"])
    if path is None:
        raise HTTPException(status_code=404, detail="cover not found")
    return FileResponse(path, media_type="image/jpeg", headers=edition_cache(edition))


@app.get("/download/{book_id}.epub")
def download_book(book_id: int, request: Request):
    edition = catalog().editions.get(book_id)
    path = _served_file(edition["epub_path"]) if edition else None
    if path is None:
        raise HTTPException(status_code=404, detail="book not found")
    country = request_country(request)
    if not edition_free_in_country(edition, country):
        return deny_unavailable()
    # Full-file downloads (app install, "Download EPUB") count once. Ranged
    # reads from the web reader are many small requests; those go through
    # GET /reads/{id} instead so a single open is one count.
    if request.headers.get("range") is None:
        record_read(book_id)
    return FileResponse(
        path,
        media_type="application/epub+zip",
        filename=f"{book_id}.epub",
        headers=edition_cache(edition),
    )


@app.get("/reads/{book_id}")
def count_read(book_id: int, request: Request):
    """Anonymous open beacon: one increment per successful call, no body.

    The web reader calls this once when a book opens. No cookies, no body,
    Cache-Control: no-store. Returns 204 when the edition is served.
    """
    edition = catalog().editions.get(book_id)
    if edition is None:
        raise HTTPException(status_code=404, detail="book not found")
    if not edition_free_in_country(edition, request_country(request)):
        return deny_unavailable()
    record_read(book_id)
    return Response(status_code=204, headers=NO_STORE)


@app.get("/extra-info")
def get_extra_info(request: Request, title: str = ""):
    """Synopsis and page count for the edition the app is showing, looked up by
    its title (the app only sends the title). The description is the work's
    synopsis (Scrollia's own jacket copy from work.synopsis) in the edition's language
    when available, with its attribution."""
    empty = {"coverImage": "", "pageCount": 0, "description": ""}
    wanted = title.strip().lower()
    if not wanted:
        return empty
    cat = catalog()
    country = request_country(request)
    edition = next(
        (e for e in cat.editions.values()
         if e["title"].strip().lower() == wanted and edition_free_in_country(e, country)),
        None,
    )
    if edition is None:
        return empty
    record = cat.records.get(edition["work_id"])
    if record is None:
        return empty
    by_lang = {d["lang"]: d for d in record["descriptions"]}
    chosen = by_lang.get(edition["language"])
    if chosen is None and record["description"]:
        chosen = by_lang.get(record["description"]["lang"])
    description = ""
    if chosen:
        notes = ATTRIBUTION if chosen["origin"] != "scrollia" else (
            None if chosen["process"] == "human" else ATTRIBUTION_OWN_AI)
        note = notes.get(edition["language"], notes["en"]).format(lang=chosen["lang"]) if notes else ""
        description = f"{chosen['text']}\n\n{note}" if note else chosen["text"]
    return {
        "coverImage": "",
        "pageCount": edition["page_count"] or record["page_count"] or 0,
        "description": description,
    }


# --- Works API (v2, additive) ---------------------------------------------------

def resolve_work(work_or_edition_id: int) -> dict:
    """Full work record; an edition id finds its work (shared links may carry either)."""
    cat = catalog()
    record = cat.records.get(work_or_edition_id)
    if record is None and work_or_edition_id in cat.editions:
        record = cat.records.get(cat.editions[work_or_edition_id]["work_id"])
    if record is None:
        raise HTTPException(status_code=404, detail="work not found")
    return record


def visible_work(work_or_edition_id: int, request: Request) -> dict:
    """The work with the editions free in the visitor's country; 404 when none is."""
    record = record_for_country(resolve_work(work_or_edition_id), request_country(request))
    if record is None:
        raise HTTPException(status_code=404, detail="work not found")
    return record


def base_lang(code: str | None) -> str:
    return (code or "").split("-", 1)[0].lower()


def share_edition(record: dict, lang: str | None) -> dict:
    """Edition matching ?lang=, else the primary served edition."""
    want = base_lang(lang)
    if want:
        for edition in record["editions"]:
            if base_lang(edition["language"]) == want:
                return edition
    return record["editions"][0]


def share_title(record: dict, edition: dict, lang: str | None) -> str:
    want = base_lang(lang) or base_lang(edition["language"])
    titles = record.get("titles") or {}
    if want and titles.get(want):
        return titles[want]
    if want and base_lang(edition["language"]) == want:
        return edition["title"]
    return record["title"]


def share_synopsis(record: dict, lang: str | None) -> dict | None:
    """Synopsis in the requested language, then the work's lead, then any."""
    all_desc = list(record.get("descriptions") or [])
    if not all_desc and record.get("description"):
        all_desc = [record["description"]]
    if not all_desc:
        return None
    want = base_lang(lang)
    lead = base_lang((record.get("description") or {}).get("lang"))
    return (
        next((d for d in all_desc if base_lang(d.get("lang")) == want), None)
        or next((d for d in all_desc if base_lang(d.get("lang")) == lead), None)
        or all_desc[0]
    )


def clip_text(text: str, limit: int = 200) -> str:
    """At most `limit` characters, cut between words (Chinese has no spaces to cut at)."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if not text[limit - 1].isspace() and " " in cut[limit // 2:]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,;:") + "…"


# What a reader finds on the page, first in the description search engines show.
SHARE_LEAD = {
    "en": "Read {title} by {author} free online or download the EPUB.",
    "es": "Lee gratis {title}, de {author}, en línea o descarga el EPUB.",
    "fr": "Lisez gratuitement {title}, de {author}, en ligne ou téléchargez l’EPUB.",
    "de": "{title} von {author} kostenlos online lesen oder als EPUB herunterladen.",
    "it": "Leggi gratis {title}, di {author}, online o scarica l’EPUB.",
    "pt": "Leia grátis {title}, de {author}, online ou baixe o EPUB.",
    "zh": "免费在线阅读{author}的《{title}》，或下载 EPUB。",
}


def share_description(title: str, author: str, synopsis: str, lang: str) -> str:
    lead = SHARE_LEAD.get(lang, SHARE_LEAD["en"]).format(title=title, author=author) if author else ""
    return clip_text(f"{lead} {synopsis}".strip()) or f"{title}, free on Scrollia."


CC0_URL = "https://creativecommons.org/publicdomain/zero/1.0/"


def share_rights(edition: dict) -> tuple[str, str]:
    """Plain-language rights line and schema.org license URL for one edition."""
    process = edition.get("process")
    origin = edition.get("origin")
    since = edition.get("universal_since")
    since_bit = f" Free to use worldwide since {since}." if since else ""

    if process and process != "human":
        reviewed = " Human-reviewed." if edition.get("human_reviewed") else " Not yet human-reviewed."
        text = (
            f"Public-domain work. This {edition.get('language', '')} edition is a Scrollia "
            f"translation (process: {process}, CC0-1.0).{reviewed}{since_bit}"
        )
        return " ".join(text.split()), CC0_URL
    if origin == "scrollia" or process == "human":
        text = (
            f"Public-domain work. This edition is published by Scrollia "
            f"(CC0-1.0 for Scrollia's contributions).{since_bit}"
        )
        return " ".join(text.split()), CC0_URL
    text = (
        f"Public-domain work. Historical free edition"
        f"{f' in {edition['language']}' if edition.get('language') else ''}."
        f"{since_bit} Scrollia's packaging is CC0-1.0."
    )
    return " ".join(text.split()), CC0_URL


def share_page(record: dict, lang: str | None) -> str:
    """Minimal HTML with Open Graph / Twitter / JSON-LD for crawlers (no EPUB)."""
    edition = share_edition(record, lang)
    page_lang = base_lang(lang) or base_lang(edition["language"]) or "en"
    title = share_title(record, edition, page_lang)
    author = record.get("author") or ""
    synopsis = share_synopsis(record, page_lang)
    synopsis_text = (synopsis or {}).get("text") or ""
    description = share_description(title, author, synopsis_text, page_lang)
    other_titles = sorted({*(record.get("titles") or {}).values(),
                           *(e["title"] for e in record["editions"] if e.get("title"))} - {title})
    page_title = f"{title} — {author} · Scrollia" if author else f"{title} · Scrollia"
    canonical = f"{SITE_BASE}/book.html?id={record['id']}"
    cover = record.get("cover") or f"{PUBLIC_BASE}/works/{record['id']}/cover.jpg"
    languages = sorted({base_lang(e["language"]) for e in record["editions"] if e.get("language")})
    rights_text, license_url = share_rights(edition)
    process = edition.get("process")

    book_ld: dict = {
        "@context": "https://schema.org",
        "@type": "Book",
        "name": title,
        "url": canonical,
        "image": cover,
        "inLanguage": languages,
        "isAccessibleForFree": True,
        "license": license_url,
        "copyrightNotice": rights_text,
    }
    if other_titles:
        book_ld["alternateName"] = other_titles
    if record.get("wikidata"):
        book_ld["sameAs"] = f"https://www.wikidata.org/wiki/{record['wikidata']}"
    if author:
        book_ld["author"] = {"@type": "Person", "name": author}
    if record.get("year") is not None:
        book_ld["datePublished"] = str(record["year"])
    if process:
        book_ld["creativeWorkStatus"] = process

    esc = html.escape
    author_html = f'<p class="author">{esc(author)}</p>' if author else ""
    synopsis_html = f"<p>{esc(synopsis_text)}</p>" if synopsis_text else ""
    editions_html = "".join(
        f'<li lang="{esc(e["language"])}">{esc(e.get("title") or title)} ({esc(e["language"])})</li>'
        for e in record["editions"] if e.get("language"))
    process_meta = (
        f'  <meta name="scrollia:translation_process" content="{esc(process)}">\n'
        if process else ""
    )
    return f"""<!DOCTYPE html>
<html lang="{esc(page_lang)}">
<head>
  <meta charset="utf-8">
  <title>{esc(page_title)}</title>
  <meta name="description" content="{esc(description)}">
  <link rel="canonical" href="{esc(canonical)}">
  <meta property="og:type" content="book">
  <meta property="og:site_name" content="Scrollia">
  <meta property="og:title" content="{esc(page_title)}">
  <meta property="og:description" content="{esc(description)}">
  <meta property="og:url" content="{esc(canonical)}">
  <meta property="og:image" content="{esc(cover)}">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="{esc(page_title)}">
  <meta name="twitter:description" content="{esc(description)}">
  <meta name="twitter:image" content="{esc(cover)}">
{process_meta}  <script type="application/ld+json">{json.dumps(book_ld, ensure_ascii=False).replace("<", "\\u003c")}</script>
</head>
<body>
  <article>
    <h1>{esc(title)}</h1>
    {author_html}
    {synopsis_html}
    <ul>{editions_html}</ul>
    <p class="rights">{esc(rights_text)}</p>
    <p><a href="{esc(canonical)}">Read on Scrollia</a> · <a href="{esc(SITE_BASE)}/llms.txt">About Scrollia for AI</a></p>
  </article>
</body>
</html>
"""


class RatingInput(BaseModel):
    stars: int = Field(ge=1, le=5)


def visible_work_id(work_or_edition_id: int, request: Request) -> int:
    return int(visible_work(work_or_edition_id, request)["id"])


def bearer(request: Request) -> str | None:
    """The bearer token of the request; "" when the header is malformed."""
    value = request.headers.get("Authorization")
    if value is None:
        return None
    scheme, _, token = value.partition(" ")
    return token if scheme.lower() == "bearer" else ""


def rating_token(request: Request, required: bool = False) -> str | None:
    token = bearer(request)
    if token is None:
        if required:
            raise HTTPException(status_code=401, detail="rating token required")
        return None
    try:
        ratings.reader_hash(token)
    except ValueError:
        raise HTTPException(status_code=401, detail="invalid rating token") from None
    return token


def rating_response(result: dict) -> JSONResponse:
    return JSONResponse(result, headers=NO_STORE)


@app.get("/works/{work_id}/rating")
def get_work_rating(work_id: int, request: Request):
    work_id = visible_work_id(work_id, request)
    token = rating_token(request)
    return rating_response(ratings.get_rating(work_id, token))


@app.put("/works/{work_id}/rating")
def set_work_rating(work_id: int, payload: RatingInput, request: Request):
    work_id = visible_work_id(work_id, request)
    token = rating_token(request, required=True)
    return rating_response(ratings.set_rating(work_id, token, payload.stars))


@app.delete("/works/{work_id}/rating")
def delete_work_rating(work_id: int, request: Request):
    work_id = visible_work_id(work_id, request)
    token = rating_token(request, required=True)
    return rating_response(ratings.delete_rating(work_id, token))


# --- Accounts (accounts.py) ------------------------------------------------------

class AvatarInput(BaseModel):
    avatar: str = Field(max_length=20)


class BookPosition(BaseModel):
    edition: int
    block: int = Field(ge=0, le=10_000_000)
    fraction: float = Field(ge=0, le=1)
    at: int = Field(ge=0, le=10**14)


class BooksInput(BaseModel):
    books: list[BookPosition] = Field(max_length=accounts.MAX_BOOKS)


class CommentInput(BaseModel):
    text: str = Field(max_length=accounts.COMMENT_LENGTH * 2)  # accounts.py applies the limit once cleaned


class VoteInput(BaseModel):
    value: Literal[-1, 0, 1]


@app.exception_handler(accounts.Refused)
def refused(_: Request, error: accounts.Refused):
    return private({"detail": error.reason}, error.status)


def private(result: dict, status: int = 200) -> JSONResponse:
    return JSONResponse(result, status_code=status, headers=NO_STORE)


def signed_in(request: Request) -> dict:
    account = accounts.account_for(bearer(request))
    if account is None:
        raise HTTPException(status_code=401, detail="key", headers=NO_STORE)
    return account


def public_account(account: dict) -> dict:
    return {"name": account["name"], "avatar": account["avatar"], "speaks_from": accounts.speaks_from(account),
            "rules": account["rules_at"] is not None}


@app.post("/account")
def create_account():
    return private({"key": accounts.create_account()})


@app.get("/account")
def get_account(request: Request):
    return private(public_account(signed_in(request)))


@app.put("/account")
def set_account_avatar(payload: AvatarInput, request: Request):
    account = signed_in(request)
    accounts.set_avatar(account["id"], payload.avatar)
    return private(public_account({**account, "avatar": payload.avatar}))


@app.post("/account/name")
def reroll_account_name(request: Request):
    account = signed_in(request)
    return private(public_account({**account, "name": accounts.reroll_name(account)}))


@app.put("/account/rules")
def accept_rules(request: Request):
    """The reader accepts the community rules (scrollia.org/rules/); needed to comment."""
    account = signed_in(request)
    accounts.accept_rules(account["id"])
    return private(public_account({**account, "rules_at": True}))


@app.get("/account/blocked")
def get_blocked(request: Request):
    return private({"blocked": accounts.blocked(signed_in(request)["id"])})


@app.delete("/account/blocked/{name}")
def unblock_reader(name: str, request: Request):
    accounts.unblock(name, signed_in(request)["id"])
    return get_blocked(request)


@app.delete("/account")
def delete_account(request: Request):
    accounts.delete_account(signed_in(request)["id"])
    return private({"ok": True})


@app.get("/account/export")
def export_account(request: Request):
    return private(accounts.export(signed_in(request)["id"]))


@app.put("/account/books")
def sync_account_books(payload: BooksInput, request: Request):
    """Merge the reading positions of a device and return those of every device.
    An edition not free in the visitor's country, or withdrawn, is kept but not listed."""
    account = signed_in(request)
    cat, country = catalog(), request_country(request)
    known = [book.model_dump() for book in payload.books if book.edition in cat.editions]
    listed = []
    for book in accounts.sync_books(account["id"], known):
        edition = cat.editions.get(book["edition"])
        if edition is None or not edition_free_in_country(edition, country):
            continue
        listed.append({**book, "work": edition["work_id"], "title": edition["title"],
                       "author": cat.records[edition["work_id"]]["author"], "language": edition["language"]})
    return private({"books": listed})


@app.get("/account/comments")
def get_account_comments(request: Request):
    """The reader's own comments, with the title of each work still in the catalog."""
    account, records = signed_in(request), catalog().records
    return private({"comments": [
        {**comment, "title": records[comment["work"]]["title"], "titles": records[comment["work"]]["titles"]}
        for comment in accounts.comments_by(account["id"]) if comment["work"] in records]})


@app.get("/works/{work_id}/comments")
def get_comments(work_id: int, request: Request, before: int | None = Query(None, ge=1, le=2**62)):
    # A key that no longer exists still reads the comments, as any visitor does.
    account = accounts.account_for(bearer(request))
    return private(accounts.comments(visible_work_id(work_id, request), account and account["id"], before))


@app.post("/works/{work_id}/comments")
def add_comment(work_id: int, payload: CommentInput, request: Request):
    """Publish a comment and return the first page, which starts with it."""
    account = signed_in(request)
    work_id = visible_work_id(work_id, request)
    accounts.add_comment(work_id, account["id"], payload.text)
    return private(accounts.comments(work_id, account["id"]))


@app.delete("/comments/{comment_id}")
def delete_comment(comment_id: int, request: Request):
    accounts.delete_comment(comment_id, signed_in(request)["id"])
    return private({"ok": True})


@app.put("/comments/{comment_id}/vote")
def vote_comment(comment_id: int, payload: VoteInput, request: Request):
    return private(accounts.vote_comment(comment_id, signed_in(request)["id"], payload.value))


@app.post("/comments/{comment_id}/report")
def report_comment(comment_id: int):
    accounts.report_comment(comment_id)
    report_alerts.reported()
    return private({"ok": True})


@app.post("/comments/{comment_id}/report-reader")
def report_reader(comment_id: int):
    accounts.report_author(comment_id)
    report_alerts.reported()
    return private({"ok": True})


@app.post("/comments/{comment_id}/block")
def block_reader(comment_id: int, request: Request):
    """The reader stops seeing every comment of whoever wrote this one."""
    accounts.block_author(comment_id, signed_in(request)["id"])
    return private({"ok": True})


@app.get("/works/{work_id}")
def get_work(work_id: int, request: Request):
    """The work; an edition id also finds its work (shared links may carry either).

    Includes `reads` on the work and each edition: anonymous Scrollia
    opens/downloads in the last POPULAR_DAYS (0 when none). Editions not free
    in the visitor's country are omitted.
    """
    return annotate_reads([visible_work(work_id, request)])[0]


@app.get("/share/book", response_class=HTMLResponse)
def share_book(request: Request,
               id: int = Query(..., description="Work or edition id"),
               lang: str | None = Query(None, description="Preferred edition language")):
    """HTML card for crawlers (Open Graph, Twitter, JSON-LD Book). Humans still
    get book.html + JS; nginx routes preview bots here."""
    return HTMLResponse(share_page(visible_work(id, request), lang), headers=PRIVATE_CACHE)


@app.get("/works/{work_id}/cover.jpg")
def get_work_cover(work_id: int):
    # Resolved in load_catalog via work_cover_path: edition art beats typographic.
    cat = catalog()
    if work_id not in cat.records:
        raise HTTPException(status_code=404, detail="work not found")
    path = cover_file(cat.work_covers.get(work_id), work_id)
    if path is None:
        raise HTTPException(status_code=404, detail="cover not found")
    return FileResponse(path, media_type="image/jpeg", headers=CACHE_HEADERS)


_digests: dict[tuple, str] = {}


def file_entry(path: Path | None, url: str) -> dict | None:
    """url, bytes and sha256 of a served file; digests are cached by size and mtime."""
    if path is None:
        return None
    st = path.stat()
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _digests:
        h = hashlib.sha256()
        with path.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        _digests[key] = h.hexdigest()
    return {"url": url, "bytes": st.st_size, "sha256": _digests[key]}


@app.get("/catalog/manifest.json")
def get_manifest():
    """Universal editions only (docs/DATA-MODEL.md §13): size and sha256 so anyone
    can mirror without a country filter. Regional historicals are omitted."""
    cat = catalog()
    works = []
    for w in cat.works:
        record = cat.records[cat.editions[w["id"]]["work_id"]]
        cover = cover_file(cat.work_covers.get(record["id"]), record["id"])
        editions = []
        for e in record["editions"]:
            if not is_universal(e):
                continue
            epub = _served_file(cat.editions[e["id"]]["epub_path"])
            entry = {k: e[k] for k in ("id", "language", "full_title", "origin", "process", "human_reviewed",
                                       "revision", "universal_since", "status") if k in e}
            entry["translators"] = e["translators"]
            entry["files"] = [f for f in [file_entry(epub, e["formats"]["application/epub+zip"])] if f]
            editions.append(entry)
        if not editions:
            continue
        works.append({
            "id": record["id"], "title": record["title"], "author": record["author"],
            "authors": editions[0].get("authors") or record["editions"][0]["authors"],
            "cover": file_entry(cover, record["cover"]),
            "editions": editions,
        })
    return {
        "catalog": "scrollia",
        "generated": datetime.fromtimestamp(DB_PATH.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "license": "CC0-1.0 for Scrollia's contributions; listed editions are in the public domain "
                   "in every country (universal_since). Country-specific editions are not in this dump.",
        "works": works,
    }


def site_card(cat: Catalog, w: dict) -> dict:
    """One shelf card for GET /site: canonical work fields plus edition covers."""
    edition = cat.editions[w["id"]]
    record = cat.records[edition["work_id"]]
    edition_covers: dict[str, str] = {}
    for e in w["editions"]:
        lang = cat.editions[e["id"]]["language"]
        edition_covers.setdefault(lang, e["formats"]["image/jpeg"])
    return {
        "id": record["id"],
        "title": record["title"],
        "titles": dict(record.get("titles") or w.get("titles") or {}),
        "covers": edition_covers,
        "author": record["author"],
        "language": edition["language"],
        "cover": record["cover"],
        "original_cover": w["formats"].get("image/jpeg"),
        "epub": w["formats"]["application/epub+zip"],
        "added": w.get("added") or record.get("added"),
        "reads": int(w.get("reads") or 0),
    }


@app.get("/site")
def get_site(request: Request, limit: int = Query(12, ge=1, le=100)):
    """Catalog summary for the website: how many works, in which languages,
    the most-read works on Scrollia (fallback: Gutenberg popularity), and the
    newest additions. Filtered to editions free in the visitor's country."""
    cat = catalog()
    country = request_country(request)
    works = [fw for w in cat.works if (fw := work_for_country(w, country))]
    languages: dict[str, int] = {}
    for w in works:
        for lang in w["languages"]:
            languages[lang] = languages.get(lang, 0) + 1
    featured = rank_by_popularity(works)
    recent_works = annotate_reads(sorted(works, key=sort_key("added"), reverse=True))
    return {
        "works": len(works),
        "country": country,
        "languages": dict(sorted(languages.items(), key=lambda kv: (-kv[1], kv[0]))),
        "featured": [site_card(cat, w) for w in featured[:limit]],
        "recent": [site_card(cat, w) for w in recent_works[:limit]],
    }


@app.post("/donations/webhooks/kofi")
async def kofi_webhook(request: Request):
    """Ko-fi payment notifications (donations/kofi.py). 200 only once stored, so
    Ko-fi retries anything we could not save; duplicates are ignored."""
    from urllib.parse import parse_qs
    from donations import kofi
    body = await request.body()
    if len(body) > 64_000:
        raise HTTPException(status_code=413)
    raw = parse_qs(body.decode("utf-8", "replace")).get("data", [""])[0]
    conn = donation_store.connect()
    try:
        kofi.record(conn, raw)
    except kofi.Rejected:
        raise HTTPException(status_code=400, detail="rejected")
    finally:
        conn.close()
    return {"ok": True}


@app.get("/donations/fund")
def get_donation_fund():
    """Public aggregates of the donation addresses, kept by `python3 -m donations
    watch`: balance per asset and monthly USD received. Never single donations."""
    if not donation_store.DB_PATH.exists():
        raise HTTPException(status_code=503, detail="donation ledger unavailable")
    conn = donation_store.connect(readonly=True)
    try:
        summary = donation_store.fund_summary(conn, donation_config())
    except sqlite3.OperationalError:
        summary = None
    finally:
        conn.close()
    if summary is None:
        raise HTTPException(status_code=503, detail="donation ledger unavailable")
    return JSONResponse(summary, headers={"Cache-Control": "public, max-age=60"})


@app.get("/health")
def health():
    return {"status": "ok", "service": "scrollia-api"}
