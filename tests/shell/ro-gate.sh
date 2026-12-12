#!/bin/bash
# SPDX-License-Identifier: MIT
# ro-gate with a fake systemd-run that prints its arguments (the sandbox itself is tested in e2e.sh).
# shellcheck disable=SC2016  # literal ${...} is the point of some checks
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"

mkdir -p "$WORK/bin"
cat > "$WORK/bin/systemd-run" <<'X'
#!/bin/bash
if [ "$1" = --help ]; then [ -n "${HELP_EXPAND:-}" ] && echo "  --expand-environment=BOOL"; exit 0; fi
printf '%s\n' "$@"
X
chmod +x "$WORK/bin/systemd-run"
export PATH="$WORK/bin:$PATH"
G="$ROOT/host/ro-gate"

out=$(SSH_ORIGINAL_COMMAND='' RO_GATE_CONF="$WORK/none" "$G" 2>&1) && rc=0 || rc=$?
check "no command -> refused" [ "$rc" = 1 ]
check "no command -> message" contains "$out" "no command given"

out=$(SSH_ORIGINAL_COMMAND="id" RO_GATE_CONF="$WORK/none" "$G" 2>&1) && rc=0 || rc=$?
check "missing config -> refused" [ "$rc" = 1 ]
check "missing config -> message" contains "$out" "refusing to run"

cat > "$WORK/conf" <<'X'
# comment
@docker_host=tcp://127.0.0.1:9999
@max_runtime=42
/srv/secret   # trailing comment
  /etc/app/.env
relative/path
X
out=$(SSH_ORIGINAL_COMMAND="cat /etc/hostname" RO_GATE_CONF="$WORK/conf" "$G" 2>"$WORK/err")
check "read-only file system" contains "$out" "ProtectSystem=strict"
check "home read-only" contains "$out" "ProtectHome=read-only"
check "network only localhost" contains "$out" "IPAddressAllow=localhost"
check "no new privileges" contains "$out" "NoNewPrivileges=yes"
check "only read capability" contains "$out" "CapabilityBoundingSet=CAP_DAC_READ_SEARCH"
check "runtime from config" contains "$out" "RuntimeMaxSec=42"
check "docker host from config" contains "$out" "--setenv=DOCKER_HOST=tcp://127.0.0.1:9999"
check "hidden paths" contains "$out" "InaccessiblePaths=-/srv/secret -/etc/app/.env -/root/.ssh"
check "command passed as one argument" [ "$(tail -1 <<<"$out")" = "cat /etc/hostname" ]
check "invalid line reported" contains "$(cat "$WORK/err")" "ignoring invalid line"
check "old systemd: no --expand-environment" bash -c "! grep -q expand-environment <<<\"\$1\"" _ "$out"
out=$(HELP_EXPAND=1 SSH_ORIGINAL_COMMAND='echo ${PIPESTATUS[0]}' RO_GATE_CONF="$WORK/conf" "$G" 2>/dev/null)
check "new systemd: no expansion of \${VAR} by systemd" contains "$out" "--expand-environment=no"
check "variables reach bash untouched" [ "$(tail -1 <<<"$out")" = 'echo ${PIPESTATUS[0]}' ]

printf '/path with space\n' > "$WORK/conf2"
out=$(SSH_ORIGINAL_COMMAND="id" RO_GATE_CONF="$WORK/conf2" "$G" 2>&1) && rc=0 || rc=$?
check "path with spaces -> refused" [ "$rc" = 1 ]
finish
