"""Public-domain tests (docs/DATA-MODEL.md §8).

Scrollia serves editions that are free in the visitor's country (API filter).
Dumps and replicas only include editions that are free everywhere
(`universal_since` in the past).

An edition's free-from date for a country is the first of January after the
latest of these, over every layer it contains (original work, translation,
preface, notes, illustrations, cover painting):

- each person's death + that country's death term (rules.json);
- when the country is US (or for the worldwide test): each publication
  (original and translation) + the US publication term.

Organizations (Scrollia, Standard Ebooks) dedicate their contributions to the
public domain and add no term. A person with an unknown death year makes the
edition not free until the fact is found, unless the edition carries a
justified exception.

Unknown / Tor country codes (XX, T1, …): only editions that pass the worldwide
test are served. Countries absent from rules.json.countries use the worldwide
death term (100 years).
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

RULES = json.loads((Path(__file__).parent / "rules.json").read_text(encoding="utf-8"))

# Cloudflare / geo placeholders: treat as "country unknown" → universals only.
UNKNOWN_COUNTRIES = frozenset({"", "XX", "T1", "A1", "A2", "O1"})


def normalize_country(code: str | None) -> str:
    return (code or "").strip().upper()


def is_unknown_country(code: str | None) -> bool:
    return normalize_country(code) in UNKNOWN_COUNTRIES


def death_term_for(country: str | None) -> int | None:
    """Years after death for this country, or None if the country is unknown.

    None means the caller must fall back to the worldwide test only.
    """
    c = normalize_country(country)
    if c in UNKNOWN_COUNTRIES:
        return None
    entry = (RULES.get("countries") or {}).get(c)
    if entry and isinstance(entry, dict) and "death_term_years" in entry:
        return int(entry["death_term_years"])
    return int(RULES["death_term_years"])


def _layer_years(
    work: dict,
    edition: dict,
    persons: dict[str, dict],
    death_term: int,
    apply_us_publication: bool,
) -> tuple[list[int], list[str]]:
    """Collect free-from calendar years and human-readable reasons."""
    years: list[int] = []
    reasons: list[str] = []
    people = [c["person"] for c in work.get("creators", [])]
    if (work.get("illustrations") or {}).get("creator"):
        people.append(work["illustrations"]["creator"])
    if (work.get("cover_art") or {}).get("creator"):
        people.append(work["cover_art"]["creator"])
    people += [c["person"] for c in edition.get("contributors", [])]
    for pid in dict.fromkeys(people):
        p = persons[pid]
        if p.get("kind") == "organization":
            continue
        if p.get("kind") == "anonymous":
            first = work.get("first_published", {}).get("year")
            if first is None:
                reasons.append("anonymous work, publication year unknown")
                return [], reasons
            years.append(first + death_term + 1)
            reasons.append(f"anonymous, published {first}: free from {first + death_term + 1}")
            continue
        death = (p.get("death") or {}).get("year")
        if death is None:
            reasons.append(f"{p['display']}: death year unknown")
            return [], reasons
        years.append(death + death_term + 1)
        reasons.append(f"{p['display']} †{death}: free from {death + death_term + 1}")
    first_year = work.get("first_published", {}).get("year")
    if first_year is None:
        reasons.append("original publication year unknown")
        return [], reasons
    if apply_us_publication:
        us_term = RULES["us_publication_years"]
        published = [first_year]
        if edition.get("origin") == "historical" and edition.get("published", {}).get("year"):
            published.append(edition["published"]["year"])
        for year in published:
            years.append(year + us_term + 1)
            reasons.append(f"published {year}: free in the US from {year + us_term + 1}")
    return years, reasons


def free_since(
    work: dict,
    edition: dict,
    persons: dict[str, dict],
    country: str | None,
) -> tuple[str | None, list[str]]:
    """(ISO date from which the edition is free in `country`, or None; reasons)."""
    exception = edition.get("rights_exception")
    if exception:
        # Optional per-country override; else the worldwide exception date.
        by_country = exception.get("free_since") or {}
        c = normalize_country(country)
        if c and c in by_country:
            return by_country[c], [f"exception ({c}): {exception['justification']}"]
        return exception["universal_since"], [f"exception: {exception['justification']}"]

    if is_unknown_country(country):
        return universal_since(work, edition, persons)

    death_term = death_term_for(country)
    assert death_term is not None
    apply_us = normalize_country(country) == "US"
    years, reasons = _layer_years(work, edition, persons, death_term, apply_us)
    if not years:
        return None, reasons
    # Zero-pad so ISO strings compare correctly before year 1000 (e.g. 0451 < 2026).
    return f"{max(years):04d}-01-01", reasons


def universal_since(work: dict, edition: dict, persons: dict[str, dict]) -> tuple[str | None, list[str]]:
    """(ISO date from which the edition is free everywhere, or None; reasons)."""
    exception = edition.get("rights_exception")
    if exception:
        return exception["universal_since"], [f"exception: {exception['justification']}"]
    death_term = RULES["death_term_years"]
    years, reasons = _layer_years(work, edition, persons, death_term, apply_us_publication=True)
    if not years:
        return None, reasons
    return f"{max(years):04d}-01-01", reasons


def is_universal(work: dict, edition: dict, persons: dict[str, dict], today: date | None = None) -> bool:
    since, _ = universal_since(work, edition, persons)
    return since is not None and since <= (today or date.today()).isoformat()


def is_free_in(
    work: dict,
    edition: dict,
    persons: dict[str, dict],
    country: str | None,
    today: date | None = None,
) -> bool:
    since, _ = free_since(work, edition, persons, country)
    return since is not None and since <= (today or date.today()).isoformat()


def is_free_somewhere(work: dict, edition: dict, persons: dict[str, dict], today: date | None = None) -> bool:
    """True if the edition is free in at least one modelled country (or worldwide)."""
    if is_universal(work, edition, persons, today):
        return True
    for code, entry in (RULES.get("countries") or {}).items():
        if not isinstance(entry, dict) or "death_term_years" not in entry:
            continue
        if is_free_in(work, edition, persons, code, today):
            return True
    return False


def countries_free(work: dict, edition: dict, persons: dict[str, dict], today: date | None = None) -> list[str]:
    """ISO codes where the edition is free today (for onboard check messages)."""
    out = []
    for code, entry in sorted((RULES.get("countries") or {}).items()):
        if not isinstance(entry, dict) or "death_term_years" not in entry:
            continue
        if is_free_in(work, edition, persons, code, today):
            out.append(code)
    return out
