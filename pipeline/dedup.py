"""Stage 3 — dedup: group verified editions into works.

Signals, in order:
  1. Wikidata. A Gutenberg ebook id is linked to an item via P2034 ("Project
     Gutenberg ebook ID"; P1938 is the *author* id). If that item is an
     edition/translation, P629 ("edition or translation of") names the work;
     otherwise the item is the work. Editions sharing a work QID merge.
  2. Safety net for editions without a Wikidata link: same normalized title
     (lowercase, no accents, no subtitle, no leading article) and same
     first-author surname as an edition already grouped.
  3. The content store: every edition of a store work joins that work, whose
     id (its main edition's) is the primary.
  4. pipeline/overrides.json, applied last and always honored:
     "merge": [[primary, other, ...], ...]  force one work (primary first)
     "split": [id, ...]                       force a single-edition work

Works still without a QID get one from a Wikidata title+author search
(pipeline.wdsearch) for enrichment only; works sharing such a QID are listed
in the report as merge suggestions, never merged automatically.

Writes editions.work_id, the works table and merges-report.md (every
automatic merge with its evidence, for human review / veto via overrides).

Usage (from repos/scrollia-api):  python3 -m pipeline.dedup
Resumable: Wikidata answers are cached per Gutenberg id; grouping itself is
cheap and recomputed deterministically.
"""
from __future__ import annotations

import json
import urllib.parse
from collections import defaultdict

from .common import (
    CACHE_DIR, MERGES_REPORT, OVERRIDES_FILE, connect, http_get, now_iso, setup_logging,
    surname_key, title_key,
)
from .wdsearch import find_work_qid

log = setup_logging("dedup")

SPARQL = "https://query.wikidata.org/sparql"
WIKIDATA_CACHE = CACHE_DIR / "wikidata" / "gutenberg"
BATCH = 100


LABEL_LANGS = '"en", "es", "fr", "de", "it", "pt", "nl", "fi", "sv", "la"'


def fetch_wikidata_links(ids: list[int]) -> dict[int, dict]:
    """{gutenberg_id: {"items": [qid], "work_of": {item: work}, "labels": {item: [label]}}},
    cached per id."""
    WIKIDATA_CACHE.mkdir(parents=True, exist_ok=True)
    result: dict[int, dict] = {}
    missing = []
    for gid in ids:
        path = WIKIDATA_CACHE / f"{gid}.json"
        cached = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
        if cached is not None and "labels" in cached:
            result[gid] = cached
        else:
            missing.append(gid)
    for start in range(0, len(missing), BATCH):
        chunk = missing[start:start + BATCH]
        values = " ".join(f'"{gid}"' for gid in chunk)
        query = (
            "SELECT ?gid ?item ?work ?label WHERE { "
            f"VALUES ?gid {{ {values} }} ?item wdt:P2034 ?gid . "
            "OPTIONAL { ?item wdt:P629 ?work } "
            f"OPTIONAL {{ ?item rdfs:label ?label FILTER(LANG(?label) IN ({LABEL_LANGS})) }} }}"
        )
        url = f"{SPARQL}?format=json&query={urllib.parse.quote(query)}"
        data = json.loads(http_get(url, pause=2.0, accept="application/sparql-results+json"))
        found = {gid: {"items": [], "work_of": {}, "labels": {}} for gid in chunk}
        for b in data["results"]["bindings"]:
            gid = int(b["gid"]["value"])
            qid = b["item"]["value"].rsplit("/", 1)[-1]
            entry = found[gid]
            if qid not in entry["items"]:
                entry["items"].append(qid)
            if "work" in b:
                work = b["work"]["value"].rsplit("/", 1)[-1]
                # Several P629 values: keep the lowest QID, deterministically.
                if qid not in entry["work_of"] or qid_num(work) < qid_num(entry["work_of"][qid]):
                    entry["work_of"][qid] = work
            if "label" in b:
                labels = entry["labels"].setdefault(qid, [])
                if b["label"]["value"] not in labels:
                    labels.append(b["label"]["value"])
        for gid, entry in found.items():
            entry["items"].sort(key=qid_num)
            for labels in entry["labels"].values():
                labels.sort()
            (WIKIDATA_CACHE / f"{gid}.json").write_text(json.dumps(entry), encoding="utf-8")
            result[gid] = entry
        log.info("wikidata: %d/%d ids resolved", min(start + BATCH, len(missing)), len(missing))
    return result


def qid_num(qid: str) -> int:
    return int(qid[1:])


def pick_item(link: dict | None, title: str) -> str | None:
    """The item for an edition. One Gutenberg id can be linked to several items (a
    collection and its stories): prefer the one whose label is the edition title."""
    if not link or not link["items"]:
        return None
    key = title_key(title)
    for item in link["items"]:
        if any(title_key(label) == key for label in link["labels"].get(item, [])):
            return item
    return link["items"][0]


def work_qid(link: dict | None, item: str | None) -> str | None:
    if not item:
        return None
    return link["work_of"].get(item, item)


class Groups:
    """Union-find over edition ids, remembering why ids were joined."""

    def __init__(self, ids):
        self.parent = {i: i for i in ids}
        self.evidence: dict[int, list[str]] = defaultdict(list)

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int, why: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)
        self.evidence[a].append(why)
        self.evidence[b].append(why)

    def isolate(self, i: int) -> None:
        members = [m for m in self.parent if self.find(m) == self.find(i) and m != i]
        self.parent[i] = i
        if members:
            root = min(members)
            for m in members:
                self.parent[m] = root
        self.evidence[i] = ["override: split"]

    def clusters(self) -> list[list[int]]:
        out: dict[int, list[int]] = defaultdict(list)
        for i in self.parent:
            out[self.find(i)].append(i)
        return [sorted(v) for v in out.values()]


def load_overrides() -> dict:
    if not OVERRIDES_FILE.exists():
        return {"merge": [], "split": []}
    data = json.loads(OVERRIDES_FILE.read_text(encoding="utf-8"))
    return {"merge": data.get("merge", []), "split": data.get("split", [])}


def store_works() -> dict[int, list[int]]:
    """{work id: its edition ids} for every work in the content store, retired
    editions included (they must not reappear as works of their own)."""
    from . import content
    conn = content.connect()
    out: dict[int, list[int]] = {}
    for slug in content.work_slugs(conn):
        view = content.work_view(conn, slug, include_retired=True)
        out[int(view["work"]["data"]["id"])] = sorted(int(e["id"]) for e in view["editions"])
    return out


def main() -> None:
    conn = connect()
    editions = {
        r["id"]: r for r in conn.execute("SELECT * FROM editions WHERE verified = 1")
    }
    ids = sorted(editions)
    links = fetch_wikidata_links(ids)
    overrides = load_overrides()

    groups = Groups(ids)
    qid_of: dict[int, str | None] = {}
    by_qid: dict[str, int] = {}
    for gid in ids:
        link = links.get(gid)
        item = pick_item(link, editions[gid]["title"])
        qid = work_qid(link, item)
        qid_of[gid] = qid
        conn.execute(
            "UPDATE editions SET wikidata_item = ?, wikidata_work = ? WHERE id = ?",
            (item, qid, gid),
        )
        if qid is None:
            continue
        if qid in by_qid:
            groups.union(by_qid[qid], gid, f"wikidata work {qid}")
        else:
            by_qid[qid] = gid

    # Safety net: title + first-author surname, only for editions Wikidata can't place.
    def key(gid: int) -> tuple[str, str]:
        authors = json.loads(editions[gid]["authors_json"])
        surname = surname_key(authors[0]["name"]) if authors else ""
        return title_key(editions[gid]["title"]), surname

    by_key: dict[tuple[str, str], int] = {}
    for gid in ids:
        if qid_of[gid] is not None:
            by_key.setdefault(key(gid), gid)
    for gid in ids:
        if qid_of[gid] is not None:
            continue
        k = key(gid)
        if not k[0]:
            continue
        if k in by_key:
            groups.union(by_key[k], gid, f"title+author '{k[0]}' / {k[1]}")
        else:
            by_key[k] = gid

    # The content store says which editions are one work: no override needed.
    primary_override: dict[int, int] = {}
    for work_id, members in store_works().items():
        present = [g for g in [work_id, *members] if g in groups.parent]
        for other in present[1:]:
            groups.union(present[0], other, "content store: same work")
        if present:
            primary_override[groups.find(present[0])] = present[0]

    # Overrides last: they always win.
    for gid in overrides["split"]:
        if gid in groups.parent:
            groups.isolate(gid)
    for merge in overrides["merge"]:
        present = [g for g in merge if g in groups.parent]
        missing = [g for g in merge if g not in groups.parent]
        if missing:
            log.warning("override merge %s: ids not verified/ingested: %s", merge, missing)
        for other in present[1:]:
            groups.union(present[0], other, "override: merge")
        if present:
            primary_override[groups.find(present[0])] = present[0]

    clusters = groups.clusters()
    stamp = now_iso()
    work_ids = set()
    report_rows = []
    searched = 0
    work_of_qid: dict[str, list[int]] = defaultdict(list)
    for members in clusters:
        root = groups.find(members[0])
        primary = primary_override.get(root, members[0])  # lowest id: stable over time
        work_ids.add(primary)
        p = editions[primary]
        authors = json.loads(p["authors_json"])
        qids = sorted({qid_of[m] for m in members if qid_of[m]})
        evidence = sorted({e for m in members for e in groups.evidence.get(m, [])})
        qid, qid_source = (qids[0], "gutenberg") if qids else (None, None)
        if qid is None:
            for m in sorted(members, key=lambda m: -editions[m]["download_count"]):
                e_authors = json.loads(editions[m]["authors_json"])
                qid = find_work_qid(editions[m]["title"],
                                    e_authors[0]["name"] if e_authors else None,
                                    editions[m]["language"])
                if qid:
                    qid_source = "search"
                    break
            searched += 1
        if qid:
            work_of_qid[qid].append(primary)
        conn.execute(
            """
            INSERT INTO works (id, qid, qid_source, canonical_title, canonical_author,
                               canonical_author_display, download_count,
                               primary_edition_id, merge_evidence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                qid = excluded.qid,
                qid_source = excluded.qid_source,
                canonical_title = excluded.canonical_title,
                canonical_author = excluded.canonical_author,
                canonical_author_display = excluded.canonical_author_display,
                download_count = excluded.download_count,
                primary_edition_id = excluded.primary_edition_id,
                merge_evidence = excluded.merge_evidence
            """,
            (
                primary,
                qid,
                qid_source,
                p["title"],
                authors[0]["name"] if authors else None,
                authors[0]["display"] if authors else None,
                max(editions[m]["download_count"] for m in members),
                primary,
                json.dumps(evidence, ensure_ascii=False),
            ),
        )
        conn.executemany(
            "UPDATE editions SET work_id = ? WHERE id = ?", [(primary, m) for m in members]
        )
        if len(members) > 1:
            report_rows.append((primary, members, qids, evidence))

    # Works whose primary is gone (edition excluded or regrouped) are removed.
    stale = [r[0] for r in conn.execute("SELECT id FROM works") if r[0] not in work_ids]
    for wid in stale:
        conn.execute("DELETE FROM descriptions WHERE work_id = ?", (wid,))
        conn.execute("DELETE FROM works WHERE id = ?", (wid,))
    conn.execute("UPDATE editions SET work_id = NULL WHERE verified = 0")
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('dedup_at', ?)", (stamp,))
    conn.commit()

    suggestions = sorted(
        (qid, sorted(wids)) for qid, wids in work_of_qid.items() if len(wids) > 1
    )
    write_report(conn, report_rows, suggestions, editions, len(clusters), len(ids))
    log.info("done: %d verified editions -> %d works (%d multi-edition, %d stale removed); "
             "title search for %d works without a P2034 link; %d merge suggestions",
             len(ids), len(clusters), len(report_rows), len(stale), searched, len(suggestions))


def write_report(conn, rows, suggestions, editions, n_works: int, n_editions: int) -> None:
    lines = [
        "# Merges report",
        "",
        f"Generated by `pipeline.dedup`: {n_editions} verified editions → {n_works} works, "
        f"{len(rows)} with more than one edition.",
        "",
        "Review every group below. To veto a merge add the edition id to `split` in",
        "`pipeline/overrides.json`; to force one, add a list to `merge` (primary first).",
        "",
    ]
    for primary, members, qids, evidence in sorted(rows, key=lambda r: editions[r[0]]["title"]):
        qid_text = ", ".join(f"[{q}](https://www.wikidata.org/wiki/{q})" for q in qids) or "—"
        lines.append(f"## {editions[primary]['title']} (work {primary})")
        lines.append("")
        lines.append(f"- Wikidata: {qid_text}")
        lines.append(f"- Evidence: {'; '.join(evidence)}")
        lines.append("- Editions:")
        for m in members:
            e = editions[m]
            authors = ", ".join(a["display"] for a in json.loads(e["authors_json"])) or "?"
            lines.append(
                f"  - #{m} [{e['language']}] {e['title']} — {authors} "
                f"(downloads {e['download_count']}, source {e['source']})"
            )
        lines.append("")
    if suggestions:
        lines += [
            "## Suggested merges (not applied)",
            "",
            "These works resolve to the same Wikidata item through the title+author",
            "search fallback. If they are the same work, add them to `merge` in",
            "`pipeline/overrides.json` (primary first).",
            "",
        ]
        for qid, wids in suggestions:
            listed = "; ".join(
                f"#{w} [{editions[w]['language']}] {editions[w]['title']}" for w in wids
            )
            lines.append(f"- [{qid}](https://www.wikidata.org/wiki/{qid}): {listed} "
                         f"→ `{json.dumps(wids)}`")
        lines.append("")
    MERGES_REPORT.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()
