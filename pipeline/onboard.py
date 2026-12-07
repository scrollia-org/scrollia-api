"""Bring a work into the content store with as little hand work as possible.

The Alice pilot was done with one-off scripts; this turns its steps into
commands that work for any book (docs/DATA-MODEL.md, docs/TRANSLATING.md):

    survey GID [--qid Q] facts (Wikidata, Gutendex, Standard Ebooks) and every
                         translation found in Gutenberg, Standard Ebooks and,
                         through Wikidata, on Wikisource, with the 'free
                         everywhere' test and the decision per language; saved
                         in pipeline_cache/surveys/, the workspace is untouched.
                         --qid when the Wikidata search finds no work;
                         --translation GID for a translation under another title
    survey --catalog     the same for every curated work not onboarded yet
    import GID [--qid Q] [--translation GID]
                         writes the working copy: persons, work.json with the
                         translation registry, the original edition (one file
                         per chapter, paragraph ids) from Standard Ebooks or,
                         when SE has none, from Gutenberg split at its own
                         headings (to review), the cover art from the SE
                         painting, and the historical translations that are
                         free everywhere (SE's text first, as SE divides it)
    historical SLUG GID… imports one Gutenberg translation as a historical edition
                         (several GIDs: its volumes, in order), replacing the
                         language's historical edition if there is one
    wikisource SLUG URL  imports one ProofreadPage Wikisource translation as a
                         historical edition (MediaWiki API → cleaned XHTML);
                         --translator and --death required (worldwide rights)
    liberliber URL       Italian original from Liber Liber / Progetto Manuzio
                         (free mediateca EPUB; text only — not their layout);
                         --year and --death required (worldwide rights)
    elg ID [ID…]         French original from Ebooks libres et gratuits
                         (OPDS / newsendbook EPUB; text only — not their layout);
                         several IDs concatenate volumes (e.g. Misérables);
                         --year and --death required (worldwide rights)
    block GID LANG WHY blocks a surveyed edition on worldwide-rights grounds;
                         import refuses it and backlog shows the reason
    reject SLUG LANG WHY drops a historical edition that review found unusable
                         (a transcription with text missing, an adaptation):
                         the reason goes to the survey and the language waits
                         for Scrollia's own translation
    drop-braced SLUG LANG WHY  removes the passages the transcription marks
                         with {braces} (another edition's additions), each one
                         in the edition's corrections
    translate SLUG LANG  scaffolds Scrollia's own translation: id, edition.json,
                         the original text to translate in place, GLOSARIO.md
                         and the briefs: one per part of about PART_CHARS (part 1
                         fixes the glossary, the rest can run in parallel) and one
                         for the editorial pass
    briefs SLUG LANG     writes those briefs again
    synopsis SLUG        writes the catalog brief (work.titles + work.synopsis
                         in the UI languages; docs/AGENTIC-PIPELINE.md step 6)
    titles SLUG LANG     copies the translated chapter titles from the XHTML to
                         edition.json
    check SLUG           what still blocks publishing: structure parity of every
                         own translation with the original, untranslated
                         paragraphs, synopsis per language, rights
    next SLUG            the steps that can start now and the model tier each
                         needs (docs/AGENTIC-PIPELINE.md); own translations
                         are listed apart, as backlog: they never block
    backlog              own translations still to do in every work, and the
                         curated works not onboarded yet
    publish SLUG LANG    status 'published' for an edition check finds clean

Then: python3 -m pipeline.content commit -m "…" --author agent:… and
python3 -m pipeline.run --skip-ingest.

Network: Gutendex, Wikidata, GitHub raw and gutenberg.org, one request at a
time with pauses (common.http_get), every answer cached in pipeline_cache/.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from datetime import date
from pathlib import Path

from . import build, content, ingest, rights
from .common import (BOOKS_DIR, CACHE_DIR, CURATION_FILE, DB_PATH, FetchError, cached_json, display_name,
                     http_get, slugify, split_title, strip_accents, title_key)

WBAPI = "https://www.wikidata.org/w/api.php"
SPARQL = "https://query.wikidata.org/sparql"
SURVEYS = CACHE_DIR / "surveys"
WD_CACHE = CACHE_DIR / "wikidata" / "onboard"
SURVEY_CACHE = CACHE_DIR / "gutendex" / "survey"
SE_RAW = "https://raw.githubusercontent.com/standardebooks/{repo}/master/{path}"
SE_ART_CACHE = CACHE_DIR / "standardebooks" / "cover-art"
LABEL_LANGS = "en|es|fr|de|it|pt|zh|eo|nl|fi|ru|ja|pl|sv|la"

# Languages Scrollia translates into when no translation is free everywhere:
# the web's interface languages, but the work's own. Other languages get an
# edition only when a free historical translation exists.
TARGET_LANGUAGES = ("en", "es", "fr", "de", "pt", "zh")

X = "{http://www.w3.org/1999/xhtml}"
EPUB_TYPE = "{http://www.idpf.org/2007/ops}type"
XHTML_NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"

# Standard Ebooks files that are SE's own (title page, imprint, colophon,
# licence): Scrollia's build writes its own.
SE_SKIP = {"titlepage", "imprint", "colophon", "uncopyright", "halftitlepage", "toc", "loi"}

# 'CHAPITRE XII. Titre', 'Lettre Ière', 'Chapter IV', 'XII. Titre': (label, numeral, title)
ROMAN = re.compile(r"^(?:(chapitre|chapter|kapitel|cap[ií]tulo|capitolo|ĉapitro|lettre|letter|carta|lettera|brief)"
                   r"\s*([IVXLC]+)(?:er|re|ère|e|º|o)?|([IVXLC]+))(?:[.:]\s*|\s+|$)(.*)$", re.I)


def numbered_heading(heading: str) -> tuple[str, str, str] | None:
    m = ROMAN.match(heading)
    return (m.group(1) or "", (m.group(2) or m.group(3)).upper(), m.group(4)) if m else None


# A play's parts in its translations: 'ERSTER AKT', 'Acte premier', 'Eerste Bedrijf.'
ACT_HEADING = re.compile(r"\b(?:act|acte|acto|atto|ato|akt|aufzug|bedrijf|näytös|actus)\b", re.I)
PROLOGUE_HEADING = re.compile(r"^(?:prologue|prolog|proloog|prologi|prólogo|prologo)\b", re.I)
SCENE_WORDS = r"scene|scène|scena|escena|szene|auftritt|tooneel|kohtaus|cena"
SCENE_HEADING = re.compile(rf"\b(?:{SCENE_WORDS})\b", re.I)
# a scene heading printed as a paragraph: 'Ensimmäinen kohtaus.', 'Scène II'
SCENE_LINE = re.compile(rf"^(?:\w+\s+)?(?:{SCENE_WORDS})(?:\s+[IVXLC]+)?\.*$", re.I)
CHORUS_HEADING = re.compile(r"^(?:chorus|chœur|chor|chór|koor|kuoro|coro)\b", re.I)


def is_act(heading: str) -> bool:
    return len(heading) < 40 and bool(ACT_HEADING.search(heading))

LANGUAGE_NAMES = {  # the original's language, as the translation_process sentence names it
    "en": {"es": "inglés", "fr": "anglais", "de": "englischen", "pt": "inglês", "zh": "英文", "it": "inglese"},
}
TRANSLATION_PROCESS = {
    "es": "Traducción hecha con asistencia de inteligencia artificial a partir del texto {lang} de {source}, "
          "con revisión editorial; pendiente de la revisión humana final.",
    "fr": "Traduction réalisée avec l’aide de l’intelligence artificielle à partir du texte {lang} de {source}, "
          "avec une relecture éditoriale. La relecture humaine finale reste à faire.",
    "de": "Mit Unterstützung künstlicher Intelligenz aus dem {lang} Text von {source} übersetzt und redaktionell "
          "überarbeitet; die abschließende Durchsicht durch einen Menschen steht noch aus.",
    "pt": "Tradução feita com auxílio de inteligência artificial a partir do texto {lang} da {source}, com "
          "revisão editorial; aguardando a revisão humana final.",
    "zh": "本译本由人工智能辅助，根据 {source} 的{lang}本翻译，并经过编辑审校；尚待最终的人工审读。",
}


class OnboardError(Exception):
    pass


# --- Wikidata --------------------------------------------------------------------

def _cached(name: str, url: str) -> dict:
    path = WD_CACHE / f"{hashlib.sha1(name.encode()).hexdigest()}.json"
    data = cached_json(path, url, pause=1.0)
    return data or {}


def entity(qid: str) -> dict:
    url = (f"{WBAPI}?action=wbgetentities&format=json&props=labels|aliases|claims|sitelinks"
           f"&languages={LABEL_LANGS}&ids={qid}")
    return _cached(f"entity|{qid}", url).get("entities", {}).get(qid, {})


def claims(ent: dict, prop: str) -> list:
    out = []
    for c in ent.get("claims", {}).get(prop, []):
        if c.get("rank") == "deprecated":
            continue
        value = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if value is not None:
            out.append(value)
    return out


PRECISION = {6: "millennium", 7: "century", 8: "decade"}


def latest_year(y: int, precision: int) -> int:
    """The last year a Wikidata date can mean: '+1900' at century precision is the
    19th century, so 1900; '+1850' at decade precision is 1859. For a death this
    is the reading that never makes a work free too early."""
    if precision == 8:
        return y // 10 * 10 + 9
    if precision in (6, 7):
        span = 1000 if precision == 6 else 100
        return ((y - 1) // span + 1) * span
    return y


def _dates(ent: dict, prop: str) -> list[tuple[int, int]]:
    return [(latest_year(int(m.group(1)), v.get("precision", 9)), v.get("precision", 9))
            for v in claims(ent, prop) if isinstance(v, dict) and (m := re.match(r"[+-](\d{1,4})-", v.get("time", "")))]


def year(ent: dict, prop: str) -> int | None:
    years = [y for y, _ in _dates(ent, prop)]
    return min(years) if years else None


def year_precision(ent: dict, prop: str) -> str | None:
    """'century' or 'decade' when the year `year` gives is only the latest possible."""
    dates = sorted(_dates(ent, prop))
    return PRECISION.get(dates[0][1]) if dates else None


def label(ent: dict, lang: str = "en") -> str | None:
    labels = ent.get("labels", {})
    return (labels.get(lang) or labels.get("en") or next(iter(labels.values()), {})).get("value")


def country_code(qid: str) -> str | None:
    codes = claims(entity(qid), "P297")
    return codes[0] if codes else None


LANGUAGE_CODES = {"Q107358": "grc"}  # Koine Greek has no ISO 639-1 code in Wikidata


def language_code(qid: str) -> str | None:
    codes = claims(entity(qid), "P218")  # ISO 639-1
    return codes[0] if codes else LANGUAGE_CODES.get(qid)


def qid_for_wikipedia(url: str) -> str | None:
    m = re.match(r"https?://(\w+)\.wikipedia\.org/wiki/(.+)", url)
    if not m:
        return None
    site, title = f"{m.group(1)}wiki", urllib.parse.unquote(m.group(2))
    api = (f"{WBAPI}?action=wbgetentities&format=json&props=info&sites={site}"
           f"&titles={urllib.parse.quote(title)}")
    found = [q for q in _cached(f"site|{site}|{title}", api).get("entities", {}) if q.startswith("Q")]
    return found[0] if found else None


def search_person(name: str, birth: int | None, before: int | None = None) -> str | None:
    """A human on Wikidata with this name (and this birth year, when known).
    `before`: the year their work was printed; a namesake born later, or too
    late to have written it (a mathematician born in 1891 for a book of 1892),
    is not them."""
    api = (f"{WBAPI}?action=wbsearchentities&format=json&type=item&limit=7&language=en"
           f"&search={urllib.parse.quote(name)}")
    for hit in _cached(f"search|{name}", api).get("search", []):
        ent = entity(hit["id"])
        if not any(v.get("id") == "Q5" for v in claims(ent, "P31") if isinstance(v, dict)):
            continue
        born = year(ent, "P569")
        if before is not None and (born is None or born > before - 15):
            continue
        if birth is None or born == birth:
            return hit["id"]
    return None


# --- Persons ---------------------------------------------------------------------

def person_id(name: str) -> str:
    """'Stevenson, Robert Louis' -> 'stevenson-robert-louis'."""
    return slugify(re.sub(r"\s*\(.*?\)", "", name).replace(",", " "))


def catalog_name(display: str) -> str:
    """'Hans von Marées' -> 'Marées, Hans von' (catalog order, last word as surname)."""
    parts = display.split()
    return f"{parts[-1]}, {' '.join(parts[:-1])}" if len(parts) > 1 else display


ANONYMOUS = re.compile(r"^(?:anonymous|an[oó]nimo|anonyme|anonym|unknown|autor desconocido)$", re.I)


def person(name: str, *, qid: str | None = None, birth: int | None = None, death: int | None = None,
           source: str | None = None, before: int | None = None) -> dict:
    """A person record (docs/DATA-MODEL.md §4.2). Wikidata fills or confirms the
    dates; `before` as in search_person."""
    name = re.sub(r"\s*\(.*?\)", "", name).strip()
    if ANONYMOUS.match(name):
        # not a person to look up: a search for 'Anonymous' finds someone who died in 1829
        return {"id": "anonymous", "name": "Anonymous", "display": "Anonymous", "kind": "anonymous"}
    if birth is not None and death is not None and birth % 100 == 0 and death % 100 == 0:
        # Gutenberg's '18th century' (1700-1800): no real dates, so ask Wikidata
        birth = death = None
    if qid is None and death is None:
        qid = search_person(display_name(name), birth, before)
    ent = entity(qid) if qid else {}
    wd_birth = year(ent, "P569") if not year_precision(ent, "P569") else None
    wd_death = year(ent, "P570")
    record = {"id": person_id(name if "," in name else catalog_name(name)),
              "name": name if "," in name else catalog_name(name),
              "display": display_name(name) if "," in name else name}
    kinds = {v["id"] for v in claims(ent, "P31") if isinstance(v, dict)}
    if kinds and "Q5" not in kinds:
        record["kind"] = "organization"
    born = birth or wd_birth
    if born:
        record["birth"] = {"year": born}
    died = death or wd_death
    if died:
        record["death"] = {"year": died, "source": f"wikidata:{qid}" if wd_death and not death else source,
                           "precision": year_precision(ent, "P570") if wd_death and not death else None}
        record["death"] = {k: v for k, v in record["death"].items() if v}
    else:
        record["death"] = {"status": "unknown"}
    codes = [c for v in claims(ent, "P27") if isinstance(v, dict) and (c := country_code(v["id"]))]
    if codes:
        record["nationality"] = codes[:2]
    if qid:
        record["wikidata"] = qid
    return record


# --- Survey ----------------------------------------------------------------------

def work_qid(gid: int, record: dict) -> str | None:
    if DB_PATH.exists():
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT w.qid FROM editions e JOIN works w ON w.id = e.work_id WHERE e.id = ?",
                               (gid,)).fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return row[0]
    from .wdsearch import find_work_qid
    authors = record.get("authors") or [{}]
    return find_work_qid(record["title"], authors[0].get("name"), (record.get("languages") or ["en"])[0])


def work_id(gid: int) -> int:
    """The work keeps the id it already has in the catalog (its main edition's)."""
    if DB_PATH.exists():
        conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT work_id FROM editions WHERE id = ?", (gid,)).fetchone()
        finally:
            conn.close()
        if row and row[0]:
            return int(row[0])
    return gid


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]{4,}", title_key(text))}


def gutendex_search(surname: str, languages: list[str]) -> list[dict]:
    """Every Gutenberg book matching the author's surname in these languages (cached).
    Results are full records, so each one also fills the per-id cache that import
    reads: a translation found by survey needs no second request to Gutendex."""
    key = f"{surname}|{','.join(sorted(languages))}"
    path = SURVEY_CACHE / f"{hashlib.sha1(key.encode()).hexdigest()}.json"
    if path.exists():
        books = json.loads(path.read_text(encoding="utf-8"))
    else:
        url = f"{ingest.GUTENDEX}?search={urllib.parse.quote(surname)}&languages={','.join(sorted(languages))}"
        books = []
        try:
            while url:
                data = json.loads(http_get(url, pause=1.0, timeout=45, retries=2))
                books += data.get("results", [])
                url = data.get("next")
        except FetchError as e:
            # Gutendex is flaky; continue with Wikidata/SE/--translation rather than hanging.
            print(f"warning: gutendex search failed for {surname!r} ({e}); "
                  "continuing without surname hits", file=sys.stderr)
            return []
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(books, ensure_ascii=False), encoding="utf-8")
    for book in books:
        per_id = ingest.GUTENDEX_CACHE / f"{book['id']}.json"
        if not per_id.exists():
            per_id.write_text(json.dumps(book, ensure_ascii=False), encoding="utf-8")
    return books


def same_author(a: str, b: str) -> bool:
    """'Shelley, Mary Wollstonecraft' and 'Shelley, Mary' are one author; 'Shelley,
    Percy Bysshe' is another (a surname search finds both)."""
    def key(name: str) -> tuple[str, str]:
        surname, _, given = (slugify(x) for x in re.sub(r"\s*\(.*?\)", "", name).partition(","))
        return surname, given.split("-")[0]
    return key(a) == key(b)


VOLUME = re.compile(r"\s*[-–,.;:]?\s*\b(?:volume|vol\.|tome|tomo|band)\s*(\d+|[IVX]+)\s*(?:\(of\s*(\d+)\))?\s*$", re.I)
# Literary parts published as separate Gutenberg ebooks ('… erster Teil',
# 'Faust [part 1]', 'Fausto: Primera parte'): one work, several volumes.
LITERARY_PART = re.compile(
    r"\s*[-–,.:;]?\s*(?:(?:der\s+)?tragödie\s+)?"
    r"(?:(?P<de>erster|zweiter|dritter|vierter|fünfter)\s+teil|"
    r"(?:part|parte|partie)\s*(?P<n>\d+|[IVX]+|one|two|three|1st|2nd|3rd|primera|segunda|tercera|premi[eè]re|deuxi[eè]me|troisi[eè]me))"
    r"\s*$", re.I)
_PART_ORDINAL = {
    "erster": 1, "zweiter": 2, "dritter": 3, "vierter": 4, "fünfter": 5,
    "one": 1, "two": 2, "three": 3, "1st": 1, "2nd": 2, "3rd": 3,
    "primera": 1, "segunda": 2, "tercera": 3,
    "premiere": 1, "première": 1, "deuxieme": 2, "deuxième": 2,
    "troisieme": 3, "troisième": 3,
}


def _part_number(m: re.Match) -> int:
    if m.groupdict().get("de"):
        return _PART_ORDINAL[m.group("de").lower()]
    raw = (m.group("n") or m.group(1) or "").lower()
    if raw.isdigit():
        return int(raw)
    if raw in _PART_ORDINAL:
        return _PART_ORDINAL[raw]
    return roman_to_int(raw.upper())


def join_volumes(candidates: list[dict]) -> list[dict]:
    """The volumes of one translation ('… Volume 2 (of 3)', '… - Tome II') or of
    one literary work split by part ('… erster Teil', '… Part 2') as one
    candidate with `volumes` in reading order. A translation with a volume
    missing from Gutenberg is left out: it cannot be imported whole. Without
    '(of N)' the volumes found must run from 1 with no gap."""
    out, groups = [], {}
    for c in candidates:
        m = VOLUME.search(c["title"]) or LITERARY_PART.search(c["title"])
        if not m:
            out.append(c)
            continue
        if m.re is LITERARY_PART:
            number = _part_number(m)
        elif m.group(1).isdigit():
            number = int(m.group(1))
        else:
            number = roman_to_int(m.group(1).upper())
        key = (c["lang"], c["title"][:m.start()].strip(), tuple(t["id"] for t in c["translators"]))
        g = groups.setdefault(key, {"of": None, "parts": {}})
        g["parts"][number] = c
        if m.re is VOLUME and m.group(2):
            g["of"] = int(m.group(2))
    for (_, title, _), g in groups.items():
        if sorted(g["parts"]) != list(range(1, (g["of"] or max(g["parts"])) + 1)) or len(g["parts"]) < 2 and not g["of"]:
            continue
        parts = [g["parts"][n] for n in sorted(g["parts"])]
        out.append({**parts[0], "title": title, "volumes": [p["gid"] for p in parts],
                    "downloads": min(p["downloads"] for p in parts)})
    return out


def wikidata_translations(qid: str, original: str) -> list[dict]:
    """Translations of the work that Wikidata knows (P629), with translator, year,
    Gutenberg id and Wikisource page: the ones outside Gutenberg are found here."""
    query = f"""SELECT ?ed ?edLabel ?lang ?tr ?trLabel ?death ?prec ?date ?pg ?ws WHERE {{
      ?ed wdt:P629 wd:{qid}; wdt:P407 ?l. ?l wdt:P218 ?lang.
      OPTIONAL {{ ?ed wdt:P655 ?tr.
                  OPTIONAL {{ ?tr p:P570/psv:P570 [wikibase:timeValue ?death; wikibase:timePrecision ?prec]. }} }}
      OPTIONAL {{ ?ed wdt:P577 ?date. }}
      OPTIONAL {{ ?ed wdt:P2034 ?pg. }}
      OPTIONAL {{ ?ws schema:about ?ed; schema:isPartOf ?site. FILTER(CONTAINS(STR(?site), "wikisource.org")) }}
      SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en,es,fr,de,pt,zh". }}
    }}"""
    path = WD_CACHE / f"{hashlib.sha1(f'translations-precision|{qid}'.encode()).hexdigest()}.json"
    data = cached_json(path, f"{SPARQL}?format=json&query={urllib.parse.quote(query)}", pause=2.0,
                       accept="application/sparql-results+json") or {}
    found: dict[str, dict] = {}
    for row in data.get("results", {}).get("bindings", []):
        val = {k: v["value"] for k, v in row.items()}
        if val["lang"] == original:
            continue
        ed = found.setdefault(val["ed"].rsplit("/", 1)[1], {
            "lang": val["lang"], "title": val.get("edLabel") if val.get("edLabel") != val["ed"].rsplit("/", 1)[1]
            else None, "translators": {}, "year": None,
            "gutenberg": set(), "wikisource": None})
        if val.get("tr", "").startswith("http://www.wikidata.org/entity/"):
            q = val["tr"].rsplit("/", 1)[1]
            name = val.get("trLabel") if val.get("trLabel") != q else None
            t = ed["translators"].setdefault(q, {"display": name, "death": None})
            if m := re.match(r"-?(\d{1,4})-", val.get("death", "")):
                died = latest_year(int(m.group(1)), int(val.get("prec", 9)))
                t["death"] = min(filter(None, [t["death"], died]))
        if m := re.match(r"-?(\d{1,4})-", val.get("date", "")):
            ed["year"] = min(filter(None, [ed["year"], int(m.group(1))]))
        if val.get("pg", "").isdigit():
            ed["gutenberg"].add(int(val["pg"]))
        ed["wikisource"] = ed["wikisource"] or val.get("ws")
    return [{"qid": q, **ed, "gutenberg": sorted(ed["gutenberg"])} for q, ed in found.items()]


def se_same_work(record: dict, repos: list[str]) -> dict | None:
    """The SE production of this work made from another Gutenberg transcription
    (ingest.se_match only accepts this exact one): same author and translator,
    and the repo's title is the Gutenberg main title or its start
    ('a-christmas-carol' for 'A Christmas Carol in Prose; Being a Ghost Story
    of Christmas')."""
    if not record.get("authors"):
        return None
    name = re.sub(r"\s*\(.*?\)", "", record["authors"][0]["name"])
    author = slugify(display_name(name))
    surname, _, given = (slugify(x) for x in name.partition(","))
    main = slugify(re.sub(r"['’]", "", split_title(record["title"])[0]))
    translators = {slugify(display_name(t["name"])) for t in record.get("translators", [])}
    for repo in repos:
        parts = repo.split("_")
        if translators and not translators.issubset(set(parts[2:])):
            continue
        # 'mary-shelley' for 'Shelley, Mary Wollstonecraft': first given name and surname.
        # 'marcus-aurelius' for 'Marcus Aurelius, Emperor of Rome': the full sort surname.
        aliases = {author, surname}
        if given:
            aliases.add(f"{given.split('-')[0]}-{surname}")
        if len(parts) < 2 or parts[0] not in aliases:
            continue
        title = parts[1]
        variants = {main, re.sub(r"^(the|a|an)-", "", main)}
        if any(v == t or v.startswith(t + "-") for v in variants for t in (title, re.sub(r"^(the|a|an)-", "", title))):
            match = ingest._se_files(repo)
            match["gutenberg"] = ingest.se_sources(repo)
            return match
    return None


def se_opf(repo: str) -> str:
    path = CACHE_DIR / "standardebooks" / "content-opf" / f"{repo}.opf"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(http_get(ingest.SE_OPF_RAW.format(repo=repo), pause=0.5))
    return path.read_text(encoding="utf-8")


def se_translation_year(repo: str) -> int | None:
    path = CACHE_DIR / "standardebooks" / "colophon" / f"{repo}.xhtml"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(http_get(SE_RAW.format(repo=repo, path="src/epub/text/colophon.xhtml"), pause=0.5))
    text = html.unescape(re.sub(r"<[^>]+>", " ", path.read_text(encoding="utf-8")))
    text = re.sub(r"\s+", " ", text)
    match = re.search(r"\btranslated from\b.{0,120}?\bin\s+(\d{4})\b", text)
    return int(match.group(1)) if match else None


def se_translators(opf: str, repo: str, printed: int | None = None) -> list[dict]:
    """The translators an SE production credits (MARC role trl), found on Wikidata
    through their Wikipedia page when SE links one, or else by name among people
    born before `printed`, the year of the edition SE transcribed."""
    out = []
    for ref in re.findall(r'<meta property="role" refines="#([^"]+)" scheme="marc:relators">trl</meta>', opf):
        found = se_person(opf, ref, repo, printed)
        if found:
            out.append(found)
    return out


def se_person(opf: str, ref: str, repo: str, printed: int | None) -> dict | None:
    name = re.search(rf'<dc:contributor id="{ref}">([^<]+)</dc:contributor>', opf)
    file_as = re.search(rf'<meta property="file-as" refines="#{ref}">([^<]+)</meta>', opf)
    wiki = re.search(rf'<link href="(https://\w+\.wikipedia\.org/wiki/[^"]+)" refines="#{ref}"', opf)
    if not name:
        return None
    return person(html.unescape((file_as or name).group(1)), qid=qid_for_wikipedia(wiki.group(1)) if wiki else None,
                  source=f"standardebooks:{repo}", before=printed)


# MARC roles that add text to an SE production, as edition contributor roles;
# SE's own roles (transcriber, proofreader, typographer…) are CC0 and add no term
SE_TEXT_ROLES = {"ann": "notes", "aui": "introduction", "win": "introduction", "wpr": "preface",
                 "aft": "afterword", "wat": "notes"}


def se_contributors(opf: str, repo: str, translators: list[dict], printed: int | None = None) -> list[dict]:
    """Who else wrote part of the text (introduction, notes, preface…), with
    their roles: they count in the rights test like the translator. The work's
    author (an SE 'author' with a preface role) is already in it."""
    out = []
    roles = re.findall(r'<meta property="role" refines="#([^"]+)" scheme="marc:relators">([a-z]+)</meta>', opf)
    for ref, marc in roles:
        role = SE_TEXT_ROLES.get(marc)
        # SE's producers ('producer-1') dedicate what they add, notes included, with CC0
        if not role or ref.startswith("producer") or not re.search(rf'<dc:contributor id="{ref}">', opf):
            continue
        is_translator = any(r == "trl" for x, r in roles if x == ref)
        p = translators[0] if is_translator and len(translators) == 1 else se_person(opf, ref, repo, printed)
        if p and not any(c["person"]["id"] == p["id"] and c["role"] == role for c in out):
            out.append({"person": p, "role": role})
    return out


def edition_contributors(candidate: dict) -> list[dict]:
    return [{"person": t["id"], "role": "translator"} for t in candidate["translators"]] + \
           [{"person": x["person"]["id"], "role": x["role"]} for x in candidate.get("contributors", [])]


def se_translations(authors: list[dict], label_tokens: list[set[str]], names: set[str], lang: str,
                    repos: list[str], given: set[int] = frozenset()) -> list[dict]:
    """Translations of the work that Standard Ebooks produced ('anonymous_the-life-of-
    lazarillo-de-tormes_clements-markham'): the author's slug, a title like one of the
    work's labels, and a translator after them. A production made from one of the
    `given` Gutenberg translations matches whatever its title ('Pablo de Segovia,
    the Spanish Sharper' is the Buscón)."""
    slugs = {"anonymous" if a.get("kind") == "anonymous" else slugify(a["display"]) for a in authors}
    found = []
    for repo in repos:
        parts = repo.split("_")
        if len(parts) < 3 or parts[0] not in slugs:
            continue
        toks = _tokens(parts[1].replace("-", " ")) - names
        best = max((len(toks & lt) / len(toks) for lt in label_tokens if toks), default=0)
        if best < 0.5:
            if not given or not set(ingest.se_sources(repo)) & given:
                continue
            best = 1.0
        opf = se_opf(repo)
        written = re.search(r"<dc:language>([a-z]{2})", opf)
        if not written or written.group(1) == lang:
            continue
        match = ingest._se_files(repo)
        match["gutenberg"] = ingest.se_sources(repo)
        title = re.search(r'<dc:title id="title">([^<]+)</dc:title>', opf)
        printed = published_year(match["gutenberg"][0]) if match["gutenberg"] else None
        translators = se_translators(opf, repo, printed)
        found.append({"lang": written.group(1), "gid": (match["gutenberg"] or [None])[0],
                      "title": html.unescape(title.group(1)) if title else parts[1], "downloads": 0,
                      "translators": translators, "contributors": se_contributors(opf, repo, translators, printed),
                      "match": round(best, 2), "se": match})
    return found


def published_year(gid: int) -> int | None:
    """The year on the 'Original publication' line of a Gutenberg header, if any."""
    epub = BOOKS_DIR / f"{gid}.epub"
    if not epub.exists():
        ingest.fetch_gutenberg_files(gid)
    if not epub.exists():
        return None
    with zipfile.ZipFile(epub) as z:
        # '….wrap-0.html.xhtml' pages only frame an illustration
        names = sorted((n for n in z.namelist() if n.endswith((".xhtml", ".html", ".htm")) and ".wrap-" not in n),
                       key=lambda n: [int(d) if d.isdigit() else d for d in re.split(r"(\d+)", n)])
        texts = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", z.read(n).decode("utf-8", "replace"))) for n in names]
    for text in texts[:3]:
        m = re.search(r"Original publication\s*:\s*(.{0,120}?)\b(1[5-9]\d\d)\b", text)
        if m:
            return int(m.group(2))
    # The title page right after the Gutenberg header ('Helsingissä, … 1878.').
    for text in texts[:3]:
        start = re.search(r"\*\*\* ?START OF TH(?:E|IS) PROJECT GUTENBERG[^*]*\*\*\*", text)
        # an illustrated title page credits its artists before the imprint ('… 1892')
        if start and (years := re.findall(r"\b(1[5-9]\d\d)\b", text[start.end():start.end() + 1200])):
            return int(years[0])
    # The scanned title page or copyright line: short pages before the text.
    for text in texts[1:8]:
        if len(text) < 3000 and (m := re.search(r"\b(?:Copyright|©)\W{0,3}(1[5-9]\d\d)\b", text, re.I)):
            return int(m.group(1))
    title = ((ingest.gutendex_record(gid) or {}).get("title") or "").split(";")[0].split(":")[0].strip()
    for text in texts[1:8]:
        # The title page may share a file with a long introduction (Dante, 1921).
        # Requiring the title keeps a historical date in the endnotes from becoming the imprint year.
        if not title or title.casefold() not in text[:300].casefold():
            continue
        years = re.findall(r"\b(1[5-9]\d\d)\b", text[:1200])
        if years:
            return int(years[-1])
    return None


def note(p: dict, since: str | None, reasons: list[str], digitized: bool) -> str:
    death = p.get("death", {}).get("year")
    if since is None:
        born = p.get("birth", {}).get("year")
        return ("Se desconoce su año de muerte" + (f" (nació en {born})" if born else "")
                + ": no se puede afirmar que sea libre en todo el mundo. Si aparece una fecha anterior a "
                f"{date.today().year - rights.RULES['death_term_years']}, pasa a ser la opción por defecto.")
    if since > date.today().isoformat():
        if death and death + rights.RULES["death_term_years"] + 1 == int(since[:4]):
            return f"Murió en {death}: no es libre en todo el mundo hasta {since[:4]}."
        return f"No es libre en todo el mundo hasta {since[:4]} ({'; '.join(reasons[-1:])})."
    return "Libre en todo el mundo." if digitized else "Libre en todo el mundo, pero sin digitalizar."


def survey(gid: int, qid: str | None = None, translations: list[int] | None = None,
           translated_base: bool = False, edition_year: int | None = None) -> dict:
    """`qid` when the Wikidata search finds no work: Gutenberg's title is often not
    the work's label ('Vida De Lazarillo De Tormes Y De Sus Fortunas…').
    `translations`: Gutenberg ebooks known to translate the work under another
    title ('Pablo de Segovia, the Spanish Sharper'); they skip the title test.
    `translated_base`: use SE's translation as the source edition and defer the original."""
    given = set(translations or ())
    record = ingest.gutendex_record(gid) or {}
    if not record:
        raise OnboardError(f"Gutenberg #{gid} not found on Gutendex")
    if record.get("copyright"):
        # a modern edition under copyright ('Copyright 1998 R. S. Rudder'), even of an old text
        raise OnboardError(f"Gutenberg #{gid} is a copyrighted edition: look for another transcription")
    lang = (record.get("languages") or ["en"])[0]
    qid = qid or work_qid(gid, record)
    went = entity(qid) if qid else {}
    # Gutendex gives the ebook's language: Crime and Punishment in Garnett's English
    # is a translation (not free everywhere), never the original
    written = {c for v in claims(went, "P407") + claims(went, "P364")
               if isinstance(v, dict) and (c := language_code(v["id"]))}
    if written and lang not in written and not translated_base:
        raise OnboardError(f"Gutenberg #{gid} is in {lang} but the work was written in {', '.join(sorted(written))}: "
                           "use --translated-base to import a reviewed translation as the source")
    if translated_base and lang not in written and len(written) != 1:
        raise OnboardError("--translated-base needs exactly one original language in Wikidata")
    original_language = next(iter(written)) if len(written) == 1 and lang not in written else lang
    repos = ingest.se_repos()
    se = ingest.se_match(gid, record, repos) or se_same_work(record, repos)
    first_year = year(went, "P577")
    country = next((c for v in claims(went, "P495") if isinstance(v, dict) and (c := country_code(v["id"]))), None)
    authors = [person(a["name"], birth=a.get("birth_year"), death=a.get("death_year"),
                      source=f"gutenberg:{gid}") for a in record.get("authors", [])]
    for a, wd in zip(authors, [v["id"] for v in claims(went, "P50") if isinstance(v, dict)]):
        if a.get("kind") == "anonymous":
            continue
        a.setdefault("wikidata", wd)
        # Gutendex often omits death years (Wu Cheng'en); fill from the work's P50.
        if a.get("death", {}).get("status") == "unknown" and a.get("wikidata"):
            filled = person(a["name"], qid=a["wikidata"], source=f"wikidata:{a['wikidata']}")
            if filled.get("death", {}).get("year"):
                a["death"] = filled["death"]
            if filled.get("birth") and not a.get("birth"):
                a["birth"] = filled["birth"]
    titles = [record["title"]] + [v["value"] for v in went.get("labels", {}).values()]
    titles += [a["value"] for aliases in went.get("aliases", {}).values() for a in aliases]
    # the author's name is no evidence ('La ventego de Shakespeare' is not Romeo and Juliet)
    names = set().union(*(_tokens(a["name"]) for a in record.get("authors", [])))
    label_tokens = [_tokens(t) - names for t in titles if _tokens(t) - names]

    author = record["authors"][0]["name"] if record.get("authors") else None
    work_label = went.get("labels", {}).get(lang, {}).get("value") or split_title(record["title"])[0]
    if author and not ANONYMOUS.match(author):
        term = author.split(",")[0]
    else:  # every anonymous book in 14 languages is thousands of pages: search the title's longest word
        term = max(_tokens(work_label) or {record["title"]}, key=len)
    others = sorted({"en", "es", "fr", "de", "pt", "it", "zh", "eo", "nl", "fi", "ru", "pl", "sv", "ja"} - {lang})
    candidates = []
    books = gutendex_search(term, others)
    books += [r for g in sorted(given - {b["id"] for b in books}) if (r := ingest.gutendex_record(g))]
    for book in books:
        toks = _tokens(book["title"]) - names
        best = 1.0 if book["id"] in given else \
            max((len(toks & lt) / len(toks) for lt in label_tokens if toks), default=0)
        if best < 0.5 or not book.get("languages") or book["id"] == gid or book.get("copyright"):
            continue
        if author and not any(same_author(author, a["name"]) for a in book.get("authors", [])):
            continue
        translators = [person(t["name"], birth=t.get("birth_year"), death=t.get("death_year"),
                              source=f"gutenberg:{book['id']}") for t in book.get("translators", [])]
        candidates.append({"lang": book["languages"][0], "gid": book["id"], "title": book["title"],
                           "downloads": book.get("download_count", 0), "translators": translators,
                           "match": round(best, 2)})
    candidates = join_volumes(candidates)
    # SE's text of a translation is better than the Gutenberg transcription it was made from
    from_se = se_translations(authors, label_tokens, names, lang, repos, given)
    made_from = {g for c in from_se for g in c["se"]["gutenberg"]}
    candidates = from_se + [c for c in candidates if not set(c.get("volumes", [c["gid"]])) & made_from]

    base_contributors, base_year, base_people = [], None, []
    if original_language != lang:
        if se:
            opf = se_opf(se["repo"])
            base_year = se_translation_year(se["repo"])
            translators = se_translators(opf, se["repo"], base_year)
            others = se_contributors(opf, se["repo"], translators, base_year)
            base_people = translators + [x["person"] for x in others]
            base_contributors = [{"person": t["id"], "role": "translator"} for t in translators]
            base_contributors += edition_contributors({"translators": [], "contributors": others})
        else:
            base_year = published_year(gid)
            base_people = [person(t["name"], birth=t.get("birth_year"), death=t.get("death_year"),
                                  source=f"gutenberg:{gid}") for t in record.get("translators", [])]
            base_contributors = [{"person": t["id"], "role": "translator"} for t in base_people]
        if edition_year is not None:
            base_year = edition_year
        if not base_year:
            raise OnboardError(
                "the source edition does not give the translation's publication year "
                "(pass --year YYYY for --translated-base)"
            )
        if not base_contributors:
            raise OnboardError("the source edition does not credit a translator")

    persons = {a["id"]: a for a in authors}
    for c in candidates:
        persons.update({t["id"]: t for t in c["translators"]})
        persons.update({x["person"]["id"]: x["person"] for x in c.get("contributors", [])})
    persons.update({p["id"]: p for p in base_people})
    work_stub = {"creators": [{"person": a["id"], "role": "author"} for a in authors],
                 "first_published": {"year": first_year or 0}}
    for c in candidates:
        ed = {"origin": "historical", "contributors": edition_contributors(c)}
        if not c["translators"]:
            c.update(universal_since=None, reasons=["translator unknown"], year=None)
            continue
        since, reasons = rights.universal_since(work_stub, ed, persons)
        if since and since <= date.today().isoformat() and not c.get("se"):
            c["year"] = published_year(c["gid"])
            if c["year"]:
                ed["published"] = {"year": c["year"]}
                since, reasons = rights.universal_since(work_stub, ed, persons)
        c.update(universal_since=since, reasons=reasons)
        c.setdefault("year", None)

    decisions: dict[str, dict] = {lang: {"edition": gid, "decision": "original"}}
    for target in sorted(set(TARGET_LANGUAGES) | {c["lang"] for c in candidates}):
        if target == lang:
            continue
        found = sorted((c for c in candidates if c["lang"] == target), key=lambda c: (not c.get("se"), -c["downloads"]))
        free = [c for c in found if c["universal_since"] and c["universal_since"] <= date.today().isoformat()]
        entries = []
        for c in found:
            for t in c["translators"] or [{"id": None}]:
                entry = {"translator": t["id"], "year": c["year"], "digitized": True, "edition": c["gid"]}
                if c.get("se"):
                    entry.update(source="standardebooks", url=c["se"]["url"])
                if c is not (free[0] if free else None):
                    entry["note"] = note(t, c["universal_since"], c["reasons"], True) if t["id"] else \
                        "Traductor desconocido: no se puede afirmar que sea libre en todo el mundo."
                entries.append({k: v for k, v in entry.items() if v is not None})
        if free:
            decisions[target] = {"edition": free[0]["gid"], "decision": "historical", "survey": entries}
            if free[0].get("volumes"):
                decisions[target]["volumes"] = free[0]["volumes"]
            if free[0].get("se"):
                decisions[target]["se"] = free[0]["se"]
        elif target in TARGET_LANGUAGES:
            decisions[target] = {"edition": None, "decision": "scrollia", "survey": entries}
        elif entries:
            decisions[target] = {"edition": None, "decision": "none", "survey": entries}

    known = {g for c in candidates for g in c.get("volumes", [c["gid"]])}
    elsewhere = [e for e in (wikidata_translations(qid, lang) if qid else [])
                 if not set(e["gutenberg"]) & known]
    for e in elsewhere:
        tmp = {f"wd:{q}": {"display": t["display"] or q, **({"death": {"year": t["death"]}} if t["death"] else {})}
               for q, t in e["translators"].items()}
        ed = {"origin": "historical", "contributors": [{"person": p, "role": "translator"} for p in tmp],
              **({"published": {"year": e["year"]}} if e["year"] else {})}
        e["universal_since"], e["reasons"] = rights.universal_since(work_stub, ed, {**persons, **tmp}) \
            if tmp else (None, ["translator unknown"])
        free = bool(e["universal_since"] and e["universal_since"] <= date.today().isoformat())
        d = decisions.get(e["lang"])
        if free and e["wikisource"] and d and d["decision"] in ("scrollia", "none"):
            names = ", ".join(t["display"] or q for q, t in e["translators"].items())
            d.setdefault("survey", []).append({
                "source": "wikisource", "url": e["wikisource"], "wikidata": e["qid"], "translator_name": names,
                **({"year": e["year"]} if e["year"] else {}),
                "note": "Libre en todo el mundo según Wikidata; import no la trae sola: revisarla antes de traducir."})

    if original_language != lang:
        decisions[original_language] = {
            "edition": None,
            "decision": "deferred",
            "survey": [{"note": f"La edición original en {original_language} queda pendiente; "
                                f"la traducción {lang} revisada es el texto base."}],
        }

    slug = se["repo"].split("_")[1] if se else slugify(re.split(r"[;:]", work_label)[0])
    if not slug:  # CJK titles strip to empty under slugify; fall back to the English label
        slug = slugify(went.get("labels", {}).get("en", {}).get("value") or f"work-{gid}")
    original_title = record["title"] if original_language == lang else next(
        (v["text"] for v in claims(went, "P1476")
         if isinstance(v, dict) and v.get("language") == original_language),
        went.get("labels", {}).get(original_language, {}).get("value") or record["title"])
    result = {"gid": gid, "work_id": work_id(gid), "slug": slug, "qid": qid, "title": record["title"],
              "work_label": work_label, "original_title": original_title,
              "language": lang, "original_language": original_language,
              "base_contributors": base_contributors, "base_year": base_year,
              "first_published": {"year": first_year, "country": country},
              "authors": authors, "se": se, "candidates": candidates, "elsewhere": elsewhere,
              "decisions": decisions, "persons": persons}
    previous = SURVEYS / f"{result['work_id']}.json"
    if previous.exists():
        saved = json.loads(previous.read_text(encoding="utf-8"))
        for target, decision in saved.get("decisions", {}).items():
            if decision.get("decision") == "blocked":
                result["decisions"][target] = decision
    return result


def print_survey(s: dict) -> None:
    fp = s["first_published"]
    print(f"{s['title']} — Gutenberg #{s['gid']}, work {s['work_id']} ({s['slug']}), {s['qid'] or 'no QID'}")
    print(f"  source: {s['language']}; original: {s['original_language']}, "
          f"first published {fp['year'] or '?'} {fp['country'] or ''}")
    for a in s["authors"]:
        print(f"  author: {a['display']}" + ("" if a.get("kind") == "anonymous" else f" †{a['death'].get('year', '?')}"))
    se = s["se"]
    other = f" (made from PG {', '.join(f'#{g}' for g in se['gutenberg'])})" \
        if se and se.get("gutenberg") and s["gid"] not in se["gutenberg"] else ""
    print(f"  Standard Ebooks: {se['url'] + other if se else 'none (the original needs a Gutenberg import)'}")
    print("  translations found:")
    for c in s["candidates"]:
        who = ", ".join(f"{t['display']} †{t['death'].get('year', '?')}"
                        + (f" ({t['death']['precision']})" if t["death"].get("precision") else "")
                        for t in c["translators"]) or "?"
        gids = " + ".join(f"#{g}" for g in c.get("volumes", [c["gid"]]) if g)
        if c.get("se"):
            gids = f"Standard Ebooks{f' (from PG {gids})' if gids else ''}"
        print(f"    {c['lang']} {gids} {c['title'][:50]!r} — {who}; year {c['year'] or '?'}; "
              f"free everywhere from {c['universal_since'] or 'unknown'}")
    if s.get("elsewhere"):
        print("  outside Gutenberg (Wikidata):")
    for e in s.get("elsewhere", []):
        who = ", ".join(f"{t['display'] or q} †{t['death'] or '?'}" for q, t in e["translators"].items()) or "?"
        print(f"    {e['lang']} {e['qid']} {(e['title'] or '')[:40]!r} — {who}; year {e['year'] or '?'}; "
              f"free everywhere from {e['universal_since'] or 'unknown'}; {e['wikisource'] or 'no Wikisource page'}")
    print("  decisions:")
    for lang, d in s["decisions"].items():
        detail = f"edition {d['edition']}" if d["edition"] else "needs Scrollia's own translation" \
            if d["decision"] == "scrollia" else "nothing to serve"
        if d.get("se"):
            detail = f"Standard Ebooks {d['se']['url']}" + (f", edition {d['edition']}" if d["edition"] else "")
        ws = [x["url"] for x in d.get("survey", []) if x.get("source") == "wikisource"]
        if ws:
            detail += f"; free on Wikisource first: {ws[0]}"
        print(f"    {lang}: {d['decision']} — {detail}")


def save_survey(s: dict) -> None:
    """Kept so the backlog can list catalog works that are not onboarded yet."""
    SURVEYS.mkdir(parents=True, exist_ok=True)
    (SURVEYS / f"{s['work_id']}.json").write_text(json.dumps(s, ensure_ascii=False, indent=1, default=str),
                                                  encoding="utf-8")


def curated_works() -> list[dict]:
    """Every chosen work: the served whitelist, then the pending ones (not served until onboarded)."""
    data = json.loads(CURATION_FILE.read_text(encoding="utf-8"))
    return data["works"] + data.get("pending", [])


def onboarded_ids() -> dict[int, str]:
    """{work id: slug} of the works in the working copy."""
    out = {}
    for p in (content.WORKSPACE / "works").glob("*/work.json"):
        out[json.loads(p.read_text(encoding="utf-8"))["id"]] = p.parent.name
    return out


def survey_catalog() -> None:
    """Survey every curated work not onboarded yet (sequential, cached)."""
    done = onboarded_ids()
    for w in curated_works():
        if w["id"] in done:
            continue
        try:
            s = survey(w["id"])
        except (OnboardError, FetchError) as e:
            print(f"{w['id']}: {e}")
            continue
        save_survey(s)
        by = {}
        for lang, d in s["decisions"].items():
            by.setdefault(d["decision"], []).append(lang)
        print(f"{w['id']} {s['slug']}: SE {'yes' if s['se'] else 'no'}; "
              + "; ".join(f"{k} {','.join(v)}" for k, v in sorted(by.items())))


# --- Standard Ebooks → store -------------------------------------------------------

def paragraph_prefix(stem: str) -> str:
    return "c" + stem.removeprefix("chapter-") if stem.startswith("chapter-") else stem


def add_paragraph_ids(text: str, prefix: str) -> str:
    """id="c3-p17" on every paragraph that has none, except heading titles."""
    n = 0

    def repl(m: re.Match) -> str:
        nonlocal n
        attrs = m.group(1)
        if re.search(r'\bid="', attrs) or re.search(r'epub:type="[^"]*\b(sub)?title\b', attrs):
            return m.group(0)
        n += 1
        return f'<p id="{prefix}-p{n}"{attrs}>'
    return re.sub(r"<p\b([^>]*)>", repl, text)


def clean_se(text: str, lang: str) -> str:
    text = re.sub(r"\n?\s*<link\b[^>]*/>", "", text)
    text = re.sub(r'\s+srcset="[^"]*"', "", text)  # build packs only the 1x image
    text = re.sub(r'\b(xml:)?lang="[^"]*"(?=[^<]*>\s*<head)', lambda m: f'{m.group(1) or ""}lang="{lang}"', text, count=2)
    text = re.sub(r"<html\b[^>]*>", lambda m: re.sub(r'\b(xml:)?lang="[^"]*"',
                                                       lambda n: f'{n.group(1) or ""}lang="{lang}"', m.group(0)),
                  text, count=1)
    return text


def heading_label(root: ET.Element) -> str:
    ordinal, title, h2 = build.chapter_heading(root)
    if title is not None:
        return re.sub(r"\s+", " ", "".join(title.itertext())).strip()
    title = root.find(f"{X}head/{X}title")
    return (title.text or "").strip() if title is not None else ""


def se_edition(epub: Path, lang: str, gid: int, se: dict, slug: str) -> tuple[dict, dict[str, bytes]]:
    with zipfile.ZipFile(epub) as z:
        opf = z.read("epub/content.opf").decode("utf-8")
        hrefs = dict(re.findall(r'<item href="([^"]+)" id="([^"]+)"', opf))
        by_id = {v: k for k, v in hrefs.items()}
        spine = [by_id[i] for i in re.findall(r'<itemref idref="([^"]+)"', opf) if i in by_id]
        title = html.unescape(re.search(r"<dc:title[^>]*>(.*?)</dc:title>", opf).group(1))
        ed = {"id": gid, "work": slug, "language": lang, "title": title, "contributors": [], "origin": "historical",
              "source": {"name": "Standard Ebooks", "url": se["url"], "kind": "transcription"},
              "license": "CC0-1.0", "status": "published", "frontmatter": [], "chapters": [], "backmatter": [],
              "notes": "Text and markup from the Standard Ebooks edition (CC0), imported with pipeline.onboard: "
                       "SE's title page, imprint, colophon and licence dropped (Scrollia's build writes its own), "
                       "stylesheet links removed, paragraph ids added.",
              "corrections": []}
        if se.get("gutenberg") and gid not in se["gutenberg"]:
            ed["notes"] += (" Standard Ebooks produced it from PG " + ", ".join(f"#{g}" for g in se["gutenberg"])
                            + f", another transcription of the work; the edition keeps the catalog id {gid}.")
        files: dict[str, bytes] = {}
        for href in spine:
            name = href.rsplit("/", 1)[-1]
            stem = name.removesuffix(".xhtml")
            if stem in SE_SKIP or not href.startswith("text/"):
                continue
            text = add_paragraph_ids(typography(clean_se(z.read(f"epub/{href}").decode("utf-8"), lang), lang),
                                     paragraph_prefix(stem))
            root = ET.fromstring(text.encode("utf-8"))
            body_type = root.find(f"{X}body").get(EPUB_TYPE, "")
            files[f"text/{name}"] = text.encode("utf-8")
            if "bodymatter" in body_type:
                ed["chapters"].append({"file": name, "title": heading_label(root)})
            elif "backmatter" in body_type:
                ed["backmatter"].append(name)
            else:
                ed["frontmatter"].append(name)
    for key in ("frontmatter", "backmatter"):
        if not ed[key]:
            del ed[key]
    return ed, files


def se_text_images(epub: Path, files: dict[str, bytes]) -> dict[str, bytes]:
    """The images SE's text shows when they belong to the text itself (Queequeg's
    mark in Moby Dick, Christie's plans) or to its translator's edition. An
    illustrator the OPF credits apart from them has their own rights to check, so
    that import stops."""
    names = sorted({n.decode() for data in files.values()
                    for n in re.findall(rb'src="\.\./images/([\w-]+)\.png"', data)})
    if not names:
        return {}
    with zipfile.ZipFile(epub) as z:
        opf = z.read("epub/content.opf").decode("utf-8")
        roles = re.findall(r'<meta property="role" refines="#([^"]+)" scheme="marc:relators">([^<]+)</meta>', opf)
        # a translator's drawings (Markham's map) pass the rights test with the translation
        translators = {who for who, role in roles if role == "trl"}
        if any(role == "ill" and not who.startswith("author") and who not in translators for who, role in roles):
            raise OnboardError(f"{epub.name} is illustrated by someone other than the author or translator: "
                               "adding an illustrator is not automated yet")
        return {n: z.read(f"epub/images/{n}.png") for n in names}


def se_cover_art(se: dict) -> tuple[Path, dict] | None:
    """The SE cover painting without text (images/cover.jpg in the source repo) and
    what the SE colophon says about it: title, year, artist and the artist's page."""
    repo = se["repo"]
    art = SE_ART_CACHE / f"{repo}.jpg"
    meta_path = SE_ART_CACHE / f"{repo}.json"
    if not art.exists():
        try:
            data = http_get(SE_RAW.format(repo=repo, path="images/cover.jpg"), pause=1.0)
        except FetchError:
            return None
        art.parent.mkdir(parents=True, exist_ok=True)
        art.write_bytes(data)
    if not meta_path.exists():
        epub = BOOKS_DIR / "se" / f"{repo}.epub"
        if epub.exists():
            with zipfile.ZipFile(epub) as z:
                colophon = z.read("epub/text/colophon.xhtml").decode("utf-8")
        else:
            colophon = http_get(SE_RAW.format(repo=repo, path="src/epub/text/colophon.xhtml"), pause=1.0).decode()
        meta_path.write_text(json.dumps(colophon_cover(colophon), ensure_ascii=False), encoding="utf-8")
    return art, json.loads(meta_path.read_text(encoding="utf-8"))


COMMONS_API = "https://commons.wikimedia.org/w/api.php"
ART_MAX_SIDE = 2400


def commons_files(query: str, limit: int = 8) -> list[dict]:
    """Wikimedia Commons files for a search, with what choosing cover art needs:
    title, artist and their death year (from the Wikidata link of the Creator
    template), date, licence, size and URLs. Every answer is cached."""
    params = {"action": "query", "format": "json", "generator": "search", "gsrnamespace": "6",
              "gsrsearch": f"{query} filetype:bitmap", "gsrlimit": str(limit), "prop": "imageinfo",
              "iiprop": "url|size|extmetadata", "iiurlwidth": "400"}
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
    data = cached_json(CACHE_DIR / "commons" / "search" / f"{key}.json",
                       f"{COMMONS_API}?{urllib.parse.urlencode(params)}", pause=1.0) or {}
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    return [commons_entry(p) for p in pages]


def commons_file(name: str, width: int = 2400) -> dict:
    """One Commons file as commons_files describes it; 'thumb' is a copy at most
    `width` wide (the original when it is smaller)."""
    params = {"action": "query", "format": "json", "titles": f"File:{name}", "prop": "imageinfo",
              "iiprop": "url|size|extmetadata", "iiurlwidth": str(width)}
    key = hashlib.sha1(json.dumps(params, sort_keys=True).encode()).hexdigest()
    data = cached_json(CACHE_DIR / "commons" / "file" / f"{key}.json",
                       f"{COMMONS_API}?{urllib.parse.urlencode(params)}", pause=1.0) or {}
    page = next(iter(data.get("query", {}).get("pages", {}).values()), {})
    if "imageinfo" not in page:
        raise OnboardError(f"File:{name} is not on Wikimedia Commons")
    return commons_entry(page)


def commons_entry(p: dict) -> dict:
    info = (p.get("imageinfo") or [{}])[0]
    meta = {k: v.get("value", "") for k, v in info.get("extmetadata", {}).items()}
    artist_html = meta.get("Artist", "")
    strip = lambda s: html.unescape(re.sub(r"<[^>]+>|\s+", " ", s)).strip()  # noqa: E731
    artist = strip(artist_html)
    # several artists ('Keppler, 1872-1956; Doré, 1832-1883'): the last to die decides
    qid = re.search(r"wikidata\.org/wiki/(Q\d+)", artist_html)
    lived = re.findall(r"\b1[0-9]{3}\s*[-–]\s*(1[0-9]{3}|20[0-9]{2})\b", artist)
    if qid:
        died = year(entity(qid.group(1)), "P570")
    elif lived:
        died = max(int(y) for y in lived)
    elif artist and len(artist) < 40 and not re.search(r"\d|unknown|anonym|archive", artist, re.I):
        found = search_person(artist, None)
        qid = re.match(r"(Q\d+)", found or "")
        died = year(entity(found), "P570") if found else None
    else:
        died = None
    return {"file": p["title"].removeprefix("File:"), "artist": artist[:80],
            "artist_qid": qid.group(1) if qid else None, "died": died,
            "date": strip(meta.get("DateTimeOriginal", ""))[:40],
            "license": meta.get("LicenseShortName", ""), "width": info.get("width"),
            "height": info.get("height"), "url": info.get("descriptionurl"),
            "thumb": info.get("thumburl")}


def art_search(queries: list[str]) -> list[dict]:
    """Cover art candidates (DESIGN.md §17.2): free everywhere means an artist
    dead for the longest term in the world; 'free' says whether that holds."""
    term = rights.RULES["death_term_years"]
    seen, found = set(), []
    for q in queries:
        for f in commons_files(q):
            if f["file"] in seen:
                continue
            seen.add(f["file"])
            f["free"] = f["died"] is not None and f["died"] + term < date.today().year
            found.append(f)
    return found


def cover_art(slug: str, file: str, title: str, year_: int, why: str, title_lang: str = "en",
              crop: str | None = None, treatment: str = "painting", artist: str | None = None) -> dict:
    """A Commons image as the work's cover art (DESIGN.md §17.2), only if its
    artist and its date pass the free-everywhere test."""
    work_path = content.WORKSPACE / "works" / slug / "work.json"
    if not work_path.exists():
        raise OnboardError(f"{work_path.parent} is not checked out")
    work = json.loads(work_path.read_text(encoding="utf-8"))
    f = commons_file(file)
    if artist:
        painter = person(artist, source=f["url"])
    elif re.search(r"\bafter\b|[/;]|\band\b", f["artist"], re.I):
        # an engraver 'after' a painter: the credit goes to the one who drew it
        raise OnboardError(f"Commons names more than one maker of {file} ('{f['artist']}'): pass --artist")
    elif f["artist_qid"] or f["died"]:
        painter = person(f["artist"], qid=f["artist_qid"], death=None if f["artist_qid"] else f["died"],
                         source=f["url"])
    else:
        raise OnboardError(f"Commons does not say who made {file} ('{f['artist']}'): pass --artist")
    cover_work = {"creators": [], "cover_art": {"creator": painter["id"]}, "first_published": {"year": year_}}
    since, reasons = rights.universal_since(cover_work, {}, {painter["id"]: painter})
    if not since or since > date.today().isoformat():
        raise OnboardError(f"{file} is not free everywhere: {'; '.join(reasons)}")
    suffix = Path(urllib.parse.urlparse(f["thumb"]).path).suffix.lower() or ".jpg"
    download = CACHE_DIR / "commons" / "art" / (hashlib.sha1(file.encode()).hexdigest() + suffix)
    if not download.exists():
        download.parent.mkdir(parents=True, exist_ok=True)
        download.write_bytes(http_get(f["thumb"], pause=1.0))
    # Commons often answers with the original (9 MB for a Doré plate): twice the
    # cover's size is enough for any crop
    path = download.with_name(f"{download.stem}.{ART_MAX_SIDE}.jpg")
    if not path.exists():
        subprocess.run(["magick", str(download), "-resize", f"{ART_MAX_SIDE}x{ART_MAX_SIDE}>", "-strip",
                        "-quality", "90", str(path)], check=True)
    conn = content.connect()
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    owners = content.cover_art_owners(content.works_with_workspace(conn, content.WORKSPACE))
    used_by = [owner for owner in owners.get(sha, []) if owner != slug]
    if used_by:
        raise OnboardError(f"cover asset is already used by {', '.join(used_by)}; choose another image")
    sha = content.add_asset(conn, path, {
        "kind": "cover-art", "license": "public-domain", "creator": painter["id"], "source": f["url"],
        "provenance": f"{title} ({year_}) by {painter['display']}; Wikimedia Commons, File:{file} "
                      f"({f['license']}, {f['width']}×{f['height']}), scaled to at most {ART_MAX_SIDE} px."})
    write_person(conn, painter)
    art = {"asset": sha, "treatment": treatment, "why": why, "creator": painter["id"],
           "title": title, "title_lang": title_lang, "year": year_}
    if crop:
        art["crop"] = crop
    work["cover_art"] = art
    write_json(work_path, work)
    return art


def colophon_cover(colophon: str) -> dict:
    """{title, kind, year, artist, artist_url} from the SE colophon paragraph
    'The cover page is adapted from <i>Title</i>, a painting completed in 1863 by <a>Artist</a>.'"""
    para = next((p for p in re.findall(r"<p\b[^>]*>(.*?)</p>", colophon, re.S) if "cover page is adapted" in p), "")
    para = para.split("The cover and title pages")[0]
    title = re.search(r"<i\b[^>]*>(.*?)</i>", para, re.S)
    kind = re.search(r"\ban? (painting|drawing|illustration|engraving|photograph|print|watercolou?r|woodcut|"
                     r"etching|lithograph|poster|fresco|mosaic|sculpture)\b", para)
    year_ = re.search(r"<time[^>]*>(\d{4})</time>", para)
    # the artist linked to their page, or only named ('<b epub:type="z3998:personal-name">')
    artist = re.search(r"\bby\s*(?:<br/>)?\s*(?:<a href=\"([^\"]+)\">|<b\b[^>]*>)?([^<]+?)(?:</a>|</b>|\.?\s*<br/>|\.\s*$)",
                       para, re.S)
    clean = lambda s: html.unescape(re.sub(r"<[^>]+>|\s+", " ", s)).strip().rstrip(".,")
    if not title:
        return {}
    return {"title": clean(title.group(1)), "kind": kind.group(1) if kind else None,
            "year": int(year_.group(1)) if year_ else None,
            "artist": clean(artist.group(2)) if artist else None, "artist_url": artist.group(1) if artist else None}


# --- Gutenberg translation → store ---------------------------------------------------

def _inline(el: ET.Element) -> str:
    """An element's content as inline XHTML: emphasis, superscripts and line breaks
    kept; page numbers, anchors, small caps and other spans reduced to their text."""
    out = [html.escape(el.text or "", quote=False)]
    for ch in el:
        tag, cls = ch.tag.replace(X, ""), ch.get("class", "")
        if tag == "span" and ("pageno" in cls or "pagenum" in cls):
            pass
        elif tag == "a" and "#footnote" in ch.get("href", "").lower():
            pass  # the call of a footnote, which _child_blocks drops
        elif tag in ("i", "em"):
            out.append(f"<i>{_inline(ch)}</i>" if tag == "i" else f"<em>{_inline(ch)}</em>")
        elif tag in ("b", "strong"):
            out.append(f"<b>{_inline(ch)}</b>")
        elif tag in ("sup", "sub"):
            out.append(f"<{tag}>{_inline(ch)}</{tag}>")
        elif tag == "br":
            out.append("<br/>")
        elif tag != "img":
            out.append(_inline(ch))
        out.append(html.escape(ch.tail or "", quote=False))
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _blocks(el: ET.Element, skip: ET.Element | None) -> list[str]:
    """Paragraph-level blocks of a Gutenberg chapter, in order, as XHTML."""
    out, dropcap = [], ""
    for ch in el:
        if ch is skip:
            continue
        image = next((i for i in ch.iter(f"{X}img") if "idropcap" in i.get("class", "").split()), None)
        if image is not None:
            alt = image.get("alt", "")
            dropcap = alt.rstrip() + (" " if alt[-1:].isspace() else "")
            continue
        blocks = _child_blocks(ch, skip)
        if dropcap and blocks and blocks[0].startswith("<p>"):
            blocks[0] = "<p>" + html.escape(dropcap, quote=False) + blocks[0][3:]
            dropcap = ""
        out += blocks
    return out


SUBHEAD = '<p class="subhead">'


def _child_blocks(ch: ET.Element, skip: ET.Element | None) -> list[str]:
    tag, cls = ch.tag.replace(X, ""), ch.get("class", "")
    if tag in ("blockquote", "div") and "footnote" in cls.split():
        return [f"<aside>{html.escape(' '.join(''.join(ch.itertext()).split()), quote=False)}</aside>"]
    # a stanza with its lines as bare text
    loose = tag == "div" and ((ch.text or "").strip() or any((c.tail or "").strip() for c in ch)) \
        and not any(c.tag.replace(X, "") in ("p", "div", "blockquote", "table") for c in ch)
    if tag == "p" or loose:
        text = _inline(ch)
        return [f"<p>{text}</p>"] if re.sub(r"<[^>]+>|[\s_*.·-]", "", text) else []
    # a minor heading inside the text ('Plac publiczny.', 'À MADAME SAVILLE, EN ANGLETERRE') is
    # text, never the chapter's title: gutenberg_edition makes it a plain paragraph at the end
    if tag in ("h4", "h5", "h6") and not ch.get("id", "").startswith("pg-"):
        text = _inline(ch)
        return [f"{SUBHEAD}{text}</p>"] if re.sub(r"<[^>]+>|[\s_*.·-]", "", text) else []
    if tag == "blockquote" or (tag == "div" and re.search(r"quot|letter|poem|stanza", cls)):
        inner = _blocks(ch, skip)
        return ["<blockquote>" + "".join(inner) + "</blockquote>"] if inner else []
    if tag in ("div", "section"):
        return _blocks(ch, skip)
    return []


def curly_quotes(block: str) -> str:
    """Straight quotes of a transcription to typographic ones (“ ” ‘ ’), outside tags."""
    parts = re.split(r"(<[^>]+>)", block)
    prev = " "
    for i, part in enumerate(parts):
        if part.startswith("<"):
            if re.match(r"<(p|blockquote|br)\b", part):
                prev = " "
            continue
        out = []
        for ch in part:
            if ch in "\"'":
                opening = prev.isspace() or prev in "([{—–-¿¡«"
                ch = ("“" if opening else "”") if ch == '"' else ("‘" if opening else "’")
            out.append(ch)
            prev = ch
        parts[i] = "".join(out)
    return "".join(parts)


def proper_words(texts: list[str]) -> set[str]:
    """Words the body writes capitalized mid-sentence more often than not: names."""
    caps: dict[str, int] = {}
    low: dict[str, int] = {}
    for t in texts:
        for m in re.finditer(r"(?<=[a-zà-ÿ,;] )([A-ZÀ-Þa-zà-ÿ][\wÀ-ÿ’'-]*)", re.sub(r"<[^>]+>", "", t)):
            w = m.group(1)
            (caps if w[0].isupper() else low)[w.lower()] = (caps if w[0].isupper() else low).get(w.lower(), 0) + 1
    return {w for w, n in caps.items() if n > low.get(w, 0)}


def sentence_case(heading: str, names: set[str], lang: str) -> str:
    """'L’HISTOIRE DE LA PORTE' -> 'L’histoire de la porte'; names keep their capital."""
    if not heading.isupper():
        return heading
    words, prev = [], ""
    for i, w in enumerate(heading.lower().split()):
        core = re.sub(r"^[^\wÀ-ÿ]*|[^\wÀ-ÿ]*$", "", w)
        if lang == "fr" and core == "a":
            w = w.replace("a", "à", 1)
        # 'SCENA I' is a numeral; a lone 'I' elsewhere is a word (Polish 'i', 'and')
        roman = re.fullmatch(r"[ivxlc]+", core) and (len(core) > 1 or SCENE_HEADING.fullmatch(prev)
                                                      or ACT_HEADING.fullmatch(prev))
        if core in names or (i == 0) or roman:
            w = w.upper() if roman else re.sub(r"[\wÀ-ÿ]", lambda m: m.group(0).upper(), w, count=1)
        # the part after an elided article: l’histoire -> L’histoire, d’Hyde
        w = re.sub(r"^([ldjmnstc]’)([\wÀ-ÿ]+)", lambda m: m.group(1) + (m.group(2).capitalize()
                                                                       if m.group(2) in names else m.group(2)), w)
        words.append(w)
        prev = core
    out = " ".join(words)
    return out[0].upper() + out[1:]


def chapter_page(lang: str, n: int, ordinal: str, title: str, blocks: list[str]) -> str:
    body = "\n".join(f"\t\t\t{b}" for b in blocks)
    if ordinal and title:
        name = f"{html.escape(ordinal)}: {html.escape(title)}"
        roman_type = " z3998:roman" if re.fullmatch(r"[IVXLC]+", ordinal) else ""
        heading = f"""			<hgroup>
				<h2 epub:type="z3998:ordinal{roman_type}">{html.escape(ordinal)}</h2>
				<p epub:type="title">{html.escape(title)}</p>
			</hgroup>"""
    else:  # 'Lettre I' alone, or an unnumbered 'Suite, par Walton'
        name = html.escape(ordinal or title)
        heading = f"\t\t\t<h2>{name}</h2>"
    # a heading with no text under it opens a part of the book
    kind = "part" if not blocks else "chapter"
    text = f"""<?xml version="1.0" encoding="utf-8"?>
<html xmlns="{XHTML_NS}" xmlns:epub="{EPUB_NS}" lang="{lang}" xml:lang="{lang}">
	<head>
		<title>{name}</title>
	</head>
	<body epub:type="bodymatter z3998:fiction">
		<section id="chapter-{n}" role="doc-{kind}" epub:type="{kind}">
{heading}
{body}
		</section>
	</body>
</html>
"""
    return add_paragraph_ids(text, f"c{n}")


def roman_to_int(letters: str) -> int:
    values = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}
    total = 0
    for a, b in zip(letters, letters[1:] + " "):
        total += -values[a] if values.get(b, 0) > values[a] else values[a]
    return total


def roman(n: int) -> str:
    out = ""
    for value, letters in ((100, "C"), (90, "XC"), (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"),
                           (4, "IV"), (1, "I")):
        while n >= value:
            out, n = out + letters, n - value
    return out


def _correlation(a: list[int], b: list[int]) -> float:
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    cov = sum((x - ma) * (y - mb) for x, y in zip(a, b))
    var = (sum((x - ma) ** 2 for x in a) * sum((y - mb) ** 2 for y in b)) ** 0.5
    return cov / var if var else 0.0


CHAPTER_WORDS = r"cap[ií]tulo|tratado|chapitre|chapter|kapitel|capitolo"
PART_WORDS = r"libro|livre|book|parte|part|teil"
# an ebook made from plain text has its headings as paragraphs:
# 'Libro Primero: Capítulo I: En que cuenta quién es el Buscón.'
PLAIN_HEADING = re.compile(rf"^(?:((?:{PART_WORDS})\s+[\wÀ-ÿ]+)\s*[:.]\s*)?((?:{CHAPTER_WORDS})\s+[\wÀ-ÿ]+\s*[:.]\s*.+)$",
                           re.I)
# Chinese chapter titles in plain-text Gutenberg EPUBs ('第八回 我佛造經…').
CHINESE_HUI = re.compile(r"^第[一二三四五六七八九十百千零〇两兩\d]+回\s*.+")
# Faust II and similar German plays: '1. Akt—Anmutige Gegend'
GERMAN_AKT = re.compile(r"^\d+\.\s*Akt\b.+$", re.I)
# Scene titles set as paragraphs with a large top margin (Faust II PG #2230).
MARGIN_TOP_EM = re.compile(r"margin-top:\s*([\d.]+)\s*em", re.I)
SCENE_BREAK = re.compile(r"^[*\s]+$")


def _promote_plain_headings(body: ET.Element, state: dict) -> None:
    """Turn the heading paragraphs of a plain-text ebook into <h2>, with a part
    heading where the part changes ('Libro segundo'); the row of asterisks just
    before each goes. `state` carries the current part across files."""
    for parent in list(body.iter()):
        for p in [c for c in parent if c.tag == f"{X}p"]:
            text = re.sub(r"\s+", " ", "".join(p.itertext())).strip()
            if len(text) >= 200:
                continue
            m = PLAIN_HEADING.match(text)
            hui = None if m else CHINESE_HUI.match(text)
            akt = None if m or hui else GERMAN_AKT.match(text)
            margin = MARGIN_TOP_EM.search(p.get("style") or "")
            # Short, non-dialogue lines with ≥3em top margin are scene titles
            # ('Laboratorium', 'Bergschluchten'), not 'MEPHISTOPHELES: …'.
            scene = (None if m or hui or akt else text
                     if margin and float(margin.group(1)) >= 3 and len(text) < 100
                     and ":" not in text and not text.lower().startswith(("produced by", "this book"))
                     else None)
            if not m and not hui and not akt and not scene:
                continue
            i = list(parent).index(p)
            if i and parent[i - 1].tag == f"{X}p" and SCENE_BREAK.match("".join(parent[i - 1].itertext()) or "x"):
                parent.remove(parent[i - 1])
                i -= 1
            heads = []
            if m:
                if m.group(1) and m.group(1).lower() != state.get("part"):
                    state["part"] = m.group(1).lower()
                    heads.append(m.group(1)[0].upper() + m.group(1)[1:].lower())
                heads.append(m.group(2))
            elif hui:
                heads.append(hui.group(0))
            else:
                heads.append(akt.group(0) if akt else scene)
            parent.remove(p)
            for n, t in enumerate(heads):
                h = ET.Element(f"{X}h2")
                h.text = t
                parent.insert(i + n, h)
        # Location headings mistagged as h4 ('KAISERLICHE PFALZ') while speakers
        # keep a trailing period ('FAUST.') and chorus cues stay one short word.
        for h4 in [c for c in parent if c.tag == f"{X}h4"]:
            text = re.sub(r"\s+", " ", "".join(h4.itertext())).strip()
            if (not text or text.endswith(".") or len(text) >= 80
                    or len(text.split()) < 2 or CHORUS_HEADING.match(text)):
                continue
            h4.tag = f"{X}h2"


HIDDEN_STYLE = re.compile(r"visibility\s*:\s*hidden|display\s*:\s*none", re.I)


def _drop_hidden(body: ET.Element) -> None:
    """Remove text the page does not show, keeping what follows it: a split
    verse repeats its first half hidden to indent the second
    ('<span style="visibility: hidden">en la villa?</span>Ya lo sabe.')."""
    for parent in list(body.iter()):
        for child in list(parent):
            if not HIDDEN_STYLE.search(child.get("style", "")):
                continue
            if child.tail:
                i = list(parent).index(child)
                prev = parent[i - 1] if i else None
                if prev is None:
                    parent.text = (parent.text or "") + child.tail
                else:
                    prev.tail = (prev.tail or "") + child.tail
            parent.remove(child)


def gutenberg_sections(epub: Path) -> list[dict]:
    """Every headed page of a Gutenberg EPUB in reading order, without the
    Gutenberg header and licence: heading text, paragraph blocks, text length.
    A file with no headings may have them as paragraphs (a plain-text ebook)."""
    with zipfile.ZipFile(epub) as z:
        opf_name = next(n for n in z.namelist() if n.endswith(".opf"))
        base = opf_name.rsplit("/", 1)[0] + "/" if "/" in opf_name else ""
        opf = z.read(opf_name).decode("utf-8")
        items = {i: h for h, i in re.findall(r'<item[^>]*href="([^"]+)"[^>]*id="([^"]+)"', opf)}
        items.update({i: h for i, h in re.findall(r'<item[^>]*id="([^"]+)"[^>]*href="([^"]+)"', opf)})
        spine = [base + items[i] for i in re.findall(r'<itemref[^>]*idref="([^"]+)"', opf) if i in items]
        sections, plain = [], {}
        for name in spine:
            body = ET.fromstring(z.read(name)).find(f"{X}body")
            _drop_hidden(body)
            if not any("gutenberg" not in "".join(h.itertext()).lower()
                       for h in body.iter() if h.tag in (f"{X}h2", f"{X}h3")):
                _promote_plain_headings(body, plain)
            levels = ("h2", "h3")
            # chapters as h4 under the volume's title in h2/h3 ('CHAPITRE Ier')
            h4s = [re.sub(r"\s+", " ", "".join(h.itertext())).strip() for h in body.iter(f"{X}h4")]
            # or a play's act set one level down by mistake ('KOLMAS NÄYTÖS.')
            if sum(1 for h in h4s if numbered_heading(h)) >= 2 or any(is_act(h) for h in h4s):
                levels += ("h4",)
            heads = [h for h in body.iter() if h.tag.replace(X, "") in levels and not h.get("id", "").startswith("pg-")
                     and "gutenberg" not in "".join(h.itertext()).lower()]
            lead, split = _split_sections(body, levels)
            lead = [b for b in lead if "project gutenberg" not in b.lower()]
            if lead and sections:  # the file starts mid-chapter: it continues the previous one
                sections[-1]["blocks"] += lead
                sections[-1]["length"] = sum(len(_strip(b)) for b in sections[-1]["blocks"])
            if len(heads) > 1 or (lead and sections):
                sections += split
                continue
            head = heads[0] if heads else None
            if head is None:
                continue
            lines = [re.sub(r"\s+", " ", "".join(s.itertext())).strip() for s in head.findall(f"{X}span")]
            text = " ".join(l for l in lines if l) or re.sub(r"\s+", " ", "".join(head.itertext())).strip()
            if not text or "gutenberg" in text.lower():
                continue
            parent = next((p for p in body.iter() if head in list(p)), body)
            skip = parent if parent is not body and len(list(parent)) <= 2 else head
            blocks = _blocks(body, skip)
            sections.append({"heading": text, "blocks": blocks, "length": sum(len(_strip(b)) for b in blocks)})
    return sections


def _split_sections(body: ET.Element, levels: tuple[str, ...] = ("h2", "h3")) -> tuple[list[str], list[dict]]:
    """A page split at its headings of these levels (headings may sit in wrapper
    divs): the blocks before the first heading, and one section per heading."""
    lead: list[str] = []
    sections: list[dict] = []

    def walk(el: ET.Element) -> None:
        for ch in el:
            tag = ch.tag.replace(X, "")
            if tag in levels:
                text = re.sub(r"\s+", " ", "".join(ch.itertext())).strip()
                gutenberg = "gutenberg" in text.lower() or ch.get("id", "").startswith("pg-")
                sections.append({"heading": "" if gutenberg else text, "blocks": []})
            elif tag in ("div", "section") and any(h.tag.replace(X, "") in levels for h in ch.iter()):
                walk(ch)
            else:
                (sections[-1]["blocks"] if sections else lead).extend(_child_blocks(ch, None))
    walk(body)
    out = [s for s in sections if s["heading"]]
    for s in out:
        s["length"] = sum(len(_strip(b)) for b in s["blocks"])
    return lead, out


BACK_NOTES = re.compile(r"^(?:fußnoten|footnotes|notes|notas|anmerkungen|alaviitteet|selityksiä|transcriber’?'?s notes?|"
                        r"anmerkung(?:en)? zur transkription|note du transcripteur|nota del transcriptor)\s*:?\s*$",
                        re.I)
ORDINAL_HEADING = re.compile(r"^\S+\s+(?:kapitel|chapitre|couplet|cap[ií]tulo|chapter|stave|luku)\b[.:]?\s*", re.I)


def play_acts(sections: list[dict], expected: int) -> list[tuple[str, str, list[str], bool]] | None:
    """A play whose acts (and a prologue before them) are the original's chapters:
    each act takes the pages after it, its scenes, with their headings as <h3>.
    None if the acts found are not as many as the original's chapters."""
    acts = [i for i, s in enumerate(sections) if is_act(s["heading"])]
    if not acts:
        return None
    prologue = next((i for i in range(acts[0] - 1, -1, -1) if PROLOGUE_HEADING.match(sections[i]["heading"])), None)
    if len(acts) + (prologue is not None) != expected:
        return None
    # a chorus just before an act opens it, as in the original ('CHÓR' before 'AKT DRUGI')
    first = prologue if prologue is not None else -1
    starts = [i - 1 if i - 1 > first and i - 1 not in acts and CHORUS_HEADING.match(sections[i - 1]["heading"])
              else i for i in acts]
    # the last act ends with its last scene: notes and colophons follow it
    scenes = [i for i in range(acts[-1] + 1, len(sections)) if SCENE_HEADING.search(sections[i]["heading"])]
    end = (scenes[-1] if scenes else acts[-1]) + 1
    spans = ([(prologue, prologue + 1)] if prologue is not None else []) \
        + list(zip(starts, starts[1:] + [end]))
    picked = []
    for lo, hi in spans:
        main = next(i for i in range(lo, hi) if i in acts or i == prologue)
        blocks = []
        for i in range(lo, hi):
            s = sections[i]
            s["in_act"] = True
            if i != main:
                tag = "h3" if SCENE_HEADING.search(s["heading"]) or CHORUS_HEADING.match(s["heading"]) else "p"
                blocks.append(f"<{tag}>{html.escape(s['heading'], quote=False)}</{tag}>")
            blocks += s["blocks"]
        blocks = [f"<h3>{_strip(b)}</h3>" if b.startswith("<p>") and SCENE_LINE.match(_strip(b)) else b
                  for b in blocks]
        picked.append(("", sections[main]["heading"], blocks, False))
    return picked


def pick_chapters(sections: list[dict], lengths: list[int]) -> list[tuple[str, str, list[str]]]:
    """(ordinal, title, blocks) for the original's chapters. A play's acts come
    first, then headings with Roman numerals; otherwise the run of consecutive
    pages whose lengths follow the original's chapter lengths best (a volume may
    add prefaces, a table of contents or other works around the text)."""
    expected = len(lengths)
    picked = play_acts(sections, expected)
    if picked:
        return [(o, t.strip().rstrip("."), b) for o, t, b, _ in picked]

    def numbered(label: str, numeral: str, title: str, blocks: list[str]) -> tuple[str, str, list[str], bool]:
        # 'CAPITOLO I.' and the title in capitals below it; 'LETTRE Ière' alone is
        # its own heading, 'Lettre I' (its first line, 'À Mme Saville', is text)
        if label and not title.strip(" ."):
            if blocks and blocks[0].startswith("<p>") and len(_strip(blocks[0])) < 80 and _strip(blocks[0]).isupper():
                return numeral, _strip(blocks.pop(0)), blocks, False
            return f"{label.capitalize()} {numeral}", "", blocks, False
        return numeral, title, blocks, True

    heads = [(h, s) for s in sections if (h := numbered_heading(s["heading"]))]
    if len(heads) >= expected:
        picked = [numbered(*h, s["blocks"]) for h, s in heads[:expected]]
    else:
        # an empty page is never a chapter: 'FIN DU TOME PREMIER' between volumes would break the run
        sections = [s for s in sections if s["length"]]
        if len(sections) < expected:
            raise OnboardError(f"{len(sections)} headed pages found, the original has {expected} chapters")
        best = max(range(len(sections) - expected + 1),
                   key=lambda i: _correlation([s["length"] for s in sections[i:i + expected]], lengths))
        run = sections[best:best + expected]
        labelled = any((h := numbered_heading(s["heading"])) and h[0] for s in run)
        picked = []
        for n, s in enumerate(run, 1):
            h = numbered_heading(s["heading"])
            if labelled and h:
                picked.append(numbered(*h, s["blocks"]))
            elif labelled:  # an unnumbered section among 'Chapitre …' ones: 'Suite, par Walton'
                picked.append(("", s["heading"], s["blocks"], False))
            else:
                picked.append((roman(n), ORDINAL_HEADING.sub("", s["heading"]), s["blocks"], True))
    out = []
    for ordinal, title, blocks, title_below in picked:
        title = title.strip().rstrip(".")
        # 'I.' as heading and the title as the first, short paragraph
        if title_below and not title and blocks and blocks[0].startswith("<p>") and len(_strip(blocks[0])) < 80:
            title = _strip(blocks.pop(0)).rstrip(".")
        out.append((ordinal, title, blocks))
    return out


# 'Capítulo II. Que trata…', 'Capítulo primero. Que trata…'
LABELLED_HEADING = re.compile(rf"^((?:{CHAPTER_WORDS}|{PART_WORDS})\s+[\wÀ-ÿ]+)[.:]\s+(.+?)\.?$", re.I)
ORDINAL_ONLY = re.compile(rf"^(?:(?:{CHAPTER_WORDS})\s+[\wÀ-ÿ]+\.?|[—–-]?[IVXLC]+[—–-])$", re.I)
DASHED_HEADING = re.compile(r"^[—–-]?([IVXLC]+)[—–-](?:\s*(.+))?$", re.I)  # '-I- Perdido'
# the table of contents' heading, left empty when the contents are links, or
# with the links inside it ('Capítulos: -I- -II- -III-')
CONTENTS_HEADING = re.compile(r"^(?:cap[ií]tulos|[ií]ndice|contents|table des mati[eè]res|inhalt|sumario)\s*:?"
                              r"(?:\s*-?[IVXLC\d]+-?\.?)*$", re.I)


def original_chapters(sections: list[dict]) -> list[tuple[str, str, list[str]]]:
    """(ordinal, title, blocks) of an original, with no other edition to follow:
    every headed page with text. An ordinal alone on its page names the next one
    ('Tratado Primero', then 'Cuenta Lázaro su vida, y cuyo hijo fue'); any other
    heading alone on its page opens a part ('Segunda parte del ingenioso caballero
    don Quijote de la Mancha') and is kept as a page of its own. Short pages
    before the first chapter (title page, editor's line) and notes after the
    text are left out, as is a title page set as headings ('Por', 'Juan Valera',
    '1874': several headings alone before any text). The text under the contents'
    heading is an untitled preface: its title is left empty."""
    picked, pending = [], None
    for s in sections:
        if BACK_NOTES.match(s["heading"]) or (CONTENTS_HEADING.match(s["heading"]) and s["length"] < 300):
            continue
        if CONTENTS_HEADING.match(s["heading"]):
            picked.append((s, "", ""))
            continue
        if not s["length"]:
            if ORDINAL_ONLY.match(s["heading"]) or numbered_heading(s["heading"]):
                pending = s
            else:
                s["part"] = True
                picked.append((s, "", s["heading"]))
            continue
        if pending is not None:
            pending["merged"] = True
            if m := DASHED_HEADING.match(s["heading"]):
                picked.append((s, m.group(1).upper(), m.group(2) or ""))
            else:
                picked.append((s, pending["heading"].rstrip(".").strip("-"), s["heading"]))
            pending = None
            continue
        h = numbered_heading(s["heading"])
        if h and not h[0] and h[2]:
            picked.append((s, h[1], h[2]))
        elif m := DASHED_HEADING.match(s["heading"]):
            picked.append((s, m.group(1).upper(), m.group(2) or ""))
        elif m := LABELLED_HEADING.match(s["heading"]):
            picked.append((s, m.group(1), m.group(2)))
        else:
            picked.append((s, "", s["heading"]))
    while picked and not picked[0][1] and not picked[0][0].get("part") and picked[0][0]["length"] < 300:
        picked.pop(0)
    return [(ordinal, title, s["blocks"]) for s, ordinal, title in picked]


END_MARK = re.compile(r"^(?:fin|end|ende|fine|finis|fim|loppu|einde|slut|koniec)\b", re.I)


def gutenberg_edition(gids: int | list[int], slug: str, lengths: list[int] | None,
                      edition_title: str | None = None) -> tuple[dict, dict[str, bytes], list[dict]]:
    """A Gutenberg translation split into the original's chapters (`lengths`:
    the original's chapter lengths in characters), or with no lengths the
    original itself, split at its own headings. Several ids are its volumes,
    in order; the edition takes the first one's id."""
    gids = [gids] if isinstance(gids, int) else list(gids)
    gid = gids[0]
    record = ingest.gutendex_record(gid) or {}
    lang = (record.get("languages") or ["?"])[0]
    sections = []
    for n, g in enumerate(gids):
        epub = BOOKS_DIR / f"{g}.epub"
        if not epub.exists():
            ingest.fetch_gutenberg_files(g)
        found = gutenberg_sections(epub)
        if n:  # a later volume repeats the title page and contents before its first chapter
            start = next((i for i, s in enumerate(found)
                          if numbered_heading(s["heading"]) or is_act(s["heading"])
                          or GERMAN_AKT.match(s["heading"] or "")), 0)
            found = found[start:]
        sections += found
    chapters = pick_chapters(sections, lengths) if lengths is not None else original_chapters(sections)
    if lengths is None:
        title_names = {n.casefold() for a in record.get("authors", [])
                       for n in (a["name"], " ".join(reversed(a["name"].split(", "))), a["name"].split(", ")[0])}
        def title_page(c):
            label = (c[1] or c[0]).casefold()
            name = re.sub(r"^(?:[a-z]\.?\s+)+", "", re.sub(r"^(?:por|by|von|de)\s+", "", label))
            return not c[2] and (name in title_names or label in {"por", "by", "von", "madrid"}
                                 or re.fullmatch(r"1[5-9]\d\d\.?", label)
                                 or label.startswith(("librería de ", "imprenta de "))
                                 or re.fullmatch(r"[a-zá-ÿ ]+\.?[—–-]\s*[a-zá-ÿ]+ de \d{4}\.?", label))
        chapters[:] = [c for c in chapters if not title_page(c)]
        first_text = next((i for i, c in enumerate(chapters) if c[2]), len(chapters))
        later_titles = {(c[1] or c[0]).casefold() for c in chapters[first_text:]}
        chapters[:] = [c for i, c in enumerate(chapters)
                       if i >= first_text or c[2] or (c[1] or c[0]).casefold() not in later_titles]
        chapters[:] = [c for c in chapters if not (END_MARK.match(c[1] or c[0])
                       and sum(len(_strip(b)) for b in c[2]) < 300)]
    if not chapters:
        raise OnboardError(f"PG {', '.join(f'#{g}' for g in gids)}: no headed pages found")
    kept = {id(b) for _, _, b in chapters}
    # a short page keeps its words in the notes: the Lazarillo's title page says what its braces mark
    dropped = ["the table of contents" if CONTENTS_HEADING.match(s["heading"]) else
               s["heading"].rstrip(".") + (f" ({' '.join(_strip(b) for b in s['blocks'])})"
                                           if 0 < s["length"] < 300 else "")
               for s in sections if id(s["blocks"]) not in kept and not s.get("in_act") and not s.get("merged")
               and not s.get("title_page")]
    repeated_ordinals = 0
    for ordinal, _, blocks in chapters:
        if ordinal and blocks and _strip(blocks[0]).strip("—–- .").casefold() == ordinal.strip("—–- .").casefold():
            blocks.pop(0)
            repeated_ordinals += 1
    if repeated_ordinals:
        dropped.append(f"{repeated_ordinals} chapter ordinals repeated at the start of the text")
    if cover := [s["heading"] for s in sections if s.get("title_page")]:
        dropped.insert(0, f"the title page set as headings ({' / '.join(cover)})")
    # the notes as a page of their own after the text ('SELITYKSIÄ:'): their calls go too
    for s in sections:
        if id(s["blocks"]) not in kept and not s.get("in_act") and BACK_NOTES.match(s["heading"]):
            notes = {m.group(1) for b in s["blocks"] if (m := re.match(r"\[(\d+)\]", _strip(b)))}
            if notes:
                i = next(i for i, d in enumerate(dropped) if d.startswith(s["heading"].rstrip(".")))
                dropped[i] = s["heading"].rstrip(".") + f" ({len(notes)} notes, their calls removed)"
                for _, _, blocks in chapters:
                    blocks[:] = [re.sub(r"\[(\d+)\]", lambda m: "" if m.group(1) in notes else m.group(0), b)
                                 for b in blocks]
    # a plain-text transcription types the dialogue dash as a hyphen
    # ('-En su tiempo, hijo…', '-dijo ella-'); a hyphen between letters stays
    paragraphs = [_strip(b) for _, _, blocks in chapters for b in blocks]
    dashes = not any("—" in p for p in paragraphs) and sum(p.startswith("-") for p in paragraphs) >= 10
    if dashes:
        dash = lambda t: re.sub(r"(?<=\S)-(?=[\s,.;:!?»)]|$)", "—", re.sub(r"(^|(?<=\s))-(?=\S)", "—", t))  # noqa: E731
        for _, _, blocks in chapters:
            blocks[:] = ["".join(part if part.startswith("<") else dash(part) for part in re.split(r"(<[^>]+>)", b))
                         for b in blocks]
    inline_notes = 0
    for _, _, blocks in chapters:
        # running heads in capitals before the text (the book's title repeated); in
        # an original such a line is a subheading ('APROBACIÓN')
        while (lengths is not None and blocks and blocks[0].startswith("<p>") and len(_strip(blocks[0])) < 80
               and _strip(blocks[0]).isupper()):
            dropped.append(_strip(blocks.pop(0)).rstrip("."))
        # the volume's footnotes and transcriber's notes after the text
        cut = next((i for i, b in enumerate(blocks) if BACK_NOTES.match(_strip(b))), None)
        if cut is not None:
            tail = blocks[cut:]
            del blocks[cut:]
            notes = {m.group(1): _strip(b)[m.end():].strip() for b in tail if (m := re.match(r"\[(\d+)\]", _strip(b)))}
            if notes:
                dropped.append("footnotes (" + "; ".join(f"[{n}] {t}" for n, t in notes.items()) + "), their "
                               "markers removed from the text")
            dropped.append(_strip(tail[0]).rstrip(":.") + " section")
            for _, _, bl in chapters:
                bl[:] = [re.sub(r"\[(\d+)\]", lambda m: "" if m.group(1) in notes else m.group(0), x) for x in bl]
        # footnotes printed inside the text, after the paragraph that calls them
        # (_inline already dropped the calls)
        asides = [a for b in blocks for a in re.findall(r"<aside>(.*?)</aside>", b)]
        blocks[:] = [x for b in blocks if (x := re.sub(r"<aside>.*?</aside>", "", b)) not in ("", "<blockquote></blockquote>")]
        calls = [m for a in asides if (m := re.match(r"\[(\d+)\]\s*", a))]
        if asides and len(calls) == len(asides) <= 10:
            dropped.append("footnotes (" + "; ".join(f"[{m.group(1)}] {m.string[m.end():]}" for m in calls)
                           + "), their markers removed from the text")
        else:
            inline_notes += len(asides)
        # notes with no heading closing the chapter ('[1]Oiseau de mer.'): their
        # numbering starts again in each volume, so only this chapter's markers go
        start = len(blocks)
        while start and re.match(r"\[\d+\]", _strip(blocks[start - 1])):
            start -= 1
        if start < len(blocks):
            notes = {m.group(1): _strip(b)[m.end():].strip()
                     for b in blocks[start:] if (m := re.match(r"\[(\d+)\]", _strip(b)))}
            del blocks[start:]
            dropped.append("footnotes (" + "; ".join(f"[{n}] {t}" for n, t in notes.items()) + "), their "
                           "markers removed from the text")
            blocks[:] = [re.sub(r"\[(\d+)\]", lambda m: "" if m.group(1) in notes else m.group(0), x) for x in blocks]
        # and 'FIN.', 'THE END', 'FIN DU TOME PREMIER.' after it (not a letter's
        # signature in capitals, 'R. WALTON', which is text)
        while blocks and _strip(blocks[-1]).isupper() and END_MARK.match(_strip(blocks[-1])):
            dropped.append(_strip(blocks.pop()).rstrip("."))
        blocks[:] = [curly_quotes(b) for b in blocks]
    if inline_notes:
        dropped.append(f"the {inline_notes} footnotes printed inside the text, and their calls")
    names = proper_words([b for _, _, blocks in chapters for b in blocks])
    year_ = published_year(gid)
    book_title = edition_title or VOLUME.sub("", record.get("title", "").split(";")[0]).strip()
    files, entries = {}, []
    for n, (ordinal, title, blocks) in enumerate(chapters, 1):
        # an untitled preface opens under the book's title, as printed
        title = sentence_case(curly_quotes(title), names, lang) if title or ordinal else book_title
        if lengths is None and ordinal and not re.fullmatch(r"[IVXLC]+", ordinal):
            # 'Tratado Primero' → 'Tratado primero'; 'Capítulo L' keeps its numeral
            label, numeral = re.match(r"(.*?)(\s+[IVXLC]+)?$", ordinal).groups()
            ordinal = sentence_case(label.upper(), names, lang) + (numeral or "")
        # a play's scene headings inside the act, and minor headings as text, as printed
        blocks = [f"<h3>{sentence_case(_strip(b).rstrip('.'), names, lang)}</h3>" if b.startswith("<h3>")
                  else "<p>" + b[len(SUBHEAD):] if b.startswith(SUBHEAD) else b for b in blocks]
        files[f"text/chapter-{n}.xhtml"] = chapter_page(lang, n, ordinal, title, blocks).encode("utf-8")
        entries.append({"file": f"chapter-{n}.xhtml", "title": title or ordinal})
    translators = [person(t["name"], birth=t.get("birth_year"), death=t.get("death_year"),
                          source=f"gutenberg:{gid}") for t in record.get("translators", [])]
    title = book_title
    split = f"the original's {len(chapters)} chapters" if lengths is not None else \
        f"its {len(chapters)} chapters, one per headed page with text"
    ed = {"id": gid, "work": slug, "language": lang, "title": title,
          "contributors": [{"person": t["id"], "role": "translator"} for t in translators],
          "origin": "historical", "published": {"year": year_} if year_ else {},
          "source": {"name": "Project Gutenberg", "url": f"https://www.gutenberg.org/ebooks/{gid}",
                     "kind": "transcription"},
          "license": "CC0-1.0", "status": "editorial", "chapters": entries,
          "notes": f"Imported with pipeline.onboard from PG {', '.join(f'#{g}' for g in gids)}"
                   + (f" ({len(gids)} volumes, joined)" if len(gids) > 1 else "")
                   + f": {split}, text "
                   "kept as printed (period spelling and punctuation; straight quotes made typographic"
                   + ("; the hyphens of the plain-text transcription used as dialogue dashes made dashes"
                      if dashes else "") + "), page "
                   "numbers and Gutenberg header and licence dropped, chapter titles changed from capitals to "
                   "sentence case and numbered. "
                   f"Not imported: {'; '.join(dropped) or 'nothing else'}. Review before publishing.",
          "corrections": []}
    if not ed["published"]:
        del ed["published"]
    return ed, files, translators


# --- Working copy ------------------------------------------------------------------

def chapter_lengths(ed: dict, read) -> list[int]:
    # a play's speeches are table cells in Standard Ebooks
    return [sum(len(_strip(p)) for p in re.findall(r"<(?:p|td)\b[^>]*>(.*?)</(?:p|td)>", read(c["file"]), re.S))
            for c in ed["chapters"]]


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.dump(data), encoding="utf-8")


def write_person(conn, p: dict) -> None:
    """Persons already in the store keep their record: corrections happen there."""
    stored = content.current(conn, "person", p["id"])
    path = content.WORKSPACE / "persons" / f"{p['id']}.json"
    write_json(path, stored["data"] if stored else p)


def write_edition(slug: str, ed: dict, files: dict[str, bytes]) -> Path:
    folder = content.WORKSPACE / "works" / slug / ed["language"]
    write_json(folder / "edition.json", ed)
    for rel, data in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(data)
    return folder


def add_text_images(conn, work: dict, epub: Path, files: dict[str, bytes], se: dict, creator: str,
                    whose: str) -> None:
    """The images an SE text shows, as work assets with no illustrator: the
    author's are covered by the work's rights, a translator's by the edition's."""
    images = se_text_images(epub, files)
    if not images:
        return
    ill = work.setdefault("illustrations", {"credit": {"name": "Standard Ebooks", "url": se["url"]}, "assets": {}})
    for name, data in images.items():
        path = SE_ART_CACHE / se["repo"] / f"{name}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        sha = content.add_asset(conn, path, {
            "kind": "illustration", "creator": creator, "license": "public-domain", "source": se["url"],
            "provenance": f"{name}.png, part of {whose}, as redrawn by Standard Ebooks (CC0)."})
        if ill["assets"].setdefault(name, sha) != sha:
            raise OnboardError(f"two editions show different images named {name}")


def se_edition_file(se: dict) -> Path:
    epub = BOOKS_DIR / "se" / f"{se['repo']}.epub"
    if not epub.exists():
        ingest.fetch_se_files(se)
    return epub


def import_work(gid: int, force: bool = False, qid: str | None = None,
                translations: list[int] | None = None, translated_base: bool = False,
                edition_year: int | None = None) -> dict:
    s = survey(gid, qid, translations, translated_base, edition_year=edition_year)
    conn = content.connect()
    slug, wid, lang = s["slug"], s["work_id"], s["language"]
    if s["decisions"].get(lang, {}).get("decision") == "blocked":
        raise OnboardError(f"{slug}/{lang} is blocked: {s['decisions'][lang].get('note', 'rights review')}")
    work_dir = content.WORKSPACE / "works" / slug
    if (work_dir / "work.json").exists() and not force:
        raise OnboardError(f"{work_dir} exists (pass --force to overwrite)")
    if work_dir.exists():
        # an earlier import's chapter files would outlive a shorter one
        shutil.rmtree(work_dir)
    content.register_id(conn, "work", wid, slug, f"Gutenberg #{gid}; the work keeps its main edition's id")
    content.register_id(conn, "edition", gid, f"{slug}/{lang}",
                        "Standard Ebooks transcription" if s["se"] else "Gutenberg transcription")

    if s["se"]:
        epub = se_edition_file(s["se"])
        ed, files = se_edition(epub, lang, gid, s["se"], slug)
    else:  # reviewed like a historical edition before it is published
        ed, files, _ = gutenberg_edition(gid, slug, None, s["work_label"])
    if s["original_language"] != lang:
        ed.update(contributors=s["base_contributors"], status="editorial")
        if s["base_year"]:
            ed["published"] = {"year": s["base_year"]}
        ed["notes"] += f" {lang} is the source text for future Scrollia translations; the original-language edition is deferred."
    write_edition(slug, ed, files)

    work = {"id": wid, "slug": slug, "original_title": s["original_title"],
            "original_language": s["original_language"],
            "creators": [{"person": a["id"], "role": "author"} for a in s["authors"]],
            "first_published": {k: v for k, v in s["first_published"].items() if v}}
    if s["original_language"] != lang:
        work["source_language"] = lang
    if s["qid"]:
        work["wikidata"] = s["qid"]
    persons = list(s["authors"])
    found = se_cover_art(s["se"]) if s["se"] else None
    if found:
        art_path, meta = found
        painter = None
        if meta.get("artist"):
            painter = person(meta["artist"], qid=qid_for_wikipedia(meta["artist_url"] or ""))
        cover_since = None
        if painter:
            cover_work = {"creators": [], "cover_art": {"creator": painter["id"]},
                          "first_published": {"year": meta.get("year")}}
            cover_since, _ = rights.universal_since(cover_work, {}, {painter["id"]: painter})
        if cover_since and cover_since <= date.today().isoformat():
            persons.append(painter)
            sha = content.add_asset(conn, art_path, {
                "kind": "cover-art", "license": "public-domain", "creator": painter["id"],
                "source": s["se"]["url"],
                "provenance": f"{meta.get('title', 'Cover art')}"
                              + (f" ({meta['kind']}, {meta['year']})" if meta.get("year") else "")
                              + (f" by {meta['artist']}" if meta.get("artist") else "")
                              + "; cropped by Standard Ebooks (CC0)."})
            work["cover_art"] = {"asset": sha, "treatment": "painting",
                                 "why": f"El cuadro que Standard Ebooks eligió para su portada: {meta.get('title', '?')}."}
            work["cover_art"].update(creator=painter["id"], title=meta["title"])
            if meta.get("year"):
                work["cover_art"]["year"] = meta["year"]
            work["cover_art"]["credit"] = {"name": "Standard Ebooks", "url": s["se"]["url"]}
    if s["se"]:
        add_text_images(conn, work, epub, files, s["se"], s["authors"][0]["id"], "the original text")

    languages = {}
    for target, d in s["decisions"].items():
        if d["decision"] == "none":
            continue
        languages[target] = {k: v for k, v in d.items() if k in ("edition", "volumes", "decision", "survey")}
    work["languages"] = languages
    used = {e["translator"] for d in languages.values() for e in d.get("survey", []) if e.get("translator")}
    used |= {c["person"] for c in s["base_contributors"]}
    persons += [p for pid, p in s["persons"].items() if pid in used]

    lengths = chapter_lengths(ed, lambda name: files[f"text/{name}"].decode("utf-8"))
    for target, d in s["decisions"].items():
        if d["decision"] != "historical":
            continue
        if d.get("se"):
            # SE's chapters as printed: a translation may divide the text otherwise
            # (Markham splits the Lazarillo's first tratado in two)
            if d["edition"]:
                content.register_id(conn, "edition", d["edition"], f"{slug}/{target}", "Standard Ebooks transcription")
            eid = d["edition"] or content.new_id(conn, "edition", f"{slug}/{target}")
            se_epub = se_edition_file(d["se"])
            hist, hfiles = se_edition(se_epub, target, eid, d["se"], slug)
            c = next(c for c in s["candidates"] if c.get("se") and c["se"]["repo"] == d["se"]["repo"])
            hist.update(contributors=edition_contributors(c),
                        status="editorial", notes=hist["notes"] + " Review before publishing.")
            persons += [x["person"] for x in c.get("contributors", [])]
            add_text_images(conn, work, se_epub, hfiles, d["se"],
                            (c["translators"] or s["authors"])[0]["id"], "the translator's edition")
            languages[target]["edition"] = eid
        else:
            gids = d.get("volumes") or [d["edition"]]
            try:
                hist, hfiles, _ = gutenberg_edition(gids, slug, lengths)
            except OnboardError as e:
                # the work goes on without it; the language waits in the backlog
                print(f"{target}: historical PG {', '.join(f'#{g}' for g in gids)} not imported: {e}", file=sys.stderr)
                entry = languages[target]
                for x in entry.get("survey", []):
                    if x.get("edition") in gids:
                        x["note"] = (f"No se pudo extraer ({e}): probar con "
                                     f"onboard historical {slug} {' '.join(map(str, gids))}")
                entry.update(decision="scrollia")
                entry.pop("edition", None)
                entry.pop("volumes", None)
                s["decisions"][target] = {**d, "decision": "scrollia", "edition": None}
                continue
            content.register_id(conn, "edition", d["edition"], f"{slug}/{target}", "Gutenberg transcription")
        write_edition(slug, hist, hfiles)
    write_json(work_dir / "work.json", work)
    for p in {p["id"]: p for p in persons}.values():
        write_person(conn, p)
    return s


def block(gid: int, lang: str, why: str) -> None:
    """Keep a surveyed edition out of imports and the backlog until its rights are resolved."""
    path = SURVEYS / f"{gid}.json"
    if not path.exists():
        save_survey(survey(gid))
    s = json.loads(path.read_text(encoding="utf-8"))
    if (content.WORKSPACE / "works" / s["slug"]).exists():
        raise OnboardError(f"{s['slug']} is already onboarded: review its workspace edition instead")
    entry = s["decisions"].setdefault(lang, {"edition": None})
    entry.update(edition=None, decision="blocked", note=why)
    save_survey(s)


def reject(slug: str, lang: str, why: str) -> None:
    """Drop a historical edition review found unusable, before it reaches the
    store: the language becomes Scrollia's own translation, and the survey keeps
    why that transcription was not used."""
    work_dir = content.WORKSPACE / "works" / slug
    work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
    entry = work.get("languages", {}).get(lang)
    if not entry or entry["decision"] != "historical":
        raise OnboardError(f"{lang} has no historical edition in {slug}")
    if content.current(content.connect(), "edition", entry["edition"]):
        raise OnboardError(f"edition {entry['edition']} is already in the store: correct it there instead")
    for e in entry.get("survey", []):
        if e.get("edition") == entry["edition"]:
            e["note"] = f"Revisada y descartada: {why}"
    folder = work_dir / lang
    for page in (folder / "text").glob("*.xhtml"):
        page.unlink()
    (folder / "edition.json").unlink(missing_ok=True)
    for path in (folder / "text", folder):
        if path.exists():
            path.rmdir()  # anything else left in it is not the import's: stop
    entry.update(edition=None, decision="scrollia")
    entry.pop("volumes", None)
    write_json(work_dir / "work.json", work)


def translate(slug: str, lang: str) -> Path:
    """Scaffold Scrollia's own translation of a work into `lang`."""
    conn = content.connect()
    work_dir = content.WORKSPACE / "works" / slug
    work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
    original = content.source_language(work)
    src_dir = work_dir / original
    src = json.loads((src_dir / "edition.json").read_text(encoding="utf-8"))
    folder = work_dir / lang
    if (folder / "edition.json").exists():
        raise OnboardError(f"{folder} already exists")
    if lang not in TRANSLATION_PROCESS:
        raise OnboardError(f"no translation_process sentence for {lang}: add it to TRANSLATION_PROCESS")
    eid = content.new_id(conn, "edition", f"{slug}/{lang}")
    process = TRANSLATION_PROCESS[lang].format(
        lang=LANGUAGE_NAMES.get(original, {}).get(lang, original), source=src["source"]["name"])
    ed = {"id": eid, "work": slug, "language": lang, "title": f"TODO: {src['title']}",
          "contributors": [{"person": "scrollia", "role": "translator"}],
          "origin": "scrollia", "process": "ai-assisted", "human_reviewed": False,
          "translation_process": process, "published": {"year": date.today().year},
          "source": {**src["source"], "kind": "translation"}, "license": "CC0-1.0", "status": "draft",
          "frontmatter": src.get("frontmatter", []),
          "chapters": [{"file": c["file"], "title": f"TODO: {c['title']}"} for c in src["chapters"]],
          "backmatter": src.get("backmatter", []),
          "notes": f"Scrollia's own translation from the {src['source']['name']} {original} text, drafted with AI "
                   "assistance chapter by chapter (docs/TRANSLATING.md); not yet reviewed in full by a human. "
                   "Criteria and decisions in GLOSARIO.md. Dedicated to the public domain (CC0 1.0).",
          "corrections": []}
    ed = {k: v for k, v in ed.items() if v != []}
    files = {}
    for path in sorted((src_dir / "text").glob("*.xhtml")):
        text = path.read_text(encoding="utf-8")
        text = re.sub(r'(<html\b[^>]*?)\blang="[^"]*"', rf'\1lang="{lang}"', text, count=1)
        text = re.sub(r'(<html\b[^>]*?)\bxml:lang="[^"]*"', rf'\1xml:lang="{lang}"', text, count=1)
        files[f"text/{path.name}"] = text.encode("utf-8")
    files["GLOSARIO.md"] = glossary_template(work, src, lang).encode("utf-8")
    write_edition(slug, ed, files)
    work.setdefault("languages", {}).setdefault(lang, {"decision": "scrollia"})["edition"] = eid
    work["languages"][lang]["decision"] = "scrollia"
    write_json(work_dir / "work.json", work)
    return write_briefs(work, src, ed, folder)


# Source text per translation part, in characters (about 6,500 English words):
# an agent that goes much beyond this runs out of context before saving its last
# chapters (Jekyll and Hyde, 2026-11).
PART_CHARS = 40_000


def parts(src: dict, src_dir: Path) -> list[list[str]]:
    """The original's files in reading order, grouped into parts of at most
    PART_CHARS of text (a longer chapter is a part on its own)."""
    order = src.get("frontmatter", []) + [c["file"] for c in src["chapters"]] + src.get("backmatter", [])
    out: list[list[str]] = []
    size = 0
    for name in order:
        n = len(_strip((src_dir / "text" / name).read_text(encoding="utf-8")))
        if out and size + n <= PART_CHARS:
            out[-1].append(name)
            size += n
        else:
            out.append([name])
            size = n
    return out


def write_briefs(work: dict, src: dict, ed: dict, folder: Path) -> Path:
    """One brief per part plus the editorial pass, in workspace/briefs/. Part 1
    fixes the glossary; the other parts follow it and can run in parallel."""
    src_dir = folder.parent / content.source_language(work)
    plan = parts(src, src_dir)
    out = content.WORKSPACE / "briefs"
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{work['slug']}.{ed['language']}"
    for old in out.glob(f"{stem}.*.md"):
        if not old.name.endswith(".notes.md"):
            old.unlink()
    for n, files in enumerate(plan, 1):
        (out / f"{stem}.part{n}.md").write_text(brief_text(work, src, ed, folder, n, len(plan), files),
                                                 encoding="utf-8")
    (out / f"{stem}.review.md").write_text(review_text(work, src, ed, folder, len(plan)), encoding="utf-8")
    return out / f"{stem}.part1.md"


def _french_text(t: str, prev: str) -> str:
    """`prev`: the last text character before `t` (text runs are split by tags)."""
    t = t.replace("'", "’")
    t = re.sub(r"«[ \u00a0\u202f]*", "«\u00a0", t)
    t = re.sub(r"[ \u00a0\u202f]*»", "\u00a0»", t)
    # a narrow no-break space before ; : ! ? (none between '?!' or after an opening «)
    t = re.sub(r"(?<=[^\s;:!?«\u00a0\u202f])[ \u00a0\u202f]*([;:!?])", "\u202f\\1", t)
    if prev and not re.match(r"[\s;:!?«\u00a0\u202f]", prev):  # 'Mon <em>œil</em> !'
        t = re.sub(r"^[ \u00a0\u202f]*([;:!?])", "\u202f\\1", t)
    return t


def _pair_quotes(t: str, prev: str, open_q: str, close_q: str, apostrophe: bool = True) -> str:
    """Straight " to typographic pairs; optional ASCII ' → ’ between letters."""
    if apostrophe:
        t = re.sub(r"(?<=\w)'(?=\w)", "’", t)
    # Colon / comma / dash / opener → opening quote (incl. fullwidth CJK punct).
    open_after = "([{—–-¿¡«„：:，、；;"
    out, last = [], prev if prev else " "
    for ch in t:
        if ch == '"':
            opening = last.isspace() or last in open_after
            ch = open_q if opening else close_q
        out.append(ch)
        last = ch
    return "".join(out)


def _ellipsis_and_dash(t: str, prev: str, dash: str = "—") -> str:
    """`...` → …; leading -/– at a block start and spaced hyphens → dialogue dash."""
    t = t.replace("...", "…")
    if not prev or prev.isspace():
        t = re.sub(r"^[\-\u2013]\s+", dash + " ", t)
    t = re.sub(r"(?<=\S) +[\-\u2013] +(?=\S)", f" {dash} ", t)
    return t


def _es_text(t: str, prev: str) -> str:
    """Raya de diálogo, « », ellipsis (docs/TRANSLATING.md §3 español)."""
    t = _ellipsis_and_dash(t, prev, "—")
    return _pair_quotes(t, prev, "«", "»")


def _pt_text(t: str, prev: str) -> str:
    """Travessão, “ ”, ellipsis (docs/TRANSLATING.md §3 portugués)."""
    t = _ellipsis_and_dash(t, prev, "—")
    return _pair_quotes(t, prev, "“", "”")


def _de_text(t: str, prev: str) -> str:
    """„ “, Gedankenstrich – with spaces, ellipsis (docs/TRANSLATING.md §3 alemán)."""
    t = t.replace("...", "…")
    if not prev or prev.isspace():
        t = re.sub(r"^[\-—]\s+", "– ", t)
    t = re.sub(r"(?<=\S) +[\-—] +(?=\S)", " – ", t)
    return _pair_quotes(t, prev, "„", "“")


_ZH_PUNCT = str.maketrans({
    ",": "，", ".": "。", ";": "；", ":": "：", "?": "？", "!": "！",
    "(": "（", ")": "）",
})


def _zh_text(t: str, prev: str) -> str:
    """Fullwidth punctuation and —— / …… (docs/TRANSLATING.md §3 chino)."""
    t = t.replace("......", "……").replace("...", "……").replace("..", "……")
    t = re.sub(r"-{2,}|\u2013|\u2014", "——", t)
    t = t.translate(_ZH_PUNCT)
    return _pair_quotes(t, prev, "“", "”", apostrophe=False)


TYPOGRAPHY = {
    "fr": _french_text,
    "es": _es_text,
    "pt": _pt_text,
    "de": _de_text,
    "zh": _zh_text,
}


def typography(text: str, lang: str) -> str:
    """The language's spacing and apostrophes (docs/TRANSLATING.md §3), applied
    to the text between tags only: the <title> and the body."""
    text = re.sub(r"<([a-zA-Z][\w:-]*)\b([^<>]*)/>",
                  lambda m: m.group(0) if m.group(1).lower() in build.VOID
                  else f"<{m.group(1)}{m.group(2)}></{m.group(1)}>", text)
    fix = TYPOGRAPHY.get(lang)
    if not fix:
        return text
    out, prev, in_text = [], "", False
    for part in re.split(r"(<[^>]+>)", text):
        if part.startswith("<"):
            name = re.match(r"</?\s*([\w:]+)", part)
            if name and name.group(1) in ("title", "body"):
                in_text = not part.startswith("</")
            if name and name.group(1) in ("title", "body", "p", "h2", "h3", "li", "blockquote", "br", "td"):
                prev = ""
            out.append(part)
        elif in_text and part:
            part = fix(part, prev)
            prev = part.rstrip()[-1:] if part.strip() else prev
            out.append(part)
        else:
            out.append(part)
    return "".join(out)


def titles(slug: str, lang: str) -> list[str]:
    """Copy the chapter titles of a translation's XHTML into its edition.json."""
    folder = content.WORKSPACE / "works" / slug / lang
    ed = json.loads((folder / "edition.json").read_text(encoding="utf-8"))
    for c in ed["chapters"]:
        root = ET.fromstring((folder / "text" / c["file"]).read_bytes())
        if label := heading_label(root):
            c["title"] = label
    write_json(folder / "edition.json", ed)
    return [c["title"] for c in ed["chapters"]]


BRACED = re.compile(r"\{([^{}]*)\}")


def drop_braced(slug: str, lang: str, why: str) -> list[str]:
    """Remove the passages a transcription marks with braces (another edition's
    additions), each recorded in the edition's corrections. A passage may span
    paragraphs: the head of the first joins the tail of the last. Punctuation
    left doubled at the seam goes, and a sentence the passage ended keeps its
    full stop."""
    folder = content.WORKSPACE / "works" / slug / lang
    ed = json.loads((folder / "edition.json").read_text(encoding="utf-8"))
    done = []
    for path in sorted((folder / "text").glob("*.xhtml")):
        text = path.read_text(encoding="utf-8")
        if "{" not in text and "}" not in text:
            continue
        while m := BRACED.search(text):
            head, body, tail = text[:m.start()].rstrip(), m.group(1), text[m.end():]
            plain = " ".join(re.sub(r"<[^>]+>", " ", body).split())
            if re.match(r"[.,;:]", tail) and re.search(r"[.,;:]$", head):
                tail = tail[1:]
            elif tail.startswith("<") and re.search(r"\w$", head) and (stop := re.search(r"[.!?]$", plain)):
                head += stop.group(0)
            if re.match(r"\s*\w", tail):
                tail = " " + tail.lstrip()
            text = head + tail
            ed.setdefault("corrections", []).append({"file": path.name, "was": "{" + body + "}", "now": "", "why": why})
            done.append(f"{path.name}: {plain[:60]}… ({len(plain)} chars)")
        text = re.sub(r"\s*<p\b[^>]*>\s*</p>", "", text)
        if "{" in text or "}" in text:
            raise OnboardError(f"{path.name}: unbalanced brace left after removing the passages")
        ET.fromstring(text.encode("utf-8"))
        path.write_text(text, encoding="utf-8")
    if done:
        ed["notes"] += f" {len(done)} braced passages removed ({why}); each one in corrections."
        write_json(folder / "edition.json", ed)
    return done


def glossary_template(work: dict, src: dict, lang: str) -> str:
    return f"""# Glosario y criterios — *{src['title']}* ({lang})

Traducción propia de Scrollia hecha con asistencia de IA a partir del texto
{content.source_language(work)} de {src['source']['name']} ({content.source_language(work)}/text/), CC0.
Método y convenciones de la lengua: `docs/TRANSLATING.md`.

Título propuesto: **…**

## Criterios

(Lo propio de este libro: registro, trato al lector, ambientación.)

## Nombres y términos

| Original | Traducción | Por qué |
|---|---|---|

## Pendiente de revisión humana

- …
"""


def brief_text(work: dict, src: dict, ed: dict, folder: Path, n: int, total: int, files: list[str]) -> str:
    rel = folder.relative_to(content.API_DIR)
    lang, slug = ed["language"], work["slug"]
    names = ", ".join(files)
    notes = (content.WORKSPACE / "briefs" / f"{slug}.{lang}.part{n}.notes.md").relative_to(content.API_DIR)
    typo = (f"- Los espacios y apóstrofos de la lengua los pone\n  `python3 -m pipeline.onboard typography {slug} "
            f"{lang} {' '.join(files)}`\n  tras guardar tus archivos (solo los tuyos: otros agentes editan los demás).\n"
            if lang in TYPOGRAPHY else "")
    head = f"""# Encargo: traducir *{src['title']}* al `{lang}` — parte {n} de {total}

Edición {ed['id']} de la obra `{slug}`. Sigue `docs/TRANSLATING.md`
(método común y convenciones de la lengua `{lang}`) y lo propio del libro en
`{rel}/GLOSARIO.md`. Archivos de esta parte, en `{rel}/text/`: {names}.
Los originales están en `{rel.parent / content.source_language(work)}/text/`: traduce
siempre desde el original, nunca desde otra traducción.
"""
    rules = f"""
- Cada archivo ya está copiado del original con `lang="{lang}"`: sustituye solo
  el texto (también el `<title>` y los títulos de capítulo del XHTML), sin
  tocar etiquetas, atributos, ids ni la división en párrafos.
- **Guarda cada archivo en cuanto lo termines**, antes de empezar el
  siguiente: si te quedas sin contexto, lo guardado no se pierde.
{typo}- Comprueba con `python3 -m pipeline.onboard check {slug}` desde `repos/scrollia-api`:
  tus archivos no deben salir con errores ni con párrafos sin traducir (los
  de otras partes pueden seguir sin traducir).
- No hagas commit en el almacén ni en git: lo hace quien te encargó esto.
"""
    if n == 1:
        return head + f"""
Eres la primera parte: **fijas las decisiones del libro** que seguirán las
demás partes, quizá en paralelo y con otros agentes.

1. Antes de traducir, lee el original entero por encima (nombres, tono,
   juegos de palabras, canciones, cómo habla cada personaje).
2. Rellena `{rel}/GLOSARIO.md` *antes* de traducir: título propuesto y por qué,
   criterios, tabla de trato entre personajes (si la lengua distingue),
   nombres y términos de **todo** el libro con su porqué, y cómo resolver
   cada juego de palabras o verso que veas.
3. Pon el título del libro en `title` de `{rel}/edition.json` (quita el
   `TODO:`). Los títulos de capítulo los copia luego
   `python3 -m pipeline.onboard titles {slug} {lang}` desde el XHTML.
4. Traduce tus archivos.
""" + rules
    return head + f"""
El glosario ya está fijado por la parte 1: **síguelo al pie de la letra**
(nombres, trato, términos, puntuación). No edites `GLOSARIO.md` ni
`edition.json`: otras partes trabajan a la vez.

1. Lee `{rel}/GLOSARIO.md` y, para el tono, el final de la parte anterior
   ya traducida si existe.
2. Traduce tus archivos.
3. Lo que el glosario no resuelva (un término nuevo, una duda, una posible
   coincidencia con una traducción con derechos) apúntalo en
   `{notes}`, con el id del párrafo; quien haga la pasada editorial lo
   pasa al glosario.
""" + rules


def review_text(work: dict, src: dict, ed: dict, folder: Path, total: int) -> str:
    rel = folder.relative_to(content.API_DIR)
    lang, slug = ed["language"], work["slug"]
    return f"""# Encargo: pasada editorial de *{src['title']}* en `{lang}`

Edición {ed['id']} de la obra `{slug}`, traducida en {total} partes (encargos
`{slug}.{lang}.part*.md` en esta carpeta). Sigue `docs/TRANSLATING.md` §1.4.

1. `python3 -m pipeline.onboard check {slug}` desde `repos/scrollia-api` debe dar
   `{lang}` sin errores; si falta algo, tradúcelo tú.
2. Pasa al glosario las notas de las partes (`{slug}.{lang}.part*.notes.md`)
   y bórralas.
3. Lee la traducción entera, capítulo a capítulo, contra el original
   (`{rel.parent / content.source_language(work)}/text/`): unifica nombres, trato,
   términos y puntuación según el glosario y las convenciones de la lengua;
   corrige sentidos equivocados, omisiones y calcos; revisa las costuras
   entre partes (un mismo término resuelto de dos maneras).
4. Resuelve los avisos de recuento de etiquetas de `check` o justifícalos en
   el glosario.
5. `python3 -m pipeline.onboard titles {slug} {lang}` para copiar los títulos
   de capítulo del XHTML a `edition.json`; revisa `title`.
6. Completa «Pendiente de revisión humana» en el glosario: lo dudoso, lo que
   se aparta del original y las posibles coincidencias con traducciones con
   derechos.
7. No cambies `status` ni hagas commit: lo hace quien te encargó esto.
"""


def write_synopsis_brief(work: dict) -> Path:
    """Catalog brief for work.titles + work.synopsis (AGENTIC-PIPELINE step 6)."""
    out = content.WORKSPACE / "briefs"
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{work['slug']}.synopsis.md"
    path.write_text(synopsis_brief_text(work), encoding="utf-8")
    return path


def synopsis_brief_text(work: dict) -> str:
    """Instructions to fill work.titles and work.synopsis in the working copy."""
    slug = work["slug"]
    work_rel = (content.WORKSPACE / "works" / slug / "work.json").relative_to(content.API_DIR)
    titles = work.get("titles") or {}
    synopsis = (work.get("synopsis") or {}).get("text") or {}
    langs = list(UI_LANGUAGES)
    for lang, entry in (work.get("languages") or {}).items():
        if entry.get("edition") and lang not in langs:
            langs.append(lang)
    missing_titles = [lang for lang in langs if lang not in titles]
    missing_syn = [lang for lang in langs if lang not in synopsis]
    editions = []
    for lang in langs:
        entry = (work.get("languages") or {}).get(lang) or {}
        eid = entry.get("edition")
        if not eid:
            continue
        gloss = content.WORKSPACE / "works" / slug / lang / "GLOSARIO.md"
        tip = f"`{lang}/GLOSARIO.md`" if gloss.exists() else f"edición `{lang}` (histórica o propia)"
        editions.append(f"- `{lang}`: nombres de personajes según {tip}")
    edition_block = "\n".join(editions) if editions else "- (aún no hay ediciones publicadas: usa nombres habituales)"
    have_titles = ", ".join(f"`{k}`" for k in titles) or "ninguno"
    have_syn = ", ".join(f"`{k}`" for k in synopsis) or "ninguna"
    need_titles = ", ".join(f"`{k}`" for k in missing_titles) or "ninguno"
    need_syn = ", ".join(f"`{k}`" for k in missing_syn) or "ninguna"
    return f"""# Encargo: títulos de interfaz y sinopsis — `{slug}`

Obra `{slug}` (`{work.get('original_title', slug)}`). Sigue
`docs/AGENTIC-PIPELINE.md` paso 6 y `docs/DATA-MODEL.md` §4.1. Edita
`{work_rel}` y guarda; no hagas commit (lo hace quien te encargó esto).

## Estado

- `work.titles` ya tiene: {have_titles}. Falta: {need_titles}.
- `work.synopsis.text` ya tiene: {have_syn}. Falta: {need_syn}.

## Títulos (`work.titles`)

En cada lengua de la interfaz ({", ".join(f"`{l}`" for l in UI_LANGUAGES)}),
haya o no edición: el nombre **habitual y corto** del catálogo/ficha (no el
del EPUB ni un subtítulo de Gutenberg). Si ya hay edición publicada en esa
lengua, su `title` (sin subtítulo) suele bastar.

## Sinopsis (`work.synopsis`)

```json
"synopsis": {{
  "process": "ai",
  "human_reviewed": false,
  "text": {{ "en": "…", "es": "…", … }}
}}
```

- Las seis lenguas de la interfaz **más** la lengua de cada edición servida.
- **Dos párrafos**: de qué va (sin desvelar el final) y por qué leerla.
- No repetir título, autor ni año en el cuerpo (la ficha ya los muestra).
- Nombres de personajes como en la edición de esa lengua:

{edition_block}

- Hechos (fechas, estreno, contexto) comprobables; ante la duda, quítalos.
- Puedes escribir todas las lenguas a partir de la inglesa en un solo paso.

## Comprobación

```bash
python3 -m pipeline.onboard check {slug}
python3 -m pipeline.onboard next {slug}
```
"""


# --- Check ---------------------------------------------------------------------------

def _strip(t: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", t)).strip()


def parity(src_text: str, text: str, lang: str, name: str) -> tuple[list[str], list[str]]:
    """(errors, warnings) of a translated file against the original."""
    from .build import xhtml_problems
    errors = xhtml_problems(name, text, lang)
    ids_src = content.PARAGRAPH_ID.findall(src_text)
    ids = content.PARAGRAPH_ID.findall(text)
    if ids != ids_src:
        missing = [i for i in ids_src if i not in ids]
        extra = [i for i in ids if i not in ids_src]
        errors.append(f"{name}: paragraph ids differ from the original (missing {missing[:5]}, extra {extra[:5]})")
    for pat, what in ((r'<img\b[^>]*src="([^"]+)"', "images"), (r'<section\b[^>]*id="([^"]+)"', "sections")):
        if re.findall(pat, text) != re.findall(pat, src_text):
            errors.append(f"{name}: {what} differ from the original")
    warnings = []
    for tag in ("em", "b", "i", "q", "blockquote", "figure", "br", "abbr"):
        a, b = len(re.findall(rf"<{tag}\b", src_text)), len(re.findall(rf"<{tag}\b", text))
        if a != b:
            warnings.append(f"<{tag}> {a}→{b}")
    src_paras = dict(re.findall(r'<p\b[^>]*\bid="([^"]+)"[^>]*>(.*?)</p>', src_text, re.S))
    same = []
    for i, body in re.findall(r'<p\b[^>]*\bid="([^"]+)"[^>]*>(.*?)</p>', text, re.S):
        source = src_paras.get(i, "")
        plain = _strip(body)
        words = re.findall(r"[^\W\d_]+", plain)
        normalized = _strip(typography(f"<body>{body}</body>", lang))
        normalized_source = _strip(typography(f"<body>{source}</body>", lang))
        if (len(plain) > 20 and normalized == normalized_source
                and not (words and all(w[0].isupper() for w in words))):
            same.append(i)
    if same:
        errors.append(f"{name}: {len(same)} paragraphs not translated ({', '.join(same[:5])})")
    src_cells = re.findall(r"<td\b[^>]*>(.*?)</td>", src_text, re.S)
    cells = re.findall(r"<td\b[^>]*>(.*?)</td>", text, re.S)
    if len(cells) != len(src_cells):
        errors.append(f"{name}: table cells differ from the original ({len(src_cells)}→{len(cells)})")
    same_cells = []
    for n, (source, body) in enumerate(zip(src_cells, cells), 1):
        plain = _strip(body)
        words = re.findall(r"[^\W\d_]+", plain)
        normalized = _strip(typography(f"<body>{body}</body>", lang))
        normalized_source = _strip(typography(f"<body>{source}</body>", lang))
        if (len(plain) > 20 and normalized == normalized_source
                and not (words and all(w[0].isupper() for w in words))):
            same_cells.append(n)
    if same_cells:
        errors.append(f"{name}: {len(same_cells)} table cells not translated ({', '.join(map(str, same_cells[:5]))})")
    if typography(text, lang) != text:
        warnings.append(f"typography: run python3 -m pipeline.onboard typography SLUG {lang}")
    title_src = re.search(r"<title>(.*?)</title>", src_text)
    title = re.search(r"<title>(.*?)</title>", text)
    if title_src and title and title.group(1) == title_src.group(1) and lang != "en":
        warnings.append("<title> not translated")
    return errors, warnings


def _load(slug: str) -> tuple[Path, dict, dict]:
    work_dir = content.WORKSPACE / "works" / slug
    work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
    persons = {p.stem: json.loads(p.read_text(encoding="utf-8"))
               for p in (content.WORKSPACE / "persons").glob("*.json")}
    return work_dir, work, persons


def edition_state(work_dir: Path, work: dict, persons: dict, lang: str) -> tuple[dict, list[str], list[str], dict]:
    """(edition, problems, warnings, problems per text file) of one language."""
    src_dir = work_dir / content.source_language(work)
    folder = work_dir / lang
    ed = json.loads((folder / "edition.json").read_text(encoding="utf-8"))
    problems, warns, by_file = [], [], {}
    if not rights.is_free_somewhere(work, ed, persons):
        since, reasons = rights.universal_since(work, ed, persons)
        problems.append(f"not free in any modelled country ({since or reasons[-1]})")
    elif not rights.is_universal(work, ed, persons):
        free_in = ",".join(rights.countries_free(work, ed, persons)[:12]) or "?"
        warns.append(f"not free worldwide yet; free today in: {free_in}")
    if lang not in build.STRINGS or lang not in build.REVISION:
        problems.append(f"the ebook has no interface strings for {lang}: add them to build.STRINGS and build.REVISION")
    if ed.get("origin") == "scrollia":
        if "TODO" in json.dumps(ed, ensure_ascii=False):
            problems.append("edition.json still has TODO titles")
        for path in sorted((src_dir / "text").glob("*.xhtml")):
            target = folder / "text" / path.name
            if not target.exists():
                e, w = [f"{path.name} missing"], []
            else:
                e, w = parity(path.read_text(encoding="utf-8"), target.read_text(encoding="utf-8"), lang, path.name)
            by_file[path.name] = e
            problems += e
            warns += [f"{path.name}: {x}" for x in w]
    return ed, problems, warns, by_file


def check(slug: str) -> int:
    work_dir, work, persons = _load(slug)
    errors = 0
    print(f"{slug}")
    served = []
    for lang, entry in sorted(work.get("languages", {}).items()):
        if entry.get("edition") is None:
            print(f"  {lang}: {entry['decision']} — no edition yet"
                  + (" (translation backlog, not blocking)" if entry["decision"] == "scrollia" else ""))
            continue
        ed, problems, warns, _ = edition_state(work_dir, work, persons, lang)
        if ed["origin"] == "scrollia" and ed["status"] == "draft":
            state, _ = translation_steps(work_dir, work, persons, lang)
            print(f"  {lang}: edition {ed['id']} (scrollia, draft) — backlog: {state}; "
                  f"{len(problems)} problems, not blocking (python3 -m pipeline.onboard next {slug})")
            continue
        if not problems:
            served.append(lang)
        state = "ok" if not problems else f"{len(problems)} problems"
        print(f"  {lang}: edition {ed['id']} ({ed['origin']}, {ed['status']}) — {state}")
        for p in problems[:12]:
            print(f"      ERROR {p}")
        for w in warns[:8]:
            print(f"      warn  {w}")
        errors += len(problems)
    synopsis = (work.get("synopsis") or {}).get("text", {})
    missing = [lang for lang in dict.fromkeys(served + list(UI_LANGUAGES)) if lang not in synopsis]
    if missing:
        print(f"  synopsis missing in: {', '.join(missing)} (work.synopsis, docs/DATA-MODEL.md §4.1)")
        errors += 1
    titles = work.get("titles") or {}
    missing_titles = [lang for lang in dict.fromkeys(served + list(UI_LANGUAGES)) if lang not in titles]
    if missing_titles:
        print(f"  titles missing in: {', '.join(missing_titles)} (work.titles, docs/DATA-MODEL.md §4.1)")
        errors += 1
    if not work.get("cover_art"):
        print("  no cover_art: the typographic cover will be used")
    asset = (work.get("cover_art") or {}).get("asset")
    if asset:
        conn = content.connect()
        owners = content.cover_art_owners(content.works_with_workspace(conn, content.WORKSPACE))
        used_by = [owner for owner in owners.get(asset, []) if owner != slug]
        if used_by:
            print(f"  ERROR cover_art.asset is also used by: {', '.join(used_by)}")
            errors += 1
    print("  ready to commit" if not errors else f"  {errors} problems")
    return errors


# Model tier each step needs (docs/AGENTIC-PIPELINE.md §2): 'script' runs a
# command, 'local' the local translator, 'bajo' a cheap fast model, 'medio' a
# capable one, 'alto' the best.
UI_LANGUAGES = TARGET_LANGUAGES


def translation_steps(work_dir: Path, work: dict, persons: dict, lang: str) -> tuple[str, list[tuple[str, str]]]:
    """(state, [(tier, what to do)]) of one own translation; ('published', []) when done."""
    slug = work_dir.name
    briefs = content.WORKSPACE / "briefs"
    rel = lambda name: (briefs / name).relative_to(content.API_DIR)  # noqa: E731
    if work["languages"][lang].get("edition") is None:
        failed = [s["note"] for s in work["languages"][lang].get("survey", [])
                  if s.get("note", "").startswith("No se pudo extraer")]
        if failed:
            return "free historical not extracted", [
                ("alto", f"teach the extractor this transcription, then {failed[0].split('probar con ')[-1]} "
                         f"({failed[0].split(': probar')[0]})")]
        ws = [s["url"] for s in work["languages"][lang].get("survey", []) if s.get("source") == "wikisource"]
        if ws:
            return "free translation outside Gutenberg", [
                ("bajo", f"check {ws[0]} (translator, date, complete text) before translating; "
                         "importing it is by hand for now")]
        return "not started", [("script", f"python3 -m pipeline.onboard translate {slug} {lang}")]
    ed, problems, _, by_file = edition_state(work_dir, work, persons, lang)
    if ed["status"] == "draft":
        src_dir = work_dir / content.source_language(work)
        src = json.loads((src_dir / "edition.json").read_text(encoding="utf-8"))
        plan = parts(src, src_dir)
        done = [all(not by_file.get(f) for f in files) for files in plan]
        glossary = (work_dir / lang / "GLOSARIO.md").read_text(encoding="utf-8")
        if not done[0] or "Título propuesto: **…**" in glossary or ed["title"].startswith("TODO"):
            return f"glossary (part 1 of {len(plan)})", [
                ("alto", f"part 1 of {len(plan)}, fixes the glossary: {rel(f'{slug}.{lang}.part1.md')}")]
        pending = [n for n, d in enumerate(done, 1) if not d]
        if pending:
            return f"translating ({len(plan) - len(pending)} of {len(plan)} parts)", [
                ("local", f"python3 -m pipeline.translate_local {slug} {lang}  (or, with agents:)")] + [
                ("bajo", f"part {n} of {len(plan)} (parallel): {rel(f'{slug}.{lang}.part{n}.md')}")
                for n in pending]
        if "TODO" in json.dumps(ed, ensure_ascii=False) or list(briefs.glob(f"{slug}.{lang}.part*.notes.md")):
            return "translated, needs the editorial pass", [
                ("alto", f"editorial pass: {rel(f'{slug}.{lang}.review.md')}")]
    if problems:
        return "check finds problems", [("medio", f"fix what check reports ({problems[0]})")]
    if ed["status"] != "published":
        return "ready to publish", [("script", f"python3 -m pipeline.onboard publish {slug} {lang}")]
    return "published", []


def next_steps(slug: str) -> tuple[list[tuple[str, str, str]], list[tuple[str, str, str]]]:
    """(steps that can start now, translation backlog), each as (tier, language or '*', what to do).
    Own translations never block publishing the rest of the work: they are the backlog."""
    work_dir = content.WORKSPACE / "works" / slug
    if not (work_dir / "work.json").exists():
        return [("script", "*", f"python3 -m pipeline.onboard import GID (slug {slug} not in the workspace)")], []
    work_dir, work, persons = _load(slug)
    steps, backlog, ready = [], [], []
    for lang, entry in sorted(work.get("languages", {}).items()):
        if entry["decision"] == "scrollia":
            state, todo = translation_steps(work_dir, work, persons, lang)
            if todo:
                backlog += [(tier, lang, what) for tier, what in todo]
            else:
                ready.append(lang)
            continue
        if entry.get("edition") is None:
            continue
        ed, problems, _, _ = edition_state(work_dir, work, persons, lang)
        if problems:
            steps.append(("medio", lang, f"fix what check reports ({problems[0]})"))
        elif ed["status"] == "editorial" and ed["origin"] == "historical":
            steps.append(("bajo", lang, "review the historical import (docs/AGENTIC-PIPELINE.md, step 3), then "
                                        f"python3 -m pipeline.onboard publish {slug} {lang}"))
        elif ed["status"] != "published":
            steps.append(("script", lang, f"python3 -m pipeline.onboard publish {slug} {lang}"))
        else:
            ready.append(lang)
    titles = work.get("titles") or {}
    synopsis = (work.get("synopsis") or {}).get("text", {})
    catalog_langs = list(dict.fromkeys(ready + list(UI_LANGUAGES)))
    missing_titles = [lang for lang in catalog_langs if lang not in titles]
    missing_syn = [lang for lang in catalog_langs if lang not in synopsis]
    if ready and (missing_titles or missing_syn):
        brief = write_synopsis_brief(work)
        rel = brief.relative_to(content.API_DIR)
        need = []
        if missing_titles:
            need.append(f"titles ({','.join(missing_titles)})")
        if missing_syn:
            need.append(f"synopsis ({','.join(missing_syn)})")
        steps.append(("medio", ",".join(missing_titles or missing_syn),
                      f"follow {rel}: write {' and '.join(need)} (docs/AGENTIC-PIPELINE.md, step 6); "
                      f"or python3 -m pipeline.onboard synopsis {slug}"))
    curated = {w["id"] for w in json.loads(CURATION_FILE.read_text(encoding="utf-8"))["works"]}
    if ready and work["id"] not in curated:
        steps.append(("script", "*", f"add {{\"id\": {work['id']}}} to works in {CURATION_FILE.name}, or move it there "
                                     "from pending (editorial whitelist; "
                                     "without it the API does not serve the work)"))
    if not steps:
        eds = [json.loads(p.read_text(encoding="utf-8")) for p in work_dir.glob("*/edition.json")]
        own = set(content.referenced_persons(work, eds))
        changed = [eid for kind, eid, ent, _ in content.changes(content.connect(), content.WORKSPACE)
                   if work_dir in ent["path"].parents or (kind == "person" and eid in own)]
        if changed:
            steps.append(("script", "*", f"{len(changed)} entities differ from the store: python3 -m pipeline.content "
                                         "commit -m \"…\" --author agent:…; python3 -m pipeline.run --skip-ingest; "
                                         "then check the web (docs/AGENTIC-PIPELINE.md, step 8)"))
        else:
            steps.append(("script", "*", "nothing left: the store has this work as it is in the workspace"))
    return steps, backlog


def backlog() -> list[tuple[str, str, str, str, str]]:
    """(work, language, state, tier, next step) of every own translation still to do,
    then the curated works not onboarded yet (from their saved survey)."""
    rows = []
    for work_dir in sorted((content.WORKSPACE / "works").glob("*/")):
        if not (work_dir / "work.json").exists():
            continue
        _, work, persons = _load(work_dir.name)
        for lang, entry in sorted(work.get("languages", {}).items()):
            if entry["decision"] == "deferred":
                rows.append((work_dir.name, lang, "original-language edition deferred", "pendiente",
                             "not imported; the reviewed translation is the source text"))
                continue
            if entry["decision"] != "scrollia":
                continue
            state, todo = translation_steps(work_dir, work, persons, lang)
            if todo:
                tier, what = todo[0]
                rows.append((work_dir.name, lang, state, tier, what))
    done = onboarded_ids()
    for w in curated_works():
        if w["id"] in done:
            continue
        path = SURVEYS / f"{w['id']}.json"
        if not path.exists():
            rows.append((str(w["id"]), "*", "not surveyed", "script", "python3 -m pipeline.onboard survey --catalog"))
            continue
        s = json.loads(path.read_text(encoding="utf-8"))
        blocked = [(lang, d) for lang, d in s["decisions"].items() if d["decision"] == "blocked"]
        if blocked:
            for lang, d in blocked:
                rows.append((s["slug"], lang, f"blocked: {d.get('note', 'rights review')}", "pendiente",
                             "do not import; wait for a worldwide-free edition"))
            continue
        hist = [lang for lang, d in s["decisions"].items() if d["decision"] == "historical"]
        own = [lang for lang, d in s["decisions"].items() if d["decision"] == "scrollia"]
        state = (f"not onboarded; historical {','.join(hist) or '-'}; to translate {','.join(own) or '-'}"
                 + ("" if s.get("se") else "; no Standard Ebooks (original from Gutenberg: not automatic yet)"))
        rows.append((s["slug"], "*", state, "script", f"python3 -m pipeline.onboard import {s['gid']}"))
    return rows


def publish(slug: str, lang: str) -> None:
    work_dir, work, persons = _load(slug)
    ed, problems, _, _ = edition_state(work_dir, work, persons, lang)
    if problems:
        raise OnboardError(f"{lang} still has {len(problems)} problems: {problems[0]}")
    ed["status"] = "published"
    write_json(work_dir / lang / "edition.json", ed)


# --- CLI -------------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("survey", help="facts and translations of a Gutenberg ebook; changes nothing")
    p.add_argument("gid", type=int, nargs="?")
    p.add_argument("--catalog", action="store_true", help="every curated work not onboarded yet")
    qid_help = "the work's Wikidata item, when the search by Gutenberg's title finds none"
    p.add_argument("--qid", help=qid_help)
    translation_help = "a Gutenberg ebook that translates the work under another title (repeatable)"
    p.add_argument("--translation", type=int, action="append", help=translation_help)
    p.add_argument("--translated-base", action="store_true",
                   help="use a reviewed translation as the source edition; defer the original-language edition")
    p.add_argument("--year", type=int,
                   help="publication year of a --translated-base source when Gutenberg omits it")
    p = sub.add_parser("import", help="write the work to the working copy")
    p.add_argument("gid", type=int)
    p.add_argument("--force", action="store_true")
    p.add_argument("--qid", help=qid_help)
    p.add_argument("--translation", type=int, action="append", help=translation_help)
    p.add_argument("--translated-base", action="store_true",
                   help="use a reviewed translation as the source edition; defer the original-language edition")
    p.add_argument("--year", type=int,
                   help="publication year of a --translated-base source when Gutenberg omits it")
    p = sub.add_parser("historical", help="import a Gutenberg translation as a historical edition")
    p.add_argument("slug")
    p.add_argument("gid", type=int, nargs="+", help="one ebook, or every volume in order")
    p = sub.add_parser("wikisource", help="import a ProofreadPage Wikisource edition (translation or --original)")
    p.add_argument("slug_or_url", help="workspace slug (translations) or Wikisource URL (--original)")
    p.add_argument("url", nargs="?", help="https://xx.wikisource.org/wiki/Title (translations: required)")
    p.add_argument("--original", action="store_true",
                   help="create a work whose original-language text is this Wikisource index")
    p.add_argument("--translator", help="'Surname, Name' as in Gutenberg (translations)")
    p.add_argument("--author", help="author display name (--original)")
    p.add_argument("--death", type=int, help="translator/author death year (rights; optional if Anonymous)")
    p.add_argument("--birth", type=int, help="translator/author birth year")
    p.add_argument("--year", type=int, help="publication year of this edition / first published")
    p.add_argument("--title", help="edition/work title (default: Wikisource index title)")
    p.add_argument("--slug", dest="slug_opt", help="workspace slug for --original (CJK titles)")
    p.add_argument("--append", action="store_true",
                   help="keep the current historical files and add these chapters after them")
    p.add_argument("--prefix", help="only subpages under this path segment (e.g. Act for Faust Part II)")
    p.add_argument("--force", action="store_true", help="replace an existing original edition (--original)")
    p = sub.add_parser("liberliber", help="import an Italian original from Liber Liber / Progetto Manuzio")
    p.add_argument("url", help="https://liberliber.it/autori/autori-x/author/work/")
    p.add_argument("--year", type=int, required=True, help="first publication year of the work")
    p.add_argument("--death", type=int, required=True, help="author's death year (worldwide rights)")
    p.add_argument("--birth", type=int, help="author's birth year")
    p.add_argument("--author", help="override author display name from the Liber Liber page")
    p.add_argument("--title", help="override work title")
    p.add_argument("--slug", help="workspace slug (default: Liber Liber path segment)")
    p.add_argument("--force", action="store_true", help="replace an existing Italian edition in workspace")
    p = sub.add_parser("elg", help="import a French original from Ebooks libres et gratuits")
    p.add_argument("ids", nargs="+",
                   help="ELG book id(s) or newsendbook.php?id=… URL; several ids = volumes in order")
    p.add_argument("--year", type=int, required=True, help="first publication year of the work")
    p.add_argument("--death", type=int, required=True, help="author's death year (worldwide rights)")
    p.add_argument("--birth", type=int, help="author's birth year")
    p.add_argument("--author", help="override author display name from the EPUB")
    p.add_argument("--title", help="override work title (recommended for multi-tome imports)")
    p.add_argument("--slug", help="workspace slug (default: slugified title)")
    p.add_argument("--force", action="store_true", help="replace an existing French edition in workspace")
    p = sub.add_parser("block", help="block a surveyed language edition on worldwide-rights grounds")
    p.add_argument("gid", type=int)
    p.add_argument("lang")
    p.add_argument("why", help="the rights blocker and when or how it can be resolved")
    p = sub.add_parser("reject", help="drop an unusable historical edition; the language waits for an own translation")
    p.add_argument("slug")
    p.add_argument("lang")
    p.add_argument("why", help="what review found, for the survey ('Act IV missing')")
    p = sub.add_parser("translate", help="scaffold Scrollia's own translation")
    p.add_argument("slug")
    p.add_argument("lang")
    p = sub.add_parser("briefs", help="write again the part and review briefs of an own translation")
    p.add_argument("slug")
    p.add_argument("lang")
    p = sub.add_parser("synopsis", help="write the catalog brief for work.titles and work.synopsis")
    p.add_argument("slug")
    p = sub.add_parser("typography",
                       help="apply the language's typographic punctuation (fr, es, pt, de, zh)")
    p.add_argument("slug")
    p.add_argument("lang")
    p.add_argument("files", nargs="*", help="only these text files (default: all)")
    p = sub.add_parser("drop-braced", help="remove the passages a transcription marks with {braces}, into corrections")
    p.add_argument("slug")
    p.add_argument("lang")
    p.add_argument("why", help="what the braces mark ('Alcalá 1554 interpolations; the text follows Burgos 1554')")
    p = sub.add_parser("titles", help="copy chapter titles from a translation's XHTML to its edition.json")
    p.add_argument("slug")
    p.add_argument("lang")
    p = sub.add_parser("check", help="what still blocks publishing a work")
    p.add_argument("slug")
    p = sub.add_parser("next", help="the steps that can start now, with the model tier each needs")
    p.add_argument("slug")
    sub.add_parser("backlog", help="own translations still to do in every work, and curated works not onboarded")
    p = sub.add_parser("publish", help="mark an edition published if check finds no problem in it")
    p.add_argument("slug")
    p.add_argument("lang")
    p = sub.add_parser("art-search", help="cover art candidates on Wikimedia Commons, with the artist's rights")
    p.add_argument("queries", nargs="+")
    p = sub.add_parser("cover-art", help="a Wikimedia Commons image as the work's cover art, if free everywhere")
    p.add_argument("slug")
    p.add_argument("file", help="the Commons file name, without 'File:'")
    p.add_argument("--title", required=True, help="the painting's title")
    p.add_argument("--title-lang", default="en", help="the language of that title")
    p.add_argument("--year", type=int, required=True, help="the year it was made or first published")
    p.add_argument("--why", required=True, help="why this image suits the work (DESIGN.md §17.2)")
    p.add_argument("--crop", help="ImageMagick geometry cut before the 2:3 fit ('880x1320+40+0')")
    p.add_argument("--treatment", choices=sorted(content.COVER_TREATMENTS), default="painting")
    p.add_argument("--artist", help="who made it, when Commons does not say or names several; "
                                    "'Surname, Name' for compound surnames ('Madrazo y Kuntz, Federico de')")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "survey":
            if args.catalog:
                survey_catalog()
            elif args.gid is None:
                ap.error("survey needs GID or --catalog")
            else:
                s = survey(args.gid, args.qid, args.translation, args.translated_base,
                           edition_year=getattr(args, "year", None))
                save_survey(s)
                print_survey(s)
        elif args.cmd == "import":
            s = import_work(args.gid, args.force, args.qid, args.translation, args.translated_base,
                            edition_year=getattr(args, "year", None))
            print_survey(s)
            print(f"\nwritten to {(content.WORKSPACE / 'works' / s['slug']).relative_to(content.API_DIR)}. "
                  f"Next: python3 -m pipeline.onboard next {s['slug']}")
        elif args.cmd == "historical":
            work_dir = content.WORKSPACE / "works" / args.slug
            work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
            src_dir = work_dir / content.source_language(work)
            src = json.loads((src_dir / "edition.json").read_text(encoding="utf-8"))
            lengths = chapter_lengths(src, lambda name: (src_dir / "text" / name).read_text(encoding="utf-8"))
            ed, files, translators = gutenberg_edition(args.gid, args.slug, lengths)
            lang = ed["language"]
            # another historical of this language (a defective transcription) is replaced
            old_path = work_dir / lang / "edition.json"
            if old_path.exists():
                old = json.loads(old_path.read_text(encoding="utf-8"))
                if old["origin"] != "historical":
                    raise OnboardError(f"{old_path.parent} holds a {old['origin']} edition: not replaced")
                for page in (work_dir / lang / "text").glob("*.xhtml"):
                    page.unlink()
            conn = content.connect()
            content.register_id(conn, "edition", ed["id"], f"{args.slug}/{lang}", "Gutenberg transcription")
            print(write_edition(args.slug, ed, files).relative_to(content.API_DIR))
            entry = {**work.setdefault("languages", {}).get(lang, {}), "edition": ed["id"], "decision": "historical"}
            entry.pop("volumes", None)
            if len(args.gid) > 1:
                entry["volumes"] = args.gid
            work["languages"][lang] = entry
            write_json(work_dir / "work.json", work)
            for t in translators:
                write_person(conn, t)
        elif args.cmd == "wikisource":
            from . import wikisource as ws
            if args.original:
                url = args.url or args.slug_or_url
                slug = args.slug_opt
                if not slug or not url:
                    raise SystemExit("wikisource --original needs URL and --slug")
                if not args.author or args.year is None:
                    raise SystemExit("wikisource --original needs --author and --year")
                report = ws.import_wikisource_original(
                    url, year=args.year, author=args.author, death=args.death,
                    birth=args.birth, title=args.title, slug=slug, force=args.force)
                print(f"{report['path']}: work {report['work']} / {report['lang']} edition "
                      f"{report['edition']} «{report['title']}» — {report['chapters']} chapters"
                      + (f", {report['frontmatter']} front" if report["frontmatter"] else "")
                      + (f"; skipped {len(report['skipped'])}" if report["skipped"] else ""))
                print(f"Next: python3 -m pipeline.content commit "
                      f"--author agent:wikisource --message 'import Wikisource {report['lang']} original'")
            else:
                if not args.url or not args.translator or args.death is None:
                    raise SystemExit("wikisource translation needs SLUG URL --translator --death")
                report = ws.import_wikisource(
                    args.slug_or_url, args.url, translator=args.translator, death=args.death,
                    birth=args.birth, year=args.year, title=args.title,
                    append=args.append, prefix=args.prefix)
                print(f"{report['path']}: {report['lang']} edition {report['edition']} "
                      f"«{report['title']}» — {report['chapters']} chapters"
                      + (f" (+{report['added']} appended)" if report.get("append") else "")
                      + (f", {report['frontmatter']} front" if report["frontmatter"] else "")
                      + (f"; skipped {len(report['skipped'])}" if report["skipped"] else ""))
                for s in report["skipped"][:12]:
                    print(f"  skipped: {s}")
                if len(report["skipped"]) > 12:
                    print(f"  … and {len(report['skipped']) - 12} more")
                print(f"Next: review, then python3 -m pipeline.onboard publish "
                      f"{args.slug_or_url} {report['lang']}")
        elif args.cmd == "liberliber":
            from . import liberliber as ll
            report = ll.import_liberliber(
                args.url, year=args.year, birth=args.birth, death=args.death,
                author=args.author, title=args.title, slug=args.slug, force=args.force)
            print(f"{report['path']}: work {report['work']} / it edition {report['edition']} "
                  f"«{report['title']}» — {report['chapters']} chapters (op={report['op']})")
            print(f"Next: python3 -m pipeline.content commit "
                  f"--author agent:liberliber --message 'import Liber Liber Italian original'")
        elif args.cmd == "elg":
            from . import elg
            ids = elg.parse_book_ids(args.ids)
            report = elg.import_elg(
                ids, year=args.year, birth=args.birth, death=args.death,
                author=args.author, title=args.title, slug=args.slug, force=args.force)
            print(f"{report['path']}: work {report['work']} / fr edition {report['edition']} "
                  f"«{report['title']}» — {report['chapters']} chapters "
                  f"(elg={','.join(map(str, report['elg_ids']))})")
            print(f"Next: python3 -m pipeline.content commit "
                  f"--author agent:elg --message 'import ELG French original'")
        elif args.cmd == "block":
            block(args.gid, args.lang, args.why)
            print(f"{args.gid}/{args.lang}: blocked; it will not be imported or offered as the next backlog step")
        elif args.cmd == "reject":
            reject(args.slug, args.lang, args.why)
            print(f"{args.lang}: historical dropped; translation backlog: python3 -m pipeline.onboard backlog")
        elif args.cmd in ("translate", "briefs"):
            if args.cmd == "translate":
                first = translate(args.slug, args.lang)
            else:
                work_dir = content.WORKSPACE / "works" / args.slug
                work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
                src = json.loads((work_dir / content.source_language(work) / "edition.json").read_text(encoding="utf-8"))
                ed = json.loads((work_dir / args.lang / "edition.json").read_text(encoding="utf-8"))
                first = write_briefs(work, src, ed, work_dir / args.lang)
            for b in sorted(first.parent.glob(f"{args.slug}.{args.lang}.*.md")):
                if not b.name.endswith(".notes.md"):
                    print(f"brief: {b.relative_to(content.API_DIR)}")
        elif args.cmd == "synopsis":
            work_dir = content.WORKSPACE / "works" / args.slug
            work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
            brief = write_synopsis_brief(work)
            print(f"brief: {brief.relative_to(content.API_DIR)}")
        elif args.cmd == "typography":
            for path in sorted((content.WORKSPACE / "works" / args.slug / args.lang / "text").glob("*.xhtml")):
                if args.files and path.name not in args.files:
                    continue
                text = path.read_text(encoding="utf-8")
                if (fixed := typography(text, args.lang)) != text:
                    path.write_text(fixed, encoding="utf-8")
                    print(f"fixed {path.name}")
        elif args.cmd == "drop-braced":
            for d in drop_braced(args.slug, args.lang, args.why):
                print(f"removed {d}")
        elif args.cmd == "titles":
            for t in titles(args.slug, args.lang):
                print(t)
        elif args.cmd == "next":
            steps, todo = next_steps(args.slug)
            for tier, lang, what in steps:
                print(f"[{tier}] {lang}: {what}")
            if todo:
                print("translation backlog (does not block the rest):")
            for tier, lang, what in todo:
                print(f"  [{tier}] {lang}: {what}")
        elif args.cmd == "backlog":
            for work, lang, state, tier, what in backlog():
                print(f"{work:40} {lang:3} {state}\n{'':44}[{tier}] {what}")
        elif args.cmd == "art-search":
            for f in art_search(args.queries):
                mark = "free" if f["free"] else ("artist's death unknown" if f["died"] is None else "NOT free")
                print(f"{f['file']}\n    {f['artist']} †{f['died'] or '?'} · {f['date'] or '?'} · {f['license']} · "
                      f"{f['width']}×{f['height']} · {mark}\n    {f['url']}")
        elif args.cmd == "cover-art":
            art = cover_art(args.slug, args.file, args.title, args.year, args.why, args.title_lang,
                            args.crop, args.treatment, args.artist)
            print(f"cover_art of {args.slug}: {art['title']} ({art['year']}), {art['creator']}. "
                  f"Next: python3 -m pipeline.content commit")
        elif args.cmd == "publish":
            publish(args.slug, args.lang)
            print(f"{args.lang}: published")
        elif args.cmd == "check":
            sys.exit(1 if check(args.slug) else 0)
    except OnboardError as e:
        sys.exit(f"onboard: {e}")


if __name__ == "__main__":
    main()
