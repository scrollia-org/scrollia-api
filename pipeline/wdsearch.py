"""Fallback Wikidata lookup by title + author, for works Gutenberg ids don't link.

Many famous Gutenberg ebooks have no P2034 link on Wikidata (e.g. #1513 Romeo
and Juliet), which leaves their works without a QID and so without a Wikipedia
synopsis. This searches Wikidata for the edition title and accepts a hit only
when (a) a label/alias/matched text has the same normalized title and (b) one
of its authors (P50) shares a surname token with the edition's first author.
Edition items resolve to their work via P629.

Used for enrichment only: dedup never merges works on a search hit; works that
resolve to the same QID are listed in merges-report.md as merge suggestions.
Answers (including misses) are cached per (language, title, author).
"""
from __future__ import annotations

import hashlib
import json
import re
import urllib.parse

from .common import CACHE_DIR, http_get, split_title, strip_accents, title_key

WBAPI = "https://www.wikidata.org/w/api.php"
SEARCH_CACHE = CACHE_DIR / "wikidata" / "search"
SEARCH_VERSION = 1
LABEL_LANGS = "en|es|fr|de|it|pt|nl|fi|sv|la|ru|ja|zh"


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{3,}", strip_accents(text).lower()))


def _surname_tokens(name: str) -> set[str]:
    last = name.split(",", 1)[0] if "," in name else (name.split() or [""])[-1]
    return _tokens(last)


def _search_text(title: str) -> str:
    main, _ = split_title(title)
    return re.sub(r"\s*\([^)]*\)", "", main).strip() or main


def _title_keys(title: str) -> set[str]:
    return {k for k in (title_key(title), title_key(_search_text(title))) if k}


def _entities(qids: list[str], props: str) -> dict:
    if not qids:
        return {}
    url = (f"{WBAPI}?action=wbgetentities&format=json&props={props}"
           f"&languages={LABEL_LANGS}&ids={'|'.join(qids)}")
    return json.loads(http_get(url, pause=1.0)).get("entities", {})


def _claim_ids(entity: dict, prop: str) -> list[str]:
    out = []
    for c in entity.get("claims", {}).get(prop, []):
        value = c.get("mainsnak", {}).get("datavalue", {}).get("value")
        if isinstance(value, dict) and "id" in value and c.get("rank") != "deprecated":
            out.append(value["id"])
    return out


def _names(entity: dict) -> list[str]:
    names = [v["value"] for v in entity.get("labels", {}).values()]
    for aliases in entity.get("aliases", {}).values():
        names.extend(a["value"] for a in aliases)
    return names


def _title_tier(texts: list[str], keys: set[str]) -> int | None:
    """0: same normalized title; 1: the title is a word prefix of it ("Don Quijote"
    for "Don Quijote de la Mancha"); None: no match."""
    found = [title_key(t) for t in texts if t]
    if any(k in keys for k in found):
        return 0
    if any(k.startswith(key + " ") for k in found for key in keys):
        return 1
    return None


def _lookup(title: str, surname: set[str], lang: str) -> str | None:
    keys = _title_keys(title)
    tiers: dict[str, int] = {}
    for search_lang in dict.fromkeys([lang, "en"]):
        url = (f"{WBAPI}?action=wbsearchentities&format=json&type=item&limit=10"
               f"&language={search_lang}&uselang={search_lang}"
               f"&search={urllib.parse.quote(_search_text(title))}")
        for hit in json.loads(http_get(url, pause=1.0)).get("search", []):
            texts = [hit.get("label", ""), hit.get("match", {}).get("text", "")]
            tier = _title_tier(texts + hit.get("aliases", []), keys)
            if tier is not None:
                tiers[hit["id"]] = min(tier, tiers.get(hit["id"], tier))
    if not tiers:
        return None
    candidates = list(tiers)[:50]
    items = _entities(candidates, "claims|sitelinks")
    works = {q: min(_claim_ids(items.get(q, {}), "P629"), key=lambda w: int(w[1:]), default=None)
             for q in candidates}
    extra = sorted({w for w in works.values() if w and w not in items})
    items.update(_entities(extra[:50], "sitelinks"))
    authors_of = {q: _claim_ids(items.get(q, {}), "P50") for q in candidates}
    people = sorted({a for ids in authors_of.values() for a in ids})
    names: dict[str, list[str]] = {}
    for start in range(0, len(people), 50):
        for q, entity in _entities(people[start:start + 50], "labels|aliases").items():
            names[q] = _names(entity)
    passing = [
        q for q in candidates
        if any(surname & _tokens(n) for a in authors_of[q] for n in names.get(a, []))
    ]
    if not passing:
        return None
    # Exact titles first, then the most notable work (Wikipedia sitelinks): an
    # obscure translation's item must not shadow the work itself.
    best = min(passing, key=lambda q: (
        tiers[q], -len(items.get(works[q] or q, {}).get("sitelinks", {})),
    ))
    return works[best] or best


def find_work_qid(title: str, author: str | None, lang: str) -> str | None:
    """Work QID for an edition, or None when no hit passes title + author checks."""
    surname = _surname_tokens(author or "")
    if not surname or not _title_keys(title):
        return None
    digest = hashlib.sha1(f"{SEARCH_VERSION}|{lang}|{title}|{author}".encode()).hexdigest()
    path = SEARCH_CACHE / f"{digest}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))["qid"]
    qid = _lookup(title, surname, lang)
    SEARCH_CACHE.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"title": title, "author": author, "lang": lang, "qid": qid},
                               ensure_ascii=False), encoding="utf-8")
    return qid
