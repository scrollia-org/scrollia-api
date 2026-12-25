"""A catalog made only from schema.sql is enough to run the API."""
import os
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import main
from geo import edition_free_in_country

SCHEMA = (Path(__file__).resolve().parents[1] / "schema.sql").read_text(encoding="utf-8")


class OwnCatalogTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name).resolve()
        for name in ("books/1.epub", "covers/1.jpg"):
            path = self.data / name
            path.parent.mkdir()
            path.write_bytes(b"x")
        conn = sqlite3.connect(self.data / "scrollia.db")
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO works (id, canonical_title, canonical_author, cover_path, whitelisted, "
                     "primary_edition_id) VALUES (1, 'Niebla', 'Unamuno, Miguel de', 'covers/1.jpg', 1, 10)")
        conn.execute("INSERT INTO editions (id, work_id, source, source_url, title, authors_json, translators_json, "
                     "language, languages_json, subjects_json, bookshelves_json, epub_path, verified, "
                     "universal_since) VALUES (10, 1, 'gutenberg', '', 'Niebla', "
                     "'[{\"name\": \"Unamuno, Miguel de\"}]', '[]', 'es', '[\"es\"]', '[\"Fiction\"]', '[]', "
                     "'books/1.epub', 1, '2000-01-01')")
        conn.commit()
        conn.close()
        patch = mock.patch.object(main, "DATA_DIR", self.data)
        patch.start()
        self.addCleanup(patch.stop)

    def test_it_loads_and_finds_its_files(self):
        catalog = main.load_catalog(self.data / "scrollia.db")
        self.assertEqual([w["title"] for w in catalog.works], ["Niebla"])
        self.assertEqual(catalog.work_covers[1], "covers/1.jpg")
        self.assertEqual(main._served_file(catalog.editions[10]["epub_path"]), self.data / "books/1.epub")

    def test_work_records_do_not_publish_server_paths(self):
        record = main.load_catalog(self.data / "scrollia.db").records[1]
        [edition] = main.record_for_country(record, "ES")["editions"]
        self.assertNotIn("cover_path", edition)
        self.assertIn("/covers/10.jpg", edition["formats"]["image/jpeg"])

    def test_files_outside_the_catalog_folder_are_never_served(self):
        self.assertIsNone(main._served_file("../../etc/passwd"))
        self.assertIsNone(main._served_file("/etc/passwd"))


class CountryTest(unittest.TestCase):
    def test_unlisted_and_unknown_countries_need_a_universal_edition(self):
        only_us = {"universal_since": "2999-01-01", "available_since_json": '{"US": "1985-01-01"}'}
        free = {c: edition_free_in_country(only_us, c) for c in ("US", "us", "ES", "XX", "T1", "")}
        self.assertEqual(free, {"US": True, "us": True, "ES": False, "XX": False, "T1": False, "": False})

    def test_rights_start_on_the_utc_day_in_any_server_time_zone(self):
        self.addCleanup(time.tzset)
        # One of these zones is always on a different calendar day than UTC.
        for zone in ("Etc/GMT-14", "Etc/GMT+12"):
            with self.subTest(zone=zone), mock.patch.dict(os.environ, TZ=zone):
                time.tzset()
                today = datetime.now(timezone.utc).date()
                free = [edition_free_in_country({"universal_since": day.isoformat()}, "ES")
                        for day in (today, today + timedelta(days=1))]
                self.assertEqual(free, [True, False])


if __name__ == "__main__":
    unittest.main()
