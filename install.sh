#!/bin/bash
# SPDX-License-Identifier: MIT
# Installs the host part of mcp-host-shell: ro-gate, mcp-guard, the host tools (mcp-jobs,
# mcp-stack, mcp-health, mcp-journal), their config files and the systemd timer.
# Run as root from an unpacked release or a git checkout.
#
#   ./install.sh                 install / update (configs are never overwritten)
#   ./install.sh --no-guard      without the mcp-guard timer
#   ./install.sh --uninstall     remove scripts and units (configs and state stay)
#
# Options: --prefix DIR (default /usr/local), --confdir DIR (default /etc/mcp-host-shell),
#          --destdir DIR (install into a staging root, for packaging and tests; no systemctl)
set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
PREFIX=/usr/local
CONFDIR=/etc/mcp-host-shell
DESTDIR=
GUARD=1
MODE=install

while [ $# -gt 0 ]; do
  case "$1" in
    --prefix) PREFIX=$2; shift 2 ;;
    --confdir) CONFDIR=$2; shift 2 ;;
    --destdir) DESTDIR=$2; shift 2 ;;
    --no-guard) GUARD=0; shift ;;
    --uninstall) MODE=uninstall; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

TOOLS="mcp-jobs mcp-stack mcp-health mcp-journal"
BIN="$DESTDIR$PREFIX/bin"
CONF="$DESTDIR$CONFDIR"
UNITS="$DESTDIR/etc/systemd/system"

say() { printf '%s\n' "$*"; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
systemctl_live() { [ -z "$DESTDIR" ] && command -v systemctl >/dev/null; }

if [ -z "$DESTDIR" ] && [ "$(id -u)" != 0 ]; then
  echo "run as root (or use --destdir for a staging install)" >&2
  exit 1
fi

if [ "$MODE" = uninstall ]; then
  if systemctl_live; then systemctl disable --now mcp-guard.timer 2>/dev/null || true; fi
  rm -f "$BIN/ro-gate" "$BIN/mcp-guard" "$UNITS/mcp-guard.service" "$UNITS/mcp-guard.timer"
  for t in $TOOLS; do rm -f "$BIN/$t"; done
  if systemctl_live; then systemctl daemon-reload; fi
  say "removed ro-gate, mcp-guard, $TOOLS and the systemd units."
  say "kept: $CONFDIR, /var/lib/mcp-*, /var/log/mcp-guard and the authorized_keys entries (remove by hand)."
  exit 0
fi

# --- checks (only warnings: a staging install may run on another machine) ---
if command -v systemd-run >/dev/null; then
  v=$(systemd-run --version | sed -n 's/^systemd \([0-9]\+\).*/\1/p')
  if [ -n "$v" ] && [ "$v" -lt 235 ]; then warn "systemd $v is too old, ro-gate needs >= 235"; fi
else
  warn "systemd-run not found: ro-gate needs systemd"
fi
for c in jq curl docker sha256sum flock git openssl; do
  command -v "$c" >/dev/null || warn "$c not found (needed by mcp-guard and the host tools)"
done

# --- files ---
install -d -m 755 "$BIN"
install -m 755 "$SRC/host/ro-gate" "$BIN/ro-gate"
install -d -m 700 "$CONF"
install_conf() { # src dst
  if [ -e "$2" ]; then
    install -m 600 "$1" "$2.new"
    say "kept existing $2 (new template: $2.new)"
  else
    install -m 600 "$1" "$2"
    say "created $2 - edit it"
  fi
}
install_conf "$SRC/host/ro-gate.conf.example" "$CONF/ro-gate.conf"
for t in $TOOLS; do
  install -m 755 "$SRC/host/$t" "$BIN/$t"
  install_conf "$SRC/host/$t.conf.example" "$CONF/$t.conf"
done

if [ "$GUARD" = 1 ]; then
  install -m 755 "$SRC/host/mcp-guard" "$BIN/mcp-guard"
  install_conf "$SRC/host/mcp-guard.conf.example" "$CONF/mcp-guard.conf"
  install -d -m 755 "$UNITS"
  sed "s#/usr/local/bin/mcp-guard#$PREFIX/bin/mcp-guard#" "$SRC/host/systemd/mcp-guard.service" > "$UNITS/mcp-guard.service"
  install -m 644 "$SRC/host/systemd/mcp-guard.timer" "$UNITS/mcp-guard.timer"
  chmod 644 "$UNITS/mcp-guard.service"
  if systemctl_live; then
    systemctl daemon-reload
    systemctl enable --now mcp-guard.timer
    say "mcp-guard.timer enabled"
  fi
fi

say ""
say "Installed $(cat "$SRC/VERSION" 2>/dev/null || echo '?') to $DESTDIR$PREFIX/bin."
say "Next steps (see README.md):"
say "  1. list every secret path in $CONFDIR/ro-gate.conf"
[ "$GUARD" = 1 ] && say "  2. set MCP_ENV_FILE and TRACK_PATHS in $CONFDIR/mcp-guard.conf"
say "     set STACKS_DIR / TRACK_PATHS in $CONFDIR/mcp-stack.conf and mcp-journal.conf"
say "  3. add the two SSH keys to /root/.ssh/authorized_keys (examples/authorized_keys.example)"
say "  4. docker compose up -d   in the directory with docker-compose.yml and .env"
