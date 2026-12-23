import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from douban_weread import doubao_batch as batch
from douban_weread import entrypoint
from douban_weread.core.models import Edition
from douban_weread.inbox_weread import WeReadEditionLookup
from douban_weread.inbox_wish import WishFlowKind
from douban_weread.providers.douban import DoubanProviderError
from douban_weread.providers.weread import (
    WeReadClient, WeReadOmniClient, WeReadProviderError, WeReadSearchCandidate,
)


ISBN = "9787542669964"
TITLE = "夜晚的潜水艇"
BOOK = batch.Book(TITLE, "陈春成", ISBN)


class IndependentTests(unittest.TestCase):
    def setUp(self):
        self.source = Edition(title=TITLE, authors=["陈春成"], isbn=ISBN, douban_id="1")
        self.search = Mock()
        self.search.search_by_isbn.return_value = self.source
        self.wish = Mock()
        self.wish.commit.return_value = SimpleNamespace(kind=WishFlowKind.WRITTEN)
        self.shelf = Mock()
        self.shelf.shelf_book_ids.side_effect = [set(), {"11"}]
        self.shelf.add_to_shelf.return_value = {"succ": 1}
        self.provider = Mock()
        self.provider.search_books.return_value = [
            WeReadSearchCandidate("11", TITLE, deep_link="https://weread.qq.com/book-detail?v=test"),
        ]
        self.target = Edition(title=TITLE, authors=["陈春成"], isbn=ISBN, weread_id="11")
        self.provider.get_book.return_value = self.target

    def process(self, *books, write=True, **kwargs):
        return batch.process_books(
            list(books), search=self.search, wish=self.wish, shelf=self.shelf, write=write,
            lookup=WeReadEditionLookup(batch._BatchCatalog(self.provider)), **kwargs,
        )

    def test_detail_403_pauses_douban_but_continues_independent_reads(self):
        transport = Mock(return_value=SimpleNamespace(status=403, body="private"))
        self.search = batch._BatchDoubanSearch(transport=transport)
        rows = self.process(*[batch.Book(isbn=ISBN, douban_url=f"https://book.douban.com/subject/{i}/")
                              for i in range(1, 5)], write=False)
        transport.assert_called_once()
        self.assertNotIn("Cookie", transport.call_args.args[1])
        self.assertNotIn("private", str(rows))
        self.assertEqual([r["weread"] for r in rows], ["matched"] * 4)
        self.assertEqual([r["douban_error"].get("skipped", False) for r in rows], [False, True, True, True])
        self.provider.search_books.assert_called_once_with(ISBN, count=20)
        self.provider.get_book.assert_called_once_with("11")
        self.wish.commit.assert_not_called()
        self.shelf.shelf_book_ids.assert_not_called()

    def test_403_with_independent_exact_input_can_sync_shelf(self):
        self.search.search_by_isbn.side_effect = DoubanProviderError("blocked")
        row, = self.process(BOOK)
        self.assertEqual((row["douban"], row["weread"]), ("lookup_error", "added_verified"))
        self.wish.commit.assert_not_called()
        self.shelf.add_to_shelf.assert_called_once_with("11")

    def test_failed_explicit_subject_cannot_authorize_a_shelf_write(self):
        self.search.get_by_subject_id.side_effect = DoubanProviderError("blocked")
        row, = self.process(batch.Book(isbn=ISBN, douban_url="https://book.douban.com/subject/1/"))
        self.assertEqual(row["weread"], "needs_confirmation")
        self.shelf.shelf_book_ids.assert_not_called()

    def test_wrong_author_bad_checksum_or_inconsistent_title_never_write(self):
        self.search.search_by_isbn.return_value = None
        for book in [batch.Book(TITLE, "其他作者", ISBN), batch.Book("别的书", isbn=ISBN),
                     batch.Book(TITLE, isbn="9787542669960")]:
            with self.subTest(book=book):
                self.target.isbn = book.isbn
                row, = self.process(book)
                self.assertEqual(row["weread"], "needs_confirmation")
                self.assertNotIn("deep_link", row)
        self.shelf.shelf_book_ids.assert_not_called()

    def test_no_fallback_for_pending_selection_or_ambiguous_edition(self):
        self.search.search_by_title.return_value = [
            self.source, Edition(title=TITLE, authors=["陈春成"], douban_id="2")
        ]
        rows = self.process(batch.Book(TITLE, "陈春成"), batch.Book(TITLE, "陈春成", subject_id="9"))
        self.assertEqual([r["douban"] for r in rows], ["choose", "invalid_choice"])
        self.provider.search_books.assert_not_called()
        self.wish.commit.assert_not_called()

    def test_wish_error_or_block_does_not_suppress_verified_shelf_write(self):
        self.wish.commit.side_effect = [OSError("private"), SimpleNamespace(kind=WishFlowKind.BLOCKED, decision=None)]
        rows = self.process(BOOK, batch.Book(TITLE, isbn=ISBN))
        self.assertEqual([r["douban"] for r in rows], ["write_error", "blocked"])
        self.assertEqual([r["weread"] for r in rows], ["added_verified"] * 2)
        self.shelf.add_to_shelf.assert_called_once_with("11")
        self.assertNotIn("private", str(rows))

    def test_weak_input_does_not_trigger_identity_guessing(self):
        self.search.search_by_title.return_value = []
        row, = self.process(batch.Book(TITLE))
        self.assertEqual(row["weread"], "insufficient_metadata")
        self.provider.search_books.assert_not_called()
        self.shelf.shelf_book_ids.assert_not_called()

    def test_no_shelf_writes_when_isbn_differs_or_status_soldout(self):
        self.search.search_by_isbn.side_effect = DoubanProviderError("blocked")
        self.target.isbn = "9787542690845"
        row, = self.process(BOOK)
        self.assertEqual(row["weread"], "alternative")
        self.target.isbn = ISBN
        self.provider.search_books.return_value[0].soldout = True
        row, = self.process(BOOK)
        self.assertEqual(row["weread"], "unavailable")
        self.shelf.shelf_book_ids.assert_not_called()

    def test_weread_timeout_does_not_suppress_douban(self):
        self.provider.search_books.side_effect = TimeoutError("private")
        row, = self.process(BOOK)
        self.assertEqual((row["douban"], row["weread"]), ("added", "lookup_error"))
        self.shelf.shelf_book_ids.assert_not_called()
        self.assertNotIn("private", str(row))

    def test_no_blind_add_on_shelf_failure(self):
        self.shelf.shelf_book_ids.side_effect = OSError("unavailable")
        row, = self.process(BOOK)
        self.assertEqual((row["douban"], row["weread"]), ("added", "shelf_check_failed"))
        self.shelf.add_to_shelf.assert_not_called()

    def test_douban_only_repair_never_queries_shelf_or_catalog(self):
        row, = self.process(BOOK, douban_only=True)
        self.assertEqual(row["douban"], "added")
        self.assertNotIn("weread", row)
        self.provider.search_books.assert_not_called()
        self.shelf.shelf_book_ids.assert_not_called()

    def test_reads_overlap_next_douban_lookup_preserving_order(self):
        started = Event()
        def search(title, **kwargs):
            if title == "第二本":
                self.assertTrue(started.wait(2))
            return [Edition(title=title, douban_id=title)]
        self.search.search_by_title.side_effect = search
        self.provider.search_books.side_effect = lambda *args, **kw: started.set() or []
        rows = self.process(batch.Book("第一本"), batch.Book("第二本"), write=False)
        self.assertEqual([r["title"] for r in rows], ["第一本", "第二本"])

    def test_search_cache_does_not_store_errors_and_respects_limit(self):
        catalog = batch._BatchCatalog(self.provider)
        self.provider.search_books.side_effect = [WeReadProviderError("offline"), [], []]
        with self.assertRaises(WeReadProviderError):
            catalog.search_books(TITLE)
        catalog.search_books(TITLE)
        catalog.search_books(TITLE)
        catalog.search_books(TITLE, count=20)
        self.assertEqual((catalog.search_hits, self.provider.search_books.call_count), (1, 3))

    def test_mismatched_detail_id_is_rejected(self):
        with self.assertRaises(WeReadProviderError):
            batch._BatchCatalog(self.provider).get_book("12")

    def invoke(self, *args):
        stream = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps([vars(BOOK)]))), redirect_stdout(stream):
            code = batch.main(args)
        self.assertEqual(code, 0)
        return json.loads(stream.getvalue())

    def test_apply_without_omni_still_processes_wish(self):
        with patch.object(batch, "omni_client_if_available", return_value=None), \
             patch.object(batch, "_catalog_provider", return_value=self.provider), \
             patch.object(batch, "_BatchDoubanSearch", return_value=self.search), \
             patch.object(batch, "DoubanWishFlow", return_value=self.wish), patch.dict(os.environ, {}, clear=True):
            row, = self.invoke("--apply")
        self.assertEqual((row["douban"], row["weread"]), ("added", "shelf_adapter_unavailable"))
        self.wish.commit.assert_called_once_with("1")

    def test_missing_key_file_disables_only_weread(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"WEREAD_API_KEY_FILE": tmp + "/missing"}, clear=True), \
             patch.object(batch, "_BatchDoubanSearch", return_value=self.search), \
             patch.object(batch, "omni_client_if_available") as omni:
            row, = self.invoke()
        self.assertEqual((row["douban"], row["weread"]), ("matched", "catalog_unavailable"))
        omni.assert_not_called()

    def test_weread_cli_reads_private_file_skips_douban_and_finds_late_match(self):
        def transport(client, url, headers, body):
            query = json.loads(body)
            self.assertEqual(query["skill_version"], "1.0.5")
            if query["api_name"] == "/store/search":
                data = {"results": [{"books": [{"bookInfo": {"title": TITLE, "bookId": str(i), "soldout": 0}}
                                               for i in range(12)]}]}
            else:
                data = {"bookId": query["bookId"], "title": TITLE, "author": "陈春成",
                        "isbn": ISBN if query["bookId"] == "11" else None}
            return SimpleNamespace(status=200, body=json.dumps(data))
        stream = io.StringIO()
        with TemporaryDirectory() as tmp:
            path = Path(tmp, "offline")
            dummy = "wrk-" + os.urandom(10).hex()
            path.write_text(dummy + "\n")
            path.chmod(0o600)
            env = {"WEREAD_API_KEY_FILE": str(path), "WEREAD_SKILL_VERSION": "1.0.5"}
            with patch.dict(os.environ, env, clear=True), patch.object(WeReadClient, "_default_transport", transport), \
                 patch.object(batch._BatchDoubanSearch, "_get_text", side_effect=AssertionError("Douban touched")), \
                 patch.object(batch, "omni_client_if_available", side_effect=AssertionError("Omni touched")), \
                 patch.object(sys, "argv", ["douban-weread", "weread", "batch", "--timing"]), \
                 patch.object(sys, "stdin", io.StringIO(json.dumps([vars(BOOK)]))), redirect_stdout(stream), \
                 self.assertRaises(SystemExit) as exit_code:
                entrypoint.main()
        self.assertEqual(exit_code.exception.code, 0)
        self.assertNotIn(dummy, stream.getvalue())
        report = json.loads(stream.getvalue())
        self.assertEqual(report["weread_provider"], "WeReadClient")
        self.assertEqual(report["results"][0]["weread"], "matched")
        self.assertEqual(report["stages"]["weread_detail"]["calls"], 12)

    def test_omni_does_not_inherit_other_secrets(self):
        with patch.dict(os.environ, {"WEREAD_API_KEY": "fake", "DOUBAN_COOKIE": "fake", "PATH": "path"}, clear=True), \
             patch("subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="{}")) as run:
            WeReadOmniClient()._run("doctor")
        self.assertEqual(run.call_args.kwargs["env"], {"PATH": "path"})
