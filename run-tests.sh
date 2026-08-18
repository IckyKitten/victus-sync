#!/bin/bash
# Checks for the sync server. No dependencies — the standard library only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
exec python3 "$ROOT/test_sync.py"
