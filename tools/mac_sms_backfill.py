#!/usr/bin/env python3
"""Send bank SMS from this Mac's Messages history to Paisapeek: catches what the iPhone automation missed.

    python3 tools/mac_sms_backfill.py 'https://host/api/ingest/sms?token=…' [--days 30] [--dry-run]

Remembers the last message sent, so later runs only send new ones. The terminal needs Full Disk Access.
"""

import argparse
import json
import sqlite3
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

DB = Path.home() / "Library/Messages/chat.db"
STATE = Path.home() / ".paisapeek-sms-last"
APPLE_EPOCH = 978307200  # chat.db counts nanoseconds from 2001-01-01


def body(text, blob):
    """Newer macOS often leaves `text` empty and keeps the message inside the `attributedBody` blob."""
    if text:
        return text
    if not blob or b"NSString" not in blob:
        return ""
    # ponytail: reads just the first string of Apple's typedstream format; use a real decoder if a macOS update breaks it.
    s = blob.split(b"NSString", 1)[1][5:]
    if s[:1] == b"\x81":  # lengths over 127 take two bytes
        n, s = int.from_bytes(s[1:3], "little"), s[3:]
    else:
        n, s = int.from_bytes(s[:1], "little"), s[1:]
    return s[:n].decode("utf-8", "replace")


def messages(db, after=0, since=0.0):
    """(rowid, sender, text, unix time) for received bank SMS, oldest first."""
    con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT m.ROWID, h.id, m.text, m.attributedBody, m.date FROM message m JOIN handle h ON h.ROWID = m.handle_id"
            " WHERE m.is_from_me = 0 AND m.ROWID > ? AND m.date >= ? ORDER BY m.ROWID",
            (after, int((since - APPLE_EPOCH) * 1e9) if since else 0),
        ).fetchall()
    finally:
        con.close()
    for rowid, sender, text, blob, date in rows:
        # Same privacy rule as the Android app: only alphanumeric senders (VM-HDFCBK), never numbers or emails.
        if "@" in sender or not any(c.isalpha() for c in sender):
            continue
        if text := body(text, blob).strip():
            yield rowid, sender, text, int(date / 1e9) + APPLE_EPOCH


def post(url, sender, text, ts):
    req = urllib.request.Request(url, json.dumps({"sender": sender, "text": text, "ts": ts}).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["status"]


def selftest():
    long = "Rs.450 spent " * 20
    blob = b"..NSString\x01\x94\x84\x01+\x81" + len(long).to_bytes(2, "little") + long.encode() + b"\x86"
    assert body(None, blob) == long
    assert body(None, b"NSString\x01\x94\x84\x01+\x05Rs.10\x86") == "Rs.10"
    assert body("plain", blob) == "plain" and body(None, None) == ""
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "chat.db"
        con = sqlite3.connect(db)
        con.executescript("CREATE TABLE handle(id TEXT);"
                          "CREATE TABLE message(text TEXT, attributedBody BLOB, date INTEGER, is_from_me INTEGER, handle_id INTEGER);"
                          "INSERT INTO handle VALUES ('VM-HDFCBK'), ('+919800000000'), ('a@b.com');"
                          "INSERT INTO message VALUES ('Rs.1 debited', NULL, 1000000000, 0, 1), ('private', NULL, 2000000000, 0, 2),"
                          "('private', NULL, 3000000000, 0, 3), ('mine', NULL, 4000000000, 1, 1);")
        con.close()
        assert list(messages(db)) == [(1, "VM-HDFCBK", "Rs.1 debited", APPLE_EPOCH + 1)]
        assert not list(messages(db, after=1)) and not list(messages(db, since=APPLE_EPOCH + 2))
    print("ok")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url", nargs="?", help="the URL from More → SMS auto-capture")
    p.add_argument("--days", type=int, help="re-send the last N days (first run: 30)")
    p.add_argument("--dry-run", action="store_true", help="only list what would be sent")
    p.add_argument("--db", default=DB, type=Path)
    p.add_argument("--state", default=STATE, type=Path)
    p.add_argument("--selftest", action="store_true")
    a = p.parse_args()
    if a.selftest:
        return selftest()
    if not a.url and not a.dry_run:
        p.error("pass the URL from More → SMS auto-capture")
    last = int(a.state.read_text()) if a.state.exists() and a.days is None else 0
    since = 0.0 if last else time.time() - (30 if a.days is None else a.days) * 86400
    counts = {}
    try:
        for rowid, sender, text, ts in messages(a.db, last, since):
            if a.dry_run:
                print(time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)), sender, text.replace("\n", " ")[:80])
                continue
            status = post(a.url, sender, text, ts)
            counts[status] = counts.get(status, 0) + 1
            a.state.write_text(str(rowid))  # after each one, so a failed run resumes where it stopped
    except sqlite3.OperationalError as e:
        sys.exit(f"Can't read {a.db}: {e}. Give your terminal Full Disk Access and check Messages is syncing.")
    except OSError as e:  # URLError and HTTPError included
        sys.exit(f"Upload failed: {e}. Check the URL and token, then run again. Sent so far: {counts}")
    if not a.dry_run:
        print(counts or "nothing new")


if __name__ == "__main__":
    main()
