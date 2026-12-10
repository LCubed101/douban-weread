import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from douban_weread.core.models import Edition
from douban_weread.doubao_batch import Book, parse_books, process_books
from douban_weread.inbox_weread import WeReadLookupKind
from douban_weread.inbox_wish import WishFlowKind
from douban_weread.providers.weread.omni import WeReadOmniClient


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.a = Edition(title="变量", douban_id="1")
        self.b = Edition(title="白夜行", douban_id="2")
        self.c = Edition(title="白夜行", douban_id="3")
        self.search = Mock()
        self.search.search_by_title.side_effect = lambda title, **_: {
            "变量": [self.a, Edition(title="变量2", douban_id="9")],
            "白夜行": [self.b, self.c],
        }[title]
        self.wish = Mock()
        self.wish.commit.return_value = SimpleNamespace(kind=WishFlowKind.ALREADY_WISH)
        self.lookup = Mock()
        self.lookup.lookup.side_effect = lambda edition: SimpleNamespace(
            kind=WeReadLookupKind.EXACT,
            selected_edition=Edition(title=edition.title, weread_id="wr" + edition.douban_id),
            deep_link="https://weread.qq.com/book-detail?v=test",
        )
        self.shelf = Mock()
        self.shelf.shelf_book_ids.side_effect = [set(), {"wr1"}]
        self.shelf.add_to_shelf.return_value = {"succ": 1}

    def run_batch(self, books, *, write=True):
        return process_books(
            books, search=self.search, wish=self.wish, lookup=self.lookup,
            shelf=self.shelf, write=write,
        )

    def test_ambiguity_does_not_block_other_books_and_noise_is_excluded(self):
        rows = self.run_batch([Book("白夜行"), Book("变量"), Book("变量")])
        self.assertEqual([row["douban"] for row in rows], ["choose", "already_wish"])
        self.assertEqual(rows[1]["weread"], "added_verified")
        self.wish.commit.assert_called_once_with("1")
        self.shelf.add_to_shelf.assert_called_once_with("wr1")
        self.assertEqual(self.shelf.shelf_book_ids.call_count, 2)

    def test_selected_subject_is_rechecked_and_existing_shelf_is_preserved(self):
        self.shelf.shelf_book_ids.side_effect = [{"wr3"}]
        row, = self.run_batch([Book("白夜行", subject_id="3")])
        self.wish.commit.assert_called_once_with("3")
        self.assertEqual(row["weread"], "already_on_shelf")
        self.shelf.add_to_shelf.assert_not_called()

    def test_unrelated_subject_is_rejected(self):
        row, = self.run_batch([Book("变量", subject_id="9")])
        self.assertEqual(row["douban"], "invalid_choice")
        self.wish.commit.assert_not_called()

    def test_succ_without_readback_is_unverified(self):
        self.shelf.shelf_book_ids.side_effect = [set(), set()]
        row, = self.run_batch([Book("变量")])
        self.assertEqual(row["weread"], "submitted_unverified")

    def test_alternative_is_not_written(self):
        self.lookup.lookup.side_effect = None
        self.lookup.lookup.return_value = SimpleNamespace(
            kind=WeReadLookupKind.ALTERNATIVE, selected_edition=self.a,
        )
        row, = self.run_batch([Book("变量")])
        self.assertEqual(row["weread"], "alternative")
        self.shelf.add_to_shelf.assert_not_called()

    def test_read_only_never_writes(self):
        row, = self.run_batch([Book("变量")], write=False)
        self.assertEqual(row["weread"], "matched")
        self.wish.commit.assert_not_called()
        self.shelf.shelf_book_ids.assert_not_called()

    def test_validate_all_inputs_before_running(self):
        with self.assertRaises(ValueError):
            parse_books([{"title": "变量"}, {"author": "何帆"}])

    def test_full_shelf_readback_includes_items_beyond_first_200(self):
        client = WeReadOmniClient()
        client._run = Mock(return_value={"books": [{"bookId": str(i)} for i in range(350)]})
        self.assertIn("349", client.shelf_book_ids())
        client._run.assert_called_once_with("shelf", "sync", "--full", "--json")


class TimingTests(unittest.TestCase):
    def test_times_successful_and_failed_requests_by_stage(self):
        from douban_weread.doubao_batch import _attach_lookup_timers
        search = SimpleNamespace(_transport=Mock(side_effect=[None, OSError("offline")]))
        provider = SimpleNamespace(search_books=Mock(return_value=[]), get_book=Mock(return_value=None))
        metrics = {}
        _attach_lookup_timers(search, provider, metrics)
        search._transport("https://book.douban.com/subject_search?search_text=test", {})
        with self.assertRaises(OSError):
            search._transport("https://book.douban.com/subject/1/", {})
        self.assertEqual(provider.search_books("test", count=20), [])
        self.assertIsNone(provider.get_book("1"))
        self.assertEqual(
            {name: value["calls"] for name, value in metrics.items()},
            {"douban_search": 1, "douban_detail": 1, "weread_search": 1, "weread_detail": 1},
        )


class BatchCatalogTests(unittest.TestCase):
    def test_reuses_successful_details_across_queries_but_rechecks_missing_details(self):
        from douban_weread.doubao_batch import _BatchCatalog
        edition = Edition(title="测试书", weread_id="123")
        provider = Mock()
        provider.get_book.side_effect = [edition, None, None]
        provider.search_books.return_value = [SimpleNamespace(book_id="123")]
        catalog = _BatchCatalog(provider)
        catalog.search_books("测试书", count=20)
        self.assertIs(catalog.get_book("123"), edition)
        catalog.search_books("9787542669964", count=20)
        self.assertIs(catalog.get_book("123"), edition)
        self.assertIsNone(catalog.get_book("456"))
        self.assertIsNone(catalog.get_book("456"))
        self.assertEqual(provider.get_book.call_count, 3)
        self.assertEqual(catalog.cache_hits, 1)


class ParallelCatalogTests(unittest.TestCase):
    def test_later_details_overlap_and_results_follow_requested_order(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from douban_weread.doubao_batch import _BatchCatalog

        provider = Mock()
        provider.search_books.return_value = [SimpleNamespace(book_id=str(i)) for i in range(4)]
        barrier = Barrier(3)

        def detail(book_id):
            if book_id != "0":
                barrier.wait(timeout=2)
            return Edition(title=book_id)

        provider.get_book.side_effect = detail
        with ThreadPoolExecutor(max_workers=3) as executor:
            catalog = _BatchCatalog(provider, executor, workers=3)
            catalog.search_books("测试")
            self.assertEqual(catalog.get_book("0").title, "0")
            provider.get_book.assert_called_once_with("0")
            self.assertEqual([catalog.get_book(str(i)).title for i in range(1, 4)], ["1", "2", "3"])
        self.assertEqual(provider.get_book.call_count, 4)


class DoubanLookupDiagnosticTests(unittest.TestCase):
    def test_http_error_reports_only_category_stage_and_status(self):
        from douban_weread.doubao_batch import _BatchDoubanSearch

        response = SimpleNamespace(status=429, body="untrusted upstream response")
        search = _BatchDoubanSearch(transport=lambda *_: response)
        row, = process_books([Book("测试")], search=search, wish=None, lookup=None, shelf=None, write=False)
        self.assertEqual(row["douban"], "lookup_error")
        self.assertEqual(row["douban_error"], {"stage": "search", "category": "rate_limited", "http_status": 429})
        self.assertNotIn("untrusted", str(row))

    def test_detail_timeout_does_not_print_raw_exception(self):
        from douban_weread.doubao_batch import _BatchDoubanSearch, _DoubanLookupError

        def transport(*args):
            raise TimeoutError("untrusted upstream detail")

        search = _BatchDoubanSearch(transport=transport)
        with self.assertRaises(_DoubanLookupError) as captured:
            search.get_by_subject_id("1")
        self.assertEqual(captured.exception.diagnostic, {"stage": "detail", "category": "timeout"})
        self.assertNotIn("untrusted", str(captured.exception))


class DirectDoubanUrlTests(unittest.TestCase):
    def test_explicit_link_uses_details_even_when_title_search_is_forbidden(self):
        from douban_weread.doubao_batch import _BatchDoubanSearch

        urls = []

        def transport(url, _headers):
            urls.append(url)
            if "/subject_search" in url:
                return SimpleNamespace(status=403, body="forbidden")
            return SimpleNamespace(status=200, body='<span property="v:itemreviewed">夜晚的潜水艇</span>')

        search = _BatchDoubanSearch(transport=transport)
        lookup = Mock()
        lookup.lookup.return_value = SimpleNamespace(kind=WeReadLookupKind.NOT_FOUND, selected_edition=None)
        rows = process_books(
            parse_books([
                {"title": "夜晚的潜水艇"},
                {"douban_url": "https://book.douban.com/subject/35005045/?from=test"},
            ]),
            search=search, wish=None, lookup=lookup, shelf=None, write=False,
        )
        self.assertEqual(rows[0]["douban_error"]["http_status"], 403)
        self.assertEqual(rows[0]["douban_message"], "豆瓣搜索暂不可用")
        self.assertEqual(rows[1]["douban"], "matched")
        self.assertEqual(rows[1]["title"], "夜晚的潜水艇")
        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[1], "https://book.douban.com/subject/35005045/")
        lookup.lookup.assert_called_once()

    def test_rejects_lookalike_host_or_pending_choice_with_url(self):
        for url in ("https://book.douban.com.example/subject/1/", "https://book.douban.com@localhost/subject/1/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                parse_books([{"douban_url": url}])
        with self.assertRaises(ValueError):
            parse_books([{"douban_url": "https://book.douban.com/subject/1/", "subject_id": "1"}])
