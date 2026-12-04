"""Import a French original from Ebooks libres et gratuits (ELG).

The public-domain *text* is kept; ELG's ebook packaging is offered for
non-commercial use only and must not be reused (docs/CONTENT.md, docs/BACKLOG.md).
Downloads use ``newsendbook.php?id=…&format=epub`` (also linked from their OPDS).

Usage (via pipeline.onboard):
  python3 -m pipeline.onboard elg ID [ID…] --year YYYY --birth YYYY --death YYYY
  python3 -m pipeline.onboard elg URL --year YYYY --death YYYY
"""
from __future__ import annotations

import html as html_lib
import json
import re
import zipfile
from datetime import date
from pathlib import Path
from xml.etree import ElementTree as ET

from . import content
from .common import CACHE_DIR, FetchError, download, http_get, setup_logging, slugify
from .onboard import (OnboardError, TARGET_LANGUAGES, XHTML_NS, add_paragraph_ids,
                      chapter_page, person, write_edition, write_json, write_person)

log = setup_logging("elg")

ELG_CACHE = CACHE_DIR / "elg"
# Prefer the .org mirror: .com bans this IP after overlapping downloads.
# Keep pauses high and never parallelize (notice_util.php / their ban page).
ELG_HOST = "https://www.ebooksgratuits.org"
ELG_PAUSE = 20.0
EPUB_MAGIC = (b"PK\x03\x04",)
MIN_EPUB_BYTES = 20_000
BOOK_ID_RE = re.compile(
    r"(?:^|\bid=)(\d+)(?:\b|&|$)|newsendbook\.php\?[^#]*\bid=(\d+)", re.I)
SKIP_TITLE = re.compile(
    r"^(couverture|cover|colophon|table\s+des\s+mati[eè]res|toc|sommaire|"
    r"ebooks?\s+libres|à\s+propos|copyright|licence|mentions?\s+l[eé]gales|"
    r"page\s+de\s+titre|frontispice|dedicace|d[eé]dicace|"
    r"note\s+(?:de\s+l['’]?[eé]diteur|au\s+lecteur)|"
    r"avertissement|pr[eé]face\s+de\s+l['’]?[eé]diteur)$",
    re.I,
)
SKIP_FILE = re.compile(
    r"(cover|couverture|colophon|toc|nav|about|licence|license|title|titlepage)", re.I)
# Half-title / part leaves often carry only the work title or "Livre …".
PART_TITLE = re.compile(
    r"^(livre\s+(premier|second|troisi[eè]me|quatri[eè]me|cinqui[eè]me|[ivxlc\d]+)|"
    r"premi[eè]re\s+partie|deuxi[eè]me\s+partie|troisi[eè]me\s+partie|"
    r"quatri[eè]me\s+partie|cinqui[eè]me\s+partie|"
    r"tome\s+[ivxlc\d]+|partie\s+[ivxlc\d]+)$",
    re.I,
)

_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_SELF_CLOSING = re.compile(r"<([a-zA-Z][\w:-]*)(\s[^<>]*?)?\s*/>")


def parse_book_ids(args: list[str]) -> list[int]:
    """Accept bare ids, comma lists, or newsendbook / html URLs."""
    ids: list[int] = []
    for raw in args:
        for part in re.split(r"[,\s]+", raw.strip()):
            if not part:
                continue
            m = BOOK_ID_RE.search(part)
            if m:
                ids.append(int(m.group(1) or m.group(2)))
                continue
            if part.isdigit():
                ids.append(int(part))
                continue
            raise OnboardError(f"not an ELG book id or URL: {part}")
    # Preserve order, drop dupes.
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    if not out:
        raise OnboardError("pass at least one ELG book id")
    return out


def epub_url(book_id: int) -> str:
    return f"{ELG_HOST}/newsendbook.php?id={book_id}&format=epub"


def fetch_epub(book_id: int, slug: str, *, pause: float | None = None) -> Path:
    """Download one EPUB. ELG bans IPs that overlap downloads — keep pause high
    and never parallelize (notice_util.php). Default host is the .org mirror."""
    dest = ELG_CACHE / f"{slug}-{book_id}.epub"
    if dest.exists() and dest.stat().st_size >= MIN_EPUB_BYTES and dest.read_bytes()[:4] == b"PK\x03\x04":
        return dest
    url = epub_url(book_id)
    try:
        data = http_get(url, pause=ELG_PAUSE if pause is None else pause, timeout=180, retries=1)
    except FetchError as e:
        raise OnboardError(f"ELG download failed for id={book_id}: {e}") from e
    if (data.startswith(b"<!DOCTYPE") or data.startswith(b"<html")
            or b"adresse IP a" in data[:800] or b"Temporaly banned" in data[:1200]):
        raise OnboardError(
            f"ELG banned this IP for overlapping downloads (id={book_id}, host={ELG_HOST}). "
            "Stop the batch, wait ~10 minutes (or renew a dynamic IP / try the other "
            "mirror), then retry one book at a time."
        )
    if len(data) < MIN_EPUB_BYTES or not data.startswith(EPUB_MAGIC):
        raise OnboardError(f"ELG id={book_id}: response is not an EPUB ({len(data)} bytes)")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(dest)
    return dest


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def _expand_nonvoid(html: str) -> str:
    def repl(m: re.Match) -> str:
        tag = m.group(1)
        if tag.lower() in _VOID:
            return m.group(0)
        attrs = m.group(2) or ""
        return f"<{tag}{attrs}></{tag}>"
    return _SELF_CLOSING.sub(repl, html)


def _serialize_inline(el: ET.Element) -> str:
    """Serialize inline markup without namespace prefixes (ns1:type breaks XHTML)."""
    raw = ET.tostring(el, encoding="unicode")
    raw = re.sub(r'\sxmlns(?::\w+)?="[^"]*"', "", raw)
    raw = re.sub(r"</([a-zA-Z0-9]+):", r"</", raw)
    raw = re.sub(r"<([a-zA-Z0-9]+):", r"<", raw)
    # ElementTree invents ns1: on namespaced attrs (epub:type → ns1:type).
    raw = re.sub(r'\s([a-zA-Z_][\w.-]*):([a-zA-Z_][\w.-]*)="', r' \2="', raw)
    return _expand_nonvoid(raw)


def _prep_xhtml(xhtml: bytes) -> bytes:
    text = xhtml.decode("utf-8", "replace")
    text = re.sub(r"<\?xml[^?]*\?>", "", text, count=1)
    # Drop LibreOffice @page chrome; keep body markup.
    text = re.sub(r"<style\b[^>]*>.*?</style>", "", text, flags=re.I | re.S)
    text = re.sub(r'<link\b[^>]*rel=["\']stylesheet["\'][^>]*/?>', "", text, flags=re.I)

    def ent(m: re.Match) -> str:
        return html_lib.unescape(m.group(0))

    text = re.sub(r"&[a-zA-Z]+;", ent, text)
    return text.encode("utf-8")


def _heading_text(root: ET.Element) -> str | None:
    for tag in ("h1", "h2", "h3"):
        for el in root.iter():
            if _local(el.tag) == tag:
                t = _text(el)
                if t:
                    return t
    return None


def _paragraph_blocks(root: ET.Element, work_title: str | None = None) -> list[str]:
    body = root.find(f".//{{{XHTML_NS}}}body")
    if body is None:
        body = root.find(".//{*}body")
    if body is None:
        return []
    wt = (work_title or "").strip().lower()
    ps: list[str] = []
    for el in body.iter():
        if _local(el.tag) != "p":
            continue
        text = _text(el)
        if not text:
            continue
        # Running header: work title alone on a short paragraph.
        if wt and text.lower() == wt and len(text) < 120:
            continue
        parts: list[str] = []
        if el.text:
            parts.append(html_lib.escape(el.text))
        for child in el:
            parts.append(_serialize_inline(child))
            if child.tail:
                parts.append(html_lib.escape(child.tail))
        ps.append("<p>" + "".join(parts).strip() + "</p>")
    return ps


def _split_section(xhtml: bytes, work_title: str | None = None) -> list[tuple[str, list[str]]]:
    prepared = _prep_xhtml(xhtml)
    try:
        root = ET.fromstring(prepared)
    except ET.ParseError:
        try:
            root = ET.fromstring(b'<div xmlns="' + XHTML_NS.encode() + b'">' + prepared + b"</div>")
        except ET.ParseError as e:
            # Feedbooks title/about leaves sometimes carry broken entities; skip the leaf.
            log.warning("skipping unreadable EPUB section (%s)", e)
            return []
    title = _heading_text(root) or "—"
    if SKIP_TITLE.match(title.strip()):
        return []
    blocks = _paragraph_blocks(root, work_title)
    # Title-only / dedication leaves.
    text_len = sum(len(re.sub(r"<[^>]+>", "", b)) for b in blocks)
    if text_len < 40 and not PART_TITLE.match(title.strip()):
        # Keep roman/arabic chapter labels even with little text under them.
        if not re.fullmatch(r"[IVXLC\d]+", title.strip(), re.I):
            if text_len < 20:
                return []
    return [(title, blocks)]


def epub_meta(epub: Path) -> dict:
    """Title / author from the OPF when the caller did not pass overrides."""
    with zipfile.ZipFile(epub) as z:
        opf_name = next(n for n in z.namelist() if n.endswith(".opf"))
        opf = z.read(opf_name).decode("utf-8", "replace")
    title = None
    m = re.search(r"<dc:title[^>]*>([^<]+)</dc:title>", opf, re.I)
    if m:
        title = html_lib.unescape(m.group(1)).strip()
    author = None
    m = re.search(r"<dc:creator[^>]*>([^<]+)</dc:creator>", opf, re.I)
    if m:
        author = html_lib.unescape(m.group(1)).strip()
    return {"title": title, "author": author}


def epub_chapters(epub: Path, work_title: str | None = None) -> list[tuple[str, list[str]]]:
    chapters: list[tuple[str, list[str]]] = []
    with zipfile.ZipFile(epub) as z:
        opf_name = next(n for n in z.namelist() if n.endswith(".opf"))
        opf = z.read(opf_name).decode("utf-8", "replace")
        base = opf_name.rsplit("/", 1)[0] + "/" if "/" in opf_name else ""
        id_href: dict[str, str] = {}
        for m in re.finditer(r"<item\b([^>]+)/?>", opf):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            if "id" in attrs and "href" in attrs:
                id_href[attrs["id"]] = attrs["href"]
        spine = re.findall(r'<itemref[^>]+idref="([^"]+)"', opf)
        names = z.namelist()
        for sid in spine:
            href = id_href.get(sid)
            # Feedbooks/ELG packages often use .xml with media-type xhtml+xml.
            if not href or not href.lower().endswith((".xhtml", ".html", ".htm", ".xml")):
                continue
            if SKIP_FILE.search(href):
                continue
            if href.lower().endswith((".ncx", ".css", ".opf")):
                continue
            data = None
            for c in (base + href, href, "OPS/" + href.lstrip("/"), "OEBPS/" + href.lstrip("/")):
                if c in names:
                    data = z.read(c)
                    break
            if data is None:
                leaf = href.split("/")[-1]
                for n in names:
                    if n.endswith("/" + leaf) or n == leaf:
                        data = z.read(n)
                        break
            if data is None:
                continue
            for title, blocks in _split_section(data, work_title):
                if not title and not blocks:
                    continue
                text_len = sum(len(re.sub(r"<[^>]+>", "", b)) for b in blocks)
                if SKIP_TITLE.search(title) and text_len < 400:
                    continue
                if text_len < 20 and not PART_TITLE.match(title.strip()) and not re.fullmatch(
                        r"[IVXLC\d]+", title.strip(), re.I):
                    continue
                # Drop cover/title page that only repeats the work title.
                if work_title and title.strip().lower() == work_title.strip().lower() and text_len < 80:
                    continue
                chapters.append((title, blocks))
    if len(chapters) < 1:
        raise OnboardError(f"{epub.name}: no body chapters extracted")
    return chapters


def author_person(display: str, birth: int | None, death: int | None) -> dict:
    """Normalize 'Gustave Flaubert' / 'Flaubert, Gustave' / 'Honoré de Balzac'."""
    display = re.sub(r"\s+", " ", display).strip()
    if "," in display:
        surname, _, rest = display.partition(",")
        given = rest.strip()
        surname = surname.strip()
    else:
        parts = display.split()
        particles = {"de", "du", "des", "d'", "d’", "le", "la", "les", "von", "van"}
        if len(parts) >= 2 and parts[-2].lower().rstrip("’'") in {p.rstrip("’'") for p in particles}:
            # "Honoré de Balzac" / "Jean de La Fontaine" — keep particle with surname.
            if len(parts) >= 3 and parts[-2].lower() in {"de", "du"} and parts[-3].lower() in {"la", "le"}:
                surname = f"{parts[-3]} {parts[-2]} {parts[-1]}"
                given = " ".join(parts[:-3])
            else:
                surname = f"{parts[-2]} {parts[-1]}"
                given = " ".join(parts[:-2])
        else:
            surname, given = parts[-1], " ".join(parts[:-1])
    return person(f"{surname}, {given}" if given else surname, birth=birth, death=death)


def import_elg(
    book_ids: list[int] | int,
    *,
    year: int,
    birth: int | None = None,
    death: int | None = None,
    author: str | None = None,
    title: str | None = None,
    slug: str | None = None,
    force: bool = False,
) -> dict:
    """Write work + French edition into the working copy; return a short report."""
    if isinstance(book_ids, int):
        book_ids = [book_ids]
    if death is not None and death > 1925:
        raise OnboardError(f"author death {death} fails the conservative worldwide baseline (≤1925)")
    if not book_ids:
        raise OnboardError("pass at least one ELG book id")

    first_slug = slug or f"elg-{book_ids[0]}"
    first_epub = fetch_epub(book_ids[0], first_slug)
    meta = epub_meta(first_epub)
    title = title or meta.get("title") or f"ELG {book_ids[0]}"
    author = author or meta.get("author")
    if not author:
        raise OnboardError("author unknown: pass --author")
    slug = slug or slugify(title)
    # Strip volume noise from slug for multi-tome imports.
    slug = re.sub(r"-tome-[ivxlc\d]+.*$", "", slug, flags=re.I).strip("-") or slug
    work_dir = content.WORKSPACE / "works" / slug
    if (work_dir / "work.json").exists() and not force:
        raise OnboardError(f"{slug} already in workspace (use --force to replace the French edition)")

    chapters: list[tuple[str, list[str]]] = []
    for bid in book_ids:
        epub = fetch_epub(bid, slug)
        vol = epub_chapters(epub, work_title=title)
        if len(book_ids) > 1 and len(vol) >= 1:
            # Keep volume boundary visible when concatenating tomes.
            label = epub_meta(epub).get("title") or f"Tome {bid}"
            if not any(t == label for t, _ in chapters):
                chapters.append((label, []))
        chapters.extend(vol)

    conn = content.connect()
    author_p = author_person(author, birth, death)
    write_person(conn, author_p)

    if (work_dir / "work.json").exists():
        work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
        wid = work["id"]
        for page in (work_dir / "fr" / "text").glob("*.xhtml"):
            page.unlink()
        eid = work.get("languages", {}).get("fr", {}).get("edition") or content.new_id(
            conn, "edition", f"{slug}/fr")
    else:
        wid = content.new_id(conn, "work", slug)
        eid = content.new_id(conn, "edition", f"{slug}/fr")
        work = {
            "id": wid,
            "slug": slug,
            "original_title": title,
            "original_language": "fr",
            "titles": {lang: title for lang in TARGET_LANGUAGES},
            "creators": [{"person": author_p["id"], "role": "author"}],
            "first_published": {"year": year, "country": "FR"},
            "languages": {},
            "added": date.today().isoformat(),
        }
        content.register_id(conn, "work", wid, slug, f"ELG id={','.join(map(str, book_ids))}")

    files: dict[str, bytes] = {}
    chapter_entries = []
    for i, (chtitle, blocks) in enumerate(chapters, 1):
        name = f"chapter-{i}.xhtml"
        page = chapter_page("fr", i, "", chtitle, blocks)
        files[f"text/{name}"] = page.encode("utf-8")
        chapter_entries.append({"file": name, "title": chtitle})

    source_url = epub_url(book_ids[0]) if len(book_ids) == 1 else f"{ELG_HOST}/ebooks.php"
    ed = {
        "id": eid,
        "work": slug,
        "language": "fr",
        "title": title,
        "contributors": [],
        "origin": "historical",
        "published": {"year": year},
        "source": {
            "name": "Ebooks libres et gratuits",
            "url": source_url,
            "kind": "transcription",
            "elg_ids": book_ids,
        },
        "license": "CC0-1.0",
        "status": "published",
        "frontmatter": [],
        "chapters": chapter_entries,
        "backmatter": [],
        "notes": (
            f"Imported from Ebooks libres et gratuits EPUB "
            f"(id={','.join(map(str, book_ids))}): its {len(chapter_entries)} chapters. "
            "Text of the public-domain work kept; ELG packaging is non-commercial "
            "and was not reused."
        ),
        "corrections": [],
    }
    content.register_id(conn, "edition", eid, f"{slug}/fr", "ELG transcription")
    write_edition(slug, ed, files)

    langs = work.setdefault("languages", {})
    langs["fr"] = {"edition": eid, "decision": "original"}
    for lang in TARGET_LANGUAGES:
        if lang == "fr":
            continue
        langs.setdefault(lang, {"edition": None, "decision": "scrollia", "survey": []})
    write_json(work_dir / "work.json", work)

    return {
        "slug": slug,
        "work": wid,
        "edition": eid,
        "title": title,
        "author": author,
        "chapters": len(chapter_entries),
        "elg_ids": book_ids,
        "url": source_url,
        "path": str(work_dir.relative_to(content.API_DIR)),
    }
