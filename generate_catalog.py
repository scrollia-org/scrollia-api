"""Generate editions.json for the Scrollia API.

Fetches metadata from Gutendex for the curated list of Gutenberg book IDs
below (20 English + 20 Spanish public-domain classics), keeps the JSON shape
the Android app consumes (Gutendex-compatible BookSet entries) and rewrites
the two formats the app actually uses:

  - "application/epub+zip" -> https://api.scrollia.org/download/{id}.epub
  - "image/jpeg"           -> https://api.scrollia.org/covers/{id}.jpg

Each Gutenberg id is an EDITION; run build_works.py afterwards to group
editions into works and produce the catalog.json the API serves.

Usage:  python3 generate_catalog.py   (writes editions.json next to this file)
"""
import json
import time
import urllib.request
from pathlib import Path

BASE = "https://api.scrollia.org"
GUTENDEX = "https://gutendex.com/books/"

BOOK_IDS_EN = [
    1342,   # Pride and Prejudice — Jane Austen
    2701,   # Moby Dick — Herman Melville
    84,     # Frankenstein — Mary Shelley
    11,     # Alice's Adventures in Wonderland — Lewis Carroll
    1661,   # The Adventures of Sherlock Holmes — Arthur Conan Doyle
    1513,   # Romeo and Juliet — William Shakespeare
    345,    # Dracula — Bram Stoker
    43,     # Dr. Jekyll and Mr. Hyde — Robert Louis Stevenson
    2641,   # A Room with a View — E. M. Forster
    145,    # Middlemarch — George Eliot
    1727,   # The Odyssey — Homer
    67979,  # The Blue Castle — L. M. Montgomery
    2554,   # Crime and Punishment — Fyodor Dostoyevsky
    1260,   # Jane Eyre — Charlotte Brontë
    37106,  # Little Women — Louisa May Alcott
    174,    # The Picture of Dorian Gray — Oscar Wilde
    1184,   # The Count of Monte Cristo — Alexandre Dumas
    98,     # A Tale of Two Cities — Charles Dickens
    64317,  # The Great Gatsby — F. Scott Fitzgerald
    2680,   # Meditations — Marcus Aurelius
]

BOOK_IDS_ES = [
    2000,   # Don Quijote — Miguel de Cervantes
    61851,  # El crimen y el castigo — Fyodor Dostoyevsky
    78052,  # Andanzas y visiones españolas — Miguel de Unamuno
    49836,  # Niebla — Miguel de Unamuno
    55514,  # Cuentos de amor — Emilia Pardo Bazán
    58221,  # La Odisea — Homero
    57654,  # La Ilíada — Homero
    57303,  # La Divina Comedia — Dante Alighieri
    320,    # Lazarillo de Tormes — Anónimo
    16625,  # Libro de Buen Amor — Juan Ruiz, Arcipreste de Hita
    17013,  # Fortunata y Jacinta — Benito Pérez Galdós
    17340,  # Marianela — Benito Pérez Galdós
    17073,  # La Regenta — Leopoldo Alas «Clarín»
    21282,  # Tradiciones peruanas — Ricardo Palma
    13507,  # Cuentos de Amor de Locura y de Muerte — Horacio Quiroga
    45438,  # La isla del tesoro — Robert Louis Stevenson
    9980,   # Platero y yo — Juan Ramón Jiménez
    1619,   # La Celestina — Fernando de Rojas
    60198,  # Fuente Ovejuna — Lope de Vega
    60464,  # El árbol de la ciencia — Pío Baroja
]

FIELDS = (
    "id", "title", "authors", "translators", "subjects", "bookshelves",
    "languages", "copyright", "media_type", "download_count",
)


def fetch(ids: list[int]) -> list[dict]:
    # The bulk ?ids= endpoint is extremely slow; per-book endpoints are fast.
    # Sequential with a short pause to stay polite with Gutendex.
    out = []
    for i in ids:
        req = urllib.request.Request(
            f"{GUTENDEX}{i}/",
            headers={"User-Agent": "scrollia-catalog-generator/1.0"},
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            out.append(json.load(r))
        time.sleep(1)
    return out


def main() -> None:
    books = []
    for ids in (BOOK_IDS_EN, BOOK_IDS_ES):
        for b in fetch(ids):
            entry = {k: b[k] for k in FIELDS}
            entry["formats"] = {
                "application/epub+zip": f"{BASE}/download/{b['id']}.epub",
                "image/jpeg": f"{BASE}/covers/{b['id']}.jpg",
            }
            books.append(entry)
        time.sleep(1.5)

    books.sort(key=lambda b: (b["languages"][0], -b["download_count"]))
    out = Path(__file__).parent / "editions.json"
    out.write_text(
        json.dumps(books, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"wrote {out} with {len(books)} books")
    missing = set(BOOK_IDS_EN + BOOK_IDS_ES) - {b["id"] for b in books}
    if missing:
        print(f"WARNING: ids not returned by Gutendex: {sorted(missing)}")


if __name__ == "__main__":
    main()
