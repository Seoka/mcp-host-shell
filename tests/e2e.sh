#!/bin/bash
# shellcheck disable=SC2016  # $(...) inside the JSON strings is meant for the remote shell
# SPDX-License-Identifier: MIT
# End-to-end test on a real systemd host (CI: ubuntu runner, run with sudo).
# Builds the image, installs the host part with install.sh, sets up both SSH keys like the README,
# starts the container (without Traefik) and calls every tool over MCP:
#   - read tools work, cannot write, cannot see hidden paths, cannot reach the network
#   - docker is read-only through the socket proxy
#   - write tools work and register with mcp-guard
# Changes the machine it runs on (packages, /root/.ssh, /etc/mcp-host-shell): CI or throwaway VMs only.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ "$(id -u)" = 0 ] || { echo "run as root (sudo)"; exit 1; }

IMAGE=${IMAGE:-mcp-host-shell:e2e}
NET=mhs-e2e
SUBNET=172.30.99.0/29
GW=172.30.99.1
KEYS=/srv/mcp-host-shell-e2e/ssh
PORT=18000
FAILS=0
ok() { printf 'ok   %s\n' "$*"; }
fail() { printf 'FAIL %s\n' "$*"; FAILS=$((FAILS + 1)); }

cleanup() {
  docker rm -f mhs-e2e mhs-e2e-dockerproxy >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "== prerequisites"
if ! command -v sshd >/dev/null && [ ! -x /usr/sbin/sshd ]; then
  apt-get update -qq && apt-get install -y -qq openssh-server jq curl >/dev/null
fi
mkdir -p /run/sshd
systemctl start ssh 2>/dev/null || systemctl start sshd
docker build -q -f "$ROOT/server/Dockerfile" --build-arg VERSION="$(cat "$ROOT/VERSION")" -t "$IMAGE" "$ROOT" >/dev/null

echo "== install host part"
"$ROOT/install.sh" >/dev/null
systemctl disable --now mcp-guard.timer >/dev/null 2>&1 || true   # no automatic rollbacks during the test
cat > /etc/mcp-host-shell/ro-gate.conf <<EOF
@docker_host=tcp://127.0.0.1:2377
@max_runtime=60
/root/.ssh
$KEYS
/root/e2e-secret
/var/lib/mcp-guard
EOF
echo "TOP SECRET" > /root/e2e-secret
chmod 600 /root/e2e-secret

echo "== keys"
rm -rf "$KEYS"; install -d -m 700 "$KEYS"
ssh-keygen -q -t ed25519 -N '' -C mhs-e2e-rw -f "$KEYS/id_ed25519"
ssh-keygen -q -t ed25519 -N '' -C mhs-e2e-ro -f "$KEYS/id_ed25519_ro"
ssh-keyscan -t ed25519 127.0.0.1 2>/dev/null | sed 's/^127.0.0.1/host.internal/' > "$KEYS/known_hosts"
chmod 600 "$KEYS"/*
install -d -m 700 /root/.ssh
touch /root/.ssh/authorized_keys
sed -i '/mhs-e2e-/d' /root/.ssh/authorized_keys
{
  echo "restrict,from=\"$SUBNET\",command=\"/usr/local/bin/ro-gate\" $(cat "$KEYS/id_ed25519_ro.pub")"
  echo "restrict,from=\"$SUBNET\" $(cat "$KEYS/id_ed25519.pub")"
} >> /root/.ssh/authorized_keys
chmod 600 /root/.ssh/authorized_keys

echo "== containers"
cleanup
docker network create --subnet "$SUBNET" --gateway "$GW" "$NET" >/dev/null
docker run -d --name mhs-e2e-dockerproxy -e CONTAINERS=1 -e INFO=1 -e VERSION=1 -e PING=1 \
  -p 127.0.0.1:2377:2375 -v /var/run/docker.sock:/var/run/docker.sock:ro tecnativa/docker-socket-proxy:3.4 >/dev/null
docker run -d --name mhs-e2e --network "$NET" --add-host "host.internal:$GW" \
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true \
  -e MCP_GUARD_CMD=/usr/local/bin/mcp-guard -e SHELL_PRELUDE= \
  -v "$KEYS:/run/ssh:ro" -p "127.0.0.1:$PORT:8000" "$IMAGE" >/dev/null
for _ in $(seq 30); do curl -sf -o /dev/null "http://127.0.0.1:$PORT/guard-health" && break; sleep 1; done

ID=0
rpc() { # method params-json -> result json
  ID=$((ID + 1))
  curl -s -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    "http://127.0.0.1:$PORT/mcp" -d "{\"jsonrpc\":\"2.0\",\"id\":$ID,\"method\":\"$1\",\"params\":$2}"
}
call() { # tool args-json -> text
  rpc tools/call "{\"name\":\"$1\",\"arguments\":$2}" | jq -r '.result.content[0].text // .error.message // .'
}
expect() { # description text needle
  if grep -qF -- "$3" <<<"$2"; then ok "$1"; else fail "$1"; printf '      got: %s\n' "$(head -c 600 <<<"$2")"; fi
}
expect_not() {
  if grep -qF -- "$3" <<<"$2"; then fail "$1"; printf '      got: %s\n' "$(head -c 600 <<<"$2")"; else ok "$1"; fi
}

echo "== MCP"
init=$(rpc initialize '{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"e2e","version":"1"}}')
expect "server reports version" "$init" "\"version\":\"$(cat "$ROOT/VERSION")\""
expect "guard-health ok" "$(curl -s "http://127.0.0.1:$PORT/guard-health")" "ok"
tools=$(rpc tools/list '{}' | jq -r '[.result.tools[].name] | sort | join(",")')
expect "six tools" "$tools" "edit_file,list_dir,read_file,run_command,run_ro,write_file"

echo "== read-only tools"
expect "run_ro runs as root" "$(call run_ro '{"command":"echo uid=$(id -u)"}')" "uid=0"
expect "run_ro cannot write" "$(call run_ro '{"command":"touch /root/e2e-ro-write"}')" "Read-only file system"
if [ ! -e /root/e2e-ro-write ]; then ok "no file was created"; else fail "no file was created"; fi
expect "run_ro cannot write /etc" "$(call run_ro '{"command":"echo x >> /etc/hostname"}')" "Read-only file system"
expect "read_file works" "$(call read_file '{"path":"/etc/hostname"}')" "$(head -1 /etc/hostname)"
out=$(call read_file '{"path":"/root/e2e-secret"}')
expect_not "hidden file is not readable" "$out" "TOP SECRET"
# a hidden file appears as an empty, inaccessible file (systemd InaccessiblePaths), a hidden directory as empty
if grep -qxF "(empty file)" <<<"$out" || grep -qF "Error" <<<"$out"; then ok "hidden file reads as empty or error"; else fail "hidden file reads as empty or error"; fi
expect_not "run_ro cannot read hidden file" "$(call run_ro '{"command":"cat /root/e2e-secret; ls /root/.ssh"}')" "TOP SECRET"
expect_not "run_ro cannot read private keys" "$(call run_ro "{\"command\":\"cat $KEYS/id_ed25519\"}")" "PRIVATE KEY"
expect "run_ro has no network" "$(call run_ro '{"command":"curl -sS -m 5 https://example.com >/dev/null; echo rc=$?"}')" "rc="
expect_not "run_ro network blocked" "$(call run_ro '{"command":"curl -sS -m 5 -o /dev/null -w %{http_code} https://example.com"}')" "200"
expect "docker ps through the proxy" "$(call run_ro '{"command":"docker ps --format {{.Names}}"}')" "mhs-e2e"
expect_not "docker run is refused" "$(call run_ro '{"command":"docker run --rm alpine true; echo rc=$?"}')" "rc=0"
expect "list_dir works" "$(call list_dir '{"path":"/etc/mcp-host-shell"}')" "ro-gate.conf"

echo "== write tools"
expect "run_command writes" "$(call run_command '{"command":"echo written > /root/e2e-rw && cat /root/e2e-rw"}')" "written"
expect "write_file" "$(call write_file '{"path":"/root/e2e-dir/f.txt","content":"a b a"}')" "written (5 chars)"
expect "edit_file" "$(call edit_file '{"path":"/root/e2e-dir/f.txt","old_string":"a","new_string":"c","replace_all":true}')" "2 replacement(s)"
if [ "$(cat /root/e2e-dir/f.txt)" = "c b c" ]; then ok "file content"; else fail "file content"; fi
expect "write tools registered with mcp-guard" "$(cat /var/lib/mcp-guard/journal)" "edit_file /root/e2e-dir/f.txt"
if [ -z "$(ls -A /var/lib/mcp-guard/inflight)" ]; then ok "no command left in flight"; else fail "no command left in flight"; fi

echo "== read-only server"
docker rm -f mhs-e2e >/dev/null
docker run -d --name mhs-e2e --network "$NET" --add-host "host.internal:$GW" --read-only --cap-drop ALL \
  -e ENABLE_WRITE_TOOLS=false -v "$KEYS:/run/ssh:ro" -p "127.0.0.1:$PORT:8000" "$IMAGE" >/dev/null
for _ in $(seq 30); do curl -sf -o /dev/null "http://127.0.0.1:$PORT/guard-health" && break; sleep 1; done
tools=$(rpc tools/list '{}' | jq -r '[.result.tools[].name] | sort | join(",")')
expect "only read tools" "$tools" "list_dir,read_file,run_ro"
expect_not "no run_command" "$tools" "run_command"

rm -rf /root/e2e-rw /root/e2e-dir /root/e2e-secret
if [ "$FAILS" -gt 0 ]; then echo "$FAILS check(s) failed"; docker logs mhs-e2e 2>&1 | tail -20; exit 1; fi
echo "all end-to-end checks passed"
