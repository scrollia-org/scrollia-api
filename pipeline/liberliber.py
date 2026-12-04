"""Import an Italian original from Liber Liber / Progetto Manuzio.

The public-domain *text* is kept; Liber Liber's impaginazione and cover are
CC BY-NC-SA and must not be reused (docs/CONTENT.md, docs/BACKLOG.md).
Downloads go through the free mediateca EPUB linked from
`/opere/download/?op=…&type=opera_url_epub`.

Usage (via pipeline.onboard):
  python3 -m pipeline.onboard liberliber URL --year YYYY --birth YYYY --death YYYY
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

log = setup_logging("liberliber")

LL_CACHE = CACHE_DIR / "liberliber"
LL_PAGE = re.compile(r"^https?://(?:www\.)?liberliber\.it/autori/autori-[a-z]/([^?#]+)/?$", re.I)
EPUB_MAGIC = (b"PK\x03\x04",)
MIN_EPUB_BYTES = 20_000
# Liber Liber house pages / promo / indices — never body text.
SKIP_TITLE = re.compile(
    r"^(copertina|cover|colophon|informazioni|indice|toc|liber\s*liber|"
    r"questo e-?book|aiutaci|dedica|frontespizio|copyright|licenza|"
    r"nota\s+(?:dell['’]?editore|al\s+testo)|prefazione critica)$",
    re.I,
)
SKIP_FILE = re.compile(r"(cover|copertina|colophon|toc|nav|imprint|uncopyright)", re.I)
NS = {"x": XHTML_NS, "opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}


def _text(el: ET.Element | None) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", "".join(el.itertext())).strip()


def parse_work_page(url: str) -> dict:
    """Metadata and download op id from a Liber Liber work page."""
    url = url.rstrip("/") + "/"
    if not LL_PAGE.match(url):
        raise OnboardError("URL must be https://liberliber.it/autori/autori-x/author/work/")
    try:
        html = http_get(url, pause=1.5).decode("utf-8", "replace")
    except FetchError as e:
        raise OnboardError(f"Liber Liber page: {e}") from e
    op = re.search(r"opere/download/\?op=(\d+)&type=opera_url_epub", html)
    if not op:
        raise OnboardError(f"no free EPUB download on {url}")
    def meta(label: str) -> str | None:
        m = re.search(
            rf'<div class="ll_metadati_etichetta">{re.escape(label)}:</div>'
            rf'\s*<div class="ll_metadati_dato">(.*?)</div>',
            html, re.I | re.S,
        )
        if not m:
            return None
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip() or None
    title = meta("titolo") or html_lib.unescape(
        re.search(r"<title>([^|<]+)", html, re.I).group(1).strip() if re.search(r"<title>", html, re.I) else "—"
    )
    author = meta("autore")
    if author:
        author = re.sub(r"\s+", " ", author).strip()
    return {
        "url": url,
        "op": int(op.group(1)),
        "title": title,
        "author": author,
        "slug_hint": url.rstrip("/").split("/")[-1],
    }


def epub_url(op: int) -> str:
    """Resolve the free mediateca EPUB behind Liber Liber's download landing page."""
    landing = f"https://liberliber.it/opere/download/?op={op}&type=opera_url_epub"
    try:
        html = http_get(landing, pause=1.5).decode("utf-8", "replace")
    except FetchError as e:
        raise OnboardError(f"Liber Liber download page: {e}") from e
    m = re.search(r'https://www\.liberliber\.eu/mediateca/[^"\s<>]+\.epub', html)
    if not m:
        raise OnboardError(f"no mediateca EPUB link on download page for op={op}")
    return m.group(0)


def fetch_epub(op: int, slug: str) -> Path:
    dest = LL_CACHE / f"{slug}.epub"
    if dest.exists() and dest.stat().st_size >= MIN_EPUB_BYTES:
        return dest
    url = epub_url(op)
    if not download(url, dest, min_bytes=MIN_EPUB_BYTES, magic=EPUB_MAGIC, pause=2.0):
        raise OnboardError(f"EPUB download failed: {url}")
    return dest


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _heading_text(root: ET.Element) -> str | None:
    for tag in ("h1", "h2", "h3"):
        for el in root.iter():
            if _local(el.tag) == tag:
                t = _text(el)
                if t:
                    return t
    return None


def _paragraph_blocks(root: ET.Element) -> list[str]:
    """Body paragraphs as XHTML snippets (no Liber Liber chrome)."""
    body = root.find(f".//{{{XHTML_NS}}}body")
    if body is None:
        body = root.find(".//{*}body")
    if body is None:
        return []
    ps: list[str] = []
    for el in body.iter():
        if _local(el.tag) != "p":
            continue
        text = _text(el)
        if not text:
            continue
        # Drop running headers Liber Liber injects ("Title, di Author").
        if re.match(r".+,\s+di\s+.+$", text) and len(text) < 120:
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


# HTML void elements may stay self-closing; ElementTree emits <strong/> for empty
# non-void tags and the content-store validator rejects those.
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_SELF_CLOSING = re.compile(r"<([a-zA-Z][\w:-]*)(\s[^<>]*?)?\s*/>")


def _expand_nonvoid(html: str) -> str:
    def repl(m: re.Match) -> str:
        tag = m.group(1)
        if tag.lower() in _VOID:
            return m.group(0)
        attrs = m.group(2) or ""
        return f"<{tag}{attrs}></{tag}>"
    return _SELF_CLOSING.sub(repl, html)


def _serialize_inline(el: ET.Element) -> str:
    """Serialize inline markup without namespace prefixes (validators reject html:br)."""
    raw = ET.tostring(el, encoding="unicode")
    raw = re.sub(r'\sxmlns(?::\w+)?="[^"]*"', "", raw)
    raw = re.sub(r"</([a-zA-Z0-9]+):", r"</", raw)
    raw = re.sub(r"<([a-zA-Z0-9]+):", r"<", raw)
    return _expand_nonvoid(raw)


def _prep_xhtml(xhtml: bytes) -> bytes:
    """Liber Liber EPUBs often use HTML entities (&nbsp;) without a DTD."""
    text = xhtml.decode("utf-8", "replace")
    text = re.sub(r"<\?xml[^?]*\?>", "", text, count=1)
    text = text.replace("&nbsp;", "&#160;").replace("&ndash;", "&#8211;").replace("&mdash;", "&#8212;")
    text = text.replace("&lsquo;", "&#8216;").replace("&rsquo;", "&#8217;")
    text = text.replace("&ldquo;", "&#8220;").replace("&rdquo;", "&#8221;")
    text = text.replace("&hellip;", "&#8230;").replace("&agrave;", "à").replace("&egrave;", "è")
    text = text.replace("&eacute;", "é").replace("&ugrave;", "ù").replace("&ograve;", "ò")
    text = text.replace("&igrave;", "ì").replace("&Agrave;", "À").replace("&Egrave;", "È")
    # Catch-all for other named entities ElementTree rejects: strip the &name; to char via html.
    def ent(m: re.Match) -> str:
        return html_lib.unescape(m.group(0))
    text = re.sub(r"&[a-zA-Z]+;", ent, text)
    return text.encode("utf-8")


def _split_section(xhtml: bytes, lang: str) -> list[tuple[str, list[str]]]:
    """One or more (title, paragraph-html) chunks from a spine XHTML file."""
    prepared = _prep_xhtml(xhtml)
    try:
        root = ET.fromstring(prepared)
    except ET.ParseError:
        try:
            root = ET.fromstring(b"<div xmlns=\"" + XHTML_NS.encode() + b"\">" + prepared + b"</div>")
        except ET.ParseError as e:
            raise OnboardError(f"unreadable XHTML in EPUB: {e}") from e
    title = _heading_text(root) or "—"
    if SKIP_TITLE.match(title.strip()):
        return []
    blocks = _paragraph_blocks(root)
    if not blocks and SKIP_TITLE.match(title):
        return []
    # Further split on sibling h2 when the file packs many chapters (Cuore months).
    body = root.find(f".//{{{XHTML_NS}}}body")
    if body is None:
        body = root.find(".//{*}body")
    heads = [el for el in (body.iter() if body is not None else []) if _local(el.tag) in ("h2", "h3")]
    if len(heads) >= 3 and body is not None:
        chunks: list[tuple[str, list[str]]] = []
        # Walk in document order via string split on headings — fallback: one chapter.
        html = ET.tostring(body, encoding="unicode")
        parts = re.split(r"(?=<h[23]\b)", html, flags=re.I)
        for part in parts:
            hm = re.search(r"<h[23]\b[^>]*>(.*?)</h[23]>", part, re.I | re.S)
            if not hm:
                continue
            ht = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", hm.group(1))).strip()
            if not ht or SKIP_TITLE.match(ht):
                continue
            # Build a fake root for paragraph extraction.
            try:
                sub = ET.fromstring(f'<div xmlns="{XHTML_NS}">{part}</div>')
            except ET.ParseError:
                continue
            paras = _paragraph_blocks(sub)
            if paras or ht:
                chunks.append((ht, paras))
        if len(chunks) >= 2:
            return chunks
    return [(title, blocks)]


def epub_chapters(epub: Path, lang: str = "it") -> list[tuple[str, list[str]]]:
    """Ordered (title, blocks) for the literary body of a Liber Liber EPUB."""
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
            if not href or not href.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            if SKIP_FILE.search(href):
                continue
            data = None
            for c in (base + href, href, "OEBPS/" + href.lstrip("/")):
                if c in names:
                    data = z.read(c)
                    break
            if data is None:
                leaf = href.split("/")[-1]
                for n in names:
                    if n.endswith(leaf) and "Text" in n:
                        data = z.read(n)
                        break
            if data is None:
                continue
            for title, blocks in _split_section(data, lang):
                if not title and not blocks:
                    continue
                if SKIP_TITLE.match(title) and not blocks:
                    continue
                text_len = sum(len(re.sub(r"<[^>]+>", "", b)) for b in blocks)
                # Half-titles / empty spine leaves ("—") and Liber Liber chrome.
                if not title or title in {"—", "-", "–"} or SKIP_TITLE.search(title):
                    if text_len < 400:
                        continue
                if text_len < 20:
                    continue
                chapters.append((title, blocks))
    if len(chapters) < 1:
        raise OnboardError(f"{epub.name}: no body chapters extracted")
    return chapters


def author_person(display: str, birth: int | None, death: int | None) -> dict:
    # "Edmondo De Amicis" / "De Amicis, Edmondo"
    if "," in display:
        surname, _, rest = display.partition(",")
        given = rest.strip()
        surname = surname.strip()
    else:
        parts = display.split()
        if len(parts) >= 2 and parts[-2].lower() in {"de", "di", "del", "della", "da", "d'"}:
            surname = f"{parts[-2]} {parts[-1]}"
            given = " ".join(parts[:-2])
        else:
            surname, given = parts[-1], " ".join(parts[:-1])
    return person(f"{surname}, {given}" if given else surname, birth=birth, death=death)


def import_liberliber(
    url: str,
    *,
    year: int,
    birth: int | None = None,
    death: int | None = None,
    author: str | None = None,
    title: str | None = None,
    slug: str | None = None,
    force: bool = False,
) -> dict:
    """Write work + Italian edition into the working copy; return a short report."""
    if death is not None and death > 1925:
        raise OnboardError(f"author death {death} fails the conservative worldwide baseline (≤1925)")
    meta = parse_work_page(url)
    title = title or meta["title"]
    author = author or meta["author"]
    if not author:
        raise OnboardError("author unknown: pass --author")
    slug = slug or slugify(meta["slug_hint"] or title)
    work_dir = content.WORKSPACE / "works" / slug
    if (work_dir / "work.json").exists() and not force:
        raise OnboardError(f"{slug} already in workspace (use --force to replace the Italian edition)")

    epub = fetch_epub(meta["op"], slug)
    chapters = epub_chapters(epub)
    conn = content.connect()
    author_p = author_person(author, birth, death)
    write_person(conn, author_p)

    if (work_dir / "work.json").exists():
        work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
        wid = work["id"]
        # Replace IT edition files.
        for page in (work_dir / "it" / "text").glob("*.xhtml"):
            page.unlink()
        eid = work.get("languages", {}).get("it", {}).get("edition") or content.new_id(
            conn, "edition", f"{slug}/it")
    else:
        wid = content.new_id(conn, "work", slug)
        eid = content.new_id(conn, "edition", f"{slug}/it")
        work = {
            "id": wid,
            "slug": slug,
            "original_title": title,
            "original_language": "it",
            "titles": {lang: title for lang in TARGET_LANGUAGES},
            "creators": [{"person": author_p["id"], "role": "author"}],
            "first_published": {"year": year, "country": "IT"},
            "languages": {},
            "added": date.today().isoformat(),
        }
        content.register_id(conn, "work", wid, slug, f"Liber Liber op={meta['op']}")

    files: dict[str, bytes] = {}
    chapter_entries = []
    for i, (chtitle, blocks) in enumerate(chapters, 1):
        name = f"chapter-{i}.xhtml"
        page = chapter_page("it", i, "", chtitle, blocks)
        files[f"text/{name}"] = page.encode("utf-8")
        chapter_entries.append({"file": name, "title": chtitle})

    ed = {
        "id": eid,
        "work": slug,
        "language": "it",
        "title": title,
        "contributors": [],
        "origin": "historical",
        "published": {"year": year},
        "source": {
            "name": "Liber Liber",
            "url": meta["url"],
            "kind": "transcription",
            "op": meta["op"],
        },
        "license": "CC0-1.0",
        "status": "published",
        "frontmatter": [],
        "chapters": chapter_entries,
        "backmatter": [],
        "notes": (
            f"Imported from Liber Liber / Progetto Manuzio EPUB (op={meta['op']}, {meta['url']}): "
            f"its {len(chapter_entries)} chapters. Text of the public-domain work kept; "
            "Liber Liber impaginazione/cover are CC BY-NC-SA and were not reused."
        ),
        "corrections": [],
    }
    content.register_id(conn, "edition", eid, f"{slug}/it", "Liber Liber transcription")
    write_edition(slug, ed, files)

    langs = work.setdefault("languages", {})
    langs["it"] = {"edition": eid, "decision": "original"}
    for lang in TARGET_LANGUAGES:
        if lang == "it":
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
        "op": meta["op"],
        "url": meta["url"],
        "path": str(work_dir.relative_to(content.API_DIR)),
    }
