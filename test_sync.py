#!/usr/bin/env python3
"""Checks for the sync server. Run with ./Server/run-tests.sh

Drives a real server over real HTTP on a random port, against a library in a
temporary directory. Nothing is mocked: the conflict rules and the blob store
are the parts that have to be right, and both live on the far side of a socket
and a SQLite transaction, which is where mocking them would stop proving
anything.

Same shape as the Swift harness in Tests/main.swift — expect(), expectEqual(),
a tick or a cross per line, non-zero exit on failure. No test framework.
"""

import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import victus_sync  # noqa: E402

failures = 0
checks = 0


def expect(condition, description):
    global failures, checks
    checks += 1
    if condition:
        print("  ✓ %s" % description)
    else:
        failures += 1
        print("  ✗ %s" % description)


def expect_equal(actual, expected, description):
    global failures, checks
    checks += 1
    if actual == expected:
        print("  ✓ %s" % description)
    else:
        failures += 1
        print("  ✗ %s\n      expected: %r\n      actual:   %r"
              % (description, expected, actual))


def section(title):
    print("\n%s" % title)


# --------------------------------------------------------------------------

TOKEN = "test-token"
BASE = None
root = None
httpd = None


def call(method, path, body=None, token=TOKEN, raw=None):
    """One request. Returns (status, decoded body)."""
    data = raw if raw is not None else (
        json.dumps(body).encode("utf-8") if body is not None else None
    )
    request = urllib.request.Request(BASE + path, data=data, method=method)
    if token:
        request.add_header("Authorization", "Bearer " + token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request) as response:
            payload = response.read()
            if method == "HEAD" or not payload:
                return response.status, None
            try:
                return response.status, json.loads(payload)
            except ValueError:
                return response.status, payload
    except urllib.error.HTTPError as error:
        payload = error.read()
        try:
            return error.code, json.loads(payload)
        except ValueError:
            return error.code, payload


def uuid():
    return victus_sync.new_uuid()


def digest_of(data):
    return hashlib.sha256(data).hexdigest()


def record(kind="note", ident=None, payload="text", updated="2026-08-16T10:00:00Z",
           base=0, blobs=None, category=None, deleted=False):
    return {
        "id": ident or uuid(),
        "kind": kind,
        "categoryId": category,
        "payload": payload,
        "updatedAt": updated,
        "baseSeq": base,
        "blobs": blobs or [],
        "deleted": deleted,
    }


def push(records, client="test"):
    return call("POST", "/v1/changes",
                {"protocol": 1, "client": client, "records": records})


# --------------------------------------------------------------------------

def main():
    global BASE, root, httpd
    root = tempfile.mkdtemp(prefix="victus-sync-test-")
    httpd = victus_sync.build_server(root, "127.0.0.1", 0, TOKEN)
    BASE = "http://127.0.0.1:%d" % httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        run()
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(root, ignore_errors=True)

    print("\n%s" % ("All %d checks passed." % checks if failures == 0
                    else "%d of %d checks FAILED." % (failures, checks)))
    return 1 if failures else 0


def run():
    section("Is it up, and who's asking")
    status, body = call("GET", "/v1/health", token=None)
    expect_equal(status, 200, "health answers without a token")
    expect_equal(body["protocol"], 1, "and says which protocol it speaks")
    expect_equal(body["head"], 0, "a new library starts at sequence zero")

    status, _ = call("GET", "/v1/changes", token=None)
    expect_equal(status, 401, "everything else needs one")
    status, _ = call("GET", "/v1/changes", token="wrong")
    expect_equal(status, 401, "and the right one")
    status, _ = call("GET", "/v1/changes")
    expect_equal(status, 200, "which then lets you in")

    section("Pushing and catching up")
    note = record(payload="# Mitosis\n\nProphase.")
    status, body = push([note])
    expect_equal(status, 200, "a record is accepted")
    expect_equal(body["applied"][0]["seq"], 1, "and given the first sequence number")
    expect_equal(body["conflicts"], [], "with nothing to argue about")

    status, body = call("GET", "/v1/changes?since=0")
    expect_equal(len(body["records"]), 1, "it comes back to a client catching up")
    expect_equal(body["records"][0]["payload"], "# Mitosis\n\nProphase.",
                 "with its text intact")
    expect_equal(body["records"][0]["kind"], "note", "and its kind")

    status, body = call("GET", "/v1/changes?since=1")
    expect_equal(body["records"], [], "a client that is already current gets nothing")

    # The sequence has to keep moving even when a record is written again, or a
    # second client would never learn about the edit.
    edited = dict(note, payload="# Mitosis\n\nAnaphase.", baseSeq=1,
                  updatedAt="2026-08-16T11:00:00Z")
    status, body = push([edited])
    expect_equal(body["applied"][0]["seq"], 2, "editing it moves it to a new sequence")
    status, body = call("GET", "/v1/changes?since=1")
    expect_equal(len(body["records"]), 1, "so the edit reaches a client that had the first")
    expect_equal(body["records"][0]["payload"], "# Mitosis\n\nAnaphase.", "as the new text")

    section("Blobs")
    audio = b"not really audio, but it is bytes" * 100
    digest = digest_of(audio)
    status, _ = call("HEAD", "/v1/blobs/" + digest)
    expect_equal(status, 404, "a blob that was never sent is not there")

    status, body = call("PUT", "/v1/blobs/" + digest, raw=audio)
    expect_equal(status, 201, "uploading one works")
    expect_equal(body["stored"], True, "and says it stored it")
    status, body = call("PUT", "/v1/blobs/" + digest, raw=audio)
    expect_equal(status, 200, "uploading it again is accepted")
    expect_equal(body["stored"], False, "but does no work, because the name is the contents")

    status, payload = call("GET", "/v1/blobs/" + digest)
    expect_equal(payload, audio, "it comes back byte for byte")

    lying = digest_of(b"something else")
    status, _ = call("PUT", "/v1/blobs/" + lying, raw=audio)
    expect_equal(status, 400, "bytes that do not match the digest are refused")
    expect(not os.path.exists(httpd.store.blob_path(lying)),
           "and nothing is left behind under a hash that would lie for ever")

    status, _ = call("PUT", "/v1/blobs/not-a-digest", raw=b"x")
    expect_equal(status, 400, "a path that is not a digest is refused")

    section("A record may not reference a blob that isn't here")
    absent = digest_of(b"never uploaded")
    lecture = record(kind="lecture", payload='{"title":"Krebs"}',
                     blobs=[{"name": "audio.caf", "sha256": absent, "size": 10}])
    status, body = push([lecture])
    expect_equal(status, 409, "the push is refused")
    expect_equal(body["missingBlobs"], [absent], "and it says exactly what is missing")

    lecture["blobs"] = [{"name": "audio.caf", "sha256": digest, "size": len(audio)}]
    status, body = push([lecture])
    expect_equal(status, 200, "once the blob is there the record goes in")
    status, body = call("GET", "/v1/changes?since=0&limit=200")
    stored = [r for r in body["records"] if r["id"] == lecture["id"]][0]
    expect_equal(stored["blobs"][0]["name"], "audio.caf", "keeping the name it had on disk")

    section("Two clients editing one note")
    shared = record(payload="the original", updated="2026-08-16T10:00:00Z")
    status, body = push([shared], client="macbook")
    seq = body["applied"][0]["seq"]

    # The mini pushes an edit based on the version it has.
    mini = dict(shared, payload="the mini's version", baseSeq=seq,
                updatedAt="2026-08-16T12:00:00Z")
    status, body = push([mini], client="mini")
    expect_equal(body["conflicts"], [], "an edit from the client that is up to date is clean")

    # The macbook was offline and still thinks the note is at `seq`.
    stale = dict(shared, payload="the macbook's version", baseSeq=seq,
                 updatedAt="2026-08-16T11:00:00Z")
    status, body = push([stale], client="macbook")
    expect_equal(len(body["conflicts"]), 1, "an edit from a client that is behind collides")
    kept = body["conflicts"][0]["keptAs"]
    expect(kept is not None, "and the losing text is kept rather than dropped")

    status, body = call("GET", "/v1/changes?since=0&limit=200")
    texts = {r["payload"] for r in body["records"] if r["id"] in (shared["id"], kept)}
    expect(texts == {"the mini's version", "the macbook's version"},
           "so both versions of the note survive, which is the whole point")
    fork = [r for r in body["records"] if r["id"] == kept][0]
    expect_equal(fork["conflictOf"], shared["id"],
                 "and the copy points at the note it was forked from")

    section("Two clients editing one event")
    event = record(kind="event", payload='{"title":"early"}',
                   updated="2026-08-16T10:00:00Z")
    status, body = push([event])
    seq = body["applied"][0]["seq"]
    later = dict(event, payload='{"title":"later"}', baseSeq=seq,
                 updatedAt="2026-08-16T13:00:00Z")
    push([later])
    earlier = dict(event, payload='{"title":"earlier"}', baseSeq=seq,
                   updatedAt="2026-08-16T09:00:00Z")
    status, body = push([earlier])
    expect_equal(len(body["conflicts"]), 1, "the stale edit collides")
    expect_equal(body["conflicts"][0]["keptAs"], None,
                 "and is dropped rather than forked, because an event is a value not prose")
    status, body = call("GET", "/v1/changes?since=0&limit=200")
    stored = [r for r in body["records"] if r["id"] == event["id"]][0]
    expect_equal(json.loads(stored["payload"])["title"], "later",
                 "the later edit is the one that stands")

    # Fractional seconds are why the times are parsed rather than compared as
    # strings: "...:05.500Z" sorts before "...:05Z" as text, and after it in time.
    fractional = dict(event, payload='{"title":"newest"}',
                      baseSeq=httpd.store.head_seq(),
                      updatedAt="2026-08-16T13:00:00.500Z")
    push([fractional])
    status, body = call("GET", "/v1/changes?since=0&limit=200")
    stored = [r for r in body["records"] if r["id"] == event["id"]][0]
    expect_equal(json.loads(stored["payload"])["title"], "newest",
                 "a time with fractional seconds is compared as a time, not as text")

    section("Deleting")
    doomed = record(payload="delete me")
    status, body = push([doomed])
    seq = body["applied"][0]["seq"]
    status, body = push([dict(doomed, deleted=True, baseSeq=seq,
                              updatedAt="2026-08-16T14:00:00Z")])
    expect_equal(status, 200, "a delete is accepted")
    status, body = call("GET", "/v1/changes?since=%d" % (seq - 1))
    tombstones = [r for r in body["records"] if r["id"] == doomed["id"]]
    expect_equal(len(tombstones), 1, "and reaches a client that was offline for it")
    expect_equal(tombstones[0]["deleted"], True, "as a deletion")
    expect_equal(tombstones[0]["payload"], None, "with the text dropped")

    section("What the server refuses")
    status, body = push([record(ident="not-a-uuid")])
    expect_equal(status, 400, "an id that is not a UUID")
    status, body = push([record(kind="nonsense")])
    expect_equal(status, 400, "a kind it does not know")
    status, body = push([record(payload=None)])
    expect_equal(status, 400, "a record with no text")
    status, body = push([record(
        blobs=[{"name": "../../.ssh/authorized_keys", "sha256": digest, "size": 1}])])
    expect_equal(status, 400, "a blob name with a path in it")
    expect("path" in body["error"], "and says why")

    status, body = call("POST", "/v1/changes",
                        {"protocol": 99, "records": []})
    expect_equal(status, 409, "a client speaking a protocol it does not know")

    status, body = call("GET", "/v1/nope")
    expect_equal(status, 404, "an endpoint that does not exist")

    section("Paging")
    many = [record(payload="note %d" % n) for n in range(10)]
    push(many)
    status, body = call("GET", "/v1/changes?since=0&limit=3")
    expect_equal(len(body["records"]), 3, "a limit is honoured")
    expect_equal(body["more"], True, "and it says there is more to come")
    seqs = [r["seq"] for r in body["records"]]
    expect_equal(seqs, sorted(seqs), "with the oldest change first")

    # Walking the whole library in pages must land on exactly the same set as
    # asking for it in one go, or a client would silently skip a note.
    seen, cursor = [], 0
    while True:
        status, page = call("GET", "/v1/changes?since=%d&limit=4" % cursor)
        seen.extend(r["id"] for r in page["records"])
        if not page["more"] or not page["records"]:
            break
        cursor = page["records"][-1]["seq"]
    status, body = call("GET", "/v1/changes?since=0&limit=500")
    expect_equal(sorted(seen), sorted(r["id"] for r in body["records"]),
                 "and paging through it all sees every record exactly once")

    section("A page is bounded by its size, not only by its count")
    # `limit` bounds rows and a row may carry 8 MB, so a page of 500 was allowed
    # to be gigabytes. On the Pi that is the difference between serving a term of
    # lectures and being killed for it.
    fat = "x" * (700 * 1024)
    push([record(payload=fat) for _ in range(12)])
    status, body = call("GET", "/v1/changes?since=0&limit=500")
    expect_equal(status, 200, "a pull of oversized records still answers")
    served = sum(len(r["payload"] or "") for r in body["records"])
    expect(served <= victus_sync.MAX_PAGE_BYTES + len(fat),
           "and stops once the page is big enough (%d bytes)" % served)
    expect_equal(body["more"], True, "saying there is more to come")

    # The client pages on `more` and the last seq, so a short page must not lose
    # anything — this is the check that the cap did not silently drop records.
    seen, cursor = [], 0
    while True:
        status, page = call("GET", "/v1/changes?since=%d&limit=500" % cursor)
        seen.extend(r["id"] for r in page["records"])
        if not page["more"] or not page["records"]:
            break
        cursor = page["records"][-1]["seq"]
    expect_equal(len(seen), len(set(seen)), "paging past the cap repeats nothing")
    expect(len(seen) >= 12, "and reaches every oversized record")

    # A single record above the budget still has to travel, or it could never be
    # sent at all.
    before_huge = httpd.store.head_seq()
    huge = record(payload="y" * (5 * 1024 * 1024))
    push([huge])
    status, page = call("GET", "/v1/changes?since=%d&limit=500" % before_huge)
    expect(any(r["id"] == huge["id"] for r in page["records"]),
           "a record bigger than the whole budget is still served")

    section("What a record has to look like before it is stored")
    # Everything here comes from a half-written client rather than an attacker,
    # which is a reason to be helpful about the error and no reason to skip it.
    status, body = push([dict(record(), deleted="false")])
    expect_equal(status, 400, "a stringly-typed `deleted` is refused")
    expect("deleted" in str(body), "and says which field: %s" % body)

    status, _ = push([dict(record(), baseSeq="12")])
    expect_equal(status, 400, "so is a baseSeq that is not a number")
    status, _ = push([dict(record(), baseSeq=-1)])
    expect_equal(status, 400, "or a negative one")
    status, _ = push([dict(record(), updatedAt="not a time at all")])
    expect_equal(status, 400, "and an unreadable updatedAt, which used to become 1970")

    # A client claiming to have seen more than the server ever wrote never
    # collided with anything, so its edits silently won against everything.
    settled = record(payload="first")
    push([settled])
    ahead = dict(settled, payload="from the future", baseSeq=9_999_999,
                 updatedAt="2020-01-01T00:00:00Z")
    status, body = push([ahead])
    expect_equal(len(body["conflicts"]), 1,
                 "a baseSeq beyond the server's own head still collides")

    section("Framing the server does not read is refused, not misread")
    # A chunked body was read as zero-length and answered "body is not JSON",
    # which is true and useless: the client had sent a perfectly good request.
    import http.client as _http
    conn = _http.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
    conn.putrequest("POST", "/v1/changes")
    conn.putheader("Authorization", "Bearer " + TOKEN)
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    payload = json.dumps({"protocol": 1, "client": "chunky", "records": []}).encode()
    conn.send(b"%x\r\n%s\r\n0\r\n\r\n" % (len(payload), payload))
    reply = conn.getresponse()
    expect_equal(reply.status, 411, "chunked is answered 411, naming what is missing")
    expect(b"Content-Length" in reply.read(), "and says so in the body")
    conn.close()

    # The server is still fine afterwards.
    status, _ = call("GET", "/v1/health", token=None)
    expect_equal(status, 200, "and the server carries on")

    section("A push whose answer was lost is a retry, not an argument")
    # A push is not idempotent from the client's side. If the server applies a
    # batch and the reply is lost — Wi-Fi blinking, a lid closing — the client
    # sends exactly the same records again at exactly the same baseSeq, and every
    # one collides with what that same push just wrote. For notes the rule is
    # keep-both, so a dropped reply used to fork every note in the batch.
    retried = record(kind="note", payload="# Mitosis\n\nProphase.")
    status, first = push([retried])
    landed = first["applied"][0]["seq"]

    status, again = push([retried])          # byte for byte, same baseSeq
    expect_equal(status, 200, "the same push a second time is accepted")
    expect_equal(again["conflicts"], [], "and is not reported as a conflict")
    expect_equal(again["applied"][0]["seq"], landed,
                 "it answers with the sequence the record already had")
    expect(again["applied"][0].get("conflictOf") is None, "and forks nothing")

    status, body = call("GET", "/v1/changes?since=%d" % (landed - 1))
    same = [r for r in body["records"] if r["id"] == retried["id"]]
    expect_equal(len(same), 1, "there is still exactly one of it on the server")
    expect_equal(len([r for r in body["records"] if r.get("conflictOf") == retried["id"]]), 0,
                 "and no second copy under a fresh id")

    # The same shape from the other cause: a client that has lost its state file
    # offers its whole library at baseSeq 0, so every record collides with itself.
    forgetful = dict(retried, baseSeq=0)
    status, blank = push([forgetful])
    expect_equal(blank["conflicts"], [], "a machine that forgot where it was does not fork either")
    expect_equal(blank["applied"][0]["seq"], landed, "and is told where the record actually is")

    # But a real edit at a stale baseSeq must still fork, or this would have
    # traded one silent loss for another.
    edited = dict(retried, payload="# Mitosis\n\nAnaphase, actually.", baseSeq=0,
                  updated="2027-02-02T00:00:00Z")
    status, forked = push([edited])
    expect_equal(len(forked["conflicts"]), 1, "a genuinely different note still collides")
    expect(forked["applied"][0].get("conflictOf") == retried["id"],
           "and is kept beside the original rather than replacing it")

    # And a tombstone repeated is not a resurrection.
    gone = record(kind="note", ident=retried["id"], deleted=True, payload=None,
                  updated="2027-03-03T00:00:00Z")
    push([gone])
    status, twice = push([gone])
    expect_equal(twice["conflicts"], [], "deleting something twice is not a conflict")

    section("Asking for only the kinds you can use")
    # A phone holds a calendar and nothing else, and was downloading every
    # lecture's transcript to keep about three per cent of what arrived.
    only_events = uuid()
    push([record(kind="event", ident=only_events, payload='{"title":"Lecture"}'),
          record(kind="lecture", payload='{"title":"an hour of transcript"}'),
          record(kind="note", payload="# notes"),
          record(kind="category", payload='{"name":"Biology"}')])
    mark = httpd.store.head_seq() - 4

    status, body = call("GET", "/v1/changes?since=%d&kinds=event,category" % mark)
    expect_equal(status, 200, "a filtered pull is served")
    kinds = sorted({r["kind"] for r in body["records"]})
    expect_equal(kinds, ["category", "event"], "and holds only what was asked for")

    status, body = call("GET", "/v1/changes?since=%d" % mark)
    expect_equal(len(body["records"]), 4, "asking for nothing in particular still gets everything")

    # The trap. A tombstone carries no kind worth trusting — the Mac spells every
    # one of them `note` — so filtering on that field would leave a phone showing
    # a lecture cancelled a fortnight ago.
    before_delete = httpd.store.head_seq()
    push([record(kind="note", ident=only_events, deleted=True, payload=None,
                 base=0, updated="2027-01-01T00:00:00Z")])
    status, body = call("GET", "/v1/changes?since=%d&kinds=event,category" % before_delete)
    deletions = [r for r in body["records"] if r["deleted"]]
    expect_equal(len(deletions), 1, "a deletion reaches a filtered client anyway")
    expect_equal(deletions[0]["id"], only_events, "and it is the one that was deleted")

    status, _ = call("GET", "/v1/changes?kinds=lectures")
    expect_equal(status, 400, "a kind it does not know is refused rather than silently empty")
    status, _ = call("GET", "/v1/changes?kinds=")
    expect_equal(status, 400, "and so is an empty list, which would mean nothing at all")

    section("Compressing what is worth compressing")
    # A first sync is tens of megabytes of JSON, and it is mostly prose.
    import urllib.request as _request
    def raw_get(path, encoding):
        req = _request.Request(BASE + path, method="GET")
        req.add_header("Authorization", "Bearer " + TOKEN)
        if encoding:
            req.add_header("Accept-Encoding", encoding)
        with _request.urlopen(req) as response:
            return response.headers.get("Content-Encoding"), len(response.read())

    push([record(payload="Prophase, then metaphase, then anaphase. " * 400)
          for _ in range(8)])
    plain_encoding, plain_size = raw_get("/v1/changes?since=0&limit=500", None)
    gzip_encoding, gzip_size = raw_get("/v1/changes?since=0&limit=500", "gzip")
    expect_equal(plain_encoding, None, "a client that does not ask gets it uncompressed")
    expect_equal(gzip_encoding, "gzip", "and one that asks gets gzip")
    expect(gzip_size * 3 < plain_size,
           "which is worth doing (%d bytes against %d)" % (gzip_size, plain_size))

    # urllib decodes it transparently, which is the whole reason no client needed
    # changing — so what comes back through `call` has to be the same records.
    _, compressed_body = call("GET", "/v1/changes?since=0&limit=500")
    expect(len(compressed_body["records"]) > 0, "and it still decodes to real records")

    status, body = call("GET", "/v1/health", token=None)
    expect_equal(status, 200, "something small is left alone")

    section("A route that goes wrong answers, rather than hanging up")
    # Left to itself, an exception escapes into BaseHTTPRequestHandler's socket
    # loop and the connection closes with no status line at all: the client calls
    # that offline, and /v1/health goes on saying everything is fine.
    status, _ = call("POST", "/v1/changes", raw=b'"a string, not an object"')
    expect(status in (400, 500), "a JSON body that is not an object gets a status (%s)" % status)
    status, _ = call("POST", "/v1/changes", raw=b'[1, 2, 3]')
    expect(status in (400, 500), "and so does an array")
    status, body = call("GET", "/v1/health", token=None)
    expect_equal(status, 200, "and the server is still serving afterwards")

    section("Surviving a restart")
    head = httpd.store.head_seq()
    reopened = victus_sync.Store(root)
    expect_equal(reopened.head_seq(), head,
                 "the sequence picks up where it left off, so nothing is handed out twice")
    records, _, _ = reopened.changes_since(0, 500)
    expect(len(records) > 0, "and the library is still there")

    section("The token file")
    # The blank-file case is the one worth pinning down. A truncated write must
    # never read as "this server wants no token", because that failure would
    # turn authentication off without anything saying so.
    spare = tempfile.mkdtemp(prefix="victus-token-test-")
    try:
        path = os.path.join(spare, "token")
        first = victus_sync.load_token(path)
        expect(len(first) > 20, "a token is made on first run")
        expect_equal(victus_sync.load_token(path), first,
                     "and read back afterwards rather than replaced")
        open(path, "w").close()
        replaced = victus_sync.load_token(path)
        expect(replaced and replaced != first,
               "an empty token file is replaced, never read as no token at all")
    finally:
        shutil.rmtree(spare, ignore_errors=True)

    section("A server told not to ask for a token")
    global BASE
    open_root = tempfile.mkdtemp(prefix="victus-noauth-test-")
    open_server = victus_sync.build_server(open_root, "127.0.0.1", 0, None)
    threading.Thread(target=open_server.serve_forever, daemon=True).start()
    was = BASE
    BASE = "http://127.0.0.1:%d" % open_server.server_address[1]
    try:
        status, _ = call("GET", "/v1/changes", token=None)
        expect_equal(status, 200, "changes are served with no Authorization header at all")
        status, _ = call("GET", "/v1/changes", token="a token it never issued")
        expect_equal(status, 200, "and one it never issued is ignored rather than refused")
        status, body = push([{
            "id": "11111111-2222-3333-4444-555555555555", "kind": "note",
            "categoryId": None, "updatedAt": "2026-08-18T00:00:00Z",
            "baseSeq": 0, "deleted": False, "payload": "# open", "blobs": []}])
        expect_equal(status, 200, "and writing needs no token either")
        expect_equal(len(body["applied"]), 1, "so the record actually lands")
    finally:
        BASE = was
        open_server.shutdown()
        open_server.server_close()
        shutil.rmtree(open_root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
