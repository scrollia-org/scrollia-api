"""Optional accounts: sign-in, books, comments, and what must never leak."""
import contextlib
import io
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

import accounts
import main
import ratings


def request(token: str | None = None) -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({"type": "http", "method": "GET", "path": "/", "query_string": b"", "headers": headers,
                    "client": ("127.0.0.1", 1)})


class AccountsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "community.db"
        self.mail = {}
        for patch in (
            mock.patch.object(ratings, "COMMUNITY_PATH", self.path),
            mock.patch.object(ratings, "_ready", False),
            mock.patch.object(accounts, "send_code", lambda email, code, lang: self.mail.update({email: code})),
            mock.patch.dict("os.environ", {"SCROLLIA_ACCOUNTS_CONSOLE": "1"}),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        accounts.init()

    def sign_in(self, email="ana@example.org", name=None) -> tuple[str, int]:
        challenge = accounts.request_code(email)
        token = accounts.open_session(challenge, self.mail[email.strip().lower()])
        account_id = accounts.account_for(token)["id"]
        if name:
            accounts.set_name(account_id, name)
        return token, account_id

    def refused(self, status, reason, call, *args):
        with self.assertRaises(accounts.Refused) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    def wrong(self, email):
        return "000000" if self.mail[email] != "000000" else "111111"

    # --- sign-in ---

    def test_the_same_address_always_finds_the_same_account(self):
        first, first_id = self.sign_in("Ana@Example.org ")
        second, second_id = self.sign_in("ana@example.org")
        self.assertEqual(first_id, second_id)
        self.assertNotEqual(first, second)

    def test_a_code_works_once(self):
        challenge = accounts.request_code("ana@example.org")
        accounts.open_session(challenge, self.mail["ana@example.org"])
        self.refused(401, "code", accounts.open_session, challenge, self.mail["ana@example.org"])

    def test_guessing_stops_after_a_few_attempts(self):
        challenge = accounts.request_code("ana@example.org")
        for _ in range(accounts.CODE_ATTEMPTS):
            self.refused(401, "code", accounts.open_session, challenge, self.wrong("ana@example.org"))
        self.refused(401, "code", accounts.open_session, challenge, self.mail["ana@example.org"])

    def test_a_code_expires(self):
        challenge = accounts.request_code("ana@example.org")
        later = accounts.time.time() + accounts.CODE_MINUTES * 60 + 1
        with mock.patch.object(accounts.time, "time", return_value=later):
            self.refused(401, "code", accounts.open_session, challenge, self.mail["ana@example.org"])

    def test_a_code_needs_the_browser_that_asked_for_it(self):
        accounts.request_code("ana@example.org")
        self.refused(401, "code", accounts.open_session, "x" * 43, self.mail["ana@example.org"])

    def test_someone_elses_request_does_not_spoil_a_code(self):
        challenge = accounts.request_code("ana@example.org")
        code = self.mail["ana@example.org"]
        accounts.request_code("ana@example.org")
        self.assertTrue(accounts.open_session(challenge, code))

    def test_codes_per_address_and_overall_are_limited(self):
        for _ in range(accounts.CODES_PER_HOUR):
            accounts.request_code("ana@example.org")
        self.refused(429, "too-many-codes", accounts.request_code, "ana@example.org")
        accounts.request_code("eva@example.org")
        with mock.patch.object(accounts, "CODES_PER_HOUR_ALL", 6):
            self.refused(429, "too-many-codes", accounts.request_code, "luz@example.org")

    def test_addresses_that_could_inject_headers_are_refused(self):
        for email in ("ana", "a@b", "a@b.org\nBcc: c@d.org", "a b@c.org", "a@b..org", "ñ@b.org", "x" * 65 + "@b.org"):
            with self.subTest(email=email):
                self.refused(422, "email", accounts.request_code, email)

    def test_without_mail_accounts_are_off(self):
        with mock.patch.dict("os.environ", {"SCROLLIA_ACCOUNTS_CONSOLE": ""}):
            self.refused(503, "accounts-off", accounts.request_code, "ana@example.org")

    def test_every_language_of_the_web_has_its_message(self):
        self.assertEqual(set(accounts.MAIL), {"es", "en", "fr", "de", "pt", "it", "zh"})
        for subject, body in accounts.MAIL.values():
            self.assertIn("123456", subject.format(code="123456", minutes=10))
            self.assertIn("123456", body.format(code="123456", minutes=10))

    def test_sessions_end_by_signing_out_and_by_disuse(self):
        token, _ = self.sign_in()
        accounts.close_session(token)
        self.assertIsNone(accounts.account_for(token))
        token, _ = self.sign_in()
        later = accounts.time.time() + accounts.SESSION_DAYS * 86400 + 5
        with mock.patch.object(accounts.time, "time", return_value=later):
            self.assertIsNone(accounts.account_for(token))

    def test_the_database_holds_no_usable_secret(self):
        challenge = accounts.request_code("ana@example.org")
        code = self.mail["ana@example.org"]
        token = accounts.open_session(challenge, code)
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            dump = "\n".join(conn.iterdump())
        for secret in (challenge, token, f"'{code}'"):
            self.assertNotIn(secret, dump)

    # --- account ---

    def test_names_are_unique_however_they_are_written(self):
        self.sign_in(name="Ana  María")
        _, eva = self.sign_in("eva@example.org")
        for name in ("ana maría", "ＡＮＡ MARÍA", "Ana\u200e María"):
            with self.subTest(name=name):
                self.refused(409, "name-taken", accounts.set_name, eva, name)
        self.refused(409, "name-taken", accounts.set_name, eva, "Equipo Scrollia")
        for name in ("a", "x" * 41, "eva@example.org", "\u200e \n"):
            with self.subTest(name=name):
                self.refused(422, "name", accounts.set_name, eva, name)

    def test_deleting_the_account_leaves_nothing(self):
        token, ana = self.sign_in(name="Ana")
        accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.5, "at": 1000}])
        accounts.add_comment(1, ana, "Bravo")
        accounts.report_comment(accounts.comments(1)["comments"][0]["id"])
        accounts.delete_account(ana)
        self.assertIsNone(accounts.account_for(token))
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            for table in ("accounts", "sessions", "login_codes", "account_books", "comments", "comment_votes"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

    def test_export_has_everything_of_one_reader_only(self):
        _, ana = self.sign_in(name="Ana")
        _, eva = self.sign_in("eva@example.org", name="Eva")
        accounts.add_comment(1, ana, "Mío")
        accounts.add_comment(1, eva, "Suyo")
        accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.5, "at": 1000}])
        data = accounts.export(ana)
        self.assertEqual((data["email"], data["name"]), ("ana@example.org", "Ana"))
        self.assertEqual([c["text"] for c in data["comments"]], ["Mío"])
        self.assertEqual([b["edition"] for b in data["books"]], [10])

    # --- books ---

    def test_the_latest_reading_wins_on_any_device(self):
        _, ana = self.sign_in()
        book = {"edition": 10, "block": 3, "fraction": 0.2, "at": 2000}
        accounts.sync_books(ana, [book])
        accounts.sync_books(ana, [{**book, "block": 1, "at": 1000}])
        self.assertEqual(accounts.sync_books(ana, []), [book])
        newer = {**book, "block": 9, "fraction": 0.9, "at": 3000}
        self.assertEqual(accounts.sync_books(ana, [newer]), [newer])

    def test_a_fast_clock_does_not_win_for_ever(self):
        _, ana = self.sign_in()
        [book] = accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.2, "at": 10**14}])
        self.assertLessEqual(book["at"], accounts.time.time() * 1000)

    # --- comments ---

    def test_comments_are_public_and_never_show_the_address(self):
        _, ana = self.sign_in(name="Ana")
        accounts.add_comment(1, ana, "<b>Muy</b> bueno")
        page = accounts.comments(1)
        self.assertNotIn("example.org", str(page))
        self.assertEqual((page["count"], page["comments"][0]["name"], page["comments"][0]["mine"]), (1, "Ana", False))
        self.assertTrue(accounts.comments(1, ana)["comments"][0]["mine"])
        self.assertEqual(accounts.comments(2)["comments"], [])

    def test_a_comment_needs_a_name_and_some_text(self):
        _, ana = self.sign_in()
        self.refused(409, "name-missing", accounts.add_comment, 1, ana, "Hola")
        accounts.set_name(ana, "Ana")
        self.refused(422, "comment", accounts.add_comment, 1, ana, " \u202e\n ")
        self.refused(422, "comment", accounts.add_comment, 1, ana, "x" * (accounts.COMMENT_LENGTH + 1))
        accounts.add_comment(1, ana, "Uno\u202e\r\n\r\n\r\n\r\ndos 👩‍🏫")
        self.assertEqual(accounts.comments(1)["comments"][0]["text"], "Uno\n\ndos 👩‍🏫")

    def test_pages_go_from_newest_to_oldest_without_gaps(self):
        _, ana = self.sign_in(name="Ana")
        with mock.patch.object(accounts, "COMMENTS_PER_HOUR", 100), mock.patch.object(accounts, "PAGE_SIZE", 2):
            for n in range(5):
                accounts.add_comment(1, ana, str(n))
            seen, before = [], None
            while True:
                page = accounts.comments(1, before=before)
                seen += [c["text"] for c in page["comments"]]
                before = page["next"]
                if before is None:
                    break
        self.assertEqual(seen, ["4", "3", "2", "1", "0"])

    def test_comments_per_hour_are_limited(self):
        _, ana = self.sign_in(name="Ana")
        for _ in range(accounts.COMMENTS_PER_HOUR):
            accounts.add_comment(1, ana, "Hola")
        self.refused(429, "too-many-comments", accounts.add_comment, 1, ana, "Hola")

    def test_only_the_author_deletes_a_comment(self):
        _, ana = self.sign_in(name="Ana")
        _, eva = self.sign_in("eva@example.org", name="Eva")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        self.refused(404, "comment", accounts.delete_comment, comment, eva)
        accounts.delete_comment(comment, ana)
        self.assertEqual(accounts.comments(1)["count"], 0)

    def test_reported_comments_can_be_hidden_and_restored(self):
        _, ana = self.sign_in(name="Ana")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        accounts.report_comment(comment)
        accounts.report_comment(comment)
        self.assertEqual(accounts.reported()[0]["reports"], 2)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(accounts.main(["reports"]), 0)
            self.assertEqual(accounts.main(["hide", str(comment)]), 0)
        self.assertIn("2 report(s) · score 0\n    Hola", out.getvalue())
        self.assertEqual(accounts.comments(1), {"count": 0, "top": [], "comments": [], "next": None})
        self.refused(404, "comment", accounts.report_comment, comment)
        accounts.main(["restore", str(comment)])
        self.assertEqual(accounts.reported(), [])
        self.assertEqual(accounts.comments(1)["count"], 1)

    def voters(self, count: int) -> list[int]:
        return [self.sign_in(f"voter{n}@example.org")[1] for n in range(count)]

    def test_one_vote_per_reader_that_can_change_or_go(self):
        _, ana = self.sign_in(name="Ana")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        [eva] = self.voters(1)
        for value in (1, 1, -1, 0):
            self.assertEqual(accounts.vote_comment(comment, eva, value),
                             {"score": value, "my_vote": value, "hidden": False})
            shown = accounts.comments(1, eva)["comments"][0]
            self.assertEqual((shown["score"], shown["my_vote"]), (value, value))
        self.refused(403, "own-comment", accounts.vote_comment, comment, ana, 1)
        self.refused(404, "comment", accounts.vote_comment, comment + 1, eva, 1)

    def test_the_best_voted_come_first_and_only_once(self):
        _, ana = self.sign_in(name="Ana")
        for text in ("good", "best", "plain"):
            accounts.add_comment(1, ana, text)
        ids = {c["text"]: c["id"] for c in accounts.comments(1)["comments"]}
        voters = self.voters(accounts.TOP_SCORE + 1)
        for voter in voters:
            accounts.vote_comment(ids["best"], voter, 1)
        for voter in voters[1:]:
            accounts.vote_comment(ids["good"], voter, 1)
        page = accounts.comments(1)
        self.assertEqual([c["text"] for c in page["top"]], ["best", "good"])
        self.assertEqual([c["text"] for c in page["comments"]], ["plain"])
        self.assertEqual(accounts.comments(1, before=ids["plain"])["comments"], [])

    def test_many_votes_against_hide_a_comment_until_it_is_restored(self):
        _, ana = self.sign_in(name="Ana")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        voters = self.voters(-accounts.HIDE_SCORE)
        results = [accounts.vote_comment(comment, voter, -1)["hidden"] for voter in voters]
        self.assertEqual(results, [False] * (len(voters) - 1) + [True])
        self.assertEqual(accounts.comments(1)["count"], 0)
        self.assertEqual(accounts.reported()[0]["score"], accounts.HIDE_SCORE)
        accounts.set_hidden(comment, False)
        self.assertEqual(accounts.comments(1)["comments"][0]["score"], 0)

    # --- endpoints ---

    def test_private_endpoints_need_a_session(self):
        token, _ = self.sign_in()
        self.assertIn(b"ana@example.org", main.get_account(request(token)).body)
        calls = (main.get_account, main.delete_account, main.export_account, main.close_account_session,
                 lambda r: main.set_account_name(main.NameInput(name="Eva"), r),
                 lambda r: main.sync_account_books(main.BooksInput(books=[]), r),
                 lambda r: main.add_comment(1, main.CommentInput(text="x"), r),
                 lambda r: main.vote_comment(1, main.VoteInput(value=1), r),
                 lambda r: main.delete_comment(1, r))
        for call in calls:
            for bad in (None, "x" * 43):
                with self.assertRaises(HTTPException) as caught:
                    call(request(bad))
                self.assertEqual(caught.exception.status_code, 401)

    def test_a_rating_token_is_not_a_session(self):
        token = "A" * 43
        ratings.set_rating(1, token, 5)
        self.assertIsNone(accounts.account_for(token))


if __name__ == "__main__":
    unittest.main()
