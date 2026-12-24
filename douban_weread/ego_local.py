"""One Mac check of signed cloud receipts. No Feishu runtime or model invocation."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path

from douban_weread.doubao_batch import (
    _BatchDoubanSearch, _candidates, _matches_input, _valid_isbn,
)
from douban_weread.ego_handoff import TOKEN, TTL, verify
from douban_weread.providers.douban.normalize import normalize_isbn
from douban_weread.resolver import compare_editions
from douban_weread.storage import ReadingHistoryIndex

ROOT = Path.home() / ".local/share/douban-weread/ego"
JS = Path(__file__).resolve().parents[1] / "scripts/ego_wish.js"
DOUBAO = Path.home() / "Library/Application Support/doubao_cli/app/current/doubao"
EGO = Path.home() / ".local/bin/ego-browser"
HUMAN = {"human", "human_check", "paused"}
KNOWN = HUMAN | {"read", "reading", "wish", "added_verified", "version_conflict", "review",
                 "other_edition_review", "account_mismatch", "empty", "unverified", "done"}


class Search(_BatchDoubanSearch):
    """Reuse only successful public reads for one reconciliation."""
    def __init__(self):
        super().__init__()
        self.previous = 0
        self._fetch_subject = lru_cache(maxsize=64)(self._fetch_subject)

    def _get_text(self, url):
        time.sleep(max(0, 1.2 - (time.monotonic() - self.previous)))
        self.previous = time.monotonic()
        return super()._get_text(url)


def describe(edition):
    if not edition.douban_id or not re.fullmatch("[0-9]{1,20}", edition.douban_id):
        raise ValueError("Invalid subject")
    if not _valid_isbn(edition.isbn):
        raise ValueError("Missing or invalid ISBN")
    return dict(id=edition.douban_id, title=edition.title, isbn=edition.isbn)


def resolve(book, search):
    if book.isbn and not book.douban_url:
        # The normal single-ISBN client returns the first hit. An unattended
        # handoff must also reject duplicate subjects and conflicting input.
        ids = search._search_subject_ids(normalize_isbn(book.isbn), limit=20)
        choices = [search.get_by_subject_id(i) for i in ids]
        if None in choices:
            raise ValueError("Incomplete ISBN results")
        choices = [e for e in choices if _matches_input(book, e)]
    else:
        choices = _candidates(book, search)
    if book.subject_id:
        choices = [e for e in choices if e.douban_id == book.subject_id]
    if len(choices) != 1:
        raise ValueError("Edition needs review")
    return choices[0]


def plan(book, mode, search, history):
    edition = resolve(book, search)
    target = describe(edition)
    if mode == "check":
        return target, [], False
    if not history.status().complete:
        raise ValueError("History incomplete")
    if history.get(edition.douban_id):
        return target, [], False
    for entry in history.find_title_candidates(edition.title, limit=30):
        candidate = search.get_by_subject_id(entry.subject_id)
        if not candidate or compare_editions(edition, candidate).same_work:
            raise ValueError("Check existing edition")
    others = {}
    for candidate in search.search_by_title(edition.title, count=20):
        if candidate.douban_id != edition.douban_id and compare_editions(edition, candidate).same_work:
            others[candidate.douban_id] = describe(candidate)
    return target, list(others.values()), True


def ego(job):
    # Treat all CLI output except the fixed status line as private.
    script = JS.read_text() + "\nconsole.log('DW_RESULT:'+await runEgo(" + json.dumps(job) + "));"
    p = subprocess.run([str(EGO), "nodejs"], input=script, capture_output=True,
                       text=True, timeout=180)
    lines = re.findall(r"^DW_RESULT:([a-z_]+)$", p.stdout + "\n" + p.stderr, re.M)
    if p.returncode or len(lines) != 1 or lines[0] not in KNOWN:
        raise RuntimeError("Unexpected Ego response")
    return lines[0]


def operate(job):
    status = ego(job)
    if status not in HUMAN:
        ego({"finish": True})
    return status


def excerpts(session):
    if not re.fullmatch(r"[0-9]{1,30}", session):
        raise ValueError("Invalid session")
    p = subprocess.run([str(DOUBAO), "--export", session], capture_output=True, timeout=60)
    if p.returncode or len(p.stdout) > 32_000_000:
        raise RuntimeError("Export unavailable")
    # Use only assistant output. Never persist or log conversation history.
    return [item["response"] for item in json.loads(p.stdout)
            if isinstance(item, dict) and isinstance(item.get("response"), str)]


def database(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, issued INTEGER, token TEXT, pos INTEGER, "
               "state TEXT, subject TEXT, updated INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS seen (digest TEXT PRIMARY KEY, received INTEGER)")
    return db


def receive(db, responses, pub):
    now = int(time.time())
    for response in responses:
        for match in TOKEN.finditer(response):
            token = match[0]
            digest = hashlib.sha256(token.encode()).hexdigest()
            if db.execute("SELECT 1 FROM seen WHERE digest=?", (digest,)).fetchone():
                continue
            try:
                issued, nonce, _, jobs = verify(token, pub)
            except (ValueError, TypeError, KeyError):
                continue
            for pos in range(len(jobs)):
                db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,'pending','',?)",
                           (nonce + "-" + str(pos), issued, token, pos, now))
            db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)", (digest, now))
    db.execute("UPDATE jobs SET token=NULL WHERE issued<?", (now - TTL,))
    db.execute("UPDATE jobs SET state='expired' WHERE token IS NULL AND state IN ('pending','human','human_check','paused','checking')")


def process(db, pub, *, resume=False, browser=operate, search_factory=Search, history=None):
    history = history or ReadingHistoryIndex()
    for key, token, pos, prior, old_id in db.execute(
        "SELECT id,token,pos,state,subject FROM jobs WHERE token IS NOT NULL AND state IN "
        "('pending','human','human_check','paused','checking') ORDER BY (state='pending'),rowid").fetchall():
        if prior in HUMAN and not resume:
            return prior
        sid = old_id
        def update(state):
            db.execute("UPDATE jobs SET state=?,subject=?,updated=? WHERE id=?", (state, sid, int(time.time()), key))
        try:
            issued, nonce, account, jobs = verify(token, pub)
            if key != nonce + "-" + str(pos):
                raise ValueError("Mismatched receipt")
            mode, book = jobs[pos]
            if prior in {"checking", "human_check"}:
                mode = "check"  # interruption during a possible write
            target, others, write = plan(book, mode, search_factory(), history)
            if old_id and old_id != target["id"]:
                raise ValueError("Edition changed")
            sid = target["id"]
            if time.time() - issued > TTL:
                update("expired")
                continue
            update("checking")  # durable before handing any write to the browser
            result = browser(dict(account=account, target=target, others=others, write=write,
                                  resume=resume and prior in HUMAN))
            resume = False
            update(result)
            if result in HUMAN:
                return result
            if result in {"added_verified", "wish", "reading", "read"}:
                state = {"added_verified":"wish", "wish":"wish", "reading":"do", "read":"collect"}[result]
                existing = history.get(sid)
                if existing is None:
                    history.set_state(sid, target["title"], state)
        except Exception:
            # Never re-submit after an uncertain result. Retain the subject
            # for review, without saving private exception bodies.
            db.execute("UPDATE jobs SET state='review',subject=?,updated=? WHERE id=? "
                       "AND state IN ('pending','checking','human','human_check','paused')",
                       (sid, int(time.time()), key))
    return "done"


def notify():
    msg = 'display notification "请在 Ego Lite 完成豆瓣验证，再打开项目中的「验证后继续」" with title "Douban-Weread"'
    subprocess.run(["/usr/bin/osascript", "-e", msg], capture_output=True, timeout=12)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--status", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (ROOT / "lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        db = database(ROOT / "jobs.sqlite3")
        if args.status:
            for row in db.execute("SELECT subject,state,datetime(updated,'unixepoch','localtime') FROM jobs ORDER BY updated DESC LIMIT 20"):
                print(*row)
            return
        cfg = json.loads((ROOT / "pair.json").read_text())
        if not args.resume:
            from douban_weread.release_handoff import ROOT as RELEASE_ROOT, receive_releases
            paused = db.execute("SELECT 1 FROM jobs WHERE state IN ('human','human_check','paused')").fetchone()
            if paused and not (RELEASE_ROOT / "state.json").is_file():
                return
            responses = excerpts(cfg["session"])
            try:
                receive_releases(db, responses, cfg)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, sqlite3.Error):
                # A busy watch list can be retried from the same export on the next poll.
                print("Release import deferred", file=sys.stderr)
            if paused:
                return
            receive(db, responses, cfg["public"])
        if process(db, cfg["public"], resume=args.resume) in HUMAN:
            notify()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Local handoff unavailable:", type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
