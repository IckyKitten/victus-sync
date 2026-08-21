#!/usr/bin/env python3
"""The Victus sync server.

Runs on the Raspberry Pi and holds the authoritative copy of a library, so that
more than one Victus can share it and a phone can eventually read it.

Standard library only, on purpose. The app it serves is built without a package
manager and without Xcode; a server for it that needed pip, a virtualenv and a
lockfile would be the heaviest thing in the project by a wide margin. Python 3.9
is the floor, which is what Raspberry Pi OS Bullseye shipped.

The shape of the thing
----------------------

Two stores, because the data is two different problems wearing one coat.

*Records* are small, mutable and change constantly: a category, a lecture's
metadata, a note's Markdown, one calendar event, a conversation. They live in
SQLite, each with a server-assigned sequence number, and a client catches up by
asking for everything after the last sequence it saw.

*Blobs* are large, immutable and are most of the bytes: recordings, slide decks,
attachments, pictures in notes. They are stored by the SHA-256 of their contents
and never change — a recording is written once and is then history. Being
content-addressed means they deduplicate for free, can be uploaded in any order,
and can never conflict, because two files with the same hash *are* the same file.

Nothing needs both conflict resolution and bandwidth management, which is why
they are split. It is also what lets a phone hold every note and no audio at all.

Authentication is a bearer token, and the network is expected to be a Tailscale
tailnet. The token is not the security boundary — the tailnet is. It is there so
that something already inside the tailnet can't scribble on the library by
accident, and so the logs say which client did what.
"""

import argparse
import gzip
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

# Bumped when the wire format changes in a way an older client would get wrong.
# The client sends the version it speaks and is told plainly to update rather
# than being allowed to half-work.
PROTOCOL_VERSION = 1

# The kinds of record the server will accept. Checked rather than trusted: the
# kind decides how a client materialises a record on disk, and a typo that
# reached the database would be a row nothing could ever place.
KINDS = {"category", "lecture", "note", "event", "chat"}

# A record's payload is one file's text — a note's Markdown, a session.json.
# 8 MB is far above anything real (the largest session.json in a year of
# lectures is a few hundred KB of transcript) and far below anything that would
# trouble the Pi's memory. Anything genuinely large is a blob.
MAX_PAYLOAD_BYTES = 8 * 1024 * 1024

# A single blob. An hour of lecture audio is about 90 MB; four hours would be an
# unusually long one. Above this something has gone wrong rather than right.
MAX_BLOB_BYTES = 512 * 1024 * 1024

# How much of a push the server will take in one request. Batching is the
# client's job; this is only here so a runaway loop can't ask the Pi to hold an
# unbounded list in memory.
MAX_BATCH = 500

# And how much of a *pull* it will build at once. `MAX_BATCH` alone bounds the
# row count and not the size, and a row may carry `MAX_PAYLOAD_BYTES`, so a page
# of 500 was allowed to be four gigabytes. Measured on a real library it did not
# need anything like that to hurt: one default pull of a term's lectures peaked
# at over a gigabyte of resident memory, on a machine that has one.
#
# 4 MB rather than something smaller because the cost of a page is a round trip,
# and over a relayed tailnet connection a 256 KB budget turned one catch-up into
# four hundred of them and took 40% longer. A page always carries at least one
# record, so a single large one still travels.
MAX_PAGE_BYTES = 4 * 1024 * 1024

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------

def parse_time(text):
    """Seconds since the epoch, from the ISO 8601 the app writes, or None.

    None rather than 0.0 for something it cannot read, because the two mean
    different things and conflating them lost edits: an unparseable time became
    1970, which loses every last-write-wins it is ever in — silently, and for
    ever, since nothing revisits a resolved conflict. Callers that need a number
    say what an unreadable one should count as; `check_record` refuses it
    outright, so it only arises for a row written before that check existed.


    Hand-rolled rather than `datetime.fromisoformat`, which on Python 3.9 — the
    version on Bullseye — refuses a trailing `Z` outright. Comparing the strings
    instead was tried and is wrong: Swift's JSONEncoder emits fractional seconds
    only when a date happens to have them, so `...:05Z` and `...:05.500Z` sort
    the wrong way round against each other and a save could lose to the save
    before it.
    """
    if not isinstance(text, str):
        return None
    cleaned = text.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        import datetime
        return datetime.datetime.fromisoformat(cleaned).timestamp()
    except (ValueError, ImportError):
        return None


# --------------------------------------------------------------------------
# Storage
# --------------------------------------------------------------------------

class Store:
    """The library, as SQLite plus a directory of blobs."""

    def __init__(self, root):
        self.root = os.path.abspath(root)
        self.blobs = os.path.join(self.root, "blobs")
        self.database = os.path.join(self.root, "victus.sqlite3")
        os.makedirs(self.blobs, exist_ok=True)
        # One writer at a time. SQLite would serialise these itself, but the
        # sequence number is allocated by reading the maximum and adding one,
        # and two threads doing that inside separate transactions is exactly the
        # race that hands out one number twice.
        self.write_lock = threading.Lock()
        self._prepare()

    def connect(self):
        # A connection per request rather than one shared across threads:
        # sqlite3 objects are not safe to move between threads, and a pool would
        # be a lot of machinery for a server whose busiest hour is one person
        # opening a laptop.
        connection = sqlite3.connect(self.database, timeout=30)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=NORMAL")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _prepare(self):
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    id          TEXT PRIMARY KEY,
                    kind        TEXT NOT NULL,
                    category_id TEXT,
                    seq         INTEGER NOT NULL,
                    updated_at  TEXT NOT NULL,
                    deleted     INTEGER NOT NULL DEFAULT 0,
                    payload     TEXT,
                    blobs       TEXT NOT NULL DEFAULT '[]',
                    conflict_of TEXT,
                    origin      TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS records_seq ON records(seq);
                CREATE INDEX IF NOT EXISTS records_kind ON records(kind);
                """
            )

    # -- records ---------------------------------------------------------

    def changes_since(self, since, limit, kinds=None):
        """Every record with a sequence number above `since`, oldest first.

        Ordered by sequence and not by time. The sequence is the only thing that
        is guaranteed to move forward: a client's clock can be wrong, and a
        laptop that was closed over a weekend will push edits stamped before
        changes the server already has.

        `kinds` narrows it to the kinds a client can actually use. A phone that
        holds a calendar and nothing else was downloading every lecture's
        transcript to keep about three per cent of what arrived.

        **A deletion is always sent, whatever the filter says.** A tombstone
        carries no kind worth trusting — the Mac spells every one of them `note`,
        deliberately, because by the time a record is deleted the client no
        longer has the thing to ask. Filtering on that field would leave a phone
        showing a lecture that was cancelled a fortnight ago, which is the exact
        class of quiet cross-client disagreement this protocol exists to avoid.
        """
        clause = "seq > ?"
        arguments = [since]
        if kinds:
            # `deleted` first, so a tombstone survives the filter.
            clause += " AND (deleted = 1 OR kind IN (%s))" % ",".join("?" * len(kinds))
            arguments.extend(sorted(kinds))
        arguments.append(limit + 1)

        with self.connect() as connection:
            # One snapshot for both reads. Taken separately, a write landing
            # between them produced a page whose `head` was above records the
            # client had not been given — and a client stores `head` and asks for
            # everything after it, so those records were skipped for ever. The
            # connection-level fix below was not enough on its own: two
            # statements on one connection in autocommit mode are still two
            # snapshots.
            connection.execute("BEGIN DEFERRED")
            rows = connection.execute(
                "SELECT * FROM records WHERE " + clause + " ORDER BY seq LIMIT ?",
                arguments,
            )
            # Read on the same connection as the rows, so the two readings agree.
            # Taken separately, a write landing between them produced a page whose
            # `head` was above records the client had not been given — and the
            # client stores `head` and asks for everything after it, so those
            # records were skipped for ever.
            # Walked rather than fetched. `fetchall` read every row the LIMIT
            # allowed before a single byte was counted, so a page of five hundred
            # records — each of which may carry 8 MB — peaked at over a gigabyte
            # of resident memory on a machine that has one. The byte budget now
            # bounds what is *read*, not only what is sent.
            #
            # Always at least one record, or something larger than the whole
            # budget could never be sent at all.
            records = []
            used = 0
            more = False
            for row in rows:
                if len(records) == limit:
                    more = True
                    break
                record = row_to_record(row)
                payload = record.get("payload") or ""
                if records and used + len(payload) > MAX_PAGE_BYTES:
                    more = True
                    break
                records.append(record)
                used += len(payload)

            top = connection.execute("SELECT MAX(seq) AS top FROM records").fetchone()
            head = top["top"] or 0
            connection.execute("COMMIT")

        return records, more, head

    def head_seq(self):
        with self.connect() as connection:
            row = connection.execute("SELECT MAX(seq) AS top FROM records").fetchone()
        return row["top"] or 0

    def apply(self, incoming, origin):
        """Write a batch of records, resolving whatever collided.

        The conflict rule, in full:

        A client sends `baseSeq` with each record — the sequence number it last
        saw for that record, or 0 for something it has just made. If the stored
        record has moved past that, somebody else changed it in the meantime.

        For a note, both versions are kept. The server's stays where it is and
        the incoming one is stored again under a fresh id, pointing at the
        original through `conflictOf`. A note is prose somebody wrote, and the
        one thing this must never do is decide which paragraph mattered.

        For everything else the later `updatedAt` wins. A category's colour, a
        lecture's title and an event's date are single values rather than
        writing, and two copies of a calendar entry would be worse than losing
        the older edit.

        Resolution lives here rather than in the client so that every client
        gets it right by construction — including one written later, by someone
        else, for a phone.
        """
        applied, conflicts = [], []
        with self.write_lock, self.connect() as connection:
            row = connection.execute("SELECT MAX(seq) AS top FROM records").fetchone()
            seq = (row["top"] or 0)

            for record in incoming:
                existing = connection.execute(
                    "SELECT * FROM records WHERE id = ?", (record["id"],)
                ).fetchone()

                base = int(record.get("baseSeq") or 0)
                # A sequence this server never issued is not a claim to be taken
                # at face value. A client saying it last saw 9,999,999 — a
                # corrupted state file, or one that has been talking to a
                # different server — matched no stored sequence, so `collided`
                # was false and every edit it sent won silently against whatever
                # was here. It cannot have seen more than has been written, so
                # this counts as not being up to date, which for a note means
                # keeping both rather than choosing.
                impossible = base > seq

                # Before anything else: is this actually saying something new?
                # A client that never heard the answer to a push sends the same
                # records again, and a client that lost its state offers its
                # whole library as though it were new. Either way the bytes are
                # the ones already here, and the answer is the sequence they
                # already have — not a second copy of somebody's note.
                if existing is not None and says_the_same(existing, record):
                    applied.append({"id": record["id"], "seq": existing["seq"]})
                    continue

                collided = existing is not None and (existing["seq"] > base or impossible)

                if collided and record["kind"] == "note" and not record.get("deleted"):
                    seq += 1
                    fork = dict(record)
                    fork["id"] = new_uuid()
                    fork["conflictOf"] = record["id"]
                    write_record(connection, fork, seq, origin)
                    applied.append({"id": fork["id"], "seq": seq,
                                    "conflictOf": record["id"]})
                    conflicts.append({"id": record["id"], "keptAs": fork["id"],
                                      "serverSeq": existing["seq"]})
                    continue

                if collided:
                    # A stored row from before `updatedAt` was checked can still
                    # be unreadable; it counts as the beginning of time, which is
                    # the same answer as before and now only reachable that way.
                    theirs = parse_time(existing["updated_at"]) or 0.0
                    mine = parse_time(record.get("updatedAt", "")) or 0.0
                    # Ties break on the id so that two clients resolving the
                    # same collision independently reach the same answer. Left
                    # to chance, they would each keep their own and push it
                    # again for ever.
                    if theirs > mine or (theirs == mine and existing["id"] >= record["id"]):
                        conflicts.append({"id": record["id"], "keptAs": None,
                                          "serverSeq": existing["seq"]})
                        continue

                seq += 1
                write_record(connection, record, seq, origin)
                applied.append({"id": record["id"], "seq": seq})

        return applied, conflicts

    # -- blobs -----------------------------------------------------------

    def blob_path(self, digest):
        # Fanned out over the first two characters. One directory holding every
        # blob works until it holds tens of thousands, at which point listing it
        # on a Pi's SD card becomes something you notice.
        return os.path.join(self.blobs, digest[:2], digest)

    def has_blob(self, digest):
        return os.path.exists(self.blob_path(digest))

    def missing_blobs(self, digests):
        return [d for d in digests if not self.has_blob(d)]

    def store_blob(self, digest, stream, length):
        """Write a blob, verifying it really is what it claims to be.

        Hashed as it arrives and thrown away if the hash doesn't match. Without
        that check the store stops being content-addressed the first time
        something is truncated in transit: every future client asks for that
        hash, gets those bytes, and believes them.
        """
        os.makedirs(os.path.dirname(self.blob_path(digest)), exist_ok=True)
        temporary = self.blob_path(digest) + ".incoming-" + secrets.token_hex(8)
        hasher = hashlib.sha256()
        written = 0
        try:
            with open(temporary, "wb") as handle:
                while written < length:
                    chunk = stream.read(min(1024 * 256, length - written))
                    if not chunk:
                        break
                    hasher.update(chunk)
                    handle.write(chunk)
                    written += len(chunk)
            if written != length or hasher.hexdigest() != digest:
                os.unlink(temporary)
                return False
            # Rename rather than write in place, so a reader can never open a
            # blob that is still arriving. On the same file system this is
            # atomic, which is the entire reason the temporary file sits next to
            # its destination rather than in /tmp.
            os.replace(temporary, self.blob_path(digest))
            return True
        except OSError:
            if os.path.exists(temporary):
                os.unlink(temporary)
            raise


def new_uuid():
    import uuid
    return str(uuid.uuid4()).upper()


def says_the_same(existing, record):
    """Whether writing `record` would change the row that is already there.

    The point of asking is that a push is not idempotent from the client's side
    and cannot easily be made so. If the server applies a batch and the answer is
    lost on the way back — Wi-Fi blinking, a lid closing, the Pi restarting — the
    client has no record of the push having landed and sends exactly the same
    records again on the next tick, at exactly the same `baseSeq`. Every one of
    them then collides with the version the server has just written from that
    same push, and for notes the rule is to keep both. A dropped reply forked
    every note in the batch, on every machine.

    The same thing happens for a different reason when `.sync-state.json` is lost
    or unreadable: the client falls back to an empty state and offers its whole
    library at `baseSeq 0`, so every record collides with itself.

    Comparing what is actually being said settles both. Identical bytes are a
    retry, not an argument, and the honest answer to a retry is the sequence the
    record already has.

    `updatedAt` is deliberately not compared on its own: for every kind it is
    carried *inside* the payload — a note's front matter, an event's encoded JSON
    — so payload equality already implies it. Comparing the column as well would
    make a record that was merely re-saved look like a change, which is the loop
    a separate fix on the Mac has just been through.
    """
    if bool(existing["deleted"]) != bool(record.get("deleted")):
        return False
    if existing["category_id"] != record.get("categoryId"):
        return False
    if bool(record.get("deleted")):
        # A tombstone says one thing and the row already says it.
        return True
    if existing["payload"] != record.get("payload"):
        return False
    return json.loads(existing["blobs"]) == record.get("blobs", [])


def write_record(connection, record, seq, origin):
    connection.execute(
        """
        INSERT INTO records (id, kind, category_id, seq, updated_at,
                             deleted, payload, blobs, conflict_of, origin)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            kind = excluded.kind,
            category_id = excluded.category_id,
            seq = excluded.seq,
            updated_at = excluded.updated_at,
            deleted = excluded.deleted,
            payload = excluded.payload,
            blobs = excluded.blobs,
            conflict_of = excluded.conflict_of,
            origin = excluded.origin
        """,
        (
            record["id"],
            record["kind"],
            record.get("categoryId"),
            seq,
            record.get("updatedAt", ""),
            1 if record.get("deleted") else 0,
            # A tombstone keeps its row and drops its contents. The row has to
            # stay: it is the only way a delete reaches a client that was
            # offline when it happened, and a row that simply vanished would be
            # read as "never existed" and the note pushed straight back.
            None if record.get("deleted") else record.get("payload"),
            json.dumps([] if record.get("deleted") else record.get("blobs", [])),
            record.get("conflictOf"),
            origin,
        ),
    )


def row_to_record(row):
    return {
        "id": row["id"],
        "kind": row["kind"],
        "categoryId": row["category_id"],
        "seq": row["seq"],
        "updatedAt": row["updated_at"],
        "deleted": bool(row["deleted"]),
        "payload": row["payload"],
        "blobs": json.loads(row["blobs"]),
        "conflictOf": row["conflict_of"],
        "origin": row["origin"],
    }


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------

def check_record(record):
    """Why a record can't be stored, or None if it can.

    Everything a client sends is checked. The tailnet means the sender is
    probably one of this person's own machines, which is a reason to be helpful
    about errors and no reason at all to skip the checks — most of what this
    catches will be a half-written client, not an attacker.
    """
    if not isinstance(record, dict):
        return "record is not an object"
    if not UUID_RE.match(str(record.get("id", ""))):
        return "id is not a UUID"
    if record.get("kind") not in KINDS:
        return "kind must be one of " + ", ".join(sorted(KINDS))
    category = record.get("categoryId")
    if category is not None and not UUID_RE.match(str(category)):
        return "categoryId is not a UUID"

    # A JSON boolean, not anything Python finds truthy. `"deleted": "false"` is a
    # string, a string is truthy, and it tombstoned the record — while every
    # check below it was skipped, so the payload was never even looked at. A
    # client with a stringly-typed encoder deleted the library it meant to send.
    if not isinstance(record.get("deleted", False), bool):
        return "deleted must be true or false"

    # The sequence a client claims to have seen. Checked here because `apply`
    # reads it as an integer and a string or a float would raise inside the write
    # lock, and because a client cannot fix what it is never told about.
    base = record.get("baseSeq", 0)
    if not isinstance(base, int) or isinstance(base, bool) or base < 0:
        return "baseSeq must be a whole number, zero or more"

    # An unparseable time used to become 1970, which loses every last-write-wins
    # it is ever in — silently, and for ever, since nothing ever revisits it.
    if parse_time(record.get("updatedAt", "")) is None:
        return "updatedAt must be an ISO 8601 time"

    if record.get("deleted"):
        return None

    payload = record.get("payload")
    if not isinstance(payload, str):
        return "payload must be a string"
    if len(payload.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        return "payload is larger than %d bytes" % MAX_PAYLOAD_BYTES

    blobs = record.get("blobs", [])
    if not isinstance(blobs, list):
        return "blobs must be a list"
    for blob in blobs:
        if not isinstance(blob, dict):
            return "each blob must be an object"
        if not SHA256_RE.match(str(blob.get("sha256", ""))):
            return "blob sha256 is not a hex digest"
        if not isinstance(blob.get("name", ""), str) or not blob.get("name"):
            return "blob name is missing"
        # The name is written straight into a folder by the client. A blob
        # called ../../.ssh/authorized_keys must not be able to make that the
        # client's problem.
        name = blob["name"]
        if "/" in name or "\\" in name or name in (".", ".."):
            return "blob name may not contain a path"
    return None


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):

    server_version = "victus-sync/1"
    protocol_version = "HTTP/1.1"

    # A connection that says nothing does not get to keep a thread for ever.
    #
    # `ThreadingHTTPServer` gives each connection a thread and nothing timed one
    # out, so anything that opened a socket and stopped — a laptop that slept
    # mid-request, a port scanner, a proxy that lost interest — parked a thread
    # until the process restarted. `BaseHTTPRequestHandler` honours this as the
    # socket timeout. Generous, because the Pi is at the far end of a tailnet and
    # a slow link is not a stalled one.
    timeout = 30

    # -- plumbing --------------------------------------------------------

    def log_message(self, fmt, *args):
        sys.stderr.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), fmt % args))

    # Below this, compressing costs more than it saves — the header alone is a
    # fair fraction of a small page, and the Pi's CPU is the scarce thing here.
    GZIP_THRESHOLD = 1024

    def send_json(self, status, body):
        encoded = json.dumps(body).encode("utf-8")

        # A first sync is tens of megabytes of JSON, which is mostly prose and
        # compresses about six to one. Level 1 rather than the default: on a Pi
        # the difference between level 1 and level 6 is most of the CPU for a few
        # per cent of the size, and this is a machine that has to serve while it
        # does it. Both clients already send `Accept-Encoding` and decode the
        # answer without being asked to, so nothing on either side changes.
        if len(encoded) >= self.GZIP_THRESHOLD and self.wants_gzip():
            encoded = gzip.compress(encoded, compresslevel=1)
            self.send_response(status)
            self.send_header("Content-Encoding", "gzip")
        else:
            self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def wants_gzip(self):
        offered = self.headers.get("Accept-Encoding", "")
        return any(part.strip().split(";")[0] == "gzip" for part in offered.split(","))

    def fail(self, status, message):
        self.send_json(status, {"error": message})

    def authorised(self):
        token = self.server.token
        if not token:
            return True
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        # Constant-time, so the server can't be asked to spell the token out one
        # character at a time by measuring how long it takes to say no.
        return secrets.compare_digest(header[7:].strip(), token)

    def body_bytes(self):
        try:
            return int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return -1

    def drain(self, length):
        """Reads and throws away a request body nobody is going to look at.

        An early answer — 401, 404, 413 — used to return without reading what the
        client was in the middle of sending, and on a keep-alive connection the
        unread bytes are then parsed as the *next* request. What the client sees
        is one refusal followed by something incoherent.

        Capped, because the 413 path exists precisely because the declared length
        may be absurd; past the cap the connection is closed instead, which is the
        honest way to stop listening.
        """
        remaining = min(max(length, 0), 2 * 1024 * 1024)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)
        if length > 2 * 1024 * 1024:
            self.close_connection = True

    def refuses_framing(self):
        """Whether the body is framed in a way this server does not read.

        Chunked bodies were read as a zero-length one and answered "body is not
        JSON", which is true and useless — the client had sent a perfectly good
        request in a framing nobody here understands. 411 says what is actually
        wrong, and closing stops the unread chunks being read as the next
        request.
        """
        encoding = (self.headers.get("Transfer-Encoding") or "").strip().lower()
        return encoding not in ("", "identity")

    # -- routes ----------------------------------------------------------

    # Every route goes through here.
    #
    # `BaseHTTPRequestHandler` lets an exception out into its own socket loop,
    # which closes the connection with no status line at all — so a client sees a
    # transport failure, reports the server as offline, and `/v1/health` goes on
    # saying everything is fine. A 500 with a body is a far better answer: the
    # client knows the server is there and knows the request was the problem.
    def guarded(self, route):
        try:
            route()
        except Exception:
            traceback.print_exc()
            try:
                self.fail(500, "the server hit an internal error")
            except Exception:
                # The response is already part-written, or the client has gone.
                # Nothing useful is left to say.
                pass

    def do_GET(self):
        self.guarded(self.route_get)

    def do_HEAD(self):
        self.guarded(self.route_head)

    def do_PUT(self):
        self.guarded(self.route_put)

    def do_POST(self):
        self.guarded(self.route_post)

    def route_get(self):
        url = urlparse(self.path)
        if url.path == "/v1/health":
            # Deliberately outside the token check, so that "is it up?" and "is
            # my token right?" are two different questions with two different
            # answers.
            return self.send_json(200, {
                "ok": True,
                "protocol": PROTOCOL_VERSION,
                "head": self.server.store.head_seq(),
            })

        if not self.authorised():
            self.drain(self.body_bytes())
            return self.fail(401, "bad or missing bearer token")

        if url.path == "/v1/changes":
            # Blanks kept, so `?kinds=` is seen and refused rather than reading
            # as "no filter at all". An empty filter is a client bug — it asks
            # for nothing — and it should be told, not quietly given everything.
            query = parse_qs(url.query, keep_blank_values=True)
            try:
                since = int(query.get("since", ["0"])[0])
                limit = int(query.get("limit", ["200"])[0])
            except ValueError:
                return self.fail(400, "since and limit must be whole numbers")
            limit = max(1, min(limit, MAX_BATCH))

            # Absent means everything, so an older client is unaffected and this
            # needs no protocol bump.
            kinds = None
            raw = query.get("kinds", [None])[0]
            if raw is not None:
                kinds = {k for k in raw.split(",") if k}
                unknown = sorted(kinds - KINDS)
                if unknown or not kinds:
                    return self.fail(400, "kinds must be a comma-separated list of "
                                          + ", ".join(sorted(KINDS)))

            records, more, head = self.server.store.changes_since(since, limit, kinds)
            return self.send_json(200, {
                "records": records,
                "head": head,
                "more": more,
            })

        if url.path.startswith("/v1/blobs/"):
            return self.serve_blob(url.path[len("/v1/blobs/"):], body=True)

        return self.fail(404, "no such endpoint")

    def route_head(self):
        url = urlparse(self.path)
        if not self.authorised():
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if url.path.startswith("/v1/blobs/"):
            return self.serve_blob(url.path[len("/v1/blobs/"):], body=False)
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def serve_blob(self, digest, body):
        if not SHA256_RE.match(digest):
            return self.fail(400, "not a sha256 digest")
        path = self.server.store.blob_path(digest)
        if not os.path.exists(path):
            if body:
                return self.fail(404, "no such blob")
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        # Immutable by construction: the name is the hash of the contents, so
        # the bytes behind a URL can never change. Worth saying out loud, since
        # it lets a phone cache a lecture for ever without asking again.
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.end_headers()
        if not body:
            return
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 256)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def route_put(self):
        # Framing first: an unread body is read as the next request.
        if self.refuses_framing():
            self.close_connection = True
            return self.fail(411, "a Content-Length is required; chunked bodies are not read")
        if not self.authorised():
            self.drain(self.body_bytes())
            return self.fail(401, "bad or missing bearer token")
        url = urlparse(self.path)
        if not url.path.startswith("/v1/blobs/"):
            self.drain(self.body_bytes())
            return self.fail(404, "no such endpoint")

        digest = url.path[len("/v1/blobs/"):]
        if not SHA256_RE.match(digest):
            return self.fail(400, "not a sha256 digest")

        length = self.body_bytes()
        if length < 0:
            return self.fail(400, "Content-Length is required")
        if length > MAX_BLOB_BYTES:
            return self.fail(413, "blob is larger than %d bytes" % MAX_BLOB_BYTES)

        if self.server.store.has_blob(digest):
            # Already here, and it cannot be a different file — the name is the
            # hash. The client still had to send a Content-Length, so drain the
            # body rather than leaving it in the socket for the next request on
            # this connection to read as a request line.
            self.drain(length)
            return self.send_json(200, {"stored": False, "sha256": digest})

        if self.server.store.store_blob(digest, self.rfile, length):
            return self.send_json(201, {"stored": True, "sha256": digest})
        return self.fail(400, "contents did not match the digest")

    def drain(self, length):
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 256, remaining))
            if not chunk:
                break
            remaining -= len(chunk)

    def route_post(self):
        # Framing first: an unread body is read as the next request.
        if self.refuses_framing():
            self.close_connection = True
            return self.fail(411, "a Content-Length is required; chunked bodies are not read")
        if not self.authorised():
            self.drain(self.body_bytes())
            return self.fail(401, "bad or missing bearer token")
        url = urlparse(self.path)
        if url.path != "/v1/changes":
            self.drain(self.body_bytes())
            return self.fail(404, "no such endpoint")

        length = self.body_bytes()
        if length < 0 or length > MAX_PAYLOAD_BYTES * 4:
            self.close_connection = True
            return self.fail(413, "push is too large")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self.fail(400, "body is not JSON")

        if body.get("protocol") not in (None, PROTOCOL_VERSION):
            return self.fail(
                409,
                "this server speaks protocol %d; the client speaks %s"
                % (PROTOCOL_VERSION, body.get("protocol")),
            )

        records = body.get("records")
        if not isinstance(records, list):
            return self.fail(400, "records must be a list")
        if len(records) > MAX_BATCH:
            return self.fail(413, "send at most %d records at a time" % MAX_BATCH)

        for index, record in enumerate(records):
            problem = check_record(record)
            if problem:
                return self.fail(400, "record %d: %s" % (index, problem))

        # Every blob a record leans on has to be here before the record is.
        #
        # The other order was tried and is worse: a lecture whose audio hadn't
        # finished uploading would sync to the mini and the phone as a lecture
        # with a recording that 404s, and nothing in the protocol would ever go
        # back to check. Refusing up front turns a permanent silent hole into
        # one retry after the upload finishes.
        wanted = []
        for record in records:
            if record.get("deleted"):
                continue
            for blob in record.get("blobs", []):
                wanted.append(blob["sha256"])
        missing = self.server.store.missing_blobs(sorted(set(wanted)))
        if missing:
            return self.send_json(409, {
                "error": "upload these blobs first",
                "missingBlobs": missing,
            })

        origin = str(body.get("client") or self.client_address[0])[:64]
        applied, conflicts = self.server.store.apply(records, origin)
        return self.send_json(200, {
            "applied": applied,
            "conflicts": conflicts,
            "head": self.server.store.head_seq(),
        })


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def load_token(path):
    """The shared secret, made on first run if it isn't there yet.

    Generated rather than asked for. A server that starts up with no token and
    waits to be configured is a server that gets left with no token.
    """
    if os.path.exists(path):
        with open(path) as handle:
            existing = handle.read().strip()
        if existing:
            return existing
        # An empty file is a truncated write, not a request for an open server.
        # Falling through to make a new one matters because a blank token would
        # otherwise mean "accept everybody": a disk that filled up halfway
        # through this function would quietly turn authentication off and
        # nothing would say so. Asking for that is what --no-auth is for, and it
        # announces itself on the way up.
    token = secrets.token_urlsafe(32)
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(handle, "w") as file:
        file.write(token + "\n")
    sys.stderr.write("A new token was written to %s\n" % path)
    return token


def build_server(root, host, port, token):
    store = Store(root)
    httpd = ThreadingHTTPServer((host, port), Handler)
    httpd.store = store
    httpd.token = token
    # Otherwise a client that goes away mid-upload leaves a thread sitting on a
    # dead socket until the Pi reboots.
    httpd.daemon_threads = True
    return httpd


def main(argv=None):
    parser = argparse.ArgumentParser(description="The Victus sync server.")
    parser.add_argument("--root", default=os.path.expanduser("~/victus-sync"),
                        help="where the database and blobs are kept")
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to bind; see the README before opening this up")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--token-file", default=None,
                        help="defaults to <root>/token")
    parser.add_argument("--no-auth", action="store_true",
                        help="accept every request; only sane on a private network")
    arguments = parser.parse_args(argv)

    os.makedirs(arguments.root, exist_ok=True)
    if arguments.no_auth:
        # The token file is left exactly as it is rather than blanked, so that
        # dropping this flag puts the old token back and every client that still
        # has it keeps working. Turning authentication off should be one word in
        # a compose file, and reversible by deleting that word.
        token = None
        sys.stderr.write(
            "Authentication is OFF. Anything that can reach this port can read "
            "and write the whole library.\n")
    else:
        token_file = arguments.token_file or os.path.join(arguments.root, "token")
        token = load_token(token_file)

    httpd = build_server(arguments.root, arguments.host, arguments.port, token)
    sys.stderr.write(
        "Victus sync on http://%s:%d, library at %s, %d records\n"
        % (arguments.host, arguments.port, arguments.root, httpd.store.head_seq())
    )
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\nStopping.\n")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
