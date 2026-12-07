"""Stage 1 — ingest: metadata from Gutendex, blobs from the mirror or Gutenberg,
and the Standard Ebooks edition when one exists for the same transcription.

Usage (from repos/scrollia-api):
  python3 -m pipeline.ingest --poc                       # the 40 PoC editions
  python3 -m pipeline.ingest --ids 1342,2701             # explicit ids
  python3 -m pipeline.ingest --popular 100 --languages es # top-N by downloads
  options: --no-files (metadata only), --no-se (skip Standard Ebooks)

Resumable: Gutendex/GitHub responses are cached under pipeline_cache/ and
files already on disk are never downloaded again.
"""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

from .common import (
    API_DIR, BOOKS_DIR, CACHE_DIR, COVERS_DIR, MIRROR_DIR, FetchError, cached_json,
    connect, download, http_get, now_iso, setup_logging, slugify, split_title,
)

log = setup_logging("ingest")

GUTENDEX = "https://gutendex.com/books/"
GUTENDEX_CACHE = CACHE_DIR / "gutendex"
SE_CACHE = CACHE_DIR / "standardebooks"
SE_SITE = "https://standardebooks.org"
SE_REPOS_API = "https://api.github.com/orgs/standardebooks/repos?per_page=100&page={page}"
SE_OPF_RAW = "https://raw.githubusercontent.com/standardebooks/{repo}/master/src/epub/content.opf"

EPUB_MAGIC = (b"PK\x03\x04",)
JPEG_MAGIC = (b"\xff\xd8\xff",)
MIN_EPUB_BYTES = 51200
MIN_COVER_BYTES = 4096


# --- Edition ids ---------------------------------------------------------------

def poc_ids() -> list[int]:
    editions = json.loads((API_DIR / "editions.json").read_text(encoding="utf-8"))
    return [e["id"] for e in editions]


def popular_ids(limit: int, languages: str) -> list[int]:
    """Top Gutendex books by downloads. List pages carry full records, which are
    written to the per-id cache so no second request is needed."""
    ids: list[int] = []
    page = 1
    while len(ids) < limit:
        cache = GUTENDEX_CACHE / f"popular-{languages.replace(',', '+')}-{page}.json"
        url = f"{GUTENDEX}?sort=popular&languages={languages}&page={page}"
        data = cached_json(cache, url, pause=2.0, timeout=180)
        if not data or not data.get("results"):
            break
        for book in data["results"]:
            per_id = GUTENDEX_CACHE / f"{book['id']}.json"
            if not per_id.exists():
                per_id.write_text(json.dumps(book, ensure_ascii=False), encoding="utf-8")
            if book.get("media_type") == "Text":
                ids.append(book["id"])
        if not data.get("next"):
            break
        page += 1
    return ids[:limit]


def gutendex_record(gid: int) -> dict | None:
    return cached_json(GUTENDEX_CACHE / f"{gid}.json", f"{GUTENDEX}{gid}/", pause=1.0)


# --- Gutenberg files -------------------------------------------------------------

def mirror_epub(gid: int) -> Path | None:
    """An EPUB already in the local mirror (data/), if the mirror carries one."""
    digits = str(gid)
    sub = "0" if gid < 10 else "/".join(digits[:-1])
    folder = MIRROR_DIR / sub / digits
    if folder.is_dir():
        for candidate in sorted(folder.glob("*.epub")):
            return candidate
    return None


def fetch_gutenberg_files(gid: int) -> None:
    epub = BOOKS_DIR / f"{gid}.epub"
    if not epub.exists():
        local = mirror_epub(gid)
        if local is not None:
            epub.parent.mkdir(parents=True, exist_ok=True)
            epub.write_bytes(local.read_bytes())
        else:
            # pglaf first: gutenberg.org often returns long 503s; fail-fast there
            # still leaves these as fallbacks when the mirror lacks a file.
            urls = [
                f"https://gutenberg.pglaf.org/cache/epub/{gid}/pg{gid}-images.epub",
                f"https://gutenberg.pglaf.org/cache/epub/{gid}/pg{gid}.epub",
                f"https://www.gutenberg.org/ebooks/{gid}.epub3.images",
                f"https://www.gutenberg.org/ebooks/{gid}.epub.images",
            ]
            for url in urls:
                if download(url, epub, min_bytes=MIN_EPUB_BYTES, magic=EPUB_MAGIC):
                    break
            else:
                log.warning("epub download failed for %s", gid)
    cover = COVERS_DIR / f"{gid}.jpg"
    if not cover.exists():
        for url in (
            f"https://gutenberg.pglaf.org/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
            f"https://www.gutenberg.org/cache/epub/{gid}/pg{gid}.cover.medium.jpg",
        ):
            if download(url, cover, min_bytes=MIN_COVER_BYTES, magic=JPEG_MAGIC):
                break
        else:
            log.warning("cover download failed for %s", gid)


# --- Standard Ebooks ---------------------------------------------------------------

def se_repos() -> list[str]:
    """Book repositories of the Standard Ebooks GitHub org (author_title[_translator])."""
    cache = SE_CACHE / "repos.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    names: list[str] = []
    page = 1
    while True:
        batch = json.loads(http_get(SE_REPOS_API.format(page=page), pause=1.0))
        if not batch:
            break
        names.extend(r["name"] for r in batch if "_" in r["name"] and not r.get("archived"))
        page += 1
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(sorted(names)), encoding="utf-8")
    return sorted(names)


def se_sources(repo: str) -> list[int]:
    """Gutenberg ebook ids an SE production declares as its source (dc:source)."""
    cache = SE_CACHE / "opf" / f"{repo}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    try:
        opf = http_get(SE_OPF_RAW.format(repo=repo), pause=0.5).decode("utf-8", "replace")
        ids = sorted({int(m) for m in re.findall(r"gutenberg\.org/ebooks/(\d+)", opf)})
    except FetchError:
        ids = []
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(ids), encoding="utf-8")
    return ids


def se_book_url(repo: str) -> str:
    """The production's page, from the OPF dc:identifier. The repo name can't be
    mapped reliably: several translators share one path segment
    (".../war-and-peace/louise-maude_aylmer-maude")."""
    cache = SE_CACHE / "url" / f"{repo}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    url = f"{SE_SITE}/ebooks/{repo.replace('_', '/')}"
    try:
        opf = http_get(SE_OPF_RAW.format(repo=repo), pause=0.5).decode("utf-8", "replace")
        found = re.search(r"<dc:identifier[^>]*>\s*(?:url:)?(https://standardebooks\.org/ebooks/[^<\s]+)",
                          opf)
        if found:
            url = found.group(1).rstrip("/")
    except FetchError:
        pass
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(url), encoding="utf-8")
    return url


def _se_files(repo: str) -> dict:
    url = se_book_url(repo)
    return {
        "repo": repo,
        "url": url,
        "epub": f"{url}/downloads/{repo}.epub?source=download",
        "cover": f"{url}/downloads/cover.jpg",
    }


def _title_slugs(title: str) -> set[str]:
    main, _ = split_title(title)
    slug = slugify(re.sub(r"['’]", "", main))
    return {slug, re.sub(r"^(the|a|an)-", "", slug)}


def se_pg_index() -> dict[int, list[str]]:
    """Gutenberg id → SE repos that declare it as dc:source (from cached OPFs)."""
    cache = SE_CACHE / "pg_map.json"
    if cache.exists():
        return {int(k): v for k, v in json.loads(cache.read_text(encoding="utf-8")).items()}
    index: dict[int, list[str]] = {}
    for repo in se_repos():
        for gid in se_sources(repo):
            index.setdefault(gid, []).append(repo)
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({str(k): v for k, v in sorted(index.items())}), encoding="utf-8")
    return index


def _pick_se_repo(gid: int, record: dict, repos: list[str]) -> str | None:
    """Prefer the SE production of this transcription; title slug breaks ties."""
    by_source = se_pg_index().get(gid) or []
    if by_source:
        # Prefer originals (author_title) over translations (author_title_translator…).
        by_source = sorted(by_source, key=lambda r: (r.count("_"), len(r)))
        return by_source[0]
    slugs = _title_slugs(record["title"])
    for repo in repos:
        parts = repo.split("_")
        if len(parts) < 2 or not ({parts[1], re.sub(r"^(the|a|an)-", "", parts[1])} & slugs):
            continue
        if gid in se_sources(repo):
            return repo
    return None


def se_match(gid: int, record: dict, repos: list[str]) -> dict | None:
    """The SE edition produced from this exact Gutenberg transcription, or None.
    Uses the OPF dc:source index when cached; otherwise title slug + OPF check."""
    cache = SE_CACHE / "match" / f"{gid}.json"
    if cache.exists():
        cached = json.loads(cache.read_text(encoding="utf-8"))
        if not cached:
            return None
        fresh = _se_files(cached["repo"])
        if fresh != cached:  # normalize reads this file: keep its URLs current
            cache.write_text(json.dumps(fresh), encoding="utf-8")
        return fresh
    repo = _pick_se_repo(gid, record, repos)
    match = _se_files(repo) if repo else None
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(match), encoding="utf-8")
    return match


def fetch_se_files(match: dict) -> None:
    repo = match["repo"]
    epub = BOOKS_DIR / "se" / f"{repo}.epub"
    if not epub.exists() and not download(
        match["epub"], epub, min_bytes=MIN_EPUB_BYTES, magic=EPUB_MAGIC, pause=2.0
    ):
        log.warning("Standard Ebooks epub download failed for %s", repo)
    cover = COVERS_DIR / "se" / f"{repo}.jpg"
    if not cover.exists() and not download(
        match["cover"], cover, min_bytes=MIN_COVER_BYTES, magic=JPEG_MAGIC, pause=2.0
    ):
        log.warning("Standard Ebooks cover download failed for %s", repo)


# --- Main --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--poc", action="store_true", help="the PoC editions (editions.json)")
    parser.add_argument("--ids", default="", help="comma-separated Gutenberg ids")
    parser.add_argument("--popular", type=int, default=0, help="top-N popular ids")
    parser.add_argument("--languages", default="en", help="languages for --popular")
    parser.add_argument("--no-files", action="store_true")
    parser.add_argument("--no-se", action="store_true")
    args = parser.parse_args(argv)

    ids: list[int] = []
    if args.poc:
        ids += poc_ids()
    ids += [int(i) for i in args.ids.split(",") if i.strip()]
    if args.popular:
        ids += popular_ids(args.popular, args.languages)
    ids = list(dict.fromkeys(ids))
    if not ids:
        parser.error("nothing to ingest: use --poc, --ids or --popular")

    conn = connect()
    stamp = now_iso()
    conn.executemany(
        "INSERT OR IGNORE INTO ingested(gutenberg_id, requested_at) VALUES (?, ?)",
        [(i, stamp) for i in ids],
    )
    conn.commit()

    repos = [] if args.no_se else se_repos()
    se_found = 0
    for n, gid in enumerate(ids, 1):
        try:
            record = gutendex_record(gid)
        except FetchError as e:
            log.warning("%s: Gutendex fetch failed (%s); skipping for now", gid, e)
            continue
        if record is None:
            log.warning("%s: not found in Gutendex", gid)
            continue
        if not args.no_files:
            fetch_gutenberg_files(gid)
        if repos and "en" in record.get("languages", []):
            match = se_match(gid, record, repos)
            if match:
                se_found += 1
                if not args.no_files:
                    fetch_se_files(match)
        if n % 25 == 0:
            log.info("%d/%d ingested", n, len(ids))
    log.info("done: %d ids, %d with a Standard Ebooks edition", len(ids), se_found)


if __name__ == "__main__":
    main()
