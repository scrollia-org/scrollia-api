import unittest
from pathlib import Path

from main import clip_text, share_description, share_page


WEB_DIR = Path(__file__).resolve().parents[2] / "scrollia-web"


class ShareMetadataTest(unittest.TestCase):
    def test_canonical_url_does_not_include_language(self):
        record = {
            "id": 46,
            "title": "A Christmas Carol",
            "titles": {"en": "A Christmas Carol", "es": "Cuento de Navidad"},
            "author": "Charles Dickens",
            "editions": [{"language": "en"}],
            "descriptions": [],
        }
        page = share_page(record, "es")
        self.assertIn('<html lang="es">', page)
        self.assertIn('<link rel="canonical" href="https://scrollia.org/book.html?id=46">', page)
        self.assertIn('<meta property="og:url" content="https://scrollia.org/book.html?id=46">', page)
        self.assertNotIn("book.html?id=46&lang=es", page)


    def test_other_titles_are_named(self):
        record = {"id": 57303, "title": "La Divina Comedia", "author": "Dante Alighieri", "wikidata": "Q40185",
                  "titles": {"es": "La Divina Comedia", "it": "La Divina Commedia"}, "descriptions": [],
                  "editions": [{"language": "es", "title": "La Divina Comedia"},
                               {"language": "it", "title": "La Divina Commedia"}]}
        page = share_page(record, None)
        self.assertIn('"alternateName": ["La Divina Commedia"]', page)
        self.assertIn('"sameAs": "https://www.wikidata.org/wiki/Q40185"', page)
        self.assertIn('<li lang="it">La Divina Commedia (it)</li>', page)


class DescriptionTest(unittest.TestCase):
    def test_it_opens_with_what_the_page_offers(self):
        text = share_description("Pinocchio", "Carlo Collodi", "Un falegname trova un pezzo di legno.", "it")
        self.assertEqual(text, "Leggi gratis Pinocchio, di Carlo Collodi, online o scarica l’EPUB. "
                               "Un falegname trova un pezzo di legno.")

    def test_without_author_or_synopsis(self):
        self.assertEqual(share_description("Beowulf", "", "", "en"), "Beowulf, free on Scrollia.")

    def test_clip_between_words(self):
        self.assertEqual(clip_text("one two three four", 12), "one two…")
        self.assertEqual(clip_text("one two", 12), "one two")
        self.assertEqual(len(clip_text("爱" * 300)), 200)


class StaticMetadataTest(unittest.TestCase):
    def test_public_pages_have_one_canonical_url(self):
        expected = {
            "index.html": "https://scrollia.org/",
            "catalog.html": "https://scrollia.org/catalog.html",
            "privacy/index.html": "https://scrollia.org/privacy/",
            "faq/index.html": "https://scrollia.org/faq/",
            "support/index.html": "https://scrollia.org/support/",
        }
        for relative, url in expected.items():
            with self.subTest(page=relative):
                page = Path(WEB_DIR, relative).read_text(encoding="utf-8")
                self.assertEqual(page.count('<link rel="canonical"'), 1)
                self.assertIn(f'<link rel="canonical" href="{url}">', page)
                self.assertIn(f'<meta property="og:url" content="{url}">', page)


if __name__ == "__main__":
    unittest.main()
