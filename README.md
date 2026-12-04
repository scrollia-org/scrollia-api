# Scrollia API

The public API and editorial pipeline behind [Scrollia](https://scrollia.org), a free, multilingual library of public-domain classics.

The FastAPI service powers Scrollia Web and Scrollia Android. It groups source editions into works, serves EPUB files and covers, filters the catalog by language, genre, search and visitor country, and exposes anonymous aggregate reading counts.

## Features

- A read-only, CORS-enabled catalog compatible with the Gutendex response shape used by the Android app
- Work pages with multiple editions, languages, translators, synopses and rights metadata
- EPUB downloads with HTTP byte-range support for the web reader
- Country-aware access based on public-domain rules
- Catalog summaries, category counts, reading rankings and a verifiable catalog manifest
- A resumable content pipeline for ingestion, normalization, deduplication, enrichment and curation
- A versioned editorial store, deterministic EPUB builds and guided work onboarding
- Historical text imports from Project Gutenberg, Standard Ebooks, Wikisource, Liber Liber and Éditions en ligne de l’Imaginaire

## Requirements

- Python 3.11 or newer
- ImageMagick (`magick`) for generated covers
- SQLite for the catalog and reading-count databases
- The Python packages in `requirements.txt`

## Local development

```bash
git clone https://github.com/scrollia-org/scrollia-api.git
cd scrollia-api
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

`GET /health` is available immediately. Catalog endpoints require a `scrollia.db` built by the content pipeline. Book files, the database and editorial inputs are deliberately not included in this repository; without them, catalog requests return `503`.

For local web development, set `SCROLLIA_PUBLIC_BASE=http://127.0.0.1:8000` so EPUB and cover URLs point to the local service.

### Configuration

| Variable | Purpose | Default |
|---|---|---|
| `SCROLLIA_DB` | Path to the read-only catalog database | `scrollia.db` beside `main.py` |
| `SCROLLIA_STATS_DB` | Writable anonymous reading-count database | `stats.db` beside `main.py` |
| `SCROLLIA_PUBLIC_BASE` | Public origin used in EPUB and cover URLs | `https://api.scrollia.org` |
| `SCROLLIA_SITE_BASE` | Canonical Scrollia Web origin | `https://scrollia.org` |
| `SCROLLIA_COUNTRY` | Country override for local rights testing | Not set |
| `SCROLLIA_MIRROR_DIR` | Local Project Gutenberg mirror used by ingestion | The private workspace's `data/` directory |
| `SCROLLIA_FONT_DIR` | Directory with Fraunces SemiBold and Inter Medium for covers | The Android checkout's font directory |
| `SCROLLIA_ONLY_WORKS` | Comma-separated work ids for local review | All served works |
| `SCROLLIA_SHOW_DRAFTS` | Include non-public editorial editions in local builds | Not set |
| `SCROLLIA_LLM_CMD` | Command used by the optional local translation helper | Not set |

The API opens the catalog read-only and reloads its in-memory snapshot when the database or its WAL changes. Reading statistics contain only aggregate counts by edition and day: no reader identifiers, cookies or profiles.

## API endpoints

| Endpoint | Description |
|---|---|
| `GET /books` | Paginated works; supports `languages`, `search`, `ids`, `topic`, `sort`, `page` and `page_size` |
| `GET /categories` | Category counts, optionally scoped by language and search |
| `GET /works/{id}` | Complete work metadata and all served editions; accepts a work or edition id |
| `GET /works/{id}/cover.jpg` | The work's unique cover |
| `GET /covers/{id}.jpg` | Cover for a served edition |
| `GET /download/{id}.epub` | EPUB download with `Range` and exposed `Content-Range` |
| `GET /reads/{id}` | Anonymous opening beacon |
| `GET /extra-info` | Synopsis and estimated page count for an edition title |
| `GET /site` | Catalog totals, language counts, featured works and recent additions |
| `GET /share/book` | Metadata-rich HTML for link-preview crawlers |
| `GET /catalog/manifest.json` | Universal catalog manifest with file sizes and SHA-256 hashes |
| `GET /health` | Service health |

Only works and editions exposed by the `catalog_works` and `catalog_editions` SQLite views are public. Unknown or unavailable ids return `404`; editions not free in the visitor's country return `451` where applicable.

## Content pipeline

Each stage is re-runnable and caches expensive network or rendering work:

```text
ingest → build → normalize → dedup → enrich → curate → SQLite catalog views
```

Common commands:

```bash
python3 -m pipeline.ingest --ids 1342,2701
python3 -m pipeline.ingest --popular 200 --languages es
python3 -m pipeline.build
python3 -m pipeline.normalize
python3 -m pipeline.dedup
python3 -m pipeline.enrich
python3 -m pipeline.curate apply
python3 -m pipeline.run --skip-ingest
python3 -m pipeline.run --from-scratch
```

The editorial store keeps append-only revisions and content-addressed blobs in `content/`. Works are edited in `workspace/` and committed to that store with:

```bash
python3 -m pipeline.content checkout WORK
python3 -m pipeline.content diff
python3 -m pipeline.content commit -m "Describe the edit" --author human:name
python3 -m pipeline.verify WORK
```

Guided onboarding covers source research, rights checks, historical editions, chapter titles, synopses, cover art and publication:

```bash
python3 -m pipeline.onboard survey GUTENBERG_ID
python3 -m pipeline.onboard import GUTENBERG_ID
python3 -m pipeline.onboard next WORK
python3 -m pipeline.onboard check WORK
python3 -m pipeline.onboard publish WORK LANGUAGE
```

Network access is sequential and cached. Do not remove the polite request pauses or parallelize downloads.

## What is not in git

Git contains source code, deployment configuration and project documentation only. It does not contain:

- Book texts, EPUB files, covers or illustrations
- Work, edition, person or translation metadata
- The editorial content store or working copies
- Catalog inputs, curation lists, overrides or generated reports
- SQLite databases, caches, virtual environments or logs

These files are ignored so a public source repository cannot accidentally publish the local corpus or editorial state. The content store and working data require their own backups.

## Production configuration

`nginx-api.conf` and `scrollia-api.service` document the production reverse proxy, rate limits and uvicorn service. The private Scrollia workspace deploys the source and generated catalog separately; generated book artifacts are never committed.

## License

The API and pipeline are licensed under the [MIT License](LICENSE).

```text
Copyright (c) 2026 Oscar A. Virguez
```

Book texts, edition metadata and cover artwork are not part of this repository and retain their own rights and licenses. Scrollia's own contributions to served content are marked in the catalog and edition metadata where applicable.
