"""Signed subscriptions from one paired Doubao session. No shelf writes here."""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

from douban_weread.doubao_batch import _valid_isbn
from douban_weread.ego_handoff import _crypto, check_key

ROOT = Path.home() / ".local/share/douban-weread/release-watch"
RECEIPT = re.compile(r"(?<![\w-])WR1\.([A-Za-z0-9_-]{24,40000})\.([A-Za-z0-9_-]{86})(?![A-Za-z0-9_-])")


def pairing(cfg):
    return hashlib.sha256((cfg["session"] + "/" + cfg["public"]).encode()).hexdigest()


def _entry(fields):
    bid, isbn, title, authors, link = fields
    if (not re.fullmatch(r"[0-9]{1,20}", bid) or not _valid_isbn(isbn)
            or not isinstance(title, str) or not title.strip() or len(title) > 300
            or not isinstance(authors, list) or len(authors) > 30
            or any(not isinstance(a, str) or not a.strip() or len(a) > 200 for a in authors)
            or not isinstance(link, str)
            or (link and not re.fullmatch(r"https://weread\.qq\.com/book-detail\?type=1&v=[\w-]+", link))):
        raise ValueError("Invalid pending edition")
    return dict(book_id=bid, isbn=isbn, title=title, authors=authors, link=link,
                status="coming_soon", submitted=False)


def attach_releases(rows, key):
    """Sign one batch only after the normal resolver has confirmed its pending rows."""
    targets = []
    jobs = []
    for row in rows:
        job = row.pop("_watch", None)
        if row.get("weread") != "coming_soon":
            continue
        row["release_watch"] = "unavailable"
        if job is not None:
            targets.append(row)
            jobs.append(job)
    if not jobs:
        return
    try:
        check_key(key)
        for job in jobs:
            _entry(job)
        payload = json.dumps([int(time.time()), jobs], ensure_ascii=False, separators=(",", ":"))
        body = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        if len(body) > 40000 or len(jobs) > 20:
            return
        message = "WR1." + body
        targets[0]["release_handoff"] = message + "." + _crypto("sign", key, message)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError):
        return
    for row in targets:
        row["release_watch"] = "handoff_ready"


def _decode(match, pub, since):
    body, sig = match.groups()
    _crypto("verify-release", pub, body + "." + sig)
    issued, jobs = json.loads(base64.urlsafe_b64decode(body + "==="))
    if (not isinstance(issued, int) or not since <= issued <= time.time() + 120
            or not isinstance(jobs, list) or not 1 <= len(jobs) <= 20):
        raise ValueError("Invalid subscription receipt")
    return [_entry(job) for job in jobs]


def save_state(path, state):
    """Call under the release-watch lock, shared with the quarterly checker."""
    temp = path.with_suffix(".tmp")
    with temp.open("w") as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def receive_releases(db, responses, cfg, root=ROOT):
    """Accept only signed responses since opt-in. Keep no chat text or raw receipts."""
    path = root / "state.json"
    if not path.is_file():
        return 0
    unseen = {}
    for response in responses:
        for match in RECEIPT.finditer(response):
            digest = hashlib.sha256(match[0].encode()).hexdigest()
            if not db.execute("SELECT 1 FROM seen WHERE digest=?", (digest,)).fetchone():
                unseen[digest] = match
    if not unseen:
        return 0
    with (root / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = json.loads(path.read_text())
        if state.get("pairing") != pairing(cfg):
            return 0
        entries = state["books"]
        count = len(entries)
        accepted = []
        for digest, match in unseen.items():
            try:
                batch = _decode(match, cfg["public"], state["enabled_since"])
            except (ValueError, TypeError, KeyError):
                continue
            for book in batch:
                # Include completed and uncertain writes in deduplication.
                if not any(b["book_id"] == book["book_id"] or b["isbn"] == book["isbn"] for b in entries):
                    entries.append(book)
            accepted.append((digest, int(time.time())))
        if len(entries) != count:
            save_state(path, state)
        db.executemany("INSERT OR IGNORE INTO seen VALUES(?,?)", accepted)
        return len(entries) - count
