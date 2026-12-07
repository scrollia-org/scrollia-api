"""Shared pieces of the content pipeline: paths, SQLite schema, polite HTTP.

Every stage is a separate, re-runnable script (python3 -m pipeline.<stage>).
Expensive work (network fetches, downloads, cover renders) is cached on disk
or recorded in the database so re-running a stage skips what is done.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API_DIR = Path(__file__).resolve().parent.parent
PROJECT_DIR = API_DIR.parent.parent
DB_PATH = API_DIR / "scrollia.db"
BOOKS_DIR = API_DIR / "books"
COVERS_DIR = API_DIR / "covers"
WORK_COVERS_DIR = COVERS_DIR / "work"
CACHE_DIR = API_DIR / "pipeline_cache"
MIRROR_DIR = Path(os.environ.get("SCROLLIA_MIRROR_DIR", PROJECT_DIR / "data"))
PIPELINE_DIR = Path(__file__).resolve().parent
OVERRIDES_FILE = PIPELINE_DIR / "overrides.json"
CANON_FILE = PIPELINE_DIR / "canon.json"
CURATION_FILE = API_DIR / "curation.json"
MERGES_REPORT = API_DIR / "merges-report.md"

USER_AGENT = "scrollia-pipeline/0.1 (+https://scrollia.org; public-domain library)"

SCHEMA_VERSION = 1
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- Gutenberg ids requested by ingest; later stages process exactly these.
CREATE TABLE IF NOT EXISTS ingested (
    gutenberg_id INTEGER PRIMARY KEY,
    requested_at TEXT NOT NULL
);

-- One row per edition. id is the Gutenberg ebook id: the id the app stores.
CREATE TABLE IF NOT EXISTS editions (
    id INTEGER PRIMARY KEY,
    work_id INTEGER,
    source TEXT NOT NULL,                 -- gutenberg | standardebooks | scrollia
    source_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    title TEXT NOT NULL,
    subtitle TEXT,
    raw_title TEXT,                       -- title exactly as Gutenberg/Gutendex has it
    authors_json TEXT NOT NULL,           -- [{name, display, birth_year, death_year}]
    translators_json TEXT NOT NULL,
    language TEXT NOT NULL,               -- ISO 639-1 of the text
    languages_json TEXT NOT NULL,
    subjects_json TEXT NOT NULL,
    bookshelves_json TEXT NOT NULL,
    copyright INTEGER,
    media_type TEXT,
    download_count INTEGER NOT NULL DEFAULT 0,
    epub_path TEXT,                       -- relative to repos/scrollia-api; served file
    cover_path TEXT,                      -- publisher cover (fallback)
    gutenberg_epub_path TEXT,
    verified INTEGER NOT NULL DEFAULT 0,
    verify_error TEXT,
    text_chars INTEGER,
    page_count INTEGER,
    wikidata_item TEXT,
    wikidata_work TEXT,
    origin TEXT,                          -- content store editions: historical | scrollia
    process TEXT,                         -- own translations: human | ai-assisted | ai
    human_reviewed INTEGER,               -- own translations: 1 once a person reviewed it
    status TEXT,                          -- content store status (published, editorial…)
    revision INTEGER,                     -- content store revision of the edition
    universal_since TEXT,                 -- free everywhere from (docs/DATA-MODEL.md §8)
    available_since_json TEXT,            -- {ISO country: YYYY-MM-DD} free-from dates
    input_signature TEXT,
    updated_at TEXT
);
CREATE INDEX IF NOT EXISTS editions_work ON editions(work_id);

CREATE TABLE IF NOT EXISTS works (
    id INTEGER PRIMARY KEY,               -- primary edition id (stable)
    qid TEXT,
    qid_source TEXT,                      -- 'gutenberg' (P2034 link) | 'search' (title+author)
    canonical_title TEXT NOT NULL,
    canonical_author TEXT,                -- "Last, First"
    canonical_author_display TEXT,        -- "First Last"
    year INTEGER,
    genre TEXT,
    description TEXT,
    description_lang TEXT,
    description_source TEXT,              -- attribution line
    description_url TEXT,
    cover_path TEXT,                      -- generated typographic cover
    cover_signature TEXT,
    page_count INTEGER,
    download_count INTEGER NOT NULL DEFAULT 0,
    primary_edition_id INTEGER,
    merge_evidence TEXT,
    whitelisted INTEGER NOT NULL DEFAULT 0,
    curation_note TEXT,
    enriched_at TEXT,
    added TEXT                               -- YYYY-MM-DD when the work entered the public catalog
);

-- Synopses per language: Scrollia's own (CC0, from the content store) or the
-- Wikipedia lead section (CC BY-SA, attribution required).
CREATE TABLE IF NOT EXISTS descriptions (
    work_id INTEGER NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    source_url TEXT NOT NULL,             -- '' for Scrollia's own
    license TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'wikipedia',  -- wikipedia | scrollia
    process TEXT,                         -- own synopses: human | ai-assisted | ai
    human_reviewed INTEGER,               -- own synopses: 1 once a person reviewed it
    PRIMARY KEY (work_id, lang)
);

-- UI labels per language from work.titles (independent of editions).
CREATE TABLE IF NOT EXISTS work_titles (
    work_id INTEGER NOT NULL,
    lang TEXT NOT NULL,
    title TEXT NOT NULL,
    PRIMARY KEY (work_id, lang)
);

-- Editions dropped by a stage, and why ("fewer good books over broken ones").
CREATE TABLE IF NOT EXISTS exclusions (
    edition_id INTEGER PRIMARY KEY,
    stage TEXT NOT NULL,
    reason TEXT NOT NULL,
    at TEXT NOT NULL
);

-- What the API may serve: whitelisted + verified + enriched, nothing else.
CREATE VIEW IF NOT EXISTS catalog_works AS
    SELECT * FROM works w
    WHERE w.whitelisted = 1
      AND w.enriched_at IS NOT NULL
      AND w.cover_path IS NOT NULL
      AND EXISTS (SELECT 1 FROM editions e WHERE e.work_id = w.id AND e.verified = 1);

CREATE VIEW IF NOT EXISTS catalog_editions AS
    SELECT e.* FROM editions e
    JOIN catalog_works w ON e.work_id = w.id
    WHERE e.verified = 1;
"""


def setup_logging(stage: str) -> logging.Logger:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stdout,
    )
    return logging.getLogger(stage)


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect(path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _add_missing_columns(conn)
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return conn


def _add_missing_columns(conn: sqlite3.Connection) -> None:
    """Columns added after a table was first created (CREATE IF NOT EXISTS won't add them)."""
    added = {"editions": {"raw_title": "TEXT", "origin": "TEXT", "process": "TEXT", "human_reviewed": "INTEGER",
                          "status": "TEXT", "revision": "INTEGER", "universal_since": "TEXT",
                          "available_since_json": "TEXT"},
             "works": {"qid_source": "TEXT", "added": "TEXT"},
             "descriptions": {"origin": "TEXT NOT NULL DEFAULT 'wikipedia'", "process": "TEXT",
                              "human_reviewed": "INTEGER"}}
    for table, columns in added.items():
        present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in present:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))


def rel(path: Path) -> str:
    return str(path.relative_to(API_DIR))


# --- Polite HTTP -------------------------------------------------------------

_last_request: dict[str, float] = {}


class FetchError(Exception):
    pass


def http_get(url: str, *, pause: float = 1.0, timeout: int = 90, retries: int = 3,
             accept: str | None = None, accept_language: str | None = None) -> bytes:
    """GET with a per-host pause between requests and backoff on errors."""
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(1, retries + 1):
        wait = _last_request.get(host, 0) + pause - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        headers = {"User-Agent": USER_AGENT}
        if accept:
            headers["Accept"] = accept
        if accept_language:
            headers["Accept-Language"] = accept_language
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):
                raise FetchError(f"{e.code} {url}") from e
            # 503 with a long Retry-After (gutenberg.org outages): fail this URL
            # so callers can try the next mirror instead of burning all retries.
            if e.code == 503:
                retry_after = e.headers.get("Retry-After", "")
                if retry_after.isdigit() and int(retry_after) >= 60:
                    raise FetchError(f"503 {url} (Retry-After {retry_after})") from e
            err: Exception = e
            if e.code == 429:
                retry_after = e.headers.get("Retry-After", "")
                time.sleep(int(retry_after) if retry_after.isdigit() else 30 * attempt)
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        finally:
            _last_request[host] = time.monotonic()
        time.sleep(5 * attempt)
    raise FetchError(f"{url}: {err}")


def cached_json(cache_path: Path, url: str, **kwargs) -> dict | None:
    """JSON from cache, fetching once. 404s are cached as null so they are not retried.
    Temporary errors (503/429/network) propagate without writing the cache."""
    if cache_path.exists():
        return json.loads(cache_path.read_text(encoding="utf-8"))
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(http_get(url, **kwargs))
    except FetchError as e:
        if not str(e).startswith(("404", "410")):
            raise
        data = None
    cache_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def download(url: str, dest: Path, *, min_bytes: int, magic: tuple[bytes, ...],
             pause: float = 1.5) -> bool:
    """Download to dest atomically; keep it only if big enough and of the right type."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = http_get(url, pause=pause, timeout=180)
    except FetchError:
        return False
    if len(data) < min_bytes or not data.startswith(magic):
        return False
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return True


# --- Text normalization ------------------------------------------------------

def strip_accents(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    )


def split_title(raw: str) -> tuple[str, str | None]:
    """Gutenberg titles pack subtitles after a newline, ':' or '; Or,'."""
    text = re.sub(r"\s*\r?\n\s*", "\n", raw.strip())
    for sep in ("\n", ": ", "; "):
        start = 0
        while (pos := text.find(sep, start)) != -1:
            head, tail = text[:pos], text[pos + len(sep):]
            # "Dictionary (part 1 of 4: A-D)": a separator inside brackets isn't one.
            if head.strip() and head.count("(") == head.count(")") \
                    and head.count("[") == head.count("]"):
                return head.strip(), re.sub(r"\s+", " ", tail).strip() or None
            start = pos + len(sep)
    return re.sub(r"\s+", " ", text), None


def title_key(title: str) -> str:
    main, _ = split_title(title)
    key = strip_accents(main).lower()
    key = re.sub(r"^(the|a|an|el|la|los|las|le|les|il|lo|der|die|das)\s+", "", key)
    return re.sub(r"[^a-z0-9]+", " ", key).strip()


def display_name(name: str) -> str:
    """'Dostoyevsky, Fyodor' -> 'Fyodor Dostoyevsky'. Keeps names without a comma.
    Gutenberg puts a title after a second comma ('Pardo Bazán, Emilia, condesa de',
    'Tolstoy, Leo, graf'): it is dropped, except a suffix such as 'Jr.'."""
    name = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
    if "," in name:
        last, first, *rest = [p.strip() for p in name.split(",")]
        if first:
            suffix = "".join(f" {r}" for r in rest if re.fullmatch(r"(?:Jr|Sr)\.?|[IVX]+", r))
            if re.match(r"of\s", first):  # 'Augustine, of Hippo, Saint'
                return f"{last} {first}{suffix}"
            if re.fullmatch(r"[A-Z]\w+ of \w.*", first):  # 'Marcus Aurelius, Emperor of Rome'
                return f"{last}{suffix}"
            return f"{first} {last}{suffix}"
    return name


def surname_key(name: str) -> str:
    last = name.split(",", 1)[0] if "," in name else (name.split() or [""])[-1]
    return re.sub(r"[^a-z]+", "", strip_accents(last).lower())


# Letters NFKD leaves whole; transliterated as Standard Ebooks does in its repo names.
LATIN_LETTERS = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ß": "ss", "ł": "l", "đ": "d", "þ": "th",
                               "ð": "d", "ı": "i"})


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", strip_accents(text).lower().translate(LATIN_LETTERS)).strip("-")
