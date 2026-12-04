"""Check that a running API serves a work as the workspace has it.

    python3 -m pipeline.verify SLUG [--api http://127.0.0.1:8000]

After pipeline.run, for every published edition of the work in the workspace:
the API lists it with the same title, its EPUB answers a byte range (the web
reader reads it that way, AGENTS.md) and starts like a ZIP, its cover is a
JPEG, and the work has a synopsis in that language. Read-only; talks only to
the local API.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

from . import content


def fetch(url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    """(status, headers with lower-case names, body)."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, b""


def verify(slug: str, api: str) -> list[str]:
    work_dir = content.WORKSPACE / "works" / slug
    work = json.loads((work_dir / "work.json").read_text(encoding="utf-8"))
    status, _, body = fetch(f"{api}/works/{work['id']}")
    if status != 200:
        return [f"GET /works/{work['id']} → {status} (is the API running with this work? SCROLLIA_ONLY_WORKS)"]
    served = {e["id"]: e for e in json.loads(body)["editions"]}
    synopsis = {d["lang"] for d in json.loads(body).get("descriptions") or []}
    problems = []
    for path in sorted(work_dir.glob("*/edition.json")):
        ed = json.loads(path.read_text(encoding="utf-8"))
        if ed.get("status") != "published":
            continue
        lang, eid = ed["language"], ed["id"]
        got = served.get(eid)
        if not got:
            problems.append(f"{lang}: edition {eid} not served")
            continue
        if got["title"] != ed["title"] and got.get("full_title") != ed["title"]:
            problems.append(f"{lang}: title {got['title']!r}, workspace has {ed['title']!r}")
        epub = got["formats"].get("application/epub+zip")
        code, headers, data = fetch(epub, {"Range": "bytes=0-3"}) if epub else (0, {}, b"")
        if code != 206 or not headers.get("content-range") or data != b"PK\x03\x04":
            problems.append(f"{lang}: EPUB range request → {code}, {headers.get('content-range')}, {data[:4]!r}")
        cover = got["formats"].get("image/jpeg")
        code, _, data = fetch(cover) if cover else (0, {}, b"")
        if code != 200 or not data.startswith(b"\xff\xd8"):
            problems.append(f"{lang}: cover → {code}")
        if lang not in synopsis:
            problems.append(f"{lang}: no synopsis served")
        print(f"  {lang}: edition {eid} {got['title']!r} — {'ok' if not any(p.startswith(lang + ':') for p in problems) else 'FAIL'}")
    return problems


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("slug")
    ap.add_argument("--api", default="http://127.0.0.1:8000")
    args = ap.parse_args(argv)
    print(args.slug)
    problems = verify(args.slug, args.api.rstrip("/"))
    for p in problems:
        print(f"  ERROR {p}")
    print("  served as in the workspace" if not problems else f"  {len(problems)} problems")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
