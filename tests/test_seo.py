import unittest
from pathlib import Path

from main import share_page
from pipeline.common import API_DIR


WEB_DIR = API_DIR.parent / "scrollia-web"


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
