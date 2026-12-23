"""weread-omni adapter: catalog reads and shelf writes through the local CLI.

This module wraps the community `weread-omni` CLI (installed under
``tools/omni`` in the repository) so the bot can use it as a drop-in
replacement for the official WeChatReading Agent Gateway when
``WEREAD_API_KEY`` is not configured, and as the only implementation for
state-changing shelf operations such as adding a book to the user's shelf.

Environment knobs:
- ``WEREAD_OMNI_ENABLED``: set to 0/false/off to disable the adapter entirely.
- ``WEREAD_OMNI_NODE``: absolute path to the Node.js binary (default /usr/local/bin/node).
- ``WEREAD_OMNI_CLI``: absolute path to the weread-omni cli.js entry.
- ``WEREAD_OMNI_ACCOUNT``: account alias when more than one account is configured.
- ``WEREAD_OMNI_TIMEOUT``: per-command timeout in seconds (default 45).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from douban_weread.core.models import Edition
from douban_weread.providers.weread.client import (
    WeReadAuthError,
    WeReadProviderError,
    WeReadSearchCandidate,
    _as_bool_flag,
    _normalize_isbn,
    _normalize_publish_time,
    _optional_int,
    _optional_text,
    _people_field,
)


_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_CLI = _REPO_ROOT / "tools" / "omni" / "node_modules" / "weread-omni" / "dist" / "cli.js"
_DEFAULT_NODE = "/usr/local/bin/node"

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}


def _env_flag(name: str, default: str = "") -> bool:
    value = os.getenv(name, default).strip().lower()
    return value in _TRUTHY


class WeReadOmniClient:
    """Read/search/shelf-write client backed by the local weread-omni CLI."""

    def __init__(
        self,
        *,
        node_bin: str | None = None,
        cli_path: str | None = None,
        account: str | None = None,
        timeout: float | None = None,
    ) -> None:
        self.node_bin = (node_bin or os.getenv("WEREAD_OMNI_NODE", "") or _DEFAULT_NODE).strip()
        self.cli_path = Path(cli_path or os.getenv("WEREAD_OMNI_CLI", "") or _DEFAULT_CLI)
        self.account = (account or os.getenv("WEREAD_OMNI_ACCOUNT", "")).strip() or None
        if timeout is None:
            raw = os.getenv("WEREAD_OMNI_TIMEOUT", "").strip()
            timeout = float(raw) if raw else 45.0
        self.timeout = timeout

    # ------------------------------------------------------------------ utils

    def available(self) -> bool:
        """True when the Node binary and the CLI entry both exist on disk."""
        try:
            return Path(self.node_bin).exists() and self.cli_path.exists()
        except OSError:
            return False

    def _command(self, args: list[str]) -> list[str]:
        command = [self.node_bin, str(self.cli_path)]
        if self.account:
            command += ["--account", self.account]
        return command + args

    def _run(self, *args: str) -> Any:
        command = self._command(list(args))
        try:
            completed = subprocess.run(  # noqa: S603 - fixed local runtime, no shell
                command,
                env={k: v for k, v in os.environ.items()
                     if k not in {"DOUBAN_COOKIE", "WEREAD_API_KEY", "WEREAD_API_KEY_FILE"}},
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise WeReadProviderError(
                f"weread-omni runtime not found: {self.node_bin}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise WeReadProviderError("weread-omni command timed out") from exc

        if completed.returncode != 0:
            raise _error_from_stderr(completed.stderr, completed.returncode)

        stdout = (completed.stdout or "").strip()
        if not stdout:
            return {}
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise WeReadProviderError("weread-omni returned invalid JSON") from exc
        if isinstance(payload, dict) and payload.get("error"):
            raise _error_from_message(str(payload["error"]))
        return payload

    # --------------------------------------------------------------- reads

    def search_books(self, keyword: str, *, count: int = 10) -> list[WeReadSearchCandidate]:
        query = keyword.strip()
        if not query:
            return []

        payload = self._run(
            "search",
            "books",
            query,
            "--count",
            str(max(1, min(count, 100))),
            "--json",
        )
        books = payload.get("books") if isinstance(payload, dict) else None
        if not isinstance(books, list):
            raise WeReadProviderError("weread-omni search response is missing the books array")

        candidates: list[WeReadSearchCandidate] = []
        seen: set[str] = set()
        for item in books:
            if not isinstance(item, dict):
                continue
            raw_info = item.get("bookInfo")
            info = raw_info if isinstance(raw_info, dict) else item
            book_id = str(info.get("bookId") or "").strip()
            title = str(info.get("title") or "").strip()
            if not book_id or not title or book_id in seen:
                continue
            seen.add(book_id)
            candidates.append(
                WeReadSearchCandidate(
                    book_id=book_id,
                    title=title,
                    author=_optional_text(info.get("author")),
                    publisher=_optional_text(info.get("publisher")),
                    soldout=_as_bool_flag(info.get("soldout")),
                    deep_link=_optional_text(info.get("deepLink")),
                    search_idx=_optional_int(item.get("searchIdx")),
                    source_metadata={"provider": "weread_omni"},
                )
            )
        return candidates

    def get_book(self, book_id: str) -> Edition | None:
        normalized_id = book_id.strip()
        if not normalized_id:
            return None

        payload = self._run("book", "info", normalized_id, "--json")
        if not isinstance(payload, dict):
            return None
        title = _optional_text(payload.get("title"))
        if not title:
            return None

        returned_id = _optional_text(payload.get("bookId")) or normalized_id
        author_raw = payload.get("author")
        translator_raw = payload.get("translator")
        return Edition(
            title=title,
            authors=_people_field(author_raw),
            translators=_people_field(translator_raw),
            publisher=_optional_text(payload.get("publisher")),
            publish_date=_normalize_publish_time(payload.get("publishTime")),
            isbn=_normalize_isbn(payload.get("isbn")),
            cover_url=_optional_text(payload.get("cover")),
            weread_id=returned_id,
            source_metadata={
                "provider": "weread_omni",
                "deep_link": payload.get("deepLink"),
                "raw_author": author_raw,
                "raw_translator": translator_raw,
            },
        )

    def doctor(self) -> dict[str, object]:
        payload = self._run("doctor", "--json")
        return payload if isinstance(payload, dict) else {}

    def shelf_book_ids(self) -> set[str]:
        """Read the full shelf once and keep only IDs in the caller."""
        payload = self._run("shelf", "sync", "--full", "--json")
        books = payload.get("books") if isinstance(payload, dict) else None
        if not isinstance(books, list):
            raise WeReadProviderError("Unexpected WeRead shelf response")
        ids = set()
        for entry in books:
            book_id = entry.get("bookId") if isinstance(entry, dict) else None
            if isinstance(book_id, bool) or not isinstance(book_id, (int, str)) or not str(book_id).strip():
                raise WeReadProviderError("WeRead shelf contains an entry without an ID")
            ids.add(str(book_id).strip())
        return ids

    # -------------------------------------------------------------- writes

    def add_to_shelf(self, book_id: str) -> dict[str, object]:
        """Add one WeRead book to the account shelf (state-changing)."""
        normalized_id = book_id.strip()
        if not normalized_id:
            raise WeReadProviderError("WeRead bookId is required to add to shelf")
        payload = self._run("shelf", "add", normalized_id, "--json")
        return payload if isinstance(payload, dict) else {"result": payload}


def omni_client_if_available() -> WeReadOmniClient | None:
    """Return a configured client when the adapter is enabled and installed."""
    if os.getenv("WEREAD_OMNI_ENABLED", "1").strip().lower() in _FALSY:
        return None
    client = WeReadOmniClient()
    return client if client.available() else None


# ------------------------------------------------------------- error helpers


def _error_from_stderr(stderr: str, returncode: int) -> WeReadProviderError:
    text = (stderr or "").strip()
    message = text
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("error"):
            message = str(payload["error"])
    if not message:
        message = f"weread-omni exited with code {returncode}"
    return _error_from_message(message)


def _error_from_message(message: str) -> WeReadProviderError:
    lowered = message.casefold()
    auth_markers = (
        "no weread accounts",
        "weread-omni login",
        "not authenticated",
        "authentication",
        "auth.status",
        "logged out",
        "session expired",
    )
    if any(marker in lowered for marker in auth_markers):
        return WeReadAuthError(f"weread-omni: {message}")
    return WeReadProviderError(f"weread-omni: {message}")
