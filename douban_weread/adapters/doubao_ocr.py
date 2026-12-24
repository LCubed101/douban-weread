"""Optional Doubao (Ark) vision OCR with local-first fallback.

Default behavior stays local-only: RapidOCR runs on the machine and images
never leave it. When ``DOUBAO_API_KEY`` and ``DOUBAO_OCR_MODEL`` are both set,
the hybrid recognizer retries with the Doubao vision model only when local
OCR cannot produce a usable book hint, so normal covers cost nothing.

Environment knobs:
- ``DOUBAO_API_KEY``: Volcengine Ark API key (kept local, never logged).
- ``DOUBAO_OCR_MODEL``: model or inference-endpoint id with image input enabled.
- ``DOUBAO_API_BASE``: defaults to https://ark.cn-beijing.volces.com/api/v3
- ``DOUBAO_OCR_TIMEOUT``: request timeout in seconds (default 45).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from douban_weread.adapters.local_ocr import LocalImageOcr, LocalOcrError
from douban_weread.inbox_ocr import extract_book_hint


DEFAULT_API_BASE = "https://ark.cn-beijing.volces.com/api/v3"

_RECOGNIZE_PROMPT = (
    "请识别这张图片里的书籍信息，用于在豆瓣检索。"
    "严格按以下格式逐行输出，不要输出任何解释或其它内容：\n"
    "第一行：《书名》（书名号必须保留；多本书时只输出最主要的一本）\n"
    "第二行：作者姓名（不知道就留空）\n"
    "第三行：出版社（不知道就留空）\n"
    "第四行：ISBN（能看清就输出，否则留空）"
)


class DoubaoOcrError(RuntimeError):
    """Raised when the Doubao vision endpoint cannot serve an OCR request."""


class DoubaoImageOcr:
    """Vision OCR adapter backed by a Doubao multimodal model on Ark."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        api_base: str = DEFAULT_API_BASE,
        timeout: float = 45.0,
        transport: Callable[[str, dict[str, str], bytes, float], str] | None = None,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model.strip()
        if not self.api_key or not self.model:
            raise DoubaoOcrError("DOUBAO_API_KEY and DOUBAO_OCR_MODEL are both required")
        self.api_base = api_base.rstrip("/")
        self.timeout = timeout
        self._transport = transport or self._http_post

    @classmethod
    def from_env(cls) -> DoubaoImageOcr | None:
        api_key = os.getenv("DOUBAO_API_KEY", "").strip()
        model = os.getenv("DOUBAO_OCR_MODEL", "").strip()
        if not api_key or not model:
            return None
        raw_timeout = os.getenv("DOUBAO_OCR_TIMEOUT", "").strip()
        return cls(
            api_key=api_key,
            model=model,
            api_base=os.getenv("DOUBAO_API_BASE", "").strip() or DEFAULT_API_BASE,
            timeout=float(raw_timeout) if raw_timeout else 45.0,
        )

    async def recognize(self, image_bytes: bytes) -> tuple[str, ...]:
        if not image_bytes:
            raise DoubaoOcrError("Downloaded Feishu image is empty")
        return await asyncio.to_thread(self._recognize_sync, bytes(image_bytes))

    def _recognize_sync(self, image_bytes: bytes) -> tuple[str, ...]:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        body = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _RECOGNIZE_PROMPT},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{encoded}"},
                        },
                    ],
                }
            ],
            "temperature": 0.0,
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        raw = self._transport(
            f"{self.api_base}/chat/completions",
            headers,
            json.dumps(body, ensure_ascii=False).encode("utf-8"),
            self.timeout,
        )
        try:
            payload = json.loads(raw)
            content = payload["choices"][0]["message"]["content"]
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise DoubaoOcrError("Doubao vision returned an unexpected response shape") from exc

        if isinstance(content, list):
            text = "".join(
                str(part.get("text", "")) for part in content if isinstance(part, dict)
            )
        else:
            text = str(content or "")
        return tuple(line.strip() for line in text.splitlines() if line.strip())

    @staticmethod
    def _http_post(url: str, headers: dict[str, str], body: bytes, timeout: float) -> str:
        request = Request(url, data=body, headers=headers, method="POST")  # noqa: S310 - fixed provider URL
        try:
            with urlopen(request, timeout=timeout) as response:  # noqa: S310 - expected provider URL
                charset = response.headers.get_content_charset() or "utf-8"
                return response.read().decode(charset, errors="replace")
        except HTTPError as exc:
            raise DoubaoOcrError(f"Doubao vision request failed with HTTP {exc.code}") from exc
        except URLError as exc:
            raise DoubaoOcrError(f"Doubao vision request failed: {exc.reason}") from exc


class HybridImageOcr:
    """Configurable OCR order: local-first by default, or Doubao-first on request.

    ``DOUBAO_OCR_MODE=doubao_first`` sends every image to the Doubao vision
    model first (when configured) and uses local RapidOCR only as the safety
    net. The default ``fallback`` mode keeps local OCR primary and only calls
    Doubao when the local hint is unusable.
    """

    def __init__(
        self,
        local: Any = None,
        doubao: DoubaoImageOcr | None = None,
        mode: str | None = None,
    ) -> None:
        self.local = local or LocalImageOcr()
        self.doubao = doubao if doubao is not None else DoubaoImageOcr.from_env()
        self.mode = (mode or os.getenv("DOUBAO_OCR_MODE", "fallback")).strip().lower()

    async def recognize(self, image_bytes: bytes) -> tuple[str, ...]:
        if self.mode in {"doubao_first", "doubao", "first"} and self.doubao is not None:
            try:
                doubao_lines = await self.doubao.recognize(image_bytes)
                if doubao_lines:
                    return doubao_lines
            except DoubaoOcrError as exc:
                print(f"Doubao-first OCR failed, using local OCR: {exc}", file=sys.stderr)
            return await self.local.recognize(image_bytes)

        local_lines: tuple[str, ...] = ()
        try:
            local_lines = await self.local.recognize(image_bytes)
        except Exception as exc:  # noqa: BLE001 - local failure may still fall back
            if self.doubao is None:
                raise
            print(f"Local OCR failed before Doubao fallback: {type(exc).__name__}", file=sys.stderr)

        if extract_book_hint(local_lines).usable:
            return local_lines
        if self.doubao is None:
            return local_lines

        try:
            doubao_lines = await self.doubao.recognize(image_bytes)
        except DoubaoOcrError as exc:
            print(f"Doubao vision OCR failed: {exc}", file=sys.stderr)
            return local_lines
        return doubao_lines or local_lines


def default_image_recognizer() -> HybridImageOcr:
    return HybridImageOcr()
