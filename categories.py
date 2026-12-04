"""Category list shared with the Android app, and book-count computation.

The app (BookCategories.kt) sends the raw category string as the `topic`
query param of /books, which matches it as a case-insensitive substring
against subjects + bookshelves. /categories uses the exact same rule, so a
category with count > 0 always yields books via /books?topic=... and a
category with count == 0 never does.
"""

CATEGORIES = [
    "animal",
    "children",
    "classics",
    "countries",
    "crime",
    "education",
    "fiction",
    "geography",
    "history",
    "literature",
    "law",
    "music",
    "periodicals",
    "psychology",
    "philosophy",
    "religion",
    "romance",
    "science",
]


def book_matches_topic(book: dict, topic: str) -> bool:
    t = topic.lower()
    return any(t in s.lower() for s in book["subjects"] + book["bookshelves"])


def category_counts(books: list) -> list[dict]:
    return [
        {
            "category": cat,
            "count": sum(1 for b in books if book_matches_topic(b, cat)),
        }
        for cat in CATEGORIES
    ]
