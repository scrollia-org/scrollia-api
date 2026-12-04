"""Import a historical edition from Wikisource (ProofreadPage).

`survey` already points at free Wikisource translations; this module turns one
of those URLs into workspace XHTML the same way Gutenberg/SE imports do.

Supported layouts: numbered/Roman chapter subpages, Divine Comedy cantos,
and drama Act/Scene trees (e.g. Taylor's *Faust* Part II). Verse marked up
with Wikisource `ws-poem` becomes paragraphs with `<br/>` line breaks, matching
Gutenberg drama imports. Pages marked «en desarrollo» / incomplete are refused.
Network uses common.http_get with pauses; every parse is cached under
pipeline_cache/wikisource/.
"""
from __future__ import annotations

import html as html_lib
import json
import re
import urllib.parse
from pathlib import Path

from datetime import date

from . import content
from .common import CACHE_DIR, FetchError, cached_json, http_get, slugify
from .onboard import (OnboardError, TARGET_LANGUAGES, add_paragraph_ids, chapter_page,
                      curly_quotes, person, roman_to_int, write_edition, write_json,
                      write_person)

WS_CACHE = CACHE_DIR / "wikisource"
WS_HOST = re.compile(r"^https?://([a-z]{2})\.wikisource\.org/wiki/(.+)$", re.I)
# Flat chapter subpages: /01, /1, /I, /XXVI
CHAPTER_SUB = re.compile(r"^(.+)/((?:\d{1,3})|(?:[IVXLC]+))$")
# Chinese chapter leaves: …/第001回, …/第1回, …/第一回
CHAPTER_ZH_HUI = re.compile(r"^(.+)/第([0-9一二三四五六七八九十百千零〇两兩]+)回$")
# Chinese juan/volume leaves: …/卷001, …/卷一, …/第01卷, …/卷1
CHAPTER_ZH_JUAN = re.compile(
    r"^(.+)/(?:第([0-9一二三四五六七八九十百千零〇两兩]+)卷|卷([0-9一二三四五六七八九十百千零〇两兩]+))$",
)
# Nested cantos: …/Enfer/Chant I, …/Inferno/Canto 3, …/Hölle/Gesang XII
NESTED_CANTO = re.compile(
    r"^(.+)/([^/]+)/(?:Chant|Canto|Gesang)\s*([IVXLC]+|\d+)$", re.I,
)
_ZH_DIGITS = {
    "零": 0, "〇": 0, "○": 0, "一": 1, "二": 2, "两": 2, "兩": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
# One file per cantica (Streckfuß-style): …/Inferno, …/Purgatorio, …/Paradiso
FLAT_CANTICA = re.compile(
    r"^(.+)/(Inferno|Purgatorio|Paradiso|Enfer|Purgatoire|Paradis|"
    r"Hölle|Läuterungsberg|Paradies)$", re.I,
)
# Drama: …/Act I/II, …/Act II/III/I (Classical Walpurgis nested), …/Act III alone
ACT_SCENE = re.compile(
    r"^(.+)/Act\s+([IVXLC]+)(?:/(III))?/([IVXLC]+|\d+)$", re.I,
)
ACT_ONLY = re.compile(r"^(.+)/Act\s+([IVXLC]+)$", re.I)
CANTICA_ORDER = {
    "enfer": 1, "inferno": 1, "hell": 1, "hölle": 1,
    "purgatoire": 2, "purgatorio": 2, "purgatory": 2, "läuterungsberg": 2,
    "paradis": 3, "paradiso": 3, "paradise": 3, "paradies": 3,
}
SKIP_SUBS = re.compile(
    r"/(texte entier|biographie|notice(?: biographique)?|annexe|appendice|"
    r"table(?: des matières)?|index|cover|portada|vorwort|"
    r"berichtigungen.*|introduction/.+|part-\d-endnotes|second-part|"
    r"first part|an goethe|dedication|preface|"
    r"凡例|附錄\d*|附录\d*|讀《.*|读《.*)$",
    re.I,
)
NAV_ZH = re.compile(
    r"^(?:回目录|回目錄|目錄|目录).{0,40}(?:上一回|下一回)?$|"
    r"^(?:上一回|下一回).{0,40}(?:回目录|回目錄|目錄|目录)?$",
)
# Speaker cue in verse drama: "FAUST.", "Wagner (whispering).", "Mephistopheles."
SPEAKER_LINE = re.compile(
    r"^([A-ZÀ-Ü][A-Za-zÀ-ÿ'’\-]*(?:\s+[A-ZÀ-Ü][A-Za-zÀ-ÿ'’\-]*){0,4})"
    r"(?:\s*[\(（][^)）]{0,40}[\)）])?"
    r"\.?$"
)
# Do not treat TextQuality|100% as bad: only 0/1/2 or explicit «non validés».
BAD_QUALITY = re.compile(
    r"\{\{\s*(?:en desarrollo|en cours|ébauche|incomplete|incompleto)\s*[\|}]|"
    r"\{\{\s*TextQuality\s*\|\s*(?:0|1|2|Textes non validés)\s*[\|}]",
    re.I,
)
GOOD_QUALITY = re.compile(
    r"\{\{\s*TextQuality\s*\|\s*(?:Textes validés|100\s*%|75\s*%)\s*\}\}|"
    r"\|Avancement\s*=\s*T\b",
    re.I,
)


def parse_url(url: str) -> tuple[str, str]:
    """(lang, page title with spaces) from a Wikisource article URL."""
    m = WS_HOST.match(url.strip())
    if not m:
        raise OnboardError("URL must be https://xx.wikisource.org/wiki/Title")
    return m.group(1).lower(), urllib.parse.unquote(m.group(2).replace("_", " "))


def api(lang: str, params: dict) -> dict:
    """MediaWiki API GET, cached under pipeline_cache/wikisource/{lang}/."""
    query = urllib.parse.urlencode({**params, "format": "json"})
    key = hashlib_key(query)
    path = WS_CACHE / lang / f"{key}.json"
    url = f"https://{lang}.wikisource.org/w/api.php?{query}"
    return cached_json(path, url, pause=1.0)


def hashlib_key(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()[:24]


def page_wikitext(lang: str, title: str) -> str:
    data = api(lang, {"action": "parse", "page": title, "prop": "wikitext", "redirects": 1})
    if "error" in data:
        raise OnboardError(f"Wikisource {lang}:{title}: {data['error'].get('info', data['error'])}")
    return data["parse"]["wikitext"]["*"]


def page_html(lang: str, title: str) -> str:
    data = api(lang, {"action": "parse", "page": title, "prop": "text",
                      "disableeditsection": 1, "redirects": 1})
    if "error" in data:
        raise OnboardError(f"Wikisource {lang}:{title}: {data['error'].get('info', data['error'])}")
    return data["parse"]["text"]["*"]


def subpages(lang: str, title: str) -> list[str]:
    """Every subpage of the index (chapters, introduction, …)."""
    out, cont = [], None
    while True:
        params = {"action": "query", "list": "allpages", "apprefix": f"{title}/",
                  "aplimit": "50", "apnamespace": "0"}
        if cont:
            params["apcontinue"] = cont
        data = api(lang, params)
        out += [p["title"] for p in data.get("query", {}).get("allpages", [])]
        cont = (data.get("continue") or {}).get("apcontinue")
        if not cont:
            break
    return out


def _numeral(raw: str) -> int:
    return int(raw) if raw.isdigit() else roman_to_int(raw.upper())


def zh_numeral(raw: str) -> int | None:
    """Parse Arabic or common Chinese numerals (一…九十九, 一百二十)."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    # Strip leading zeros written as 〇/零 only when mixed oddly.
    if re.fullmatch(r"[0-9]+", raw):
        return int(raw)
    total = 0
    num = 0
    for ch in raw:
        if ch.isdigit():
            num = num * 10 + int(ch)
            continue
        if ch in _ZH_DIGITS:
            num = _ZH_DIGITS[ch]
            continue
        if ch == "十":
            total += (num or 1) * 10
            num = 0
            continue
        if ch == "百":
            total += (num or 1) * 100
            num = 0
            continue
        if ch == "千":
            total += (num or 1) * 1000
            num = 0
            continue
        return None
    return total + num


def chapter_order(title: str) -> tuple[int, str] | None:
    """Linear sort key and display label for a chapter subpage, or None."""
    if SKIP_SUBS.search(title):
        return None
    m = CHAPTER_ZH_HUI.match(title)
    if m:
        n = zh_numeral(m.group(2))
        if n is None:
            return None
        return n, f"第{n}回"
    m = CHAPTER_ZH_JUAN.match(title)
    if m:
        n = zh_numeral(m.group(2) or m.group(3) or "")
        if n is None:
            return None
        return n, f"卷{n}"
    # Bare /001 leaves under CJK indexes: keep when this title has no 第N回 sibling
    # pattern available in the leaf itself; _collect_chapters prefers 回 over digits.
    m = NESTED_CANTO.match(title)
    if m:
        cantica = m.group(2).casefold()
        if cantica not in CANTICA_ORDER:
            return None
        n = _numeral(m.group(3))
        # Inferno 1–34, Purgatorio 1–33, Paradiso 1–33 → 1..100
        base = {1: 0, 2: 34, 3: 67}[CANTICA_ORDER[cantica]]
        label = f"{m.group(2)} — {m.group(3)}"
        return base + n, label
    m = FLAT_CANTICA.match(title)
    if m:
        cantica = m.group(2).casefold()
        if cantica not in CANTICA_ORDER:
            return None
        return CANTICA_ORDER[cantica], m.group(2)
    m = ACT_SCENE.match(title)
    if m:
        act = _numeral(m.group(2))
        nested = m.group(3)  # "III" when Classical Walpurgis sub-scenes
        scene = _numeral(m.group(4))
        # Act II/III/I → 231; Act I/II → 102. Leaves room for Act-only pages at N00.
        key = act * 100 + (30 + scene if nested else scene)
        label = f"Act {m.group(2)} — {m.group(4)}" + (f" ({nested})" if nested else "")
        return key, label
    m = ACT_ONLY.match(title)
    if m:
        # Whole-act leaf (Helena): only used when the Act page has no children.
        return _numeral(m.group(2)) * 100, f"Act {m.group(2)}"
    m = CHAPTER_SUB.match(title)
    if not m:
        return None
    raw = m.group(2)
    return _numeral(raw), raw


def _drama_tokens(raw_html: str) -> list[tuple[str, str]]:
    """(kind, text) tokens from ProofreadPage HTML that uses ws-poem verse."""
    html = raw_html
    m = re.search(r'class="[^"]*prp-pages-output[^"]*"[^>]*>(.*)', html, re.S | re.I)
    if m:
        html = m.group(1)
    html = re.sub(r"<style\b[^>]*>.*?</style>", "", html, flags=re.S | re.I)
    html = re.sub(r'<span[^>]*class="[^"]*pagenum[^"]*"[^>]*>.*?</span>', "", html, flags=re.S | re.I)
    html = re.sub(r'<span[^>]*class="[^"]*(?:linenum|versenum)[^"]*"[^>]*>.*?</span>',
                  "", html, flags=re.S | re.I)
    html = re.sub(r'<[^>]+class="[^"]*ws-noexport[^"]*"[^>]*>.*?</[^>]+>', "", html, flags=re.S | re.I)
    tokens: list[tuple[str, str]] = []
    pos = 0
    pattern = re.compile(
        r'<span\b[^>]*class="[^"]*ws-poem-line[^"]*"[^>]*>|<p\b[^>]*>', re.I)
    while True:
        hit = pattern.search(html, pos)
        if not hit:
            break
        start_tag = hit.group(0).lower()
        i = hit.end()
        if start_tag.startswith("<p"):
            end = html.find("</p>", i)
            inner = html[i:end] if end != -1 else ""
            pos = (end + 4) if end != -1 else i + 1
            text = html_lib.unescape(re.sub(r"<[^>]+>", "", inner))
            text = re.sub(r"\s+", " ", text).strip()
            if text:
                tokens.append(("p", text))
            continue
        depth, j = 1, i
        while depth and j < len(html):
            nxt = re.search(r"<span\b[^>]*>|</span>", html[j:], re.I)
            if not nxt:
                break
            j += nxt.end()
            depth += 1 if nxt.group(0).lower().startswith("<span") else -1
        inner = html[i:j - 7]
        pos = j
        text = html_lib.unescape(re.sub(r"<[^>]+>", "", inner))
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            tokens.append(("line", text))
    return tokens


def _is_speaker(text: str) -> bool:
    if len(text) > 55 or text.endswith((",", ";", ":")):
        return False
    if text.startswith("(") or text.startswith("["):
        return False
    return bool(SPEAKER_LINE.fullmatch(text)) and sum(ch.isalpha() for ch in text) >= 3


def clean_drama_blocks(raw_html: str) -> list[str]:
    """Paragraphs from a verse-drama ProofreadPage (ws-poem lines → <br/> speeches)."""
    tokens = _drama_tokens(raw_html)
    if not tokens:
        return []
    blocks: list[str] = []
    speech: list[str] = []

    def flush() -> None:
        nonlocal speech
        if speech:
            body = "<br/>\n".join(html_lib.escape(line) for line in speech)
            blocks.append(f"<p>{body}</p>")
            speech = []

    for kind, text in tokens:
        if kind == "p":
            # Scene title at the top ("II. LABORATORY.") — keep once, not as speech.
            flush()
            if blocks and re.fullmatch(r"[IVXLC0-9]+\.?\s+[A-Z].{0,60}", text):
                continue
            blocks.append(f"<p>{html_lib.escape(text)}</p>")
            continue
        if text.startswith("(") or text.startswith("["):
            flush()
            blocks.append(f"<p>{html_lib.escape(text)}</p>")
        elif _is_speaker(text):
            flush()
            blocks.append(f"<p>{html_lib.escape(text)}</p>")
        else:
            speech.append(text)
    flush()
    return [curly_quotes(b) for b in blocks if b]


def refuse_if_incomplete(lang: str, title: str, wikitext: str) -> None:
    if BAD_QUALITY.search(wikitext):
        raise OnboardError(f"{lang}:{title} is marked incomplete / not validated on Wikisource")


def _assert_chapter_sequence(chapters: list[tuple[int, str, str]]) -> None:
    """Refuse gaps: flat 1..N, nested Divine Comedy 1..100, or three canticas."""
    nums = [n for n, _, _ in chapters]
    if nums == list(range(1, len(nums) + 1)):
        return
    raise OnboardError(f"chapter numbers are not 1..{len(nums)}: {nums[:5]}…{nums[-3:]}")


def _dropcap_letter(block: str) -> str:
    """Letter from a .dropinitial block (img alt, else bare text)."""
    for alt in re.findall(r'\balt="([^"]*)"', block, re.I):
        letter = html_lib.unescape(alt).strip()
        if re.fullmatch(r"[A-Za-zÀ-ÿŒœÆæ]{1,2}", letter):
            return letter
    text = re.sub(r"<[^>]+>", "", block).strip()
    return text if re.fullmatch(r"[A-Za-zÀ-ÿŒœÆæ]{1,2}", text) else ""


def _unwrap_dropinitials(html: str) -> str:
    """Swap each .dropinitial span for its letter, keeping following prose intact."""
    out: list[str] = []
    i = 0
    while True:
        m = re.search(r'<span\b[^>]*\bclass="[^"]*dropinitial[^"]*"[^>]*>', html[i:], re.I)
        if not m:
            out.append(html[i:])
            break
        start = i + m.start()
        out.append(html[i:start])
        pos = i + m.end()
        depth = 1
        while depth and pos < len(html):
            nxt = re.search(r"<span\b[^>]*>|</span>", html[pos:], re.I)
            if not nxt:
                pos = len(html)
                break
            pos += nxt.end()
            depth += 1 if nxt.group(0).lower().startswith("<span") else -1
        letter = _dropcap_letter(html[start:pos])
        out.append(letter)
        # Floated lettrines sometimes insert a gap before <span class="sc">rest</span>.
        # Keep real word spaces («O lecteur»); eat only short continuations («M on» → Mon).
        if letter:
            sc = re.match(
                r'(\s*)(<span\b[^>]*\bclass="[^"]*\bsc\b[^"]*"[^>]*>(.*?)</span>)',
                html[pos:], re.I | re.S,
            )
            if sc and sc.group(1):
                rest = re.sub(r"<[^>]+>", "", sc.group(3)).strip()
                if 0 < len(rest) <= 2:
                    pos += len(sc.group(1))
        i = pos
    return "".join(out)


def clean_blocks(raw_html: str) -> list[str]:
    """Paragraph (and simple heading) blocks from a rendered ProofreadPage chapter."""
    if "ws-poem-line" in raw_html:
        drama = clean_drama_blocks(raw_html)
        if len(drama) >= 3:
            return drama
    html = raw_html
    # Prefer the ProofreadPage body; fall back to the whole parse.
    m = re.search(r'class="[^"]*prp-pages-output[^"]*"[^>]*>(.*)', html, re.S | re.I)
    if m:
        html = m.group(1)
    # Drop chrome Wikisource itself marks as non-export, page numbers, tables of nav.
    html = re.sub(r'<[^>]+class="[^"]*(?:ws-noexport|pagenum|mw-editsection)[^"]*"[^>]*>.*?</[^>]+>',
                  "", html, flags=re.S | re.I)
    html = re.sub(r'<span[^>]*class="[^"]*pagenum[^"]*"[^>]*>.*?</span>', "", html, flags=re.S | re.I)
    html = re.sub(r"<style\b[^>]*>.*?</style>", "", html, flags=re.S | re.I)
    html = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S | re.I)
    # Drop the header template (title / translator / nav) often before the text.
    html = re.sub(r'<div[^>]*class="[^"]*headertemplate[^"]*"[^>]*>.*?</div>', "", html, flags=re.S | re.I)
    html = re.sub(r'<table[^>]*class="[^"]*(?:ws-header|headertemplate)[^"]*"[^>]*>.*?</table>',
                  "", html, flags=re.S | re.I)

    blocks: list[str] = []
    for kind, inner in re.findall(r"<(p|h[2-4]|blockquote)\b[^>]*>(.*?)</\1>", html, re.S | re.I):
        # Replace .dropinitial (lettrine image) with its alt letter before stripping tags,
        # so nested spans do not leave a gap («A u milieu» → «Au milieu»).
        inner = _unwrap_dropinitials(inner)
        text = html_lib.unescape(re.sub(r"<br\s*/?>", " ", inner, flags=re.I))
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"\u00a0", " ", text)
        text = re.sub(r"\s+", " ", text).strip()
        if not text or len(text) < 2:
            continue
        # Chinese chapter chrome («回目录 下一回»).
        if NAV_ZH.match(text):
            continue
        # Running heads / chapter labels alone («Chapitre I», «CHAPITRE PREMIER.»).
        if re.fullmatch(
            r"(?:chapitre|capítulo|chapter|cap\.?|introduzione|introduction|préface|preface)"
            r"(?:\s+(?:premier|première|primero|primera|[\divxlc]+))?\.?",
            text, re.I,
        ):
            continue
        tag = kind.lower()
        if tag.startswith("h"):
            blocks.append(f"<h3>{html_lib.escape(text)}</h3>")
        elif tag == "blockquote":
            blocks.append(f"<blockquote><p>{html_lib.escape(text)}</p></blockquote>")
        else:
            blocks.append(f"<p>{html_lib.escape(text)}</p>")
    # Drop a leading all-caps label left as its own paragraph («INTRODUCTION»).
    while blocks and re.fullmatch(r"<p>([A-ZÀ-Ü][A-ZÀ-Ü\s.'’-]{2,40})</p>", blocks[0]):
        blocks.pop(0)
    return [curly_quotes(b) for b in blocks]


def _collect_chapters(
    index_title: str, pages: list[str], *, include_front: bool, prefix: str | None,
) -> tuple[list[tuple[int, str, str]], list[str], list[str]]:
    """(chapters, frontmatter pages, skipped) from an index's subpages."""
    nested, flat, acts, simple, front, skipped = [], [], [], [], [], []
    has_children = {p for p in pages if any(q.startswith(p + "/") for q in pages)}
    prefix_root = f"{index_title}/{prefix}" if prefix else None

    def under_prefix(page: str) -> bool:
        if not prefix_root:
            return True
        # ``prefix=Act`` matches …/Act I, …/Act II/III/I, etc.
        return page == prefix_root or page.startswith(prefix_root + " ") or page.startswith(prefix_root + "/")

    for page in pages:
        if not under_prefix(page):
            skipped.append(page)
            continue
        if SKIP_SUBS.search(page):
            skipped.append(page)
            continue
        if NESTED_CANTO.match(page):
            order = chapter_order(page)
            if order:
                nested.append((order[0], order[1], page))
            else:
                skipped.append(page)
            continue
        if FLAT_CANTICA.match(page):
            order = chapter_order(page)
            if order:
                flat.append((order[0], order[1], page))
            else:
                skipped.append(page)
            continue
        if ACT_SCENE.match(page) or ACT_ONLY.match(page):
            if page in has_children:
                skipped.append(page)  # Act or Walpurgis index with scene children
                continue
            order = chapter_order(page)
            if order:
                acts.append((order[0], order[1], page))
            else:
                skipped.append(page)
            continue
        if (CHAPTER_ZH_HUI.match(page) or CHAPTER_ZH_JUAN.match(page)
                or CHAPTER_SUB.match(page)):
            if "/Act " in page:
                skipped.append(page)
                continue
            order = chapter_order(page)
            if order:
                simple.append((order[0], order[1], page))
            else:
                skipped.append(page)
            continue
        leaf = page.rsplit("/", 1)[-1]
        depth = page[len(index_title):].count("/")
        if (include_front and depth == 1
                and re.search(
                    r"introduction|préface|preface|prolog|introducci|vorwort|序|引首|楔子",
                    leaf, re.I)):
            front.append(page)
        else:
            skipped.append(page)
    chapters = nested or flat or acts or simple
    # Prefer 第N回 / 卷N over bare /001 duplicates of the same number.
    preferred: dict[int, tuple[int, str, str]] = {}
    for item in chapters:
        n, label, page = item
        leaf = page.rsplit("/", 1)[-1]
        score = 2 if ("回" in leaf or "卷" in leaf) else 1
        prev = preferred.get(n)
        if prev is None or score > (2 if ("回" in prev[2].rsplit("/", 1)[-1]
                                          or "卷" in prev[2].rsplit("/", 1)[-1]) else 1):
            preferred[n] = item
    chapters = sorted(preferred.values(), key=lambda x: x[0])
    # Some zh indexes are 0-based (/000 or /00); shift to 1..N for the store.
    if chapters and chapters[0][0] == 0:
        chapters = [(n + 1, label, page) for n, label, page in chapters]
    return chapters, front, skipped


def _scene_title(label: str, blocks: list[str]) -> str:
    """Prefer the scene heading in the text; fall back to the Act/Scene label."""
    for block in blocks[:3]:
        plain = re.sub(r"<[^>]+>", "", block).strip()
        # Chinese hui titles: 「第一回　甄士隱…」 or 「第1回 …」
        m = re.match(r"^(第\s*\d+\s*回\s*.{0,40})$", plain)
        if m and len(plain) < 80:
            return re.sub(r"\s+", " ", plain).strip()
        if re.match(r"^(?:[IVXLC]+|\d+)\.?\s+\S", plain) and len(plain) < 80:
            return plain
        if plain.isupper() and 3 < len(plain) < 60:
            return plain.title()
    return label


def import_wikisource(
    slug: str,
    url: str,
    *,
    translator: str,
    death: int,
    birth: int | None = None,
    year: int | None = None,
    title: str | None = None,
    include_front: bool = True,
    append: bool = False,
    prefix: str | None = None,
) -> dict:
    """Write a historical edition from a Wikisource index URL into the workspace.

    `append=True` keeps the current historical files and adds the new chapters
    after them (Faust Part II onto Gutenberg Part I). `prefix` limits which
    subpages count as chapters (e.g. ``Act`` for Taylor's Part II tree).

    Returns a small report: lang, edition id, chapter count, frontmatter, skipped.
    """
    lang, index_title = parse_url(url)
    work_dir = content.WORKSPACE / "works" / slug
    work_path = work_dir / "work.json"
    if not work_path.exists():
        raise OnboardError(f"{slug} is not checked out")
    work = json.loads(work_path.read_text(encoding="utf-8"))

    index_wt = page_wikitext(lang, index_title)
    # Livre:/Index: quality often lives on the scan index linked from chapters;
    # still refuse an incomplete article banner on the reading index.
    refuse_if_incomplete(lang, index_title, index_wt)

    pages = subpages(lang, index_title)
    if not pages:
        raise OnboardError(f"no subpages under {lang}:{index_title}")

    chapters, front, skipped = _collect_chapters(
        index_title, pages, include_front=include_front and not append, prefix=prefix)
    if not chapters:
        raise OnboardError(f"no numbered chapter subpages under {lang}:{index_title}")
    # Flat /01 sequences must be contiguous; Act/Scene and cantica keys are sparse by design.
    if not any(ACT_SCENE.match(p) or ACT_ONLY.match(p) or NESTED_CANTO.match(p) or FLAT_CANTICA.match(p)
               for _, _, p in chapters):
        _assert_chapter_sequence(chapters)
    # Spot-check the first chapter's quality banner before downloading all.
    first_wt = page_wikitext(lang, chapters[0][2])
    refuse_if_incomplete(lang, chapters[0][2], first_wt)
    if not GOOD_QUALITY.search(first_wt) and not GOOD_QUALITY.search(index_wt):
        # Soft warning only: some validated indexes put the badge on the Livre: page.
        pass

    conn = content.connect()
    tr = person(translator, birth=birth, death=death, source=f"wikisource:{lang}:{index_title}")
    write_person(conn, tr)

    book_title = title or index_title.split("(")[0].strip()
    old_path = work_dir / lang / "edition.json"
    eid = None
    old: dict | None = None
    existing_files: dict[str, bytes] = {}
    start_n = 1
    kept_chapters: list[dict] = []
    kept_front: list[str] = []
    if old_path.exists():
        old = json.loads(old_path.read_text(encoding="utf-8"))
        if old.get("origin") not in (None, "historical"):
            raise OnboardError(f"{old_path.parent} holds a {old['origin']} edition: not replaced")
        eid = old.get("id")
        if append:
            for page in sorted((work_dir / lang / "text").glob("*.xhtml")):
                existing_files[f"text/{page.name}"] = page.read_bytes()
            kept_chapters = list(old.get("chapters") or [])
            kept_front = list(old.get("frontmatter") or [])
            start_n = len(kept_chapters) + 1
            book_title = title or old.get("title") or book_title
        else:
            for page in (work_dir / lang / "text").glob("*.xhtml"):
                page.unlink()
    if eid is None:
        if append:
            raise OnboardError(f"append needs an existing historical edition at {old_path.parent}")
        eid = content.new_id(conn, "edition", f"{slug}/{lang}")
    else:
        content.register_id(conn, "edition", eid, f"{slug}/{lang}", "Wikisource transcription")

    files: dict[str, bytes] = dict(existing_files)
    front_entries: list[str] = list(kept_front)
    for i, page in enumerate(front, 1):
        blocks = clean_blocks(page_html(lang, page))
        if not blocks:
            skipped.append(page)
            continue
        name = f"front-{len(front_entries) + 1}.xhtml"
        leaf = page.rsplit("/", 1)[-1]
        files[f"text/{name}"] = chapter_page(lang, 1000 + len(front_entries) + 1, "", leaf, blocks).encode("utf-8")
        front_entries.append(name)

    chapter_entries = list(kept_chapters)
    empty = []
    for offset, (_num, label, page) in enumerate(chapters):
        n = start_n + offset
        # Quality banners are checked on the index and first chapter; per-chapter
        # wikitext would double the polite requests for a long novel.
        blocks = clean_blocks(page_html(lang, page))
        if not blocks:
            empty.append(page)
            continue
        scene = _scene_title(label, blocks)
        files[f"text/chapter-{n}.xhtml"] = chapter_page(lang, n, "", scene, blocks).encode("utf-8")
        chapter_entries.append({"file": f"chapter-{n}.xhtml", "title": scene})

    if empty:
        raise OnboardError(f"{len(empty)} chapters had no text after cleaning: {empty[:3]}")
    added = len(chapter_entries) - len(kept_chapters)
    if added != len(chapters):
        raise OnboardError("chapter count mismatch after cleaning")

    source = {"name": "Wikisource", "url": url.split("#")[0], "kind": "transcription"}
    if append and old:
        # Keep Gutenberg (or prior) as the primary source; note the Wikisource add-on.
        source = dict(old.get("source") or source)
        source["also"] = {"name": "Wikisource", "url": url.split("#")[0], "kind": "transcription",
                          "part": prefix or "appended"}
    notes_extra = (
        f"{'Appended' if append else 'Imported'} with pipeline.onboard wikisource from {url}: "
        f"{added} chapters"
        + (f" after {len(kept_chapters)} existing" if append else "")
        + (f", {len(front_entries) - len(kept_front)} front-matter pages" if front and not append else "")
        + ", ProofreadPage HTML cleaned (page numbers and ws-noexport chrome dropped"
        + (", ws-poem verse → paragraphs with <br/>" if any(ACT_SCENE.match(p) or ACT_ONLY.match(p)
                                                           for _, _, p in chapters) else "")
        + "), paragraph ids added. Review before publishing."
    )
    ed = {
        "id": eid,
        "work": slug,
        "language": lang,
        "title": book_title,
        "contributors": (old.get("contributors") if append and old else None)
                        or [{"person": tr["id"], "role": "translator"}],
        "origin": "historical",
        "published": (old.get("published") if append and old and old.get("published")
                      else ({"year": year} if year else {})),
        "source": source,
        "license": (old.get("license") if append and old else None) or "CC0-1.0",
        "status": "editorial" if append else "editorial",
        "chapters": chapter_entries,
        "notes": ((old.get("notes") or "").rstrip() + "\n\n" + notes_extra).strip()
                 if append and old else notes_extra,
        "corrections": list((old.get("corrections") if append and old else None) or []),
    }
    if front_entries:
        ed["frontmatter"] = front_entries
    if append and old:
        for key in ("process", "human_reviewed", "translation_process", "volumes"):
            if key in old:
                ed[key] = old[key]
    write_edition(slug, ed, files)

    survey_note = ("Libre en todo el mundo; "
                   + ("Part II appended" if append else "importada")
                   + " con pipeline.onboard wikisource.")
    survey = list((work.get("languages") or {}).get(lang, {}).get("survey") or [])
    if append:
        survey.append({"translator": tr["id"], "year": year, "digitized": True, "edition": eid,
                       "source": "wikisource", "url": url.split("#")[0], "note": survey_note})
    else:
        survey = [{"translator": tr["id"], "year": year, "digitized": True, "edition": eid,
                   "source": "wikisource", "url": url.split("#")[0], "note": survey_note}]
    entry = {**work.setdefault("languages", {}).get(lang, {}),
             "edition": eid, "decision": "historical", "survey": survey}
    work["languages"][lang] = entry
    write_json(work_path, work)

    return {
        "slug": slug, "lang": lang, "edition": eid, "title": book_title,
        "chapters": len(chapter_entries), "added": added, "frontmatter": len(front_entries),
        "skipped": skipped, "translator": tr["id"], "append": append,
        "path": str((work_dir / lang).relative_to(content.API_DIR)),
    }


def import_wikisource_original(
    url: str,
    *,
    year: int,
    author: str,
    death: int | None = None,
    birth: int | None = None,
    title: str | None = None,
    slug: str | None = None,
    titles: dict[str, str] | None = None,
    force: bool = False,
) -> dict:
    """Create a work + original-language edition from a Wikisource reading index.

    For classical corpora (zh 回 novels, etc.) where the Wikisource text *is*
    the original, not a translation. ``death`` may be omitted when ``author``
    is Anonymous (rights use ``first_published.year``).
    """
    lang, index_title = parse_url(url)
    if death is not None and death > 1925:
        raise OnboardError(f"author death {death} fails the conservative worldwide baseline (≤1925)")
    book_title = title or index_title.split("(")[0].strip()
    slug = slug or slugify(book_title)
    if not slug or re.fullmatch(r"[\W_]*", slug or ""):
        raise OnboardError("pass --slug (CJK titles do not slugify on their own)")
    work_dir = content.WORKSPACE / "works" / slug
    if (work_dir / "work.json").exists() and not force:
        raise OnboardError(f"{slug} already in workspace (use --force to replace the {lang} edition)")

    index_wt = page_wikitext(lang, index_title)
    refuse_if_incomplete(lang, index_title, index_wt)
    pages = subpages(lang, index_title)
    if not pages:
        raise OnboardError(f"no subpages under {lang}:{index_title}")
    chapters, front, skipped = _collect_chapters(
        index_title, pages, include_front=True, prefix=None)
    if not chapters:
        raise OnboardError(f"no numbered chapter subpages under {lang}:{index_title}")
    if not any(ACT_SCENE.match(p) or ACT_ONLY.match(p) or NESTED_CANTO.match(p) or FLAT_CANTICA.match(p)
               or CHAPTER_ZH_HUI.match(p) or CHAPTER_ZH_JUAN.match(p) for _, _, p in chapters):
        _assert_chapter_sequence(chapters)
    first_wt = page_wikitext(lang, chapters[0][2])
    refuse_if_incomplete(lang, chapters[0][2], first_wt)

    conn = content.connect()
    author_p = person(author, birth=birth, death=death, source=f"wikisource:{lang}:{index_title}")
    write_person(conn, author_p)

    if (work_dir / "work.json").exists():
        work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
        wid = work["id"]
        for page in (work_dir / lang / "text").glob("*.xhtml"):
            page.unlink()
        eid = work.get("languages", {}).get(lang, {}).get("edition") or content.new_id(
            conn, "edition", f"{slug}/{lang}")
    else:
        wid = content.new_id(conn, "work", slug)
        eid = content.new_id(conn, "edition", f"{slug}/{lang}")
        title_map = {code: book_title for code in TARGET_LANGUAGES}
        if titles:
            title_map.update(titles)
        title_map[lang] = book_title
        work = {
            "id": wid,
            "slug": slug,
            "original_title": book_title,
            "original_language": lang,
            "titles": title_map,
            "creators": [{"person": author_p["id"], "role": "author"}],
            "first_published": {"year": year},
            "languages": {},
            "added": date.today().isoformat(),
        }
        content.register_id(conn, "work", wid, slug, f"Wikisource {lang}:{index_title}")

    files: dict[str, bytes] = {}
    front_entries: list[str] = []
    for page in front:
        blocks = clean_blocks(page_html(lang, page))
        if not blocks:
            skipped.append(page)
            continue
        name = f"front-{len(front_entries) + 1}.xhtml"
        leaf = page.rsplit("/", 1)[-1]
        files[f"text/{name}"] = chapter_page(lang, 1000 + len(front_entries) + 1, "", leaf, blocks).encode("utf-8")
        front_entries.append(name)

    chapter_entries: list[dict] = []
    empty: list[str] = []
    for n, (_num, label, page) in enumerate(chapters, 1):
        blocks = clean_blocks(page_html(lang, page))
        if not blocks:
            empty.append(page)
            continue
        scene = _scene_title(label, blocks)
        files[f"text/chapter-{n}.xhtml"] = chapter_page(lang, n, "", scene, blocks).encode("utf-8")
        chapter_entries.append({"file": f"chapter-{n}.xhtml", "title": scene})
    if empty:
        raise OnboardError(f"{len(empty)} chapters had no text after cleaning: {empty[:3]}")
    if len(chapter_entries) != len(chapters):
        raise OnboardError("chapter count mismatch after cleaning")

    source_url = url.split("#")[0]
    ed = {
        "id": eid,
        "work": slug,
        "language": lang,
        "title": book_title,
        "contributors": [],
        "origin": "historical",
        "published": {"year": year},
        "source": {"name": "Wikisource", "url": source_url, "kind": "transcription"},
        "license": "CC0-1.0",
        "status": "published",
        "frontmatter": front_entries,
        "chapters": chapter_entries,
        "backmatter": [],
        "notes": (
            f"Imported from Wikisource ({source_url}): its {len(chapter_entries)} chapters. "
            "Public-domain classical text; Wikisource transcription cleaned "
            "(page numbers and ws-noexport chrome dropped)."
        ),
        "corrections": [],
    }
    content.register_id(conn, "edition", eid, f"{slug}/{lang}", "Wikisource original")
    write_edition(slug, ed, files)

    langs = work.setdefault("languages", {})
    langs[lang] = {"edition": eid, "decision": "original"}
    for code in TARGET_LANGUAGES:
        if code == lang:
            continue
        langs.setdefault(code, {"edition": None, "decision": "scrollia", "survey": []})
    write_json(work_dir / "work.json", work)

    return {
        "slug": slug,
        "work": wid,
        "edition": eid,
        "lang": lang,
        "title": book_title,
        "author": author_p["id"],
        "chapters": len(chapter_entries),
        "frontmatter": len(front_entries),
        "skipped": skipped,
        "url": source_url,
        "path": str(work_dir.relative_to(content.API_DIR)),
    }
