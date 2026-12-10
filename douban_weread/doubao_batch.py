"""Compact, non-interactive book-list entry point for a host agent."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack
from dataclasses import dataclass
from threading import Lock
from time import perf_counter
from urllib.error import URLError
from urllib.parse import urlsplit

from douban_weread.core.models import Edition
from douban_weread.inbox_weread import WEREAD_LOOKUP_ERRORS, WeReadEditionLookup, WeReadLookupKind
from douban_weread.inbox_wish import DoubanWishFlow, WISH_FLOW_ERRORS, WishFlowKind
from douban_weread.providers.douban import DoubanBookSearchClient, DoubanProviderError
from douban_weread.providers.douban.normalize import normalize_isbn
from douban_weread.providers.weread.omni import omni_client_if_available
from douban_weread.reconciliation import ReconciliationAction


@dataclass(frozen=True)
class Book:
    title: str = ""
    author: str = ""
    isbn: str = ""
    subject_id: str = ""
    douban_url: str = ""


def _subject_from_url(value: str) -> str:
    parsed = urlsplit(value)
    path = re.fullmatch(r"/subject/([0-9]{1,20})/?", parsed.path)
    if parsed.scheme not in {"http", "https"} or parsed.netloc != "book.douban.com" or not path:
        raise ValueError("Expected a Douban Book subject URL")
    return path.group(1)


def parse_books(value: object) -> list[Book]:
    if not isinstance(value, list) or not 1 <= len(value) <= 20:
        raise ValueError("Expected an array of 1–20 books")
    books = []
    for item in value:
        fields = {"title", "author", "isbn", "subject_id", "douban_url"}
        if not isinstance(item, dict) or item.keys() - fields:
            raise ValueError("Unexpected book fields")
        if any(not isinstance(v, str) or len(v) > 200 for v in item.values()):
            raise ValueError("Expected short string fields")
        book = Book(**{key: val.strip() for key, val in item.items()})
        if not book.title and not book.douban_url:
            raise ValueError("Expected a title or Douban URL")
        if book.douban_url:
            _subject_from_url(book.douban_url)
            if book.subject_id:
                raise ValueError("Choose a URL or a pending subject ID")
        if book.subject_id and not (book.subject_id.isascii() and book.subject_id.isdigit()):
            raise ValueError("Invalid subject ID")
        if book.isbn and not normalize_isbn(book.isbn):
            raise ValueError("Invalid ISBN")
        books.append(book)
    return books


def title_key(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def author_key(value: str) -> str:
    value = title_key(value)
    if value.startswith("[") and "]" in value:
        value = value.split("]", 1)[1]
    return "".join(value.split())


def _candidates(book: Book, search) -> list[Edition]:
    if book.douban_url:
        subject = _subject_from_url(book.douban_url)
        edition = search.get_by_subject_id(subject)
        editions = [edition] if edition and edition.douban_id == subject else []
    elif book.isbn:
        edition = search.search_by_isbn(normalize_isbn(book.isbn))
        editions = [edition] if edition and normalize_isbn(edition.isbn) == normalize_isbn(book.isbn) else []
    else:
        editions = search.search_by_title(book.title, count=20)
    return list({
        edition.douban_id: edition for edition in editions
        if edition.douban_id
        and (not book.title or title_key(edition.title) == title_key(book.title))
        and (not book.isbn or normalize_isbn(edition.isbn) == normalize_isbn(book.isbn))
        and (not book.author or author_key(book.author) in {author_key(a) for a in edition.authors})
    }.values())


_PRESERVED = {
    ReconciliationAction.NOOP_ALREADY_READING: "reading",
    ReconciliationAction.NOOP_ALREADY_READ: "read",
    ReconciliationAction.REVIEW_OTHER_WISH_EDITION: "other_edition_wish",
}


class _DoubanLookupError(DoubanProviderError):
    def __init__(self, stage, category, http_status=None):
        super().__init__(f"Douban {stage} lookup failed: {category}")
        self.diagnostic = {"stage": stage, "category": category}
        if http_status is not None:
            self.diagnostic["http_status"] = http_status


class _BatchDoubanSearch(DoubanBookSearchClient):
    def _get_text(self, url):
        stage = "search" if urlsplit(url).path == "/subject_search" else "detail"
        try:
            return super()._get_text(url)
        except DoubanProviderError as exc:
            status = re.fullmatch(r"Douban request failed with HTTP ([1-5][0-9]{2})", str(exc))
            if status:
                code = int(status.group(1))
                category = {403: "forbidden", 418: "upstream_rejected", 429: "rate_limited"}.get(code, "http_error")
                raise _DoubanLookupError(stage, category, code) from exc
            if isinstance(exc.__cause__, URLError):
                reason = exc.__cause__.reason
                category = "timeout" if isinstance(reason, TimeoutError) else "network_error"
                raise _DoubanLookupError(stage, category) from exc
            raise _DoubanLookupError(stage, "provider_error") from exc
        except TimeoutError as exc:
            raise _DoubanLookupError(stage, "timeout") from exc
        except OSError as exc:
            raise _DoubanLookupError(stage, "network_error") from exc


def process_books(books: list[Book], *, search, wish, lookup, shelf, write: bool) -> list[dict]:
    results = []
    matched = []
    for book in dict.fromkeys(books):
        row = {"title": book.title or book.douban_url}
        results.append(row)
        try:
            candidates = _candidates(book, search)
        except DoubanProviderError as exc:
            row["douban"] = "lookup_error"
            diagnostic = getattr(exc, "diagnostic", {"category": "provider_error"})
            row["douban_error"] = diagnostic
            row["douban_message"] = {
                "search": "豆瓣搜索暂不可用",
                "detail": "豆瓣书籍详情暂不可用",
            }.get(diagnostic.get("stage"), "豆瓣查询暂不可用")
            continue
        if not candidates:
            row["douban"] = "no_match"
            continue
        if book.subject_id:
            candidates = [edition for edition in candidates if edition.douban_id == book.subject_id]
            if not candidates:
                row["douban"] = "invalid_choice"
                continue
        if len(candidates) != 1:
            row["douban"] = "choose"
            row["choices"] = [
                {"subject_id": e.douban_id, "title": e.title, "authors": e.authors,
                 "publisher": e.publisher, "date": e.publish_date, "isbn": e.isbn}
                for e in candidates
            ]
            continue
        edition = candidates[0]
        row["title"] = edition.title
        row["douban_url"] = f"https://book.douban.com/subject/{edition.douban_id}/"
        if write:
            try:
                result = wish.commit(edition.douban_id)
            except WISH_FLOW_ERRORS:
                row["douban"] = "write_error"
                continue
            if result.kind is WishFlowKind.WRITTEN:
                row["douban"] = "added"
            elif result.kind is WishFlowKind.ALREADY_WISH:
                row["douban"] = "already_wish"
            else:
                row["douban"] = _PRESERVED.get(getattr(result.decision, "action", None), "blocked")
                if row["douban"] == "blocked":
                    continue
        else:
            row["douban"] = "matched"
        try:
            result = lookup.lookup(edition)
        except WEREAD_LOOKUP_ERRORS:
            row["weread"] = "lookup_error"
            continue
        book_id = getattr(result.selected_edition, "weread_id", None)
        if result.kind is not WeReadLookupKind.EXACT or not book_id:
            row["weread"] = result.kind.value if result.kind is not WeReadLookupKind.EXACT else "no_id"
            continue
        if result.deep_link:
            row["deep_link"] = result.deep_link
        if write:
            matched.append((row, book_id))
        else:
            row["weread"] = "matched"
    if matched:
        _sync_shelf(matched, shelf)
    return results


def _sync_shelf(matched: list[tuple[dict, str]], shelf) -> None:
    try:
        before = shelf.shelf_book_ids()
    except WEREAD_LOOKUP_ERRORS:
        for row, _ in matched:
            row["weread"] = "shelf_check_failed"
        return
    pending = {}
    for _, book_id in matched:
        if book_id in before or book_id in pending:
            continue
        try:
            response = shelf.add_to_shelf(book_id)
            pending[book_id] = "submitted_unverified" if response.get("succ") in (1, "1") else "write_unverified"
        except WEREAD_LOOKUP_ERRORS:
            pending[book_id] = "write_unverified"
    after = set()
    if pending:
        try:
            after = shelf.shelf_book_ids()
        except WEREAD_LOOKUP_ERRORS:
            pass
    for row, book_id in matched:
        if book_id in before:
            row["weread"] = "already_on_shelf"
        elif book_id in after:
            row["weread"] = "added_verified" if pending[book_id] == "submitted_unverified" else "present_verified"
        else:
            row["weread"] = pending[book_id]


def _time_call(metrics, lock, name, call, *args, **kwargs):
    start = perf_counter()
    try:
        return call(*args, **kwargs)
    finally:
        elapsed = perf_counter() - start
        with lock:
            metric = metrics.setdefault(name, {"calls": 0, "seconds": 0.0})
            metric["calls"] += 1
            metric["seconds"] += elapsed


def _attach_lookup_timers(search, provider, metrics):
    """Measure requests inside the batch process without exposing queries or payloads."""
    lock = Lock()
    transport = search._transport

    def timed_transport(url, headers):
        stage = "douban_search" if urlsplit(url).path == "/subject_search" else "douban_detail"
        return _time_call(metrics, lock, stage, transport, url, headers)

    search._transport = timed_transport
    get_books = provider.search_books
    get_book = provider.get_book

    def timed_search(*args, **kwargs):
        return _time_call(metrics, lock, "weread_search", get_books, *args, **kwargs)

    def timed_detail(*args, **kwargs):
        return _time_call(metrics, lock, "weread_detail", get_book, *args, **kwargs)

    provider.search_books = timed_search
    provider.get_book = timed_detail


class _BatchCatalog:
    """Reuse successful book details within one invocation."""

    def __init__(self, provider, executor=None, workers=1):
        self.provider = provider
        self.executor = executor
        self.workers = workers
        self.order: list[str] = []
        self.pending = {}
        self.details: dict[str, Edition] = {}
        self.cache_hits = 0

    def search_books(self, keyword, *, count=10):
        # The previous search can stop at an exact match mid-window.
        for future in self.pending.values():
            future.cancel()
        wait(self.pending.values())
        self.pending.clear()
        candidates = self.provider.search_books(keyword, count=count)
        self.order = list(dict.fromkeys(candidate.book_id for candidate in candidates))
        return candidates

    def _get_detail(self, book_id):
        if book_id in self.pending:
            return self.pending.pop(book_id).result()
        # Check the first candidate alone so exact top hits make one request.
        if self.executor is None or book_id not in self.order[1:] or self.pending:
            return self.provider.get_book(book_id)
        start = self.order.index(book_id)
        for candidate_id in self.order[start:start + self.workers]:
            if candidate_id not in self.details:
                self.pending[candidate_id] = self.executor.submit(self.provider.get_book, candidate_id)
        return self.pending.pop(book_id).result()

    def get_book(self, book_id):
        if book_id in self.details:
            self.cache_hits += 1
            return self.details[book_id]
        edition = self._get_detail(book_id)
        if edition is not None:
            self.details[book_id] = edition
        return edition


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Allow writes to configured accounts")
    parser.add_argument("--timing", action="store_true", help="Include read-only lookup timings")
    parser.add_argument("--detail-workers", type=int, choices=(1, 2, 3), default=1,
                        help="Maximum concurrent WeRead details for read-only runs")
    args = parser.parse_args()
    if args.apply and args.detail_workers != 1:
        parser.error("--detail-workers above 1 requires a read-only run")
    if args.apply and args.timing:
        parser.error("--timing requires a read-only run")
    try:
        raw = sys.stdin.read(32769)
        if len(raw) > 32768:
            raise ValueError("Input exceeds limit")
        books = parse_books(json.loads(raw))
    except (ValueError, TypeError):
        print('{"error":"invalid_book_list"}')
        return 2
    write = args.apply
    if write and os.getenv("DOUBAN_DRY_RUN", "").strip().lower() in {"1", "true", "yes", "on"}:
        print('{"error":"dry_run_enabled"}')
        return 2
    try:
        shelf = omni_client_if_available() if write else None
        if write and shelf is None:
            print('{"error":"shelf_adapter_unavailable"}')
            return 2
        search = _BatchDoubanSearch()
        lookup = WeReadEditionLookup()
        metrics = {}
        if args.timing:
            _attach_lookup_timers(search, lookup.provider, metrics)
        with ExitStack() as stack:
            executor = None
            if args.detail_workers > 1:
                executor = stack.enter_context(ThreadPoolExecutor(max_workers=args.detail_workers))
            catalog = _BatchCatalog(lookup.provider, executor, args.detail_workers)
            lookup.provider = catalog
            start = perf_counter()
            rows = process_books(
                books, search=search, wish=DoubanWishFlow(search_provider=search) if write else None,
                lookup=lookup, shelf=shelf, write=write,
            )
            for future in catalog.pending.values():
                future.cancel()
    except Exception:
        print('{"error":"batch_execution_failed_check_account_state"}')
        return 1
    output = rows
    if args.timing:
        for metric in metrics.values():
            metric["seconds"] = round(metric["seconds"], 3)
        output = {
            "results": rows,
            "elapsed_seconds": round(perf_counter() - start, 3),
            "stages": metrics,
            "weread_detail_cache_hits": catalog.cache_hits,
        }
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
