"""Optional accounts: the key, books, comments, and what must never leak."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi import HTTPException
from starlette.requests import Request

import accounts
import main
import names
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
        for patch in (
            mock.patch.object(ratings, "COMMUNITY_PATH", self.path),
            mock.patch.object(ratings, "_ready", False),
            mock.patch.object(accounts, "WAIT_HOURS", 0),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        accounts.init()

    def reader(self, name=None) -> tuple[str, int]:
        with mock.patch.object(names, "invent", lambda **_: name) if name else contextlib.nullcontext():
            key = accounts.create_account()
        account = accounts.account_for(key)["id"]
        accounts.accept_rules(account)
        return key, account

    def refused(self, status, reason, call, *args):
        with self.assertRaises(accounts.Refused) as caught:
            call(*args)
        self.assertEqual((caught.exception.status, caught.exception.reason), (status, reason))

    # --- the key ---

    def test_a_key_opens_its_account_and_no_other(self):
        ana_key, ana = self.reader()
        eva_key, eva = self.reader()
        self.assertRegex(ana_key, r"^[0-9A-HJKMNP-TV-Z]{16}$")
        self.assertNotEqual(ana, eva)
        self.assertEqual(accounts.account_for(ana_key)["id"], ana)
        for key in (None, "", "0" * 16, ana_key.lower(), ana_key[:-1]):
            self.assertIsNone(accounts.account_for(key), key)

    def test_the_database_does_not_hold_the_key(self):
        key, _ = self.reader()
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            self.assertNotIn(key, "\n".join(conn.iterdump()))

    def test_new_accounts_per_hour_are_limited(self):
        with mock.patch.object(accounts, "ACCOUNTS_PER_HOUR", 2):
            self.reader(), self.reader()
            self.refused(429, "too-many-accounts", accounts.create_account)
            with mock.patch.object(accounts.time, "time", return_value=accounts.time.time() + 3601):
                self.reader()

    def test_a_new_account_waits_before_commenting_and_voting(self):
        _, ana = self.reader("Kind Ana")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        with mock.patch.object(accounts, "WAIT_HOURS", 24):
            key, eva = self.reader("Kind Eva")
            self.refused(403, "account-new", accounts.add_comment, 1, eva, "Hola")
            self.refused(403, "account-new", accounts.vote_comment, comment, eva, -1)
            accounts.sync_books(eva, [])  # everything else works at once
            account = accounts.account_for(key)
            wait = datetime.fromisoformat(accounts.speaks_from(account)) - datetime.fromisoformat(account["created_at"])
            self.assertEqual(wait, timedelta(hours=24))
            with mock.patch.object(accounts.time, "time", return_value=accounts.time.time() + 24 * 3600 + 1):
                self.assertIsNone(accounts.speaks_from(account))
                accounts.add_comment(1, eva, "Hola")
                accounts.vote_comment(comment, eva, 1)

    # --- account ---

    def test_a_new_account_has_a_name_and_an_avatar(self):
        for _ in range(30):
            account = accounts.account_for(self.reader()[0])
            adjective, noun = account["name"].split()
            self.assertIn(adjective, names.ADJECTIVES)
            self.assertIn(noun, names.NOUNS)
            self.assertIn(account["avatar"], accounts.AVATARS)
            if noun.lower() in accounts.AVATARS:
                self.assertEqual(account["avatar"], noun.lower())

    def test_random_names_never_repeat_even_when_they_run_out(self):
        with mock.patch.object(names, "ADJECTIVES", ["Smart"]), mock.patch.object(names, "NOUNS", ["Turtle"]):
            found = [accounts.account_for(self.reader()[0])["name"] for _ in range(4)]
            self.assertRegex(found[-1], r"^Smart Turtle \d{4}$")
        self.assertEqual(found[0], "Smart Turtle")
        self.assertEqual(len(set(found)), 4)

    def test_the_lists_have_no_repeated_word(self):
        for words in (names.ADJECTIVES, names.NOUNS):
            self.assertEqual(len(set(words)), len(words))

    def test_the_avatar_changes_and_the_name_does_not(self):
        key, ana = self.reader()
        name = accounts.account_for(key)["name"]
        main.set_account_avatar(main.AvatarInput(avatar="rocket", name="Eva"), request(key))
        account = accounts.account_for(key)
        self.assertEqual((account["name"], account["avatar"]), (name, "rocket"))
        self.refused(422, "avatar", accounts.set_avatar, ana, "<svg>")

    def test_the_name_can_be_rolled_again_only_before_anyone_sees_it(self):
        key, _ = self.reader("Kind Ana")
        self.refused(403, "name-fixed", main.reroll_account_name, request(key))
        with mock.patch.object(accounts, "WAIT_HOURS", 24):
            rolled = json.loads(main.reroll_account_name(request(key)).body)["name"]
        self.assertNotEqual(rolled, "Kind Ana")
        self.assertEqual(accounts.account_for(key)["name"], rolled)

    def test_deleting_the_account_leaves_nothing(self):
        token, ana = self.reader("Kind Ana")
        accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.5, "at": 1000}])
        accounts.add_comment(1, ana, "Bravo")
        accounts.report_comment(accounts.comments(1)["comments"][0]["id"])
        accounts.delete_account(ana)
        self.assertIsNone(accounts.account_for(token))
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            for table in ("accounts", "account_books", "comments", "comment_votes"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)

    def test_export_has_everything_of_one_reader_only(self):
        _, ana = self.reader("Kind Ana")
        _, eva = self.reader("Kind Eva")
        accounts.add_comment(1, ana, "Mío")
        accounts.add_comment(1, eva, "Suyo")
        accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.5, "at": 1000}])
        data = accounts.export(ana)
        self.assertEqual(set(data), {"name", "avatar", "created_at", "rules_at", "books", "blocked", "comments", "votes"})
        self.assertEqual(data["name"], "Kind Ana")
        self.assertEqual([c["text"] for c in data["comments"]], ["Mío"])
        self.assertEqual([b["edition"] for b in data["books"]], [10])

    # --- books ---

    def test_the_latest_reading_wins_on_any_device(self):
        _, ana = self.reader()
        book = {"edition": 10, "block": 3, "fraction": 0.2, "at": 2000}
        accounts.sync_books(ana, [book])
        accounts.sync_books(ana, [{**book, "block": 1, "at": 1000}])
        self.assertEqual(accounts.sync_books(ana, []), [book])
        newer = {**book, "block": 9, "fraction": 0.9, "at": 3000}
        self.assertEqual(accounts.sync_books(ana, [newer]), [newer])

    def test_a_fast_clock_does_not_win_for_ever(self):
        _, ana = self.reader()
        [book] = accounts.sync_books(ana, [{"edition": 10, "block": 3, "fraction": 0.2, "at": 10**14}])
        self.assertLessEqual(book["at"], accounts.time.time() * 1000)

    # --- comments ---

    def test_comments_are_public_and_show_only_the_name(self):
        _, ana = self.reader("Kind Ana")
        accounts.add_comment(1, ana, "<b>Muy</b> bueno")
        page = accounts.comments(1)
        self.assertEqual(set(page["comments"][0]),
                         {"id", "name", "avatar", "text", "created_at", "mine", "score", "my_vote"})
        self.assertEqual((page["count"], page["comments"][0]["name"], page["comments"][0]["mine"]), (1, "Kind Ana", False))
        self.assertTrue(accounts.comments(1, ana)["comments"][0]["mine"])
        self.assertEqual(accounts.comments(2)["comments"], [])

    def test_a_comment_needs_some_text(self):
        _, ana = self.reader()
        self.refused(422, "comment", accounts.add_comment, 1, ana, " \u202e\n ")
        self.refused(422, "comment", accounts.add_comment, 1, ana, "x" * (accounts.COMMENT_LENGTH + 1))
        accounts.add_comment(1, ana, "Uno\u202e\r\n\r\n\r\n\r\ndos 👩‍🏫")
        self.assertEqual(accounts.comments(1)["comments"][0]["text"], "Uno\n\ndos 👩‍🏫")

    def test_pages_go_from_newest_to_oldest_without_gaps(self):
        _, ana = self.reader("Kind Ana")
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
        _, ana = self.reader("Kind Ana")
        for _ in range(accounts.COMMENTS_PER_HOUR):
            accounts.add_comment(1, ana, "Hola")
        self.refused(429, "too-many-comments", accounts.add_comment, 1, ana, "Hola")

    def test_only_the_author_deletes_a_comment(self):
        _, ana = self.reader("Kind Ana")
        _, eva = self.reader("Kind Eva")
        accounts.add_comment(1, ana, "Hola")
        comment = accounts.comments(1)["comments"][0]["id"]
        self.refused(404, "comment", accounts.delete_comment, comment, eva)
        accounts.delete_comment(comment, ana)
        self.assertEqual(accounts.comments(1)["count"], 0)

    def test_reported_comments_can_be_hidden_and_restored(self):
        _, ana = self.reader("Kind Ana")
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

    def test_readers_find_their_own_comments_even_hidden(self):
        key, ana = self.reader("Kind Ana")
        _, eva = self.reader("Kind Eva")
        accounts.add_comment(1, ana, "Uno")
        accounts.add_comment(1, eva, "Otro")
        accounts.add_comment(2, ana, "Dos")
        accounts.add_comment(99, ana, "Retirada")
        first = accounts.comments_by(ana)[-1]["id"]
        accounts.vote_comment(first, eva, 1)
        accounts.set_hidden(first, True)
        records = {n: {"title": f"Work {n}", "titles": {}} for n in (1, 2)}
        with mock.patch.object(main, "catalog", lambda: mock.Mock(records=records)):
            mine = json.loads(main.get_account_comments(request(key)).body)["comments"]
        self.assertEqual([(c["title"], c["text"], c["score"], c["hidden"]) for c in mine],
                         [("Work 2", "Dos", 0, False), ("Work 1", "Uno", 1, True)])

    def test_nobody_comments_before_accepting_the_rules(self):
        key = accounts.create_account()
        ana = accounts.account_for(key)["id"]
        self.assertFalse(json.loads(main.get_account(request(key)).body)["rules"])
        self.refused(403, "rules", accounts.add_comment, 1, ana, "Hola")
        self.assertTrue(json.loads(main.accept_rules(request(key)).body)["rules"])
        accounts.add_comment(1, ana, "Hola")

    def test_a_blocked_reader_disappears_only_for_who_blocked(self):
        ana_key, ana = self.reader("Kind Ana")
        eva_key, eva = self.reader("Kind Eva")
        _, leo = self.reader("Kind Leo")
        for reader in (eva, leo):
            accounts.add_comment(1, reader, f"De {reader}")
        accounts.add_comment(2, eva, "En otra obra")
        comment = accounts.comments_by(eva)[-1]["id"]
        with self.assertRaises(HTTPException) as caught:
            main.block_reader(comment, request())
        self.assertEqual(caught.exception.status_code, 401)
        main.block_reader(comment, request(ana_key))
        main.block_reader(comment, request(ana_key))  # twice is the same
        seen = accounts.comments(1, ana)
        self.assertEqual(([c["name"] for c in seen["comments"]], seen["count"]), (["Kind Leo"], 1))
        self.assertEqual(accounts.comments(2, ana)["count"], 0)
        for other in (None, eva, leo):
            self.assertEqual(accounts.comments(1, other)["count"], 2)
        self.assertEqual([b["name"] for b in accounts.blocked(ana)], ["Kind Eva"])
        self.assertEqual(accounts.export(ana)["blocked"], ["Kind Eva"])
        self.assertEqual(accounts.blocked(eva), [])
        self.refused(403, "own-comment", accounts.block_author, comment, eva)
        main.unblock_reader("Kind Eva", request(ana_key))
        self.assertEqual(accounts.comments(1, ana)["count"], 2)

    def test_a_reported_reader_can_be_removed_with_everything(self):
        _, ana = self.reader("Kind Ana")
        accounts.add_comment(1, ana, "Spam")
        main.report_reader(accounts.comments_by(ana)[0]["id"])
        self.refused(404, "comment", accounts.report_author, 999)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            accounts.main(["reports"])
        self.assertIn("reader Kind Ana · 1 report(s) · 1 comment(s)", out.getvalue())
        self.assertEqual(accounts.main(["clear", "Kind Ana"]), 0)
        self.assertEqual(accounts.reported_readers(), [])
        self.assertEqual(accounts.main(["remove", "Kind Ana"]), 0)
        self.assertEqual(accounts.comments(1)["count"], 0)

    def test_a_database_from_before_the_rules_is_upgraded(self):
        key, ana = self.reader("Kind Ana")
        with contextlib.closing(sqlite3.connect(self.path)) as conn:
            conn.executescript("ALTER TABLE accounts DROP COLUMN rules_at; ALTER TABLE accounts DROP COLUMN reports;"
                               "DROP TABLE account_blocks")
        accounts.init()
        accounts.init()
        account = accounts.account_for(key)
        self.assertEqual((account["name"], account["rules_at"], account["reports"]), ("Kind Ana", None, 0))

    def voters(self, count: int) -> list[int]:
        return [self.reader()[1] for n in range(count)]

    def test_one_vote_per_reader_that_can_change_or_go(self):
        _, ana = self.reader("Kind Ana")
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
        _, ana = self.reader("Kind Ana")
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
        _, ana = self.reader("Kind Ana")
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

    def test_private_endpoints_need_a_key(self):
        token, _ = self.reader()
        self.assertEqual(set(json.loads(main.get_account(request(token)).body)), {"name", "avatar", "speaks_from", "rules"})
        calls = (main.get_account, main.delete_account, main.export_account, main.accept_rules, main.get_blocked, main.reroll_account_name, main.get_account_comments,
                 lambda r: main.set_account_avatar(main.AvatarInput(avatar="cat"), r),
                 lambda r: main.sync_account_books(main.BooksInput(books=[]), r),
                 lambda r: main.add_comment(1, main.CommentInput(text="x"), r),
                 lambda r: main.vote_comment(1, main.VoteInput(value=1), r),
                 lambda r: main.delete_comment(1, r))
        for call in calls:
            for bad in (None, "x" * 43):
                with self.assertRaises(HTTPException) as caught:
                    call(request(bad))
                self.assertEqual(caught.exception.status_code, 401)

    def test_a_rating_token_is_not_a_key(self):
        token = "A" * 43
        ratings.set_rating(1, token, 5)
        self.assertIsNone(accounts.account_for(token))


if __name__ == "__main__":
    unittest.main()
