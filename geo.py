"""Visitor country for rights filtering (docs/DATA-MODEL.md §8).

Country comes from Cloudflare's CF-IPCountry (or SCROLLIA_COUNTRY for local
tests). It is never stored. Unknown / Tor codes → only universal editions.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone

# Local override for tests (ISO 3166-1 alpha-2, or XX for universals-only).
ENV_COUNTRY = "SCROLLIA_COUNTRY"
# Cloudflare placeholders for "country unknown": only universal editions.
UNKNOWN_COUNTRIES = frozenset({"", "XX", "T1", "A1", "A2", "O1"})


def normalize_country(code: str | None) -> str:
    return (code or "").strip().upper()


def is_unknown_country(code: str | None) -> bool:
    return normalize_country(code) in UNKNOWN_COUNTRIES


def request_country(request) -> str:
    """Effective country code for this request (uppercase, possibly XX)."""
    forced = os.environ.get(ENV_COUNTRY, "").strip()
    if forced:
        return normalize_country(forced) or "XX"
    header = request.headers.get("cf-ipcountry") or request.headers.get("CF-IPCountry") or ""
    code = normalize_country(header)
    return code if code else "XX"


def is_universal(edition: dict, today: date | None = None) -> bool:
    """Whether the edition is free in every country today (UTC)."""
    since = edition.get("universal_since")
    return bool(since and since <= (today or datetime.now(timezone.utc).date()).isoformat())


def edition_free_in_country(edition: dict, country: str, today: date | None = None) -> bool:
    """Whether a catalog edition row/dict may be served in `country` today (UTC).

    Uses `available_since` / `available_since_json` from the catalog when
    present; falls back to `universal_since` for unknown countries, unlisted
    countries, or editions without a map (legacy Gutenberg rows).
    """
    today = today or datetime.now(timezone.utc).date()
    if is_unknown_country(country):
        return is_universal(edition, today)

    available = edition.get("available_since")
    if available is None and edition.get("available_since_json"):
        raw = edition["available_since_json"]
        available = json.loads(raw) if isinstance(raw, str) else raw
    available = available or {}

    since = available.get(normalize_country(country))
    if since is None:
        # No date for this country: only serve if already universal (conservative).
        return is_universal(edition, today)
    return since <= today.isoformat()


def cover_class(path: str | None) -> int:
    """Lower is better: Scrollia art, Standard Ebooks, other or unknown, generated plate."""
    norm = (path or "").replace("\\", "/")
    for rank, folder in ((0, "covers/scrollia/"), (1, "covers/se/"), (3, "covers/work/")):
        if norm.startswith(folder):
            return rank
    return 2


def prefer_editions_for_country(editions: list[dict], country: str) -> list[dict]:
    """Keep editions free in `country`, at most one per language (historical first)."""
    free = [e for e in editions if edition_free_in_country(e, country)]
    by_lang: dict[str, list[dict]] = {}
    for e in free:
        lang = e.get("language") or (e.get("languages") or [None])[0]
        if isinstance(e.get("languages"), list) and e["languages"]:
            lang = e["languages"][0]
        by_lang.setdefault(lang, []).append(e)

    def rank(e: dict) -> tuple:
        origin = e.get("origin") or ""
        # Prefer the content-store edition (historical/passthrough, then Scrollia
        # AI) over a parallel Gutenberg/SE row. Empty origin used to share the
        # historical bucket, so a lower Gutenberg id stole the card cover
        # (Moby Dick 15 vs 2701, Jekyll 42 vs 43, …).
        if origin in ("historical", "passthrough"):
            prefer = 0
        elif origin == "scrollia":
            prefer = 1
        else:
            prefer = 2
        # Same origin/language: Standard Ebooks (or Scrollia JPEG) before thin
        # Gutenberg stubs so the ficha shows the SE cover (Scarlet Letter 25344).
        return (prefer, cover_class(e.get("cover_path")), e.get("id") or 0)

    chosen = []
    for lang in sorted(by_lang, key=lambda x: (x is None, x or "")):
        group = sorted(by_lang[lang], key=rank)
        chosen.append(group[0])
    return chosen
