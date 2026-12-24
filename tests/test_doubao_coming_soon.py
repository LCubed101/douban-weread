"""Offline Gateway fixtures. A pre-release listing is neither readable nor a shelf receipt."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from douban_weread import doubao_batch as batch
from douban_weread.core.models import Edition
from douban_weread.inbox_weread import WeReadEditionLookup
from douban_weread.providers.weread import WeReadClient


BOOKS = [
    batch.Book("像女孩那样丢球", "艾丽斯·玛丽恩·杨", "9787532191741"),
    batch.Book("我的风暴，我的庇护所", "阿兰达蒂·洛伊", "9787513363815"),
]
LINK = "https://weread.qq.com/book-detail?type=1&v=fixture"


def group(title, *items, scope=3):
    return {"title": title, "scope": scope, "books": [{"bookInfo": info} for info in items]}


class ComingSoonTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.shelf = Mock()
        self.shelf.shelf_book_ids.side_effect = [set(), {"1"}]
        self.shelf.add_to_shelf.return_value = {"succ": 1}
        self.details = {
            str(i): dict(bookId=str(i), title=b.title, author="[美]" + b.author if i == 1 else "[印]" + b.author,
                         isbn=b.isbn, deepLink=LINK + str(i))
            for i, b in enumerate(BOOKS, 1)
        }
        self.listings = [dict(bookId=i, title=d["title"], author=d["author"], soldout=1)
                         for i, d in self.details.items()]
        self.regular = []
        self.groups = [group("待上架", *self.listings)]
        self.client = WeReadClient(api_key="wrk-test", skill_version="1.0.7", transport=self.transport)

    def transport(self, url, headers, body):
        query = json.loads(body)
        self.calls.append(query)
        if query["api_name"] == "/store/search":
            if query["scope"] == 0:
                self.assertIn(query["keyword"], query["context"])
                payload = {"results": self.groups}
            else:
                self.assertEqual(query["scope"], 10)
                payload = {"results": self.regular}
        else:
            self.assertEqual(query["api_name"], "/book/info")
            payload = self.details[query["bookId"]]
        return SimpleNamespace(status=200, body=json.dumps(payload))

    def process(self, *books, write=False, resolved=False):
        search, wish = Mock(), Mock()
        if resolved:
            b, = books
            search.search_by_isbn.return_value = Edition(
                b.title, authors=[b.author], isbn=b.isbn, douban_id="123")
            wish.commit.return_value = SimpleNamespace(kind=batch.WishFlowKind.ALREADY_WISH)
        else:
            search.search_by_isbn.return_value = None
        catalog = batch._BatchCatalog(self.client)
        return batch.process_books(list(books), search=search, wish=wish, shelf=self.shelf, write=write,
                                   lookup=WeReadEditionLookup(catalog), weread_only=not write)

    def test_real_pair_keeps_order_and_official_links_without_writing(self):
        rows = self.process(*BOOKS)
        self.assertEqual([row["weread"] for row in rows], ["coming_soon"] * 2)
        self.assertEqual([row["deep_link"] for row in rows], [LINK + "1", LINK + "2"])
        self.assertEqual([q["keyword"] for q in self.calls if q.get("scope") == 0],
                         [b.title for b in BOOKS])
        self.shelf.shelf_book_ids.assert_not_called()

    def test_apply_keeps_douban_success_and_does_not_submit_a_pending_book(self):
        row, = self.process(BOOKS[0], write=True, resolved=True)
        self.assertEqual((row["douban"], row["weread"]), ("already_wish", "coming_soon"))
        self.assertEqual(row["deep_link"], LINK + "1")
        self.shelf.add_to_shelf.assert_not_called()

    def test_readable_exact_has_priority_and_no_extra_search(self):
        self.regular = [group("电子书", dict(self.listings[0], soldout=0), scope=17)]
        row, = self.process(BOOKS[0], write=True)
        self.assertEqual(row["weread"], "added_verified")
        self.shelf.add_to_shelf.assert_called_once_with("1")
        self.assertNotIn(0, [q.get("scope") for q in self.calls])

    def test_soldout_and_scope_number_alone_never_mean_coming_soon(self):
        self.regular = [group("电子书", self.listings[0], scope=17)]
        self.groups = [group("下架", self.listings[0])]
        row, = self.process(BOOKS[0], write=True)
        self.assertEqual(row["weread"], "unavailable")
        self.shelf.add_to_shelf.assert_not_called()

    def test_other_groups_or_unrelated_pending_titles_do_not_leak(self):
        self.groups = [group("书单", self.listings[0]), group("待上架", self.listings[1])]
        row, = self.process(BOOKS[0])
        self.assertEqual(row["weread"], "not_found")
        self.assertNotIn("deep_link", row)
        self.assertFalse(any(q["api_name"] == "/book/info" for q in self.calls))

    def test_conflicting_or_missing_metadata_fails_closed(self):
        original = self.details["1"]
        for fields in (dict(title=BOOKS[0].title+"2"), dict(author="另一个人"), dict(isbn=""),
                       dict(isbn=BOOKS[1].isbn), dict(bookId="9"), dict(bookId="")):
            with self.subTest(fields=fields):
                self.details["1"] = dict(original, **fields)
                row, = self.process(BOOKS[0], write=True)
                self.assertNotEqual(row["weread"], "coming_soon")
                self.assertNotIn("deep_link", row)
        self.shelf.add_to_shelf.assert_not_called()

    def test_distinct_pending_ids_for_same_isbn_need_confirmation(self):
        self.details["3"] = dict(self.details["1"], bookId="3")
        self.groups = [group("待上架", self.listings[0], dict(self.listings[0], bookId="3"))]
        row, = self.process(BOOKS[0], write=True)
        self.assertEqual(row["weread"], "needs_confirmation")
        self.assertNotIn("deep_link", row)
        self.shelf.add_to_shelf.assert_not_called()

    def test_no_fabricated_or_non_weread_link(self):
        self.details["1"]["deepLink"] = "https://weread.qq.com.example.org/book-detail?type=1&v=x"
        row, = self.process(BOOKS[0])
        self.assertEqual(row["weread"], "coming_soon")
        self.assertNotIn("deep_link", row)

    def test_mixed_search_cache_does_not_reuse_regular_search_and_deduplicates_ids(self):
        self.groups = [group("电子书", self.listings[0], scope=17),
                       group("待上架", self.listings[0], self.listings[0])]
        del self.details["1"]["deepLink"]
        self.listings[0]["deepLink"] = LINK + "1"
        cache = batch._BatchCatalog(self.client)
        lookup = WeReadEditionLookup(cache)
        source = Edition(BOOKS[0].title, authors=[BOOKS[0].author], isbn=BOOKS[0].isbn)
        for _ in range(2):
            data, book_id = batch._read_weread(lookup, source, True)
            self.assertEqual(data, {"weread": "coming_soon", "deep_link": LINK + "1"})
            self.assertIsNone(book_id)
        self.assertEqual([q.get("scope") for q in self.calls], [10, 10, 0, None])

    def test_unverified_or_missing_isbn_never_promotes_a_title(self):
        b = BOOKS[0]
        for isbn in ("", "9787532191742"):
            row, = self.process(batch.Book(b.title, b.author, isbn))
            self.assertEqual(row["weread"], "not_found")
        self.assertNotIn(0, [q.get("scope") for q in self.calls])

    def test_mixed_search_failure_is_not_a_catalog_miss(self):
        self.client.search_coming_soon = Mock(side_effect=TimeoutError("private"))
        row, = self.process(BOOKS[0])
        self.assertEqual(row["weread"], "lookup_error")
        self.assertNotIn("private", str(row))
        self.regular = [group("电子书", self.listings[0], scope=17)]
        row, = self.process(BOOKS[0])
        self.assertEqual(row["weread"], "unavailable")
