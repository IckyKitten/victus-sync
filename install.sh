#!/bin/bash
# Installs the Victus sync server as a system service and publishes it to the
# tailnet. Run it on the Pi, as root:
#
#     sudo bash install.sh
#
# Safe to run twice. Every step checks for what it is about to make, so a rerun
# after a failure halfway through picks up rather than falling over — which is
# the state you are actually in when you need to run it again.
set -euo pipefail

PORT="${PORT:-8787}"
ROOT="${ROOT:-/var/lib/victus-sync}"
SOURCE="$(cd "$(dirname "$0")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
    echo "This needs root: sudo bash $0" >&2
    exit 1
fi

for file in victus_sync.py victus-sync.service; do
    if [ ! -f "$SOURCE/$file" ]; then
        echo "Can't find $file next to this script." >&2
        exit 1
    fi
done

echo "==> the service account"
# --system, so it can't be logged into and doesn't take a number out of the
# range real people use.
if id victus >/dev/null 2>&1; then
    echo "    already there"
else
    useradd --system --home-dir "$ROOT" --shell /usr/sbin/nologin victus
    echo "    created"
fi

echo "==> the program and the unit"
install -m 755 -o root -g root "$SOURCE/victus_sync.py" /usr/local/bin/victus_sync.py
install -m 644 -o root -g root "$SOURCE/victus-sync.service" \
    /etc/systemd/system/victus-sync.service
install -d -m 750 -o victus -g victus "$ROOT"

echo "==> starting it"
systemctl daemon-reload
systemctl enable --now victus-sync

# systemd reports "started" the moment it has forked, which is before the socket
# is listening. Without this the health check below races it and fails on a
# service that is perfectly fine.
for _ in $(seq 1 20); do
    if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/v1/health" >/dev/null 2>&1; then
        break
    fi
    sleep 0.5
done

if ! curl -fsS --max-time 5 "http://127.0.0.1:$PORT/v1/health" >/dev/null 2>&1; then
    echo
    echo "It isn't answering on port $PORT. What it said for itself:" >&2
    systemctl --no-pager --lines=30 status victus-sync >&2 || true
    exit 1
fi
echo "    answering on 127.0.0.1:$PORT"

echo "==> publishing it to the tailnet"
# `serve`, never `funnel`. Serve is visible to your own devices; funnel is the
# public internet, and this holds a person's lecture recordings.
if tailscale serve status 2>/dev/null | grep -q "$PORT"; then
    echo "    already published"
else
    tailscale serve --bg "$PORT"
fi

NAME="$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))')"

echo
echo "Done."
echo
echo "  URL    https://$NAME"
echo "  Token  $(cat "$ROOT/token")"
echo "  Data   $ROOT"
echo
echo "Check it from another machine on the tailnet with:"
echo "  curl https://$NAME/v1/health"
echo
echo "The token is what you paste into Victus. Anyone on your tailnet who has it"
echo "can read and write the whole library, so treat it like a password."
