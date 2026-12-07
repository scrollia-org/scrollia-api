"""Run the whole pipeline in order. Every stage is resumable, so this is safe to
re-run; pass --from-scratch to rebuild scrollia.db from the on-disk caches
(no network needed for anything already fetched). A from-scratch rebuild
re-ingests the ids the old database had ingested, plus any ingest args given.

Usage (from repos/scrollia-api):
  python3 -m pipeline.run [--from-scratch] [ingest args...]
  e.g. python3 -m pipeline.run --poc
       python3 -m pipeline.run --skip-ingest
       python3 -m pipeline.run --from-scratch
"""
from __future__ import annotations

import sqlite3
import sys

from . import build, curate, dedup, enrich, ingest, normalize
from .common import DB_PATH


def ingested_ids() -> list[int]:
    if not DB_PATH.exists():
        return []
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    try:
        return [r[0] for r in conn.execute("SELECT gutenberg_id FROM ingested ORDER BY 1")]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def main() -> None:
    args = sys.argv[1:]
    skip_ingest = "--skip-ingest" in args
    if skip_ingest:
        args.remove("--skip-ingest")
    if "--from-scratch" in args:
        args.remove("--from-scratch")
        if skip_ingest:
            raise SystemExit("--from-scratch rebuilds from ingest; drop --skip-ingest")
        previous = ingested_ids()
        if not previous and not args:
            raise SystemExit("--from-scratch: no ingested ids to rebuild; pass ingest args")
        for suffix in ("", "-wal", "-shm"):
            path = DB_PATH.with_name(DB_PATH.name + suffix)
            if path.exists():
                path.unlink()
        if previous:
            ingest.main(["--ids", ",".join(map(str, previous))])
    if not skip_ingest and args:
        ingest.main(args)
    build.build_all()
    normalize.main([])
    dedup.main()
    enrich.main([])
    curate.main(["apply"])


if __name__ == "__main__":
    main()
