#!/bin/bash
# SPDX-License-Identifier: MIT
# Helpers for the shell tests. Source it; it sets ROOT and WORK (removed on exit).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export ROOT WORK
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
FAILS=0
ok() { printf 'ok   %s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*"; FAILS=$((FAILS + 1)); }
check() { # description command...
  local d=$1; shift
  if "$@"; then ok "$d"; else fail "$d"; fi
}
contains() { grep -qF -- "$2" <<<"$1"; }
finish() {
  if [ "$FAILS" -gt 0 ]; then echo "$FAILS check(s) failed"; exit 1; fi
  echo "all checks passed"
}
