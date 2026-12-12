#!/bin/bash
# SPDX-License-Identifier: MIT
# mcp-journal with a temporary tracked directory: pre/post, list, show (masked), undo, conflicts.
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"

T="$WORK/stacks"
mkdir -p "$T/app/data"
printf 'a=1\nb=2\nc=3\nd=4\ne=5\nf=6\ng=7\nh=8\n' > "$T/app/app.conf"
echo 'TOKEN=supersecret' > "$T/app/.env"
echo 'db' > "$T/app/data/big.db"
cat > "$WORK/conf" <<X
STATE=$WORK/state
STACKS_DIR=$T
TRACK_PATHS=($T)
EXTRA_EXCLUDES='$T/*/data/'
X
export MCP_JOURNAL_CONF="$WORK/conf"
J="$ROOT/host/mcp-journal"

check "init" [ "$("$J" init)" = ok ]
"$J" pre
sed -i 's/^a=1/a=10/' "$T/app/app.conf"
echo 'TOKEN=newsecret' > "$T/app/.env"
id1=$("$J" post run_command "sed a")
check "post returns an id" [ -n "$id1" ]
sed -i 's/^h=8/h=80/' "$T/app/app.conf"
id2=$("$J" post edit_file "$T/app/app.conf")
echo 'by hand' > "$T/app/manual.conf"
"$J" pre
list=$("$J" list 1)
check "list has the command" contains "$list" "run_command: sed a"
check "list has the external change" contains "$list" "external: changes outside"
show=$("$J" show "$id1")
check "show has the diff" contains "$show" "+a=10"
check "env value masked" contains "$show" "+TOKEN=***"
check "secret not shown" bash -c "! grep -q supersecret <<<\"\$1\" && ! grep -q newsecret <<<\"\$1\"" _ "$show"
check "data directory excluded" bash -c "! '$J' show '$id1' | grep -q big.db && ! git --git-dir='$WORK/state/git' ls-files | grep -q big.db"

out=$("$J" undo "$id1" --dry-run)
check "dry run ok" contains "$out" "can be undone cleanly"
check "dry run changed nothing" grep -q '^a=10' "$T/app/app.conf"
out=$("$J" undo "$id1" "$T/app/app.conf")
check "undo one file" contains "$out" "Undone"
check "line restored" grep -q '^a=1$' "$T/app/app.conf"
check "later change kept" grep -q '^h=80$' "$T/app/app.conf"
check ".env not touched (only app.conf undone)" grep -q newsecret "$T/app/.env"
check "backup copy" bash -c "ls '$T/app/'app.conf.bak-*-undo-$id1 >/dev/null"
check "stack hint" contains "$out" "Stacks concerned"

sed -i 's/^h=80/h=800/' "$T/app/app.conf"
"$J" post run_command "h again" >/dev/null
out=$("$J" undo "$id2") && rc=0 || rc=$?
check "conflicting undo refused" [ "$rc" = 1 ]
check "conflict explained" contains "$out" "NOT possible"
out=$("$J" show deadbeef 2>&1) && rc=0 || rc=$?
check "unknown id -> exit 2" [ "$rc" = 2 ]
finish
