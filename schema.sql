-- The catalog the API reads (scrollia.db). Build one with your own books, put
-- books/ and covers/ beside it and the API serves it: see README.md, "Catalog".
-- Extra tables and columns are ignored. Dates are YYYY-MM-DD.

-- One row per work: what /books lists.
CREATE TABLE works (
    id INTEGER PRIMARY KEY,               -- stable: it is in the public URLs
    canonical_title TEXT NOT NULL,
    canonical_author TEXT,                -- "Last, First"
    canonical_author_display TEXT,        -- "First Last"
    year INTEGER,
    genre TEXT,
    qid TEXT,                             -- Wikidata item
    description TEXT,
    description_lang TEXT,
    description_source TEXT,              -- attribution line
    description_url TEXT,
    cover_path TEXT,                      -- relative to this file, e.g. covers/work/1.jpg
    page_count INTEGER,
    download_count INTEGER NOT NULL DEFAULT 0,  -- popularity, for sorting
    primary_edition_id INTEGER,
    whitelisted INTEGER NOT NULL DEFAULT 0,     -- 1 = may be served
    added TEXT                            -- date it entered the catalog
);

-- One row per edition (a text in one language): what /download serves.
CREATE TABLE editions (
    id INTEGER PRIMARY KEY,               -- stable: apps store it
    work_id INTEGER,
    source TEXT NOT NULL,                 -- gutenberg | standardebooks | scrollia
    source_url TEXT NOT NULL,
    title TEXT NOT NULL,
    subtitle TEXT,
    raw_title TEXT,                       -- title exactly as the source has it
    authors_json TEXT NOT NULL,           -- [{name, display, birth_year, death_year}]
    translators_json TEXT NOT NULL,       -- same shape
    language TEXT NOT NULL,               -- ISO 639-1
    languages_json TEXT NOT NULL,         -- ["es"]
    subjects_json TEXT NOT NULL,          -- ["Fantasy fiction", …]; the app's categories match these
    bookshelves_json TEXT NOT NULL,
    copyright INTEGER,
    media_type TEXT,                      -- Text
    download_count INTEGER NOT NULL DEFAULT 0,
    epub_path TEXT,                       -- relative to this file, e.g. books/1.epub
    cover_path TEXT,
    verified INTEGER NOT NULL DEFAULT 0,  -- 1 = the files were checked; only these are served
    page_count INTEGER,
    origin TEXT,                          -- historical | scrollia
    process TEXT,                         -- own translations: human | ai-assisted | ai
    human_reviewed INTEGER,
    status TEXT,                          -- published | editorial
    revision INTEGER,
    universal_since TEXT,                 -- free in every country from this date
    available_since_json TEXT             -- {"US": "1985-01-01", …}; a country not listed needs universal_since
);

-- Synopsis per work and language.
CREATE TABLE descriptions (
    work_id INTEGER NOT NULL,
    lang TEXT NOT NULL,
    text TEXT NOT NULL,
    source_url TEXT NOT NULL,             -- '' for an own synopsis
    license TEXT NOT NULL,
    origin TEXT NOT NULL DEFAULT 'wikipedia',  -- wikipedia | scrollia
    process TEXT,
    human_reviewed INTEGER,
    PRIMARY KEY (work_id, lang)
);

-- Work title per interface language.
CREATE TABLE work_titles (
    work_id INTEGER NOT NULL,
    lang TEXT NOT NULL,
    title TEXT NOT NULL,
    PRIMARY KEY (work_id, lang)
);

-- The API reads works and editions only through these two views.
CREATE VIEW catalog_works AS
    SELECT * FROM works w
    WHERE w.whitelisted = 1
      AND w.cover_path IS NOT NULL
      AND EXISTS (SELECT 1 FROM editions e WHERE e.work_id = w.id AND e.verified = 1);

CREATE VIEW catalog_editions AS
    SELECT e.* FROM editions e
    JOIN catalog_works w ON e.work_id = w.id
    WHERE e.verified = 1;
