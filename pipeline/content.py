"""Scrollia's content store: the source of truth for books (docs/DATA-MODEL.md §3).

Books are data, not code, so they live here instead of git:

    content/content.db   append-only revisions of persons, works and editions,
                         each with author (person or AI agent), message, date
    content/blobs/       every text file and image, stored once by sha256

People and agents never edit the store: they check a work out into a working
copy, edit it and commit it back. A commit runs the validators first and
stores nothing if any fails.

    workspace/persons/<id>.json
    workspace/works/<slug>/work.json
    workspace/works/<slug>/<lang>/edition.json, text/*.xhtml, GLOSARIO.md …

Usage (from repos/scrollia-api):
    python3 -m pipeline.content checkout alices-adventures-in-wonderland
    python3 -m pipeline.content status
    python3 -m pipeline.content diff
    python3 -m pipeline.content commit -m "chapter 12: fix the letter's rhyme" --author human:oscar
    python3 -m pipeline.content log alices-adventures-in-wonderland
    python3 -m pipeline.content add-asset FILE --kind illustration --license PD \
        --creator tenniel-john --source URL
    python3 -m pipeline.content new-id edition alices-adventures-in-wonderland/pt

SCROLLIA_CONTENT points at another store; SCROLLIA_WORKSPACE at another
working copy.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from .common import API_DIR

STORE_DIR = Path(os.environ.get("SCROLLIA_CONTENT", API_DIR / "content"))
WORKSPACE = Path(os.environ.get("SCROLLIA_WORKSPACE", API_DIR / "workspace"))
FIRST_OWN_ID = 1_000_000

KINDS = ("person", "work", "edition")
ORIGINS = {"historical", "scrollia", "passthrough"}
PROCESSES = {"human", "ai-assisted", "ai"}
COVER_TREATMENTS = {"line", "painting"}  # covers.TREATMENTS
STATUSES = ("candidate", "draft", "editorial", "reviewed", "published", "retired")
ADDED_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PARAGRAPH_ID = re.compile(r'<p\b[^>]*\bid="([^"]+)"')

SCHEMA = """
CREATE TABLE IF NOT EXISTS revisions (
    kind TEXT NOT NULL,                 -- person | work | edition
    id TEXT NOT NULL,                   -- person slug, work slug, edition id
    number INTEGER NOT NULL,            -- 1, 2, 3… per entity
    data TEXT NOT NULL,                 -- the entity's JSON
    files TEXT NOT NULL,                -- {relative path: sha256} (editions)
    author TEXT NOT NULL,               -- human:<name> | agent:<model>
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (kind, id, number)
);
CREATE TABLE IF NOT EXISTS assets (
    sha256 TEXT PRIMARY KEY,
    data TEXT NOT NULL                  -- kind, media type, creator, license, source, provenance
);
CREATE TABLE IF NOT EXISTS ids (
    id INTEGER NOT NULL,
    kind TEXT NOT NULL,                 -- work | edition (old works share their main edition's id)
    ref TEXT NOT NULL,
    assigned_at TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (kind, id)
);
"""


class Invalid(Exception):
    pass


# --- Store ---------------------------------------------------------------------

def connect() -> sqlite3.Connection:
    STORE_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(STORE_DIR / "content.db")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def blob_path(sha: str) -> Path:
    return STORE_DIR / "blobs" / sha[:2] / sha


def put_blob(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    path = blob_path(sha)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
    return sha


def get_blob(sha: str) -> bytes:
    return blob_path(sha).read_bytes()


def current(conn, kind: str, eid: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM revisions WHERE kind = ? AND id = ? ORDER BY number DESC LIMIT 1", (kind, str(eid))
    ).fetchone()
    return revision(row) if row else None


def revision(row: sqlite3.Row) -> dict:
    return {"kind": row["kind"], "id": row["id"], "number": row["number"], "data": json.loads(row["data"]),
            "files": json.loads(row["files"]), "author": row["author"], "message": row["message"],
            "created_at": row["created_at"]}


def all_current(conn, kind: str) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT r.* FROM revisions r JOIN (SELECT kind, id, MAX(number) n FROM revisions WHERE kind = ? "
        "GROUP BY kind, id) m ON r.kind = m.kind AND r.id = m.id AND r.number = m.n", (kind,)
    ).fetchall()
    return {r["id"]: revision(r) for r in rows}


def work_view(conn, slug: str, include_retired: bool = False) -> dict:
    """Everything needed to build or serve a work: its current revision, the
    persons it references and its editions (active ones unless asked)."""
    work = current(conn, "work", slug)
    if work is None:
        raise Invalid(f"work {slug} is not in the content store")
    editions = [e for e in all_current(conn, "edition").values() if e["data"]["work"] == slug
                and (include_retired or e["data"]["status"] != "retired")]
    editions.sort(key=lambda e: e["data"]["language"])
    persons = all_current(conn, "person")
    return {"work": work, "editions": editions, "persons": {k: v["data"] for k, v in persons.items()},
            "person_revisions": persons}


def work_slugs(conn) -> list[str]:
    return sorted(all_current(conn, "work"))


def works_with_workspace(conn, root: Path) -> dict[str, dict]:
    works = {slug: rev["data"] for slug, rev in all_current(conn, "work").items()}
    for path in sorted((root / "works").glob("*/work.json")):
        works[path.parent.name] = json.loads(path.read_text(encoding="utf-8"))
    return works


def cover_art_owners(works: dict[str, dict]) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = {}
    for slug, work in works.items():
        asset = (work.get("cover_art") or {}).get("asset")
        if asset:
            owners.setdefault(asset, []).append(slug)
    return {asset: sorted(slugs) for asset, slugs in owners.items()}


# --- Working copy ----------------------------------------------------------------

def dump(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def read_workspace(root: Path) -> dict[tuple[str, str], dict]:
    """{(kind, id): {"data": ..., "files": {rel: bytes}, "path": folder}} for every entity on disk."""
    found: dict[tuple[str, str], dict] = {}
    for path in sorted((root / "persons").glob("*.json")):
        found[("person", path.stem)] = {"data": json.loads(path.read_text(encoding="utf-8")), "files": {}, "path": path}
    for work_json in sorted((root / "works").glob("*/work.json")):
        found[("work", work_json.parent.name)] = {
            "data": json.loads(work_json.read_text(encoding="utf-8")), "files": {}, "path": work_json}
        for ed_json in sorted(work_json.parent.glob("*/edition.json")):
            data = json.loads(ed_json.read_text(encoding="utf-8"))
            files = {p.relative_to(ed_json.parent).as_posix(): p.read_bytes()
                     for p in sorted(ed_json.parent.rglob("*")) if p.is_file() and p != ed_json}
            found[("edition", str(data.get("id")))] = {"data": data, "files": files, "path": ed_json}
    return found


def changes(conn, root: Path) -> list[tuple[str, str, dict, dict | None]]:
    """[(kind, id, workspace entity, current revision or None)] that differ from the store."""
    out = []
    for (kind, eid), ent in read_workspace(root).items():
        cur = current(conn, kind, eid)
        shas = {k: hashlib.sha256(v).hexdigest() for k, v in ent["files"].items()}
        if cur is None or cur["data"] != ent["data"] or cur["files"] != shas:
            out.append((kind, eid, ent, cur))
    return out


def checkout(conn, slug: str, root: Path, force: bool = False) -> list[Path]:
    view = work_view(conn, slug)
    if not force and (root / "works" / slug).exists() and changes(conn, root):
        raise Invalid(f"{root} has uncommitted changes (commit them or pass --force)")
    written = []
    work_dir = root / "works" / slug
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "work.json").write_text(dump(view["work"]["data"]), encoding="utf-8")
    written.append(work_dir / "work.json")
    for e in view["editions"]:
        ed_dir = work_dir / e["data"]["language"]
        ed_dir.mkdir(parents=True, exist_ok=True)
        (ed_dir / "edition.json").write_text(dump(e["data"]), encoding="utf-8")
        for rel, sha in e["files"].items():
            target = ed_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(get_blob(sha))
        written.append(ed_dir)
    (root / "persons").mkdir(parents=True, exist_ok=True)
    for pid in referenced_persons(view["work"]["data"], [e["data"] for e in view["editions"]]):
        path = root / "persons" / f"{pid}.json"
        path.write_text(dump(view["persons"][pid]), encoding="utf-8")
        written.append(path)
    return written


def referenced_persons(work: dict, editions: list[dict]) -> list[str]:
    ids = [c["person"] for c in work.get("creators", [])]
    if (work.get("illustrations") or {}).get("creator"):
        ids.append(work["illustrations"]["creator"])
    if (work.get("cover_art") or {}).get("creator"):
        ids.append(work["cover_art"]["creator"])
    for lang in work.get("languages", {}).values():
        ids += [s["translator"] for s in lang.get("survey", []) if s.get("translator")]
    for ed in editions:
        ids += [c["person"] for c in ed.get("contributors", [])]
    return list(dict.fromkeys(ids))


# --- Validation ------------------------------------------------------------------

def validate(conn, root: Path) -> list[str]:
    """Problems in the store as it would be after committing the working copy."""
    from .build import xhtml_problems  # build imports this module

    ws = read_workspace(root)
    merged = {kind: {k: v["data"] for k, v in all_current(conn, kind).items()} for kind in KINDS}
    for (kind, eid), ent in ws.items():
        merged[kind][eid] = ent["data"]
    assets = {r["sha256"] for r in conn.execute("SELECT sha256 FROM assets")}
    registered = {(r["kind"], r["id"]) for r in conn.execute("SELECT kind, id FROM ids")}
    problems: list[str] = []
    for asset, slugs in cover_art_owners(merged["work"]).items():
        if len(slugs) > 1:
            problems.append(f"cover_art asset {asset} is shared by works: {', '.join(slugs)}")

    def need(cond: bool, msg: str) -> None:
        if not cond:
            problems.append(msg)

    for pid, p in merged["person"].items():
        need(p.get("id") == pid, f"person {pid}: id must match the file name")
        need(bool(p.get("name")) and bool(p.get("display")), f"person {pid}: name and display are required")
    for slug, w in merged["work"].items():
        need(w.get("slug") == slug, f"work {slug}: slug must match the folder")
        need(("work", w.get("id")) in registered, f"work {slug}: id {w.get('id')} is not in the id registry")
        for c in w.get("creators", []):
            need(c["person"] in merged["person"], f"work {slug}: unknown person {c['person']}")
        ill = w.get("illustrations")
        if ill:
            if ill.get("creator"):
                need(ill["creator"] in merged["person"], f"work {slug}: unknown illustrator {ill['creator']}")
            for name, sha in ill["assets"].items():
                need(sha in assets, f"work {slug}: illustration {name} is not a registered asset")
        art = w.get("cover_art")
        if art:
            need(isinstance(art, dict) and art.get("asset") in assets,
                 f"work {slug}: cover_art.asset must be a registered asset")
            need(isinstance(art, dict) and art.get("treatment") in COVER_TREATMENTS,
                 f"work {slug}: cover_art.treatment must be one of {sorted(COVER_TREATMENTS)}")
            if isinstance(art, dict) and art.get("creator"):
                need(art["creator"] in merged["person"], f"work {slug}: unknown cover artist {art['creator']}")
        titles = w.get("titles")
        if titles is not None:
            need(isinstance(titles, dict) and titles and all(
                isinstance(k, str) and k and isinstance(v, str) and v.strip()
                for k, v in titles.items()),
                 f"work {slug}: titles must map languages to non-empty texts")
        added = w.get("added")
        if added is not None:
            need(isinstance(added, str) and ADDED_DATE.fullmatch(added),
                 f"work {slug}: added must be YYYY-MM-DD")
        syn = w.get("synopsis")
        if syn:
            need(syn.get("process") in PROCESSES, f"work {slug}: synopsis.process must be one of {sorted(PROCESSES)}")
            need(isinstance(syn.get("human_reviewed"), bool), f"work {slug}: synopsis.human_reviewed must be true/false")
            need(isinstance(syn.get("text"), dict) and all(isinstance(v, str) and v.strip()
                                                           for v in syn["text"].values()),
                 f"work {slug}: synopsis.text must map languages to non-empty texts")
        for lang, entry in w.get("languages", {}).items():
            for s in entry.get("survey", []):
                if s.get("translator"):
                    need(s["translator"] in merged["person"], f"work {slug} [{lang}]: unknown person {s['translator']}")
            eid = entry.get("edition")
            if eid is not None:
                ed = merged["edition"].get(str(eid))
                need(ed is not None and ed["language"] == lang and ed["status"] != "retired",
                     f"work {slug} [{lang}]: edition {eid} must be an active {lang} edition")
            fallback = entry.get("fallback_edition")
            if fallback is not None:
                fed = merged["edition"].get(str(fallback))
                need(fed is not None and fed["language"] == lang and fed["status"] != "retired",
                     f"work {slug} [{lang}]: fallback_edition {fallback} must be an active {lang} edition")
    active: dict[tuple[str, str], str] = {}
    for eid, ed in merged["edition"].items():
        where = f"edition {eid} ({ed.get('work')}/{ed.get('language')})"
        need(("edition", ed.get("id")) in registered, f"{where}: id is not in the id registry")
        need(ed.get("work") in merged["work"], f"{where}: unknown work")
        need(ed.get("origin") in ORIGINS, f"{where}: origin must be one of {sorted(ORIGINS)}")
        need(ed.get("status") in STATUSES, f"{where}: status must be one of {list(STATUSES)}")
        need(bool(ed.get("title")) and bool(ed.get("source", {}).get("url")), f"{where}: title and source.url are required")
        for c in ed.get("contributors", []):
            need(c["person"] in merged["person"], f"{where}: unknown person {c['person']}")
        if ed.get("origin") == "scrollia":
            need(ed.get("process") in PROCESSES, f"{where}: own translations need process in {sorted(PROCESSES)}")
            need(isinstance(ed.get("human_reviewed"), bool), f"{where}: own translations need human_reviewed true/false")
            need(bool(ed.get("translation_process")), f"{where}: own translations need translation_process (colophon)")
        if ed.get("status") != "retired":
            # Historical + Scrollia IA may both stay published for country filtering.
            key = (ed.get("work"), ed.get("language"), ed.get("origin"))
            need(key not in active,
                 f"{where}: {key[1]}/{key[2]} already has an active edition ({active.get(key)})")
            active[key] = eid
    for (kind, eid), ent in ws.items():
        if kind != "edition":
            continue
        ed = ent["data"]
        lang = ed.get("language")
        origin = ed.get("origin")
        where = f"edition {eid} ({ed.get('work')}/{lang})"
        folder = ent["path"].parent.name
        allowed = {lang, f"{lang}.{origin}"} if origin else {lang}
        need(folder in allowed,
             f"{where}: folder must be named {lang} or {lang}.{origin}")
        names = (list(ed.get("frontmatter", [])) + [c["file"] for c in ed.get("chapters", [])]
                 + list(ed.get("backmatter", [])))
        for name in names:
            raw = ent["files"].get(f"text/{name}")
            if raw is None:
                problems.append(f"{where}: text/{name} is listed but missing")
                continue
            text = raw.decode("utf-8")
            problems += [f"{where}: {p}" for p in xhtml_problems(f"text/{name}", text, lang)]
            ids = PARAGRAPH_ID.findall(text)
            dupes = sorted({i for i in ids if ids.count(i) > 1})
            need(not dupes, f"{where}: text/{name} repeats paragraph ids {dupes[:5]}")
            if ed.get("origin") == "scrollia" and ed.get("status") != "draft":
                source = original_text(conn, ws, merged, ed, name)
                need(source is None or PARAGRAPH_ID.findall(source) == ids,
                     f"{where}: text/{name} paragraph ids differ from the original edition's")
    return problems


def source_language(work: dict) -> str:
    return work.get("source_language") or work["original_language"]


def original_text(conn, ws: dict, merged: dict, ed: dict, name: str) -> str | None:
    """The same file in the work's source-language edition (working copy first,
    then the store): own translations keep its paragraphs one to one."""
    work = merged["work"].get(ed.get("work"), {})
    lang = source_language(work)
    for (kind, _), ent in ws.items():
        data = ent["data"]
        if kind == "edition" and data.get("work") == ed.get("work") and data.get("language") == lang \
                and data.get("status") != "retired":
            raw = ent["files"].get(f"text/{name}")
            return raw.decode("utf-8") if raw else None
    for rev in all_current(conn, "edition").values():
        data = rev["data"]
        if data.get("work") == ed.get("work") and data.get("language") == lang and data.get("status") != "retired":
            sha = rev["files"].get(f"text/{name}")
            return get_blob(sha).decode("utf-8") if sha else None
    return None


# --- Commands --------------------------------------------------------------------

def commit(conn, root: Path, message: str, author: str) -> list[str]:
    if not re.fullmatch(r"(human|agent):\S+", author):
        raise Invalid("--author must be human:<name> or agent:<model>")
    pending = changes(conn, root)
    if not pending:
        return []
    problems = validate(conn, root)
    if problems:
        raise Invalid("commit refused:\n  " + "\n  ".join(problems))
    stamp = now()
    done = []
    for kind, eid, ent, cur in pending:
        files = {rel: put_blob(data) for rel, data in ent["files"].items()}
        number = (cur["number"] if cur else 0) + 1
        conn.execute(
            "INSERT INTO revisions(kind, id, number, data, files, author, message, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (kind, eid, number, json.dumps(ent["data"], ensure_ascii=False), json.dumps(files), author, message, stamp))
        done.append(f"{kind} {eid} r{number}")
    conn.commit()
    return done


def diff(conn, root: Path) -> str:
    out = []
    for kind, eid, ent, cur in changes(conn, root):
        old_json = dump(cur["data"]).splitlines(True) if cur else []
        out += difflib.unified_diff(old_json, dump(ent["data"]).splitlines(True),
                                    f"{kind} {eid} (r{cur['number'] if cur else 0})", f"{kind} {eid} (workspace)")
        old_files = cur["files"] if cur else {}
        for rel in sorted(set(old_files) | set(ent["files"])):
            new = ent["files"].get(rel)
            if old_files.get(rel) == (hashlib.sha256(new).hexdigest() if new is not None else None):
                continue
            a = get_blob(old_files[rel]).decode("utf-8", "replace").splitlines(True) if rel in old_files else []
            b = new.decode("utf-8", "replace").splitlines(True) if new is not None else []
            out += difflib.unified_diff(a, b, f"{kind} {eid}/{rel}", f"{kind} {eid}/{rel} (workspace)")
    return "".join(out)


def add_asset(conn, path: Path, meta: dict) -> str:
    data = path.read_bytes()
    sha = put_blob(data)
    media = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".svg": "image/svg+xml"}
    meta = {"media_type": media.get(path.suffix.lower(), "application/octet-stream"), "bytes": len(data), **meta}
    conn.execute("INSERT OR REPLACE INTO assets(sha256, data) VALUES (?, ?)", (sha, json.dumps(meta, ensure_ascii=False)))
    conn.commit()
    return sha


def register_id(conn, kind: str, eid: int, ref: str, note: str | None = None) -> None:
    row = conn.execute("SELECT ref FROM ids WHERE kind = ? AND id = ?", (kind, eid)).fetchone()
    if row and row["ref"] != ref:
        raise Invalid(f"{kind} id {eid} already assigned to {row['ref']}")
    conn.execute("INSERT OR IGNORE INTO ids(id, kind, ref, assigned_at, note) VALUES (?,?,?,?,?)",
                 (eid, kind, ref, now(), note))
    conn.commit()


def new_id(conn, kind: str, ref: str) -> int:
    top = conn.execute("SELECT MAX(id) FROM ids WHERE id >= ?", (FIRST_OWN_ID,)).fetchone()[0]
    eid = (top or FIRST_OWN_ID) + 1
    register_id(conn, kind, eid, ref)
    return eid


def log_lines(conn, slug: str) -> list[str]:
    eids = [e["id"] for e in all_current(conn, "edition").values() if e["data"]["work"] == slug]
    rows = conn.execute(
        f"SELECT * FROM revisions WHERE (kind = 'work' AND id = ?) OR (kind = 'edition' AND id IN "
        f"({','.join('?' * len(eids))})) ORDER BY created_at, kind, id, number", (slug, *eids)).fetchall()
    return [f"{r['created_at']}  {r['kind']} {r['id']} r{r['number']}  {r['author']}  {r['message']}" for r in rows]


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("checkout", help="write a work's current revision to the working copy")
    p.add_argument("work")
    p.add_argument("--force", action="store_true")
    sub.add_parser("status", help="entities in the working copy that differ from the store")
    sub.add_parser("diff", help="unified diff of the working copy against the store")
    p = sub.add_parser("commit", help="validate the working copy and store new revisions")
    p.add_argument("-m", "--message", required=True)
    p.add_argument("--author", required=True, help="human:<name> or agent:<model>")
    p = sub.add_parser("log", help="revision history of a work and its editions")
    p.add_argument("work")
    p = sub.add_parser("add-asset", help="store an image and its provenance; prints its sha256")
    p.add_argument("file", type=Path)
    p.add_argument("--kind", required=True)
    p.add_argument("--license", required=True)
    p.add_argument("--creator")
    p.add_argument("--source")
    p.add_argument("--derived-from")
    p.add_argument("--generated", help="JSON: tool, prompt, date (AI-generated images)")
    p = sub.add_parser("new-id", help="assign the next own id (>= 1,000,000)")
    p.add_argument("kind", choices=["work", "edition"])
    p.add_argument("ref")
    args = ap.parse_args(argv)
    conn = connect()
    try:
        if args.cmd == "checkout":
            for path in checkout(conn, args.work, WORKSPACE, args.force):
                print(path.relative_to(WORKSPACE.parent))
        elif args.cmd == "status":
            pending = changes(conn, WORKSPACE)
            print("\n".join(f"{'modified' if cur else 'new'}: {kind} {eid}" for kind, eid, _, cur in pending)
                  or "nothing to commit")
        elif args.cmd == "diff":
            sys.stdout.write(diff(conn, WORKSPACE))
        elif args.cmd == "commit":
            print("\n".join(commit(conn, WORKSPACE, args.message, args.author)) or "nothing to commit")
        elif args.cmd == "log":
            print("\n".join(log_lines(conn, args.work)))
        elif args.cmd == "add-asset":
            meta = {k: v for k, v in {"kind": args.kind, "license": args.license, "creator": args.creator,
                                      "source": args.source, "derived_from": args.derived_from,
                                      "generated": json.loads(args.generated) if args.generated else None}.items() if v}
            print(add_asset(conn, args.file, meta))
        elif args.cmd == "new-id":
            print(new_id(conn, args.kind, args.ref))
    except Invalid as e:
        sys.exit(f"content: {e}")


if __name__ == "__main__":
    main()
