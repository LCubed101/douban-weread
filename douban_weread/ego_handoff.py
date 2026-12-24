"""Signed, short-lived Douban-only handoffs. No user secrets in the transport."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import time
from pathlib import Path

from douban_weread.inbox_wish import default_interest_provider

KEY = Path.home() / ".config/douban-weread/ego-sign.pem"
TTL = 24 * 3600
TOKEN = re.compile(r"(?<![\w-])DW1\.([A-Za-z0-9_-]{24,40000})\.([A-Za-z0-9_-]{86})(?![A-Za-z0-9_-])")
# Use Node's native Ed25519 implementation on both platforms. Only public
# material and signatures leave the signing process.
_CRYPTO = r"""
const c=require('node:crypto'),fs=require('node:fs');
const [op,arg]=process.argv.slice(1), msg=fs.readFileSync(0);
if(op==='verify'||op==='verify-release'){
  const key=c.createPublicKey({key:Buffer.from(arg,'base64url'),format:'der',type:'spki'});
  const [body,sig]=msg.toString().split('.');
  const prefix=op==='verify-release'?'WR1.':'DW1.';
  if(key.asymmetricKeyType!=='ed25519'||!c.verify(null,Buffer.from(prefix+body),key,Buffer.from(sig,'base64url')))process.exit(1);
}else{
  if(op==='init'&&!fs.existsSync(arg)){
    const {privateKey}=c.generateKeyPairSync('ed25519');
    fs.writeFileSync(arg,privateKey.export({type:'pkcs8',format:'pem'}),{mode:0o600,flag:'wx'});
  }
  const key=c.createPrivateKey(fs.readFileSync(arg));
  if(key.asymmetricKeyType!=='ed25519')process.exit(1);
  process.stdout.write(op==='init'?c.createPublicKey(key).export({type:'spki',format:'der'}).toString('base64url'):c.sign(null,msg,key).toString('base64url'));
}
"""


def _crypto(op, arg, message=""):
    node = os.environ.get("WEREAD_OMNI_NODE") or shutil.which("node")
    if not node:
        raise ValueError("Node unavailable")
    result = subprocess.run([node, "-e", _CRYPTO, op, str(arg)], input=message,
                            capture_output=True, text=True, timeout=5, env={})
    if result.returncode:
        raise ValueError("Invalid handoff or signing configuration")
    return result.stdout


def public_key(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists():
        check_key(path)
    return _crypto("init", path)


def check_key(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Expected a private signing key")


def account_tag(uid):
    if not uid or not re.fullmatch(r"[0-9]{1,20}", uid):
        raise ValueError("Missing account binding")
    return hashlib.sha256(("douban-wish-v1/" + uid).encode()).hexdigest()[:24]


def sign(jobs, uid, path, *, now=None):
    check_key(path)
    payload = [int(time.time() if now is None else now), secrets.token_hex(8), account_tag(uid), jobs]
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()).decode().rstrip("=")
    if len(body) > 40000:
        raise ValueError("Oversized handoff")
    message = "DW1." + body
    return message + "." + _crypto("sign", path, message)


def verify(token, pub, *, now=None):
    from douban_weread.doubao_batch import parse_books
    match = TOKEN.fullmatch(token)
    if not match or not re.fullmatch(r"[A-Za-z0-9_-]{59}", pub):
        raise ValueError("Malformed handoff")
    body, sig = match.groups()
    _crypto("verify", pub, body + "." + sig)
    issued, nonce, account, jobs = json.loads(base64.urlsafe_b64decode(body + "==="))
    age = (time.time() if now is None else now) - issued
    if not -120 <= age <= TTL or not re.fullmatch("[a-f0-9]{16}", nonce) or not re.fullmatch("[a-f0-9]{24}", account):
        raise ValueError("Invalid or expired handoff")
    result = []
    if not 1 <= len(jobs) <= 20:
        raise ValueError("Invalid handoff size")
    for mode, sid, isbn, title, author, choice in jobs:
        if mode not in ("wish", "check") or not re.fullmatch("[0-9]{0,20}", sid):
            raise ValueError("Unexpected job")
        url = f"https://book.douban.com/subject/{sid}/" if sid else ""
        book, = parse_books([dict(title=title, author=author, isbn=isbn, douban_url=url, subject_id=choice)])
        result.append((mode, book))
    return issued, nonce, account, result


def attach(rows, books, uid, path):
    """Only the authorized --apply branch can call this. Keep unknown POSTs read-only."""
    from douban_weread.doubao_batch import EGO_HANDOFF_HTTP, _subject_from_url
    targets, jobs = [], []
    for row, book in zip(rows, dict.fromkeys(books), strict=True):
        error = row.get("douban_error", {})
        if row["douban"] not in ("lookup_error", "write_error") or error.get("http_status") not in EGO_HANDOFF_HTTP:
            continue
        stage = error.get("stage")
        if stage not in ("search", "detail", "interest", "auth", "post", "readback"):
            continue
        mode = "check" if stage in ("post", "readback") or error.get("mutation_attempted") else "wish"
        url = row.get("douban_url") or book.douban_url
        sid = _subject_from_url(url) if url else ""
        # After cloud resolution pin the exact edition, including its ISBN.
        isbn = row.get("douban_isbn") or book.isbn
        choice = "" if sid else book.subject_id
        jobs.append([mode, sid, isbn, book.title, book.author, choice])
        targets.append(row)
    if not jobs:
        return
    try:
        token = sign(jobs, uid, path)
    except (OSError, ValueError, subprocess.SubprocessError):
        for row in targets:
            row["douban_local"] = "handoff_unavailable"
        return
    for row, job in zip(targets, jobs):
        row["douban_local"] = "verify_only" if job[0] == "check" else "handoff_ready"
    targets[0]["local_handoff"] = token


def main():
    parser = argparse.ArgumentParser(description="Pair with the Mac. Prints public key and a read-only receipt.")
    parser.add_argument("--pair", required=True, action="store_true")
    parser.add_argument("--subject", required=True)
    parser.add_argument("--isbn", required=True)
    args = parser.parse_args()
    user = default_interest_provider()._validate_local_cookie()
    if not user.ok or not re.fullmatch("[0-9]{1,20}", args.subject) or not re.fullmatch("[0-9]{13}", args.isbn):
        raise SystemExit("Pairing requires the configured Douban account and a known edition")
    pub = public_key(KEY)
    token = sign([["check", args.subject, args.isbn, "", "", ""]], user.user_id, KEY)
    print("DWPK1." + pub)
    print(token)


if __name__ == "__main__":
    main()
