"""Write repos/scrollia-web/sitemap.xml from the served catalog.

Run before every production deploy so crawlers see every work page:

    python3 sitemap.py

Reads catalog_works from scrollia.db (same set GET /books serves). The web
repo also has tools/sitemap.mjs for regenerating against a live API when the
DB is not at hand.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
from datetime import date
from pathlib import Path
from xml.sax.saxutils import escape

API_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("SCROLLIA_DB", API_DIR / "scrollia.db"))
WEB_DIR = API_DIR.parent / "scrollia-web"
SITE = "https://scrollia.org"


def work_ids(db: Path = DB_PATH) -> list[int]:
    conn = sqlite3.connect(db)
    try:
        rows = conn.execute("SELECT id FROM catalog_works ORDER BY id").fetchall()
    finally:
        conn.close()
    return [int(r[0]) for r in rows]


def render(ids: list[int], *, site: str = SITE, today: str | None = None) -> str:
    today = today or date.today().isoformat()
    site = site.rstrip("/")

    def entry(loc: str, changefreq: str, priority: str) -> str:
        return (
            "  <url>\n"
            f"    <loc>{escape(loc)}</loc>\n"
            f"    <lastmod>{today}</lastmod>\n"
            f"    <changefreq>{changefreq}</changefreq>\n"
            f"    <priority>{priority}</priority>\n"
            "  </url>"
        )

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
        entry(f"{site}/", "weekly", "1.0"),
        entry(f"{site}/catalog.html", "daily", "0.9"),
        entry(f"{site}/faq/", "monthly", "0.5"),
        entry(f"{site}/support/", "monthly", "0.4"),
        entry(f"{site}/privacy/", "monthly", "0.3"),
        entry(f"{site}/rules/", "monthly", "0.3"),
        entry(f"{site}/llms.txt", "monthly", "0.2"),
    ]
    parts += [entry(f"{site}/book.html?id={i}", "weekly", "0.8") for i in ids]
    parts.append("</urlset>")
    parts.append("")
    return "\n".join(parts)


def write_sitemap(
    out: Path | None = None,
    *,
    db: Path = DB_PATH,
    site: str = SITE,
) -> tuple[Path, int]:
    ids = work_ids(db)
    path = out or (WEB_DIR / "sitemap.xml")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(ids, site=site), encoding="utf-8")
    return path, len(ids)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db", type=Path, default=DB_PATH, help="scrollia.db path")
    p.add_argument("--out", type=Path, default=None, help="sitemap.xml path")
    p.add_argument("--site", default=SITE, help="public site origin")
    args = p.parse_args(argv)
    path, n = write_sitemap(args.out, db=args.db, site=args.site)
    print(f"Wrote {path} ({n} works)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
