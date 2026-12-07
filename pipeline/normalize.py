"""Stage 2 — normalize: one verified, normalized record per ingested edition.

For every ingested Gutenberg id: split title/subtitle, canonical authors
("Last, First" + display form), language, subjects; pick the served EPUB
(Scrollia's own build from the content store when it exists, then Standard
Ebooks, else Gutenberg) and verify it with the verify_files.py rules (valid
zip, OPF present; cover is a valid JPEG). Anything broken is excluded with a
logged reason. Scrollia editions with no Gutenberg id (our own translations)
are normalized from the store alone. Editions the store does not serve
(retired, not free everywhere, unreviewed) are excluded, Gutenberg ids
included, so a retired translation never comes back as a Gutenberg EPUB.

Usage (from repos/scrollia-api):  python3 -m pipeline.normalize [--force]

Resumable: an edition whose inputs (metadata + files) did not change since
its last normalization is skipped.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import sys
import zipfile
from pathlib import Path

from .common import (
    API_DIR, BOOKS_DIR, CACHE_DIR, COVERS_DIR, connect, display_name, now_iso, rel,
    setup_logging, split_title,
)

sys.path.insert(0, str(API_DIR))
from verify_files import cover_ok, epub_ok  # noqa: E402  (shared verification rules)

log = setup_logging("normalize")

# Bump when normalization logic changes, so unchanged inputs are re-normalized.
NORMALIZE_VERSION = 6
CHARS_PER_PAGE = 1800  # a printed paperback page, roughly
# Each Han or kana character is a word or syllable, not a letter.
CHARS_PER_PAGE_BY_LANGUAGE = {"zh": 600, "ja": 600}
MAX_COVER_WIDTH = 600
GUTENBERG_URL = "https://www.gutenberg.org/ebooks/{id}"
TAG_RE = re.compile(r"<[^>]+>")
SKIP_DOCS = re.compile(r"(cover|toc|nav|titlepage|imprint|colophon|uncopyright|wrap)", re.I)


def signature(*paths: Path, extra: str = "") -> str:
    h = hashlib.sha1(f"v{NORMALIZE_VERSION};{extra};".encode())
    for p in paths:
        if p.exists():
            st = p.stat()
            h.update(f"{p.name}:{st.st_size}:{int(st.st_mtime)};".encode())
        else:
            h.update(f"{p.name}:missing;".encode())
    return h.hexdigest()


def shrink_cover(path: Path) -> None:
    """Standard Ebooks covers are print-sized (1400×2100, ~600 KB); the app only needs
    list/detail sizes, like Gutenberg's medium covers."""
    width = subprocess.run(["magick", "identify", "-format", "%w", f"{path}[0]"],
                           capture_output=True, text=True).stdout.strip()
    if width.isdigit() and int(width) > MAX_COVER_WIDTH:
        subprocess.run(["magick", str(path), "-resize", f"{MAX_COVER_WIDTH}x", "-strip",
                        "-quality", "85", str(path)], check=True, capture_output=True)


def page_count(chars: int | None, language: str) -> int | None:
    if not chars:
        return None
    return max(1, math.ceil(chars / CHARS_PER_PAGE_BY_LANGUAGE.get(language, CHARS_PER_PAGE)))


def text_chars(epub: Path) -> int:
    """Visible characters of the book's content documents (front/back matter skipped)."""
    total = 0
    with zipfile.ZipFile(epub) as zf:
        for name in zf.namelist():
            if not name.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            if SKIP_DOCS.search(Path(name).name):
                continue
            html = zf.read(name).decode("utf-8", "replace")
            body = html.split("<body", 1)[-1]
            text = TAG_RE.sub(" ", body)
            total += len(re.sub(r"\s+", " ", text).strip())
    return total


def authors_of(people: list[dict]) -> list[dict]:
    return [
        {
            "name": p["name"],
            "display": display_name(p["name"]),
            "birth_year": p.get("birth_year"),
            "death_year": p.get("death_year"),
        }
        for p in people
    ]


def scrollia_editions() -> dict[int, dict]:
    """{edition_id: edition} for every edition in the content store, retired ones
    included, with whether Scrollia serves it (see pipeline.build)."""
    from . import build, content, rights
    conn = content.connect()
    found = {}
    for slug in content.work_slugs(conn):
        view = content.work_view(conn, slug, include_retired=True)
        for e in view["editions"]:
            ed = dict(e["data"])
            ed["_servable"], ed["_why"] = build.servable(view, e)
            ed["_work"] = view["work"]["data"]
            ed["_persons"] = view["persons"]
            ed["_revision"] = build.state_key(view, e)
            ed["_number"] = e["number"]
            ed["_universal_since"], _ = rights.universal_since(view["work"]["data"], e["data"], view["persons"])
            ed["_available_since"] = available_since_map(ed)
            # Distinct paths only when historical + Scrollia share a language.
            lang = ed["language"]
            siblings = [x["data"] for x in view["editions"]
                        if x["data"]["language"] == lang and x["data"]["status"] != "retired"]
            dual = len({s.get("origin") for s in siblings}) > 1
            suffix = ".scrollia" if dual and ed.get("origin") == "scrollia" else ""
            ed["_epub"] = build.OUT_BOOKS / f"{slug}.{lang}{suffix}.epub"
            ed["_cover"] = build.edition_cover_paths(slug, f"{lang}{suffix}")[1]
            ed["_source_id"] = f"{slug}/{ed['language']}"
            found[int(e["id"])] = ed
    return found


def typographic(own: dict) -> bool:
    """A store work with no cover art: its editions show the work's typographic
    cover (DESIGN.md §17), never the Gutenberg one."""
    return not own["_work"].get("cover_art")


def people_of(ids: list[str], persons: dict[str, dict]) -> list[dict]:
    return [{"name": p["name"], "display": p["display"],
             "birth_year": (p.get("birth") or {}).get("year"), "death_year": (p.get("death") or {}).get("year")}
            for p in (persons[i] for i in ids)]


def translators_of(ed: dict) -> list[dict]:
    return people_of([c["person"] for c in ed.get("contributors", []) if c["role"] == "translator"],
                     ed["_persons"])


def available_since_map(ed: dict) -> dict[str, str]:
    """country → ISO date from which this store edition is free there."""
    from . import rights
    work, persons = ed["_work"], ed["_persons"]
    out: dict[str, str] = {}
    for code, entry in (rights.RULES.get("countries") or {}).items():
        if not isinstance(entry, dict) or "death_term_years" not in entry:
            continue
        since, _ = rights.free_since(work, ed, persons, code)
        if since:
            out[code] = since
    return out


def store_fields(ed: dict | None) -> dict:
    """Content store facts the API exposes; empty for editions not from the store."""
    if ed is None:
        return dict(origin=None, process=None, human_reviewed=None, status=None, revision=None,
                    universal_since=None, available_since_json=None)
    reviewed = ed.get("human_reviewed")
    available = ed.get("_available_since")
    if available is None and ed.get("_work") is not None:
        available = available_since_map(ed)
    return dict(origin=ed["origin"], process=ed.get("process"),
                human_reviewed=None if reviewed is None else int(reviewed), status=ed["status"],
                revision=ed["_number"], universal_since=ed["_universal_since"],
                available_since_json=json.dumps(available or {}, ensure_ascii=False))


_ANONYMOUS_NAME = re.compile(
    r"^(?:anonymous|an[oó]nimo|anonyme|anonym|unknown|autor desconocido)$", re.I,
)


def gutendex_rights_fields(record: dict) -> dict:
    """Conservative worldwide free-from date from Gutendex author/translator deaths.

    Content-store editions use pipeline.rights; Gutenberg/SE rows only have
    Gutendex dates. Unknown death → no universal_since (XX visitors see nothing),
    except Gutendex ``Anonymous`` authors: classical corpora (e.g. zh) are treated
    as free worldwide from 1900-01-01 (owner-approved 2026-12-02).
    Publication-year US term is skipped when Gutendex has no year (death+100 only).
    """
    from . import rights
    people = list(record.get("authors") or []) + list(record.get("translators") or [])
    if not people:
        return {}
    death_term = int(rights.RULES["death_term_years"])
    years: list[int] = []
    for person in people:
        death = person.get("death_year")
        if death is None:
            if _ANONYMOUS_NAME.match((person.get("name") or "").strip()):
                years.append(1900)  # approved anonymous classical texts
                continue
            return {}
        years.append(int(death) + death_term + 1)
    return {"universal_since": f"{max(years)}-01-01"}


def normalize_one(conn, gid: int, force: bool, own: dict | None = None) -> str:
    raw_path = CACHE_DIR / "gutendex" / f"{gid}.json"
    if not raw_path.exists():
        return "missing-metadata"
    record = json.loads(raw_path.read_text(encoding="utf-8"))
    if record is None:
        exclude(conn, gid, "not found in Gutendex")
        return "excluded"

    se_path = CACHE_DIR / "standardebooks" / "match" / f"{gid}.json"
    se = json.loads(se_path.read_text(encoding="utf-8")) if se_path.exists() else None
    gut_epub = BOOKS_DIR / f"{gid}.epub"
    gut_cover = COVERS_DIR / f"{gid}.jpg"
    se_epub = BOOKS_DIR / "se" / f"{se['repo']}.epub" if se else None
    se_cover = COVERS_DIR / "se" / f"{se['repo']}.jpg" if se else None
    inputs = [raw_path, se_path, gut_epub, gut_cover] + ([se_epub, se_cover] if se else [])
    if own:
        inputs += [own["_epub"], own["_cover"]]
    sig = signature(*inputs, extra=own["_revision"] if own else "")

    row = conn.execute("SELECT input_signature FROM editions WHERE id = ?", (gid,)).fetchone()
    if row and row["input_signature"] == sig and not force:
        return "unchanged"

    if record.get("media_type") != "Text":
        exclude(conn, gid, f"media type {record.get('media_type')!r} is not a text")
        return "excluded"

    # Served EPUB: Scrollia's own build, then Standard Ebooks (typographic quality),
    # Gutenberg as fallback.
    source, source_id, source_url = "gutenberg", str(gid), GUTENBERG_URL.format(id=gid)
    epub, cover = None, None
    if own and epub_ok(own["_epub"]):
        source, source_id, source_url = "scrollia", own["_source_id"], own["source"]["url"]
        epub = own["_epub"]
        if cover_ok(own["_cover"]):
            cover = own["_cover"]
    elif own:
        log.warning("%s: Scrollia build %s missing or broken (run pipeline.build)", gid, own["_epub"].name)
    if epub is not None:
        pass
    elif se_epub is not None and epub_ok(se_epub):
        source, source_id, source_url = "standardebooks", se["repo"], se["url"]
        epub = se_epub
        if se_cover is not None and cover_ok(se_cover):
            shrink_cover(se_cover)
            cover = se_cover
    elif se_epub is not None and se_epub.exists():
        log.warning("%s: Standard Ebooks epub %s is broken, using Gutenberg", gid, se["repo"])
    if epub is None and epub_ok(gut_epub):
        epub = gut_epub
    if cover is None and cover_ok(gut_cover) and source != "scrollia":
        cover = gut_cover

    errors = []
    if epub is None:
        errors.append("epub missing or invalid (not a zip with an OPF)")
    if cover is None and not (source == "scrollia" and typographic(own)):
        errors.append("cover missing or not a valid JPEG")

    raw_title = own["title"] if source == "scrollia" else record["title"]
    title, subtitle = split_title(raw_title)
    languages = record.get("languages") or ["en"]
    translators = record.get("translators", [])
    chars = text_chars(epub) if epub else None
    values = dict(
        id=gid,
        source=source,
        source_id=source_id,
        source_url=source_url,
        title=title,
        subtitle=subtitle,
        raw_title=raw_title,
        authors_json=json.dumps(authors_of(record.get("authors", [])), ensure_ascii=False),
        translators_json=json.dumps(
            translators_of(own) if source == "scrollia" else authors_of(translators),
            ensure_ascii=False),
        language=languages[0],
        languages_json=json.dumps(languages),
        subjects_json=json.dumps(record.get("subjects", []), ensure_ascii=False),
        bookshelves_json=json.dumps(record.get("bookshelves", []), ensure_ascii=False),
        copyright=None if record.get("copyright") is None else int(bool(record["copyright"])),
        media_type=record.get("media_type"),
        download_count=record.get("download_count") or 0,
        epub_path=rel(epub) if epub else None,
        cover_path=rel(cover) if cover else None,
        gutenberg_epub_path=rel(gut_epub) if gut_epub.exists() else None,
        verified=0 if errors else 1,
        verify_error="; ".join(errors) or None,
        text_chars=chars,
        page_count=page_count(chars, languages[0]),
        **(store_fields(own) if source == "scrollia" else {
            **store_fields(None),
            **gutendex_rights_fields(record),
        }),
        input_signature=sig,
        updated_at=now_iso(),
    )
    return save(conn, values)


def normalize_own(conn, eid: int, own: dict, force: bool) -> str:
    """A Scrollia edition with no Gutenberg record: everything comes from the content store."""
    work = own["_work"]
    sig = signature(own["_epub"], own["_cover"], extra=own["_revision"])
    row = conn.execute("SELECT input_signature FROM editions WHERE id = ?", (eid,)).fetchone()
    if row and row["input_signature"] == sig and not force:
        return "unchanged"
    epub = own["_epub"] if epub_ok(own["_epub"]) else None
    cover = own["_cover"] if cover_ok(own["_cover"]) else None
    errors = []
    if epub is None:
        errors.append("Scrollia build missing or invalid (run pipeline.build)")
    if cover is None and not typographic(own):
        errors.append("cover missing or not a valid JPEG")
    title, subtitle = split_title(own["title"])
    chars = text_chars(epub) if epub else None
    values = dict(
        id=eid,
        source="scrollia",
        source_id=own["_source_id"],
        source_url=own["source"]["url"],
        title=title,
        subtitle=subtitle,
        raw_title=own["title"],
        authors_json=json.dumps(people_of([c["person"] for c in work["creators"] if c["role"] == "author"],
                                          own["_persons"]), ensure_ascii=False),
        translators_json=json.dumps(translators_of(own), ensure_ascii=False),
        language=own["language"],
        languages_json=json.dumps([own["language"]]),
        subjects_json="[]",
        bookshelves_json="[]",
        copyright=0,
        media_type="Text",
        download_count=0,
        epub_path=rel(epub) if epub else None,
        cover_path=rel(cover) if cover else None,
        gutenberg_epub_path=None,
        verified=0 if errors else 1,
        verify_error="; ".join(errors) or None,
        text_chars=chars,
        page_count=page_count(chars, own["language"]),
        **store_fields(own),
        input_signature=sig,
        updated_at=now_iso(),
    )
    return save(conn, values)


def save(conn, values: dict) -> str:
    eid = values["id"]
    columns = ", ".join(values)
    placeholders = ", ".join(f":{k}" for k in values)
    updates = ", ".join(f"{k} = excluded.{k}" for k in values if k != "id")
    conn.execute(
        f"INSERT INTO editions ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        values,
    )
    if values["verify_error"]:
        exclude(conn, eid, values["verify_error"])
        return "excluded"
    conn.execute("DELETE FROM exclusions WHERE edition_id = ?", (eid,))
    return "ok"


def exclude(conn, gid: int, reason: str) -> None:
    log.warning("excluded %s: %s", gid, reason)
    conn.execute(
        "INSERT OR REPLACE INTO exclusions(edition_id, stage, reason, at) VALUES (?, 'normalize', ?, ?)",
        (gid, reason, now_iso()),
    )
    conn.execute("UPDATE editions SET verified = 0, verify_error = ? WHERE id = ?", (reason, gid))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="re-normalize unchanged editions")
    args = parser.parse_args(argv)

    conn = connect()
    ids = [r[0] for r in conn.execute("SELECT gutenberg_id FROM ingested ORDER BY gutenberg_id")]
    own = scrollia_editions()
    counts: dict[str, int] = {}
    for eid in sorted(set(ids) | set(own)):
        ed = own.get(eid)
        if ed is not None and not ed["_servable"]:
            exclude(conn, eid, f"not served by Scrollia: {ed['_why']}")
            # Forget the signature so the edition is re-normalized once it becomes servable.
            conn.execute("UPDATE editions SET input_signature = NULL WHERE id = ?", (eid,))
            status = "not-served"
        elif eid in ids:
            status = normalize_one(conn, eid, args.force, ed)
        else:
            status = normalize_own(conn, eid, ed, args.force)
        counts[status] = counts.get(status, 0) + 1
        conn.commit()
    sources = dict(conn.execute("SELECT source, COUNT(*) FROM editions WHERE verified = 1 GROUP BY source").fetchall())
    log.info("done: %s; verified editions by source: %s", counts, sources)


if __name__ == "__main__":
    main()
