"""One-use metadata handoff for a trusted local producer, NOT a message receiver.

No caller-supplied paths, network or destination. Never call from Telegram or from
a model. The producer owns the only native ledger and checks actual delivery and
authenticated readback BEFORE consume. The original aeon bind is still required.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys

BASE_SHA = "8c4efebde511e08feb6db35eaa33b2c8d51027c46a7cf516eb16755f62bb63eb"
BASE_COLUMNS = ("id", "mid", "created", "state", "original_hash", "context", "receipt",
                "answer", "attempts", "due", "sent_mid", "sha")
EXTRA = ("marine_wid_digest", "marine_consumed_at")
INDEX = ("CREATE UNIQUE INDEX marine_wid_v1 ON items(marine_wid_digest) "
         "WHERE marine_wid_digest IS NOT NULL")
GUARD = """CREATE TRIGGER marine_guard_v1 BEFORE UPDATE OF state ON items
WHEN OLD.marine_wid_digest IS NOT NULL AND OLD.marine_consumed_at IS NULL
AND OLD.state='dot_uncertain' AND NEW.state='bound'
BEGIN SELECT RAISE(ABORT,'pending_marker'); END"""
CLOSED = {"status": "closed"}


def load_base():
    """Only import the approved sibling release. No mutable PYTHONPATH or source arguments."""
    path = Path(__file__).resolve().with_name("question_relay.py")
    st = path.lstat()
    if (path.is_symlink() or getattr(st, "st_file_attributes", 0) & 0x400
            or not path.is_file() or st.st_nlink != 1 or st.st_size > 64_000):
        raise ValueError()
    blob = path.read_bytes()
    if hashlib.sha256(blob.replace(b"\r\n", b"\n")).hexdigest() != BASE_SHA:
        raise ValueError()
    spec = importlib.util.spec_from_file_location("_pinned_morskoy_relay", path)
    module = importlib.util.module_from_spec(spec)
    # Execute only the bytes just verified, not a stale or substituted .pyc.
    exec(compile(blob, str(path), "exec"), module.__dict__)
    return module


def ensure_schema(base, db, install):
    """Two reservation fields on the existing row, never a second queue of questions."""
    columns = tuple(r[1] for r in db.execute("PRAGMA table_info(items)"))
    if columns == BASE_COLUMNS:
        if not install:
            return False
        db.execute("ALTER TABLE items ADD COLUMN marine_wid_digest TEXT")
        db.execute("ALTER TABLE items ADD COLUMN marine_consumed_at INTEGER")
        db.execute(INDEX)
        db.execute(GUARD)
        return True
    base.require(columns == BASE_COLUMNS + EXTRA, "incompatible_schema")
    found = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name IN ('marine_guard_v1','marine_wid_v1')"))
    base.require(found == {"marine_guard_v1": GUARD, "marine_wid_v1": INDEX}, "incompatible_schema")
    return True


def checked_context(base, raw):
    """Do not surface unrecognised fields or additional history in a damaged record."""
    ctx = base.decode(raw.encode("utf-8"))
    base.exact(ctx, "question", "manual")
    book = ctx["manual"]
    base.exact(book, "name", "edition", "status", "summary", "pages")
    base.require(base.safe_text(ctx["question"], 800) and book["name"] == "OMRON E5@C"
                 and book["edition"] == "H174-E1-18" and base.plain(book["summary"], 700)
                 and book["status"] in ("answer", "reference", "clarify", "specialist", "unsupported", "not_found")
                 and type(book["pages"]) is list and len(book["pages"]) <= 3, "invalid_context")
    for p in book["pages"]:
        base.exact(p, "pdf", "printed", "title")
        base.require(type(p["pdf"]) is int and 1 <= p["pdf"] <= 442 and base.plain(p["title"], 100)
                     and base.matches(p["printed"], r"(?:[AI1-7]-\d{1,3}|\d{1,3})?"), "invalid_context")
    return ctx


def handle(base, store, cmd):
    base.require(type(cmd) is dict and cmd.get("op") in ("reserve", "pending", "consume"))
    op = cmd["op"]
    reserve = op == "reserve"
    base.exact(cmd, "op", "wid", *(() if reserve else ("id",)))
    wid = cmd["wid"]
    base.require(base.matches(wid, base.QID))
    if not reserve:
        base.require(base.matches(cmd["id"], base.QID) and cmd["id"] != wid)
    stamp = base.digest("marine-wake/v1:" + wid)
    with store.transaction() as (db, now, _):
        # The producer mints a fresh random wid, never a private qid or Telegram id.
        base.require(not db.execute("SELECT 1 FROM items WHERE id=?", (wid,)).fetchone(), "id_collision")
        next_row = None
        if reserve:
            next_row = db.execute("SELECT id,created FROM items WHERE state='queued' ORDER BY rowid LIMIT 1").fetchone()
        if not ensure_schema(base, db, install=next_row is not None):
            return {"status": "empty"} if reserve else CLOSED
        row = db.execute("SELECT id,created,state,receipt,marine_consumed_at FROM items WHERE marine_wid_digest=?",
                         (stamp,)).fetchone()
        if row is not None:
            if (not base.matches(row["id"], base.QID) or not now - base.TTL < row["created"] <= now
                    or row["state"] != "dot_uncertain" or row["receipt"] is not None
                    or row["marine_consumed_at"] is not None):
                return CLOSED
            if reserve:
                # A crash while returning metadata never selects the next question.
                return {"status": "reserved", "id": row["id"], "expires": row["created"] + base.TTL}
            if row["id"] != cmd["id"]:
                return CLOSED
            if op == "pending":
                return {"status": "pending"}
            raw = db.execute("SELECT context FROM items WHERE id=?", (row["id"],)).fetchone()[0]
            ctx = checked_context(base, raw)
            result = {"id": row["id"], "status": "dot_uncertain", "context": ctx,
                      "quoted": base.quote(row["id"], ctx["question"])}
            base.require(db.execute("UPDATE items SET marine_consumed_at=? WHERE id=? AND marine_wid_digest=? "
                                    "AND marine_consumed_at IS NULL AND state='dot_uncertain' AND receipt IS NULL",
                                    (now, row["id"], stamp)).rowcount == 1, "conflict")
            # The transaction commits before stdout; there is no reset, release or lease expiry.
            return result
        if not reserve:
            return CLOSED
        if next_row is None:
            return {"status": "empty"}
        base.require(base.matches(next_row["id"], base.QID) and now - base.TTL < next_row["created"] <= now,
                     "invalid_item")
        base.require(db.execute("UPDATE items SET state='dot_uncertain',marine_wid_digest=? "
                                "WHERE id=? AND state='queued' AND receipt IS NULL AND marine_wid_digest IS NULL",
                                (stamp, next_row["id"])).rowcount == 1, "conflict")
        return {"status": "reserved", "id": next_row["id"], "expires": next_row["created"] + base.TTL}


def main():
    try:
        if sys.argv[1:] != ["--stdin"] or not sys.flags.isolated or not sys.dont_write_bytecode:
            raise ValueError()
        base = load_base()
        raw = sys.stdin.buffer.read(257)
        if len(raw) > 256:
            raise ValueError()
        cmd = base.decode(raw)
        result = handle(base, base.Store(), cmd)
        code = 0
    except Exception:
        result, code = {"error": "handoff_unavailable"}, 2
    sys.stdout.buffer.write((json.dumps(result, ensure_ascii=False) + "\n").encode())
    return code


if __name__ == "__main__":
    raise SystemExit(main())
