"""Best-effort SQLite cache for public JSON results. Callers decide eligibility."""

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from cross_engine_common import github_token

SEARCH_TTL = 15 * 60
DATA_TTL = 60 * 60
IMMUTABLE_TTL = 7 * 24 * 60 * 60
MAX_BYTES = 250_000_000
_CACHE_ERRORS = (
    sqlite3.Error,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    OverflowError,
)


def _path() -> Path:
    override = os.getenv("CROSS_ENGINE_CACHE_DIR")
    if override:
        return Path(override).expanduser() / "cache.sqlite3"
    root = os.getenv("XDG_CACHE_HOME") or "~/.cache"
    return Path(root).expanduser() / "cross-engine" / "cache.sqlite3"


def _digest(key: object) -> bytes:
    # Version the storage format independently of the public JSON schema.
    data = json.dumps([1, key], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).digest()


@contextmanager
def _transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """Use a short-lived connection per call, safe to share Cache across threads."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=1)
    try:
        with db:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={MAX_BYTES // page_size}")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS entries (
                key BLOB PRIMARY KEY, value BLOB NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, accessed REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS expiry ON entries(expires)")
            db.execute("CREATE INDEX IF NOT EXISTS lru ON entries(accessed)")
            yield db
    finally:
        db.close()


def _make_room(db: sqlite3.Connection, size: int) -> None:
    """Count actual database pages including indexes. Reuse freed pages on insert."""
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    capacity = MAX_BYTES // page_size
    pages = db.execute("PRAGMA page_count").fetchone()[0]
    # Allow for an overflow page and B-tree splits. SQLite enforces the hard cap.
    needed = (size // (page_size - 4)) + 4
    while pages - db.execute("PRAGMA freelist_count").fetchone()[0] + needed > capacity:
        deleted = db.execute(
            "DELETE FROM entries WHERE rowid = "
            "(SELECT rowid FROM entries ORDER BY accessed, rowid LIMIT 1)"
        )
        if not deleted.rowcount:
            break


class Cache:
    def __init__(self, enabled: bool):
        self.enabled = enabled

    def get(self, key: object) -> tuple[dict, float] | None:
        if not self.enabled:
            return None
        try:
            path = _path()
            if not path.is_file():
                return None
            digest = _digest(key)
            with _transaction(path) as db:
                now = time.time()
                row = db.execute(
                    "SELECT value, created FROM entries "
                    "WHERE key=? AND expires>? AND created<=?",
                    (digest, now, now),
                ).fetchone()
                if row is None:
                    return None
                value = json.loads(row[0])
                if not isinstance(value, dict):
                    return None
                db.execute("UPDATE entries SET accessed=? WHERE key=?", (now, digest))
                return value, now - row[1]
        except _CACHE_ERRORS:
            return None

    def put(self, key: object, value: dict, ttl: int) -> None:
        if not self.enabled or ttl <= 0:
            return
        try:
            digest = _digest(key)
            data = json.dumps(value, separators=(",", ":")).encode()
            if len(data) >= MAX_BYTES:
                return
            with _transaction(_path()) as db:
                now = time.time()
                db.execute("DELETE FROM entries WHERE expires<=?", (now,))
                db.execute("DELETE FROM entries WHERE key=?", (digest,))
                _make_room(db, len(data))
                db.execute(
                    "INSERT INTO entries VALUES (?, ?, ?, ?, ?)",
                    (digest, data, now, now + ttl, now),
                )
        except _CACHE_ERRORS:
            # Unavailable, busy or full storage must never fail the online query.
            return


def cmd_cache(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cross-engine cache")
    parser.add_argument("command", choices=("status", "clear"))
    args = parser.parse_args(argv)
    try:
        path = _path()
        live = total = size = 0
        if path.is_file():
            with _transaction(path) as db:
                total, live = db.execute(
                    "SELECT count(*), count(*) FILTER (WHERE expires>?) FROM entries",
                    (time.time(),),
                ).fetchone()
                if args.command == "clear":
                    db.execute("DELETE FROM entries")
                    db.commit()
                    db.execute("VACUUM")
            size = path.stat().st_size
        if args.command == "clear":
            print(f"Cleared {total} entries from {path}")
        else:
            print(
                f"{path}\n{live} active entries, {total - live} expired, {size} bytes"
            )
        return 0
    except _CACHE_ERRORS as exc:
        print(f"cache {args.command} failed: {exc}", file=sys.stderr)
        return 1


cat_cache = ContextVar("cat_cache", default=False)


def enabled() -> bool:
    return os.environ.get("CROSS_ENGINE_CACHE") == "1"


def public_only() -> bool:
    # Custom endpoints and credential-bearing clients may return private data.
    return not github_token() and not any(
        os.getenv(k)
        for k in (
            "SRC_ACCESS_TOKEN",
            "CR_SEARCH_API_KEY",
            "SRC_ENDPOINT",
            "CROSS_ENGINE_SEARCHFOX",
            "SEARCHFOX_URL",
            "WEBKIT_SEARCH_REPO",
            "CR_SEARCH_REPO",
            "CR_SEARCH_PROJECT",
        )
    )


def cached_file(engine, path, ref, fetch):
    """Single-engine cat. Keep provenance off stdout to preserve file contents."""
    import re

    cache = Cache(cat_cache.get() and public_only())
    key = ["cat", engine, path, ref, os.getenv("CR_SEARCH_FALLBACK", "auto")]
    if hit := cache.get(key):
        payload, age = hit
        if isinstance(payload.get("lines"), list):
            print(f"note: {engine} file cache hit, {age:.0f}s old", file=sys.stderr)
            return payload["lines"]
    lines = fetch()
    ttl = IMMUTABLE_TTL if re.fullmatch(r"[a-fA-F0-9]{40}", ref or "") else DATA_TTL
    cache.put(key, {"lines": lines}, ttl)
    return lines
