#!/bin/bash
# SPDX-License-Identifier: MIT
# install.sh into a staging root: files, permissions, configs never overwritten, uninstall.
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"
D="$WORK/root"

"$ROOT/install.sh" --destdir "$D" >/dev/null 2>&1
check "ro-gate installed" [ -x "$D/usr/local/bin/ro-gate" ]
check "mcp-guard installed" [ -x "$D/usr/local/bin/mcp-guard" ]
check "config dir 700" [ "$(stat -c %a "$D/etc/mcp-host-shell")" = 700 ]
check "ro-gate.conf 600" [ "$(stat -c %a "$D/etc/mcp-host-shell/ro-gate.conf")" = 600 ]
check "timer installed" [ -f "$D/etc/systemd/system/mcp-guard.timer" ]
for t in mcp-jobs mcp-stack mcp-health mcp-journal; do
  check "$t installed" [ -x "$D/usr/local/bin/$t" ]
  check "$t.conf created" [ -f "$D/etc/mcp-host-shell/$t.conf" ]
done

echo "# mine" >> "$D/etc/mcp-host-shell/ro-gate.conf"
out=$("$ROOT/install.sh" --destdir "$D" 2>/dev/null)
check "existing config kept" grep -q "# mine" "$D/etc/mcp-host-shell/ro-gate.conf"
check "new template next to it" [ -f "$D/etc/mcp-host-shell/ro-gate.conf.new" ]
check "says so" contains "$out" "kept existing"

"$ROOT/install.sh" --destdir "$WORK/p" --prefix /opt/mhs >/dev/null 2>&1
check "prefix used in unit" grep -q "ExecStart=/opt/mhs/bin/mcp-guard check" "$WORK/p/etc/systemd/system/mcp-guard.service"

"$ROOT/install.sh" --destdir "$WORK/n" --no-guard >/dev/null 2>&1
check "--no-guard skips mcp-guard" [ ! -e "$WORK/n/usr/local/bin/mcp-guard" ]

"$ROOT/install.sh" --destdir "$D" --uninstall >/dev/null 2>&1
check "uninstall removes scripts" [ ! -e "$D/usr/local/bin/ro-gate" ]
check "uninstall removes host tools" [ ! -e "$D/usr/local/bin/mcp-jobs" ]
check "uninstall keeps config" [ -f "$D/etc/mcp-host-shell/ro-gate.conf" ]
finish
