import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from douban_weread import doubao_batch as batch, ego_handoff, ego_local
from douban_weread.core.models import Edition
from douban_weread.inbox_weread import WeReadEditionLookup
from douban_weread.inbox_wish import WishFlowKind
from douban_weread.providers.weread import WeReadSearchCandidate


TITLE, ISBN = "百岁人生", "9787508685076"
NAMES = ["琳达·格拉顿", "安德鲁·斯科特"]
BOOK = batch.Book(TITLE, "、".join(NAMES))


class AuthorTests(unittest.TestCase):
    def setUp(self):
        self.edition = Edition(TITLE, authors=["[英]琳达·格拉顿（Lynda Gratton）",
                                              "[英]安德鲁·斯科特（Andrew Scott）"],
                               isbn=ISBN, douban_id="30245089")
        self.search = Mock()
        self.search.search_by_title.return_value = [self.edition]
        self.search.search_by_isbn.return_value = self.edition
        self.search.get_by_subject_id.return_value = self.edition
        self.search._search_subject_ids.return_value = ["30245089"]
        self.wr = Edition("百岁人生：长寿时代的生活和工作", authors=[" ".join(NAMES)],
                          isbn=ISBN, weread_id="11")
        self.provider = Mock()
        self.provider.search_books.return_value = [WeReadSearchCandidate("11", self.wr.title)]
        self.provider.get_book.return_value = self.wr
        self.wish = Mock()
        self.wish.commit.return_value = SimpleNamespace(kind=WishFlowKind.WRITTEN)
        self.shelf = Mock()
        self.shelf.shelf_book_ids.side_effect = [set(), {"11"}]
        self.shelf.add_to_shelf.return_value = {"succ": 1}

    def process(self, book):
        row, = batch.process_books([book], search=self.search, wish=self.wish, shelf=self.shelf,
                                   lookup=WeReadEditionLookup(self.provider), write=True)
        return row

    def test_two_authors_resolve_then_use_douban_isbn_for_subtitle(self):
        row = self.process(BOOK)
        self.assertEqual((row["douban"], row["weread"]), ("added", "added_verified"))
        self.assertEqual(row["douban_isbn"], ISBN)
        self.wish.commit.assert_called_once_with("30245089")
        self.shelf.add_to_shelf.assert_called_once_with("11")
        self.assertEqual(self.shelf.shelf_book_ids.call_count, 2)

    def test_structured_authors_and_legacy_text_agree(self):
        parsed, = batch.parse_books([{"title": TITLE, "authors": NAMES}])
        self.assertEqual(parsed, BOOK)
        for names in [" / ".join(reversed(NAMES)), "；".join(NAMES), NAMES[0],
                      "[英]琳达·格拉顿 (Lynda Gratton)"]:
            with self.subTest(names=names):
                self.assertEqual(batch._candidates(batch.Book(TITLE, names), self.search), [self.edition])

    def test_malformed_authors_rejected_before_processing(self):
        for fields in ({"authors": []}, {"authors": ["A", ""]}, {"authors": ["A", 1]},
                       {"author": "A", "authors": ["B"]}, {"author": "甲、、乙"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                batch.parse_books([dict(title=TITLE, **fields)])

    def test_conflicting_alias_role_or_second_author_never_write(self):
        for name in ["琳达·格拉顿（Other Author）", "琳达·格拉顿（编）", "琳达·格拉顿、另一人",
                     "琳达·格拉顿、琳达·格拉顿", "琳达·格拉"]:
            with self.subTest(name=name):
                self.assertEqual(self.process(batch.Book(TITLE, name))["douban"], "no_match")
        self.wish.commit.assert_not_called()
        self.shelf.add_to_shelf.assert_not_called()

    def test_multiple_editions_still_require_choice_and_sequel_excluded(self):
        self.search.search_by_title.return_value.extend([
            replace(self.edition, douban_id="2", isbn="9787542669964"),
            replace(self.edition, douban_id="3", title=TITLE + "2")])
        row = self.process(BOOK)
        self.assertEqual(row["douban"], "choose")
        self.assertEqual([c["subject_id"] for c in row["choices"]], ["30245089", "2"])
        self.wish.commit.assert_not_called()
        self.provider.search_books.assert_not_called()

    def test_no_subtitle_shortcut_without_identical_isbn(self):
        self.wr.isbn = "9787542669964"
        self.assertNotIn(self.process(BOOK)["weread"], ("added_verified", "matched"))
        self.shelf.add_to_shelf.assert_not_called()

    def test_independent_path_checks_every_author_and_title(self):
        source = batch._independent_edition(replace(BOOK, isbn=ISBN), {"douban": "lookup_error"})
        self.assertEqual(source.authors, NAMES)
        self.assertFalse(batch._verified_input(source, self.wr))
        self.assertTrue(batch._verified_input(source, replace(self.wr, title=TITLE)))
        self.assertFalse(batch._verified_input(source, replace(self.wr, title=TITLE, authors=[NAMES[0]])))

    def test_ego_checks_the_same_authors_when_resolving_isbn(self):
        self.assertEqual(ego_local.resolve(replace(BOOK, isbn=ISBN), self.search), self.edition)
        with self.assertRaises(ValueError):
            ego_local.resolve(batch.Book(TITLE, "琳达·格拉顿、其他人", ISBN), self.search)

    def test_403_after_resolution_pins_isbn_for_ego_and_keeps_cloud_shelf(self):
        self.check_detail_handoff(403, "forbidden")

    def test_503_after_resolution_pins_isbn_for_ego_and_keeps_cloud_shelf(self):
        self.check_detail_handoff(503, "service_unavailable")

    def check_detail_handoff(self, status, category):
        self.wish.commit.side_effect = batch._DoubanLookupError("detail", category, status)
        self.edition.isbn = "978-7-5086-8507-6"
        row = self.process(BOOK)
        self.assertEqual((row["douban"], row["weread"]), ("write_error", "added_verified"))
        with patch.object(ego_handoff, "sign", return_value="test") as sign:
            ego_handoff.attach([row], [BOOK], "123", None)
        self.assertEqual(sign.call_args.args[0], [["wish", "30245089", ISBN, TITLE, BOOK.author, ""]])

    def test_fixed_subject_with_conflicting_metadata_cannot_write(self):
        wrong = replace(BOOK, douban_url="https://book.douban.com/subject/30245089/",
                        isbn="9787542669964")
        self.assertEqual(self.process(wrong)["douban"], "no_match")
        self.wish.commit.assert_not_called()
        self.shelf.shelf_book_ids.assert_not_called()

    def test_invalid_isbn_does_not_authorize_writes(self):
        self.edition.isbn = self.wr.isbn = "9787508685077"
        self.process(batch.Book(TITLE, isbn=self.edition.isbn))
        self.wish.commit.assert_not_called()
        self.shelf.add_to_shelf.assert_not_called()
