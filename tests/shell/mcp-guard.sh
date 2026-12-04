#!/bin/bash
# SPDX-License-Identifier: MIT
# mcp-guard: snapshot, journal, rollback, pause - with a fake docker and a forced probe failure.
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"

mkdir -p "$WORK/bin" "$WORK/stacks/app" "$WORK/state" "$WORK/logs"
cat > "$WORK/bin/docker" <<X
#!/bin/bash
echo "docker \$*" >> "$WORK/docker.calls"
X
chmod +x "$WORK/bin/docker"
echo 'services: {app: {image: alpine}}' > "$WORK/stacks/app/docker-compose.yml"
echo 'v=1' > "$WORK/stacks/app/app.conf"
printf 'MCP_HOSTNAME=mcp.invalid\nMCP_SECRET_PATH=s3cr3t\n' > "$WORK/env"
cat > "$WORK/conf" <<X
STATE=$WORK/state
LOG_DIR=$WORK/logs
MCP_ENV_FILE=$WORK/env
PUBLIC_IP=127.0.0.1
TRACK_PATHS=($WORK/stacks)
SOURCE_BASHRC_EXPORTS=0
FAIL_LIMIT=2
QUIET_SECS=0
VERIFY_TRIES=1
VERIFY_SLEEP=0
X
export PATH="$WORK/bin:$PATH" MCP_GUARD_CONF="$WORK/conf"
G="$ROOT/host/mcp-guard"

id=$("$G" begin 60 "edit app.conf")
check "begin returns an id" [ -n "$id" ]
check "change set opened" [ -f "$WORK/state/changeset" ]
echo 'v=2' > "$WORK/stacks/app/app.conf"
echo 'new' > "$WORK/stacks/app/new.conf"
"$G" end "$id"
check "journal has one line" [ "$(wc -l < "$WORK/state/journal")" = 1 ]

out=$("$G" rollback --dry-run)
check "dry run lists the changed file" contains "$out" "restore: $WORK/stacks/app/app.conf (changed)"
check "dry run lists the new file" contains "$out" "new since then (left in place): $WORK/stacks/app/new.conf"
check "dry run restarts the stack" contains "$out" "docker compose up -d  in $WORK/stacks/app"
check "dry run changed nothing" [ "$(cat "$WORK/stacks/app/app.conf")" = v=2 ]

"$G" pause 5 >/dev/null
MCP_GUARD_TEST_FAIL=1 "$G" check
MCP_GUARD_TEST_FAIL=1 "$G" check
check "paused -> no rollback" [ "$(cat "$WORK/stacks/app/app.conf")" = v=2 ]
"$G" resume >/dev/null
echo 0 > "$WORK/state/fails"

MCP_GUARD_TEST_FAIL=1 "$G" check
check "one failure -> no rollback yet" [ "$(cat "$WORK/stacks/app/app.conf")" = v=2 ]
MCP_GUARD_TEST_FAIL=1 "$G" check
check "rolled back after FAIL_LIMIT" [ "$(cat "$WORK/stacks/app/app.conf")" = v=1 ]
check "changed file kept as .bak" [ "$(cat "$WORK/stacks/app/app.conf".bak-*-mcp-guard)" = v=2 ]
check "new file left in place" [ -f "$WORK/stacks/app/new.conf" ]
check "compose stack restarted" grep -q "docker compose up -d" "$WORK/docker.calls"
check "change set closed" [ ! -f "$WORK/state/changeset" ]
log=$(cat "$WORK"/logs/rollback-*.log)
check "secret not in log" bash -c "! grep -q s3cr3t <<<\"\$1\"" _ "$log"

out=$("$G" begin 60 "next" 2>&1 >/dev/null)
check "notice shown on next write" contains "$out" "mcp-guard NOTICE"
check "probe failure without secret" bash -c "! grep -rq s3cr3t '$WORK/state/guard.log'"

out=$("$G" confirm)
check "confirm closes the change set" [ ! -f "$WORK/state/changeset" ]
finish
