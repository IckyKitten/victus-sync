# The Victus sync server

Runs on the Raspberry Pi and holds the authoritative copy of a library, so more
than one Victus can share it and a phone can eventually read it.

Python 3.9 or newer, standard library only. No pip, no virtualenv, no lockfile —
the app it serves is built without a package manager and this matches it.

```bash
./run-tests.sh        # 62 checks, drives a real server over real HTTP
python3 victus_sync.py --root /tmp/victus-sync --port 8787
```

This repository is published, not developed. The server is written inside the
Victus repository, under `Server/`, because `run-sync-tests.sh` there drives the
real Swift client against the real Python server in one command and that only
works while both halves are in one tree. `Tools/publish-server.sh` copies the
files here and writes its own commit, so what you see is a snapshot and the
history is elsewhere. **Don't commit here** — the next publish would overwrite
it.

## Why it is shaped like this

The data is two problems wearing one coat, and they want opposite things.

|  | Records | Blobs |
|---|---|---|
| What | categories, lecture metadata, notes, calendar events, chats | recordings, decks, attachments, pictures |
| Size | kilobytes | ~85% of the library |
| Change | constantly | never — written once, then history |
| Hard part | conflict resolution | bandwidth and storage |

So they are stored separately. Records go in SQLite with a server-assigned
sequence number; a client catches up by asking for everything after the last
sequence it saw. Blobs are stored under the SHA-256 of their contents, which
means they deduplicate for free, can be uploaded in any order, and **cannot
conflict** — two files with the same hash are the same file.

That split is also what makes a phone practical: sync every record always, and
fetch a 90 MB recording only when somebody presses play.

## Protocol

Version 1. All bodies are JSON except blob transfers. Every endpoint except
`/v1/health` needs `Authorization: Bearer <token>` — unless the server was
started with `--no-auth`, which drops the requirement entirely and ignores the
header if it is sent anyway.

### `GET /v1/health`

No token required, deliberately — "is it up?" and "is my token right?" should be
two questions with two answers.

```json
{"ok": true, "protocol": 1, "head": 412}
```

### `GET /v1/changes?since=<seq>&limit=<n>&kinds=<a,b>`

Records with a sequence number above `since`, oldest first. `limit` caps at 500,
and a page is capped by size as well — a record may carry 8 MB, so 500 of them
would be gigabytes, and the Pi builds the page in memory. A short page is normal
and means nothing beyond "that was enough for now".

```json
{"records": [ ... ], "head": 412, "more": false}
```

Page by passing the last record's `seq` as the next `since`. Ordering is by
sequence and never by time: a client's clock can be wrong, and a laptop closed
over a weekend pushes edits stamped before changes the server already has.

`kinds` is optional and narrows the answer to a comma-separated list of the kinds
a client can actually use — `?kinds=event,category` for something that holds a
calendar and nothing else. Omitting it means everything, so a client that has
never heard of it is unaffected and this needed no protocol bump. An unknown kind
is a `400` rather than an empty answer, because a typo that silently syncs
nothing is worse than one that complains.

**A deletion is served whatever `kinds` says.** A tombstone carries no kind worth
trusting — the Mac spells every one of them `note`, deliberately, because by the
time a record is deleted the client no longer has the thing to ask what it was.
A server that filtered on that field would leave a phone showing a lecture
cancelled a fortnight ago, so it does not.

Responses are gzipped when the client sends `Accept-Encoding: gzip` and the body
is worth it. A first sync is tens of megabytes of mostly prose and compresses
about six to one; level 1 rather than the default, because on a Pi the difference
between level 1 and level 6 is most of the CPU for a few per cent of the size.

### `POST /v1/changes`

```json
{
  "protocol": 1,
  "client": "a-mac",
  "records": [{
    "id": "3F2A9C1E-...",         // UUID, from inside the file
    "kind": "note",               // category | lecture | note | event | chat
    "categoryId": "C28DE320-...", // or null for uncategorised
    "updatedAt": "2026-08-16T11:00:00Z",
    "baseSeq": 41,                // the seq this client last saw for this record; 0 if new
    "deleted": false,
    "payload": "---\nid: ...\n---\n\n# Mitosis",   // the file's text
    "blobs": [{"name": "krebs.png", "sha256": "ab12...", "size": 84213}]
  }]
}
```

Answers with `{"applied": [...], "conflicts": [...], "head": N}`.

**Blobs must be uploaded first.** A record naming a blob the server doesn't have
is refused with `409` and `{"missingBlobs": [...]}`. The other order was tried
and is worse: a lecture whose audio hadn't finished uploading would sync to every
other client as a lecture whose recording 404s, and nothing would ever go back
and check.

### `PUT /v1/blobs/<sha256>` · `GET` · `HEAD`

Every field is checked before anything is stored, and a bad one is a `400`
naming it rather than a silent coercion: `deleted` must be a JSON boolean (a
string is truthy in Python and tombstoned the record), `baseSeq` a whole number
of zero or more, and `updatedAt` a time that parses — an unreadable one used to
become 1970, which loses every last-write-wins it is ever in.

A body framed with `Transfer-Encoding: chunked` is refused with `411`. This
server reads a `Content-Length` and nothing else; chunked was previously read as
a zero-length body and answered "body is not JSON", which is true and useless.

`PUT` verifies the bytes as they arrive and refuses them if they don't hash to
the name in the URL — without that check the store stops being
content-addressed the first time something is truncated in transit. `201` when
stored, `200` when it was already there. `GET` serves them back with a
`Cache-Control: immutable`, because the name *is* the contents and they can
never change.

## What a repeating event means

The server does not read a payload, so this is the one part of the calendar it
cannot keep clients honest about. It is written here because this file is the
contract, and because getting it wrong loses somebody's timetable.

An event that repeats is stored **once**, not once per week. Its payload
carries the rule and three fields that qualify it:

```json
{
  "recurrence": "weekly",          // weekly | fortnightly | monthly; absent means a one-off
  "exceptionDays": ["2026-03-23"], // dates this series skips
  "lastDay": "2026-03-29",         // the last day it may come round on
  "exceptions": ["2026-03-23T00:00:00Z"],   // the same, for clients written before the day fields
  "recurrenceEnd": "2026-03-29T00:00:00Z",  // likewise
  "seriesID": "3F2A9C1E-..."       // on a date pulled out of a series to be changed alone
}
```

These say "this date is dealt with separately" and "the series stops here", and
both have to go on meaning that after the series is moved to a different time of
day. They are therefore about **days**, and a day is what is now written down:
`exceptionDays` and `lastDay` are plain `YYYY-MM-DD` strings, with no zone and no
instant to reinterpret.

The instants are still written beside them, and still read when the day fields are
absent, because a client written before this existed reads only those. **Prefer
the day field when it is present**, on both sides: a writer emits both, a reader
takes `exceptionDays` over `exceptions` and `lastDay` over `recurrenceEnd`.

The instants alone were wrong across a time zone, and the failure is quiet. An
exception written in Britain during BST is stored as midnight *local*, which is
23:00Z the day before; a phone in New York reads that instant as the previous
evening and so as the previous **day**. The cancelled lecture reappears and the
day before it disappears, with nothing anywhere to say which client is right.
Reinterpreting the existing instants as UTC would have been worse than leaving
them alone — it breaks the case that currently works — which is why this adds
fields rather than changing what the old ones mean.

That is what makes deleting a date of a series three different things, and every
client has to offer all three by these names, because two clients disagreeing
about what "delete" means is somebody's term gone:

| Answer | What it writes |
|---|---|
| **This event** | Appends the date to `exceptions`. The series is otherwise untouched. |
| **Future events** | Sets `recurrenceEnd` to the day *before* the one deleted, and deletes every event whose `seriesID` names this series and whose start is on or after it. An end only ever comes earlier: a series already stopped in March is not handed back April. Cutting at its own first date is deleting the series. |
| **All events** | Tombstones the series and every event whose `seriesID` names it, past dates included. |

A client that does not understand `lastDay`, `exceptionDays` or `recurrenceEnd`
yet must still **carry them**.
Records are read into a struct and written back out, so a field a client doesn't
declare is dropped the moment anything else in that category is edited there —
and a series stopped in December would quietly start repeating into next year.
The same trap is why `reminders` is declared on clients that never post one.

## Conflicts

A client sends `baseSeq` — the sequence it last saw for that record. If the
stored record has moved past it, somebody else got there first.

A `baseSeq` above the server's own head is not taken at face value — a client
cannot have seen more than has been written — so it counts as *not* being up to
date and collides. A corrupted state file otherwise won every argument it was in.

**Unless it is saying the same thing.** Before any of that, the server asks
whether writing the record would change the row already there — same payload,
same `categoryId`, same `deleted`, same blobs. If it would not, that is a retry
and the answer is the sequence the record already has: nothing is written, no
conflict is reported.

That matters because a push is not idempotent from the client's side and cannot
easily be made so. If the server applies a batch and the answer is lost on the
way back — Wi-Fi blinking, a lid closing, this Pi restarting — the client has no
record of the push having landed and sends exactly the same records again, at
exactly the same `baseSeq`. Every one then collides with the version that same
push just wrote, and by the rule below every note in the batch would be forked.
Measured before this went in: a client that lost `.sync-state.json` and re-offered
its library at `baseSeq 0` came back with twice as many notes, on both machines.

`updatedAt` is not compared on its own. Every kind carries it *inside* the
payload — a note's front matter, an event's encoded JSON — so comparing payloads
already covers it, and comparing the field as well would make a record that was
merely re-saved look like a change.

**Notes keep both.** The server's version stays put and the incoming one is
stored again under a fresh id with `conflictOf` pointing at the original. A note
is prose somebody wrote, and the one thing this must never do is decide which
paragraph mattered.

**Everything else is last-write-wins** on `updatedAt`, ties broken on the id so
that two clients resolving the same collision independently reach the same
answer. A category's colour, a lecture's title and an event's date are single
values rather than writing, and two copies of a calendar entry would be worse
than losing the older edit.

Resolution lives on the server, not in the client, so every client gets it right
by construction — including one written later, for a phone, by someone else.

Deletes are tombstones: the row stays, its contents are dropped. A row that
simply vanished would be read by an offline client as "never existed", and the
note would be pushed straight back.

## Putting it on the Pi

It runs as a container. GitHub Actions builds the image on every push to `main`
and publishes it to `ghcr.io/ickykitten/victus-sync`; Dockhand on the Pi sees
the new digest and redeploys. A push is the whole release.

Everything below happens *on the Pi*, which is expected to be on a tailnet
already. `<host>` below is whatever that machine is called on yours.

### As a Dockhand stack

| Setting | Value |
|---|---|
| Repository | `https://github.com/IckyKitten/victus-sync.git` |
| Branch | `main` |
| Compose path | `compose.yaml` |
| Auto update | on |

Published to a registry rather than built on the Pi, and the reason is Dockhand
rather than build time. Its update service works by asking a registry whether a
tag still points at the digest it deployed; there is no way to ask that of an
image built locally, so a server built on the Pi would have to be redeployed by
hand every time — which is the thing having a Dockhand stack was meant to stop.
The image is a base image and one Python file, so it builds for arm64 and amd64
in about a minute and the Pi pulls a few megabytes of it.

Dockhand also offers a webhook, so that a push deploys at once instead of at
the next poll. It can't be used here, and the poll is not a fallback for it:
GitHub has to reach Dockhand to call the webhook, Dockhand is on the tailnet,
and the only way to change that is `tailscale funnel` — the public internet, in
front of the one service on the Pi that can start and stop every container on
it. Polling is the answer.

Without Dockhand, the same file by hand:

```bash
docker compose up -d          # or -f Server/compose.yaml, from the Victus repo
```

### Reaching it

The container publishes to `127.0.0.1` on purpose, so the only route in is
Tailscale. Two ways, and they coexist:

```bash
sudo tailscale serve --bg 8787                              # https://<host>.ts.net
sudo tailscale serve --bg --http 8787 http://127.0.0.1:8787 # http://<host>.ts.net:8787
```

The second is plain HTTP, which is fine here and is not the same as unencrypted:
the tailnet is WireGuard, so it is encrypted between machines either way. Doing
it this way rather than republishing the container on `0.0.0.0:8787` keeps it
off the house LAN, and avoids a bind that races tailscaled for its address on
every reboot.

That gives it a real HTTPS certificate at `https://<host>.<your-tailnet>.ts.net/`,
with no port forwarding, no self-signed certificate warnings, and nothing
exposed to your home LAN or the internet. Do **not** use `tailscale funnel`
unless you have thought hard about it: that is the public internet.

Check it:

```bash
curl https://<host>.<your-tailnet>.ts.net/v1/health
```

### The systemd unit it replaced

`victus-sync.service` and `install.sh` ran this as a system service before the
container did, and are kept because they are the way back. Both read and write
`/var/lib/victus-sync`, which is also what `compose.yaml` bind-mounts, so
switching either way is stopping one and starting the other — no export, no
import, and the token doesn't change, so no client needs reconfiguring.

```bash
docker compose down                          # then, to go back:
sudo systemctl enable --now victus-sync
```

Never run both. They would open the same SQLite file and fight over port 8787.

The container runs as uid 997, gid 985 — the `victus` account the unit created
— so the library keeps the ownership it already had. On another machine those
numbers will be different: set `VICTUS_UID` and `VICTUS_GID` rather than
editing the compose file.


### The token

Generated on first run and written to `/var/lib/victus-sync/token`, mode 600.

```bash
sudo cat /var/lib/victus-sync/token
```

Paste that into Victus. The token is not the security boundary — the tailnet is.
It is there so something already inside the tailnet can't scribble on the library
by accident, and so the logs say which client did what.

An empty token file does **not** mean "no token". It is read as a truncated
write and replaced with a fresh one, because the alternative is a disk that
filled up halfway through a write quietly turning authentication off with
nothing to say it had happened.

### Running it without a token

`--no-auth` drops the requirement, which is what this Pi does — see the
`command:` line in `compose.yaml`. Everything on the tailnet can then read and
write the whole library, so it is only a reasonable thing to do on a network
where that sentence is already true. It says so on the way up:

```
Authentication is OFF. Anything that can reach this port can read and write the
whole library.
```

The token file is left alone rather than blanked, so deleting that one line puts
authentication back and every client still holding the token keeps working.

Victus itself treats the token as optional: with nothing saved it simply sends
no `Authorization` header. Remove a saved one under Settings → Sync.

### Storage

Reckon on a few GB a year, dominated by recordings. `blobs/` is the bulk;
`victus.sqlite3` stays small. If the Pi boots off an SD card, put `--root` on
something better — an SSD, or at minimum a card you don't mind rewriting.

Blobs are never deleted, including ones belonging to deleted lectures. That is
deliberate for now: a garbage collector that is wrong deletes a recording that
cannot be got back. Sweeping unreferenced blobs is a job for later, once the
client has been running long enough to trust.

## Not done yet

- **The Victus client.** Nothing talks to this server yet.
- **Transcoding.** Recordings are `.caf`, which an Android client cannot play.
  The Pi is the natural place to convert to Opus, and the content-addressed store
  makes the converted file just another blob.
- **Blob garbage collection**, as above.
- **A range-request endpoint**, so a phone can seek in a lecture without
  downloading all of it.
