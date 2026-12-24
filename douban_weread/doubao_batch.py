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
from dataclasses import dataclass, replace
from http.client import HTTPException
from pathlib import Path
from threading import Lock
from time import perf_counter
from urllib.error import URLError
from urllib.parse import urlsplit

from douban_weread.core.models import Edition
from douban_weread.inbox_weread import WEREAD_LOOKUP_ERRORS, WeReadEditionLookup, WeReadLookupKind
from douban_weread.inbox_wish import DoubanWishFlow, WISH_FLOW_ERRORS, WishFlowKind
from douban_weread.providers.douban import DoubanBookSearchClient, DoubanProviderError
from douban_weread.providers.douban.normalize import normalize_isbn
from douban_weread.providers.douban.interest import DoubanBookInterestClient
from douban_weread.inbox_wish import _read_cookie_env
from douban_weread.providers.weread import WeReadClient, WeReadProviderError, omni_client_if_available
from douban_weread.reconciliation import ReconciliationAction


@dataclass(frozen=True)
class Book:
    title: str = ""
    author: str = ""
    isbn: str = ""
    subject_id: str = ""
    douban_url: str = ""

    @property
    def authors(self) -> list[str]:
        return _split_authors(self.author) if self.author else []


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
        fields = {"title", "author", "authors", "isbn", "subject_id", "douban_url"}
        if not isinstance(item, dict) or item.keys() - fields:
            raise ValueError("Unexpected book fields")
        if "authors" in item:
            item = item.copy()
            names = item.pop("authors")
            if ("author" in item or not isinstance(names, list) or not names
                    or any(not isinstance(n, str) or not n.strip() for n in names)):
                raise ValueError("Expected an unambiguous author list")
            # Keep the existing hashable Book and signed handoff wire format.
            item["author"] = "、".join(n.strip() for n in names)
        if any(not isinstance(v, str) or len(v) > 200 for v in item.values()):
            raise ValueError("Expected short string fields")
        book = Book(**{key: val.strip() for key, val in item.items()})
        if any(not _author_identity(name)[0] for name in book.authors):
            raise ValueError("Empty author")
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


def _split_authors(value: str) -> list[str]:
    # Never split a western name on spaces or a family-name comma.
    return [part.strip() for part in re.split(r"[、/／;；]|(?<=[\u3400-\u9fff）)])[,，](?=\s*[\u3400-\u9fff\[])", value)]


_LATIN_ALIAS = re.compile(r"(?<=[\u3400-\u9fff])\s*\(([A-Z][a-zA-Z.'’-]*(?:\s+[A-Z][a-zA-Z.'’-]*)+)\)$")


def _author_identity(value: str) -> tuple[str, str]:
    value = unicodedata.normalize("NFKC", value).strip()
    if value.startswith("[") and "]" in value:
        value = value.split("]", 1)[1].strip()
    alias = _LATIN_ALIAS.search(value)
    if alias:
        value = value[:alias.start()]
    return "".join(value.casefold().split()), title_key(alias[1]) if alias else ""


def _authors_match(requested: list[str], listed: list[str]) -> bool:
    if not requested:
        return True
    expected = [_author_identity(n) for n in requested]
    names = [name for field in listed for name in _split_authors(field)]
    # WeRead sometimes returns one space-delimited field. Only use a split
    # corroborated by the supplied individual Chinese names.
    if len(names) == 1 and len(expected) > 1 and all(re.search(r"[\u3400-\u9fff]", n) for n in requested):
        names = names[0].split()
    actual = [_author_identity(n) for n in names]
    if len(expected) > 1 and len(expected) != len(actual):
        return False
    if len({key for key, _ in expected}) != len(expected):
        return False
    for key, alias in expected:
        matches = [other for name, other in actual if name == key]
        if not key or len(matches) != 1 or (alias and alias != matches[0]):
            return False
    return True


def _matches_input(book: Book, edition: Edition) -> bool:
    return bool(edition.douban_id
                and (not book.title or title_key(edition.title) == title_key(book.title))
                and (not book.isbn or normalize_isbn(edition.isbn) == normalize_isbn(book.isbn))
                and _authors_match(book.authors, edition.authors))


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
        if _matches_input(book, edition)
    }.values())


_PRESERVED = {
    ReconciliationAction.NOOP_ALREADY_READING: "reading",
    ReconciliationAction.NOOP_ALREADY_READ: "read",
    ReconciliationAction.REVIEW_OTHER_WISH_EDITION: "other_edition_wish",
}


EGO_HANDOFF_HTTP = {403: "forbidden", 503: "service_unavailable"}
_PAUSE_HTTP = {**EGO_HANDOFF_HTTP, 418: "upstream_rejected", 429: "rate_limited"}


class _DoubanLookupError(DoubanProviderError):
    def __init__(self, stage, category, http_status=None):
        super().__init__(f"Douban {stage} lookup failed: {category}")
        self.diagnostic = {"stage": stage, "category": category}
        if http_status is not None:
            self.diagnostic["http_status"] = http_status


class _BatchInterest(DoubanBookInterestClient):
    """Distinguish rejection before a write from an uncertain mutation."""

    stage = "interest"
    handoff_error = None

    def _request(self, method, url, *, body=None):
        if method == "POST":
            self.stage = "post"
        response = super()._request(method, url, body=body)
        if response.status in EGO_HANDOFF_HTTP:
            self.handoff_error = {
                "stage": self.stage, "category": EGO_HANDOFF_HTTP[response.status],
                "http_status": response.status, "mutation_attempted": self.stage in ("post", "readback"),
            }
        if method == "POST":
            self.stage = "readback"
        return response

    def mark_wish(self, subject_id, *, confirmed=False):
        self.stage = "auth"
        try:
            return super().mark_wish(subject_id, confirmed=confirmed)
        finally:
            self.stage = "interest"


class _BatchDoubanSearch(DoubanBookSearchClient):
    _paused: tuple[str, str, int] | None = None

    def _get_text(self, url):
        stage = "search" if urlsplit(url).path == "/subject_search" else "detail"
        # A blocked search does not prevent an explicitly provided subject URL.
        # Once details are blocked no new edition can be verified this batch.
        if self._paused and self._paused[0] in (stage, "detail"):
            error = _DoubanLookupError(*self._paused)
            error.diagnostic["skipped"] = True
            raise error
        try:
            return super()._get_text(url)
        except DoubanProviderError as exc:
            status = re.fullmatch(r"Douban request failed with HTTP ([1-5][0-9]{2})", str(exc))
            if status:
                code = int(status.group(1))
                category = _PAUSE_HTTP.get(code, "http_error")
                if code in _PAUSE_HTTP:
                    self._paused = (stage, category, code)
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


_WEREAD_ERRORS = WEREAD_LOOKUP_ERRORS + (OSError, HTTPException)


def _resolve_douban(book, row, search):
    try:
        candidates = _candidates(book, search)
    except (DoubanProviderError, ValueError, OSError, HTTPException) as exc:
        row["douban"] = "lookup_error"
        diagnostic = getattr(exc, "diagnostic", {"category": "provider_error"})
        row["douban_error"] = diagnostic
        row["douban_message"] = {
            "search": "豆瓣搜索暂不可用",
            "detail": "豆瓣书籍详情暂不可用",
        }.get(diagnostic.get("stage"), "豆瓣查询暂不可用")
        return None
    if not candidates:
        row["douban"] = "no_match"
        return None
    if book.subject_id:
        candidates = [edition for edition in candidates if edition.douban_id == book.subject_id]
        if not candidates:
            row["douban"] = "invalid_choice"
            return None
    if len(candidates) != 1:
        row["douban"] = "choose"
        row["choices"] = [
            {"subject_id": e.douban_id, "title": e.title, "authors": e.authors,
             "publisher": e.publisher, "date": e.publish_date, "isbn": e.isbn}
            for e in candidates
        ]
        return None
    edition = candidates[0]
    if edition.isbn:
        isbn = normalize_isbn(edition.isbn)
        if not _valid_isbn(isbn):
            row["douban"] = "invalid_isbn"
            return None
        edition = replace(edition, isbn=isbn)
        row["douban_isbn"] = isbn
    row["title"] = edition.title
    row["douban_url"] = f"https://book.douban.com/subject/{edition.douban_id}/"
    row["douban"] = "matched"
    return edition


def _commit_wish(wish, edition, row):
    if wish is None:
        row["douban"] = "wish_unavailable"
        return
    client = getattr(wish, "interest_provider", None)
    if isinstance(client, _BatchInterest):
        client.handoff_error = None
    try:
        result = wish.commit(edition.douban_id)
    except WISH_FLOW_ERRORS + (HTTPException,) as exc:
        row["douban"] = "write_error"
        if isinstance(exc, _DoubanLookupError):
            row["douban_error"] = exc.diagnostic
        elif isinstance(client, _BatchInterest) and client.handoff_error:
            row["douban_error"] = client.handoff_error
        if row.get("douban_error", {}).get("http_status") in EGO_HANDOFF_HTTP and edition.isbn:
            row["douban_isbn"] = edition.isbn
        return
    if result.kind is WishFlowKind.WRITTEN:
        row["douban"] = "added"
    elif result.kind is WishFlowKind.ALREADY_WISH:
        row["douban"] = "already_wish"
    else:
        row["douban"] = _PRESERVED.get(getattr(result.decision, "action", None), "blocked")


def _independent_edition(book, row):
    # Never use a failed choice or a conflicting subject as evidence.
    if book.subject_id or row["douban"] in {"choose", "invalid_choice", "invalid_isbn"}:
        return None
    if book.douban_url and row["douban"] == "no_match":
        return None
    if not book.isbn and not (book.title and book.authors):
        row["weread"] = "insufficient_metadata"
        return None
    row["weread_source"] = "input"
    return Edition(title=book.title, authors=book.authors,
                   isbn=normalize_isbn(book.isbn))


def _valid_isbn(isbn: str | None) -> bool:
    if not isbn:
        return False
    if re.fullmatch(r"97[89][0-9]{10}", isbn):
        return sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(isbn)) % 10 == 0
    if re.fullmatch(r"[0-9]{9}[0-9X]", isbn):
        return sum((10 - i) * (10 if ch == "X" else int(ch)) for i, ch in enumerate(isbn)) % 11 == 0
    return False


def _verified_input(source, selected):
    # An independent ISBN is the only edition identifier when Douban is down.
    return (_valid_isbn(source.isbn) and source.isbn == selected.isbn
            and _authors_match(source.authors, selected.authors)
            and (not source.title or title_key(source.title) == title_key(selected.title)))


def _coming_soon(catalog, source, *, track=False):
    """Never give the shelf writer a pending ID, including when subscribing."""
    if not source.title or not _valid_isbn(source.isbn):
        return None
    if not isinstance(catalog, (_BatchCatalog, WeReadClient)):
        return None
    match = None
    for candidate in catalog.search_coming_soon(source.title, count=20):
        if (not re.fullmatch(r"[0-9]{1,20}", candidate.book_id)
                or title_key(candidate.title) != title_key(source.title)
                or (candidate.author and not _authors_match(source.authors, [candidate.author]))):
            continue
        detail = catalog.get_book(candidate.book_id)
        # The regular client can fall back to the requested ID for an incomplete
        # response. Require the returned ID itself here, plus title, authors and ISBN.
        if (not detail or str(detail.source_metadata.get("raw", {}).get("bookId")) != candidate.book_id
                or not _verified_input(source, detail)):
            continue
        if match is not None:
            return {"weread": "needs_confirmation"}
        match = {"weread": "coming_soon"}
        for link in (detail.source_metadata.get("deep_link"), candidate.deep_link):
            if isinstance(link, str) and re.fullmatch(r"https://weread\.qq\.com/book-detail\?type=1&v=[\w-]+", link):
                match["deep_link"] = link
                break
        if track:
            match["_watch"] = [candidate.book_id, detail.isbn, detail.title,
                               source.authors or detail.authors, match.get("deep_link", "")]
    return match


def _read_weread(lookup, edition, independent, *, track=False):
    if lookup is None:
        return {"weread": "catalog_unavailable"}, None
    try:
        result = lookup.lookup(edition)
    except _WEREAD_ERRORS:
        return {"weread": "lookup_error"}, None
    if result.kind is not WeReadLookupKind.EXACT:
        try:
            pending = _coming_soon(getattr(lookup, "provider", None), edition, track=track)
        except _WEREAD_ERRORS:
            # A failed supplemental search cannot negate a known alternative.
            if result.kind is WeReadLookupKind.NOT_FOUND:
                return {"weread": "lookup_error"}, None
            pending = None
        if pending:
            return pending, None
        return {"weread": result.kind.value}, None
    selected = result.selected_edition
    if not selected or not selected.weread_id:
        return {"weread": "no_id"}, None
    if independent and not _verified_input(edition, selected):
        return {"weread": "needs_confirmation"}, None
    data = {"weread": "matched"}
    if result.deep_link:
        data["deep_link"] = result.deep_link
    return data, selected.weread_id


def process_books(books: list[Book], *, search, wish, lookup, shelf, write: bool,
                  weread_only=False, douban_only=False, track_pending=False) -> list[dict]:
    results = []
    queued = []
    matched = []
    # One owner of the catalog/cache. Reads can overlap the next serial Douban
    # lookup, but mutations on both platforms stay on the caller's thread.
    with ThreadPoolExecutor(max_workers=1) as reader:
        for book in dict.fromkeys(books):
            row = {"title": book.title or book.douban_url, "douban": "skipped"}
            results.append(row)
            edition = None if weread_only else _resolve_douban(book, row, search)
            if not douban_only:
                source = edition or _independent_edition(book, row)
                if source:
                    unverified = edition is None and bool(book.douban_url)
                    future = reader.submit(_read_weread, lookup, source, edition is None,
                                           track=track_pending and write and not unverified and not weread_only)
                    queued.append((row, future, unverified))
            if write and edition:
                _commit_wish(wish, edition, row)
        for row, future, unverified_url in queued:
            data, book_id = future.result()
            row.update(data)
            if not write or not book_id:
                continue
            if unverified_url:
                row["weread"] = "needs_confirmation"
            elif shelf is None:
                row["weread"] = "shelf_adapter_unavailable"
            else:
                matched.append((row, book_id))
    if matched:
        _sync_shelf(matched, shelf)
    return results


def _sync_shelf(matched: list[tuple[dict, str]], shelf) -> None:
    try:
        before = shelf.shelf_book_ids()
    except _WEREAD_ERRORS:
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
        except _WEREAD_ERRORS:
            pending[book_id] = "write_unverified"
    after = set()
    if pending:
        try:
            after = shelf.shelf_book_ids()
        except _WEREAD_ERRORS:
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
    if search is not None:
        transport = search._transport

        def timed_transport(url, headers):
            stage = "douban_search" if urlsplit(url).path == "/subject_search" else "douban_detail"
            return _time_call(metrics, lock, stage, transport, url, headers)

        search._transport = timed_transport
    if provider is None:
        return
    get_books = provider.search_books
    get_book = provider.get_book

    def timed_search(*args, **kwargs):
        return _time_call(metrics, lock, "weread_search", get_books, *args, **kwargs)

    def timed_detail(*args, **kwargs):
        return _time_call(metrics, lock, "weread_detail", get_book, *args, **kwargs)

    provider.search_books = timed_search
    provider.get_book = timed_detail
    if isinstance(provider, WeReadClient):
        get_pending = provider.search_coming_soon

        def timed_pending(*args, **kwargs):
            return _time_call(metrics, lock, "weread_coming_soon", get_pending, *args, **kwargs)

        provider.search_coming_soon = timed_pending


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
        self.searches = {}
        self.search_hits = 0

    def search_books(self, keyword, *, count=10):
        return self._search(keyword, count, coming_soon=False)

    def search_coming_soon(self, keyword, *, count=10):
        if not isinstance(self.provider, WeReadClient):
            return []
        return self._search(keyword, count, coming_soon=True)

    def _search(self, keyword, count, *, coming_soon):
        # The previous search can stop at an exact match mid-window.
        for future in self.pending.values():
            future.cancel()
        wait(self.pending.values())
        self.pending.clear()
        if not keyword.strip():
            return []
        key = (keyword, count, coming_soon)
        if key in self.searches:
            self.search_hits += 1
        else:
            search = self.provider.search_coming_soon if coming_soon else self.provider.search_books
            self.searches[key] = search(keyword, count=count)
        candidates = self.searches[key]
        # Never prefetch unrelated items from mixed search.
        self.order = [] if coming_soon else list(dict.fromkeys(candidate.book_id for candidate in candidates))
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
            if edition.weread_id and edition.weread_id != book_id:
                raise WeReadProviderError("Unexpected WeRead detail identity")
            self.details[book_id] = edition
        return edition


def _catalog_provider():
    """Use the same in-process client as the WeRead CLI. Never retry on another account."""
    key = os.getenv("WEREAD_API_KEY", "").strip()
    path = os.getenv("WEREAD_API_KEY_FILE", "").strip()
    if not key and path:
        key_file = Path(path).expanduser()
        if not key_file.is_file() or key_file.stat().st_mode & 0o077:
            raise ValueError("Expected a private key file")
        with key_file.open(encoding="utf-8") as stream:
            key = stream.read(4097).strip()
        if not key.startswith("wrk-") or len(key) > 4096 or any(c.isspace() for c in key):
            raise ValueError("Invalid key file")
    if key:
        return WeReadClient(api_key=key, skill_version=os.getenv("WEREAD_SKILL_VERSION") or "1.0.7")
    return omni_client_if_available()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Allow writes to configured accounts")
    parser.add_argument("--track-pending", action="store_true",
                        help="Include a signed pending-release receipt for authorized image sync")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--weread-only", action="store_true", help="Read WeRead directly from input metadata")
    mode.add_argument("--douban-only", action="store_true", help="Skip WeRead entirely")
    parser.add_argument("--timing", action="store_true", help="Include read-only lookup timings")
    parser.add_argument("--detail-workers", type=int, choices=(1, 2, 3),
                        help="Maximum concurrent WeRead details for read-only runs")
    args = parser.parse_args(argv)
    if args.apply and args.weread_only:
        parser.error("--weread-only is read-only")
    if args.track_pending and (not args.apply or args.douban_only or os.getenv("DOUBAN_EGO_HANDOFF") != "1"):
        parser.error("--track-pending requires paired, two-platform --apply")
    if args.detail_workers is None:
        args.detail_workers = 1 if args.apply else 3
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
        provider = shelf = wish = None
        if not args.douban_only:
            try:
                provider = _catalog_provider()
            except _WEREAD_ERRORS:
                pass
            if write and provider is not None:
                try:
                    shelf = omni_client_if_available()
                except _WEREAD_ERRORS:
                    pass
        search = None if args.weread_only else _BatchDoubanSearch()
        if write:
            try:
                interest = _BatchInterest(cookie=_read_cookie_env())
                wish = DoubanWishFlow(search_provider=search, interest_provider=interest)
            except WISH_FLOW_ERRORS:
                pass
        metrics = {}
        if args.timing:
            _attach_lookup_timers(search, provider, metrics)
        with ExitStack() as stack:
            executor = None
            if args.detail_workers > 1 and provider is not None:
                executor = stack.enter_context(ThreadPoolExecutor(max_workers=args.detail_workers))
            catalog = _BatchCatalog(provider, executor, args.detail_workers)
            lookup = WeReadEditionLookup(provider=catalog) if provider is not None else None
            start = perf_counter()
            rows = process_books(
                books, search=search, wish=wish, lookup=lookup, shelf=shelf, write=write,
                weread_only=args.weread_only, douban_only=args.douban_only,
                track_pending=args.track_pending,
            )
            if write and os.getenv("DOUBAN_EGO_HANDOFF") == "1":
                from douban_weread.ego_handoff import KEY, attach
                if args.track_pending:
                    from douban_weread.release_handoff import attach_releases
                    attach_releases(rows, KEY)
                user = interest._validate_local_cookie() if wish is not None else None
                attach(rows, books, user.user_id if user and user.ok else None, KEY)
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
            "weread_search_cache_hits": catalog.search_hits,
            "weread_provider": type(provider).__name__ if provider is not None else None,
        }
    print(json.dumps(output, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
