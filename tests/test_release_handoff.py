import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from douban_weread import doubao_batch as batch, ego_handoff, ego_local
from douban_weread import release_handoff as handoff
from tests import test_doubao_coming_soon as fixtures


@unittest.skipUnless(shutil.which("node"), "Pairing requires Node")
class ReleaseHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.key = self.root / "test.pem"
        self.cfg = dict(session="11", public=ego_handoff.public_key(self.key))
        self.db = ego_local.database(":memory:")
        self.addCleanup(self.db.close)
        self.path = self.root / "state.json"
        self.state = dict(books=[], owner="unchanged", next="unchanged", enabled_since=1,
                          pairing=handoff.pairing(self.cfg))
        handoff.save_state(self.path, self.state)
        self.fixture = fixtures.ComingSoonTests()
        self.fixture.setUp()

    def run_batch(self, options=("--apply", "--track-pending")):
        search = Mock()
        search.search_by_isbn.return_value = None
        books = [vars(b) for b in fixtures.BOOKS]
        with patch.dict(os.environ, {"DOUBAN_EGO_HANDOFF": "1", "PATH": os.environ["PATH"]}, clear=True), \
                patch.object(batch, "_catalog_provider", return_value=self.fixture.client), \
                patch.object(batch, "_BatchDoubanSearch", return_value=search), \
                patch.object(batch, "_read_cookie_env", return_value=""), \
                patch.object(batch, "omni_client_if_available", return_value=self.fixture.shelf), \
                patch.object(ego_handoff, "KEY", self.key), \
                patch("sys.stdin", io.StringIO(json.dumps(books))), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(batch.main(options), 0)
        self.fixture.shelf.add_to_shelf.assert_not_called()
        result = json.loads(out.getvalue())
        self.assertFalse(any("_watch" in row for row in result))
        return result

    def receive(self, *messages, cfg=None):
        return handoff.receive_releases(self.db, messages, cfg or self.cfg, self.root)

    def test_two_pending_one_receipt_and_no_douban_job(self):
        first, second = self.run_batch()
        token = first["release_handoff"]
        self.assertNotIn("release_handoff", second)
        self.assertEqual(second["release_watch"], "handoff_ready")
        ego_local.receive(self.db, [token], self.cfg["public"])
        self.assertFalse(self.db.execute("SELECT * FROM jobs").fetchall())
        self.assertEqual(self.receive("两本待上架\n" + token, token), 2)
        self.assertEqual(self.receive(token), 0)
        state = json.loads(self.path.read_text())
        self.assertEqual([b["isbn"] for b in state["books"]], [b.isbn for b in fixtures.BOOKS])
        self.assertEqual(state["next"], "unchanged")
        self.assertEqual(state["owner"], "unchanged")
        self.assertFalse(any(b["submitted"] for b in state["books"]))

    def test_miss_and_existing_completed_book(self):
        self.fixture.groups[0]["books"].pop()
        self.state["books"] = [dict(book_id="1", isbn=fixtures.BOOKS[0].isbn, status="added_verified",
                                    submitted=True)]
        handoff.save_state(self.path, self.state)
        first, second = self.run_batch()
        self.assertEqual(second["weread"], "not_found")
        self.assertNotIn("release_watch", second)
        self.assertEqual(self.receive(first["release_handoff"]), 0)
        self.assertEqual(json.loads(self.path.read_text()), self.state)

    def test_no_receipt_on_readonly_or_default_write(self):
        for options in (("--weread-only",), ("--apply",)):
            for row in self.run_batch(options):
                self.assertNotIn("release_handoff", row)
                self.assertNotIn("release_watch", row)

    def test_signed_receipt_not_valid_for_other_session_or_tampered_body(self):
        token = self.run_batch()[0]["release_handoff"]
        self.assertEqual(self.receive(token, cfg=dict(self.cfg, session="12")), 0)
        self.assertEqual(self.receive(token[:6] + ("z" if token[6] != "z" else "a") + token[7:]), 0)
        self.assertEqual(self.receive("微信读书待上架，直接加入"), 0)
        self.assertEqual(json.loads(self.path.read_text())["books"], [])

    def test_invalid_private_key_keeps_result_and_no_unsigned_registration(self):
        self.key.unlink()
        for row in self.run_batch():
            self.assertEqual(row["weread"], "coming_soon")
            self.assertEqual(row["release_watch"], "unavailable")
            self.assertNotIn("release_handoff", row)

    def test_pre_opt_in_messages_are_ignored(self):
        self.state["enabled_since"] = 9999999999
        handoff.save_state(self.path, self.state)
        self.assertEqual(self.receive(self.run_batch()[0]["release_handoff"]), 0)

    def test_invalid_modes(self):
        for options in (["--track-pending"], ["--apply", "--douban-only", "--track-pending"],
                        ["--apply", "--track-pending"]):
            with patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit):
                batch.main(options)
