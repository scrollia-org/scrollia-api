"""Verify mirrored files for every edition in editions.json.

Checks each books/{id}.epub is a valid ZIP containing an OPF package
document, and each covers/{id}.jpg has JPEG magic bytes. Exits non-zero
and lists every offending file if anything is broken — a broken file means
the book should be dropped from the curated list (fewer good books beat
broken ones).

Usage:  python3 verify_files.py   (run next to books/ and covers/)
"""
import json
import sys
import zipfile
from pathlib import Path

BASE_DIR = Path(__file__).parent


def epub_ok(path: Path) -> bool:
    if not path.is_file() or not zipfile.is_zipfile(path):
        return False
    with zipfile.ZipFile(path) as zf:
        if zf.testzip() is not None:
            return False
        return any(n.lower().endswith(".opf") for n in zf.namelist())


def cover_ok(path: Path) -> bool:
    if not path.is_file():
        return False
    with open(path, "rb") as f:
        return f.read(3) == b"\xff\xd8\xff"


def main() -> int:
    editions = json.loads((BASE_DIR / "editions.json").read_text(encoding="utf-8"))
    failures = []
    for e in editions:
        eid = e["id"]
        if not epub_ok(BASE_DIR / "books" / f"{eid}.epub"):
            failures.append(f"books/{eid}.epub ({e['title']})")
        if not cover_ok(BASE_DIR / "covers" / f"{eid}.jpg"):
            failures.append(f"covers/{eid}.jpg ({e['title']})")
    if failures:
        print("BROKEN FILES:")
        for f in failures:
            print(f"  {f}")
        return 1
    print(f"ALL OK: {len(editions)} editions verified "
          f"(epub = valid zip with OPF, cover = valid JPEG)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
