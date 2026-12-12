#!/bin/bash
# SPDX-License-Identifier: MIT
# mcp-stack check with a fake docker: duplicate Traefik names with a different configuration,
# network label, stray containers. Names only, never label values.
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"
command -v jq >/dev/null || { echo "jq missing"; exit 1; }

mkdir -p "$WORK/bin" "$WORK/stacks/web" "$WORK/state"
echo 'services: {}' > "$WORK/stacks/web/compose.yml"
cat > "$WORK/compose.json" <<'X'
{"name": "web", "networks": {"proxy": {"name": "traefik"}, "internal": {"name": "web_internal"}},
 "services": {
  "app": {"image": "nginx:1", "networks": {"proxy": {}, "internal": {}},
          "labels": {"traefik.enable": "true",
                     "traefik.http.routers.app.rule": "Host(`app.example.com`) && Header(`X-Secret`, `s3cr3t`)",
                     "traefik.http.middlewares.default.headers.stsSeconds": "1"}},
  "worker": {"image": "busybox", "networks": {"internal": {}},
             "labels": {"traefik.enable": "true", "traefik.http.routers.w.rule": "Host(`w.example.com`)"},
             "x": 1}
 }}
X
cat > "$WORK/inspect.json" <<'X'
[{"Name": "/other-1", "Config": {"Labels": {"com.docker.compose.project": "other",
   "traefik.http.middlewares.default.headers.stsSeconds": "31536000"}}},
 {"Name": "/stray", "Config": {"Labels": {"traefik.http.routers.t.rule": "Host(`t`)"}}}]
X
cat > "$WORK/bin/docker" <<X
#!/bin/bash
case "\$*" in
  "compose config -q") exit 0 ;;
  "compose config --format json") cat "$WORK/compose.json" ;;
  "ps -q") echo c1; echo c2 ;;
  "inspect c1 c2") cat "$WORK/inspect.json" ;;
  *) echo "unexpected docker \$*" >&2; exit 1 ;;
esac
X
chmod +x "$WORK/bin/docker"
printf 'STACKS_DIR=%s\nSTATE=%s\nSOURCE_BASHRC_EXPORTS=0\n' "$WORK/stacks" "$WORK/state" > "$WORK/conf"
export PATH="$WORK/bin:$PATH" MCP_STACK_CONF="$WORK/conf"
S="$ROOT/host/mcp-stack"

out=$("$S" check web) && rc=0 || rc=$?
check "errors -> exit 1" [ "$rc" = 1 ]
check "duplicate middleware found" contains "$out" "http.middlewares 'default' (service app) is already defined in container other-1 - with a DIFFERENT configuration"
check "several networks without label" contains "$out" "service app has Traefik routers and several networks"
check "single network needs no label" bash -c "! grep -q 'service worker' <<<\"\$1\"" _ "$out"
check "stray container warned" contains "$out" "container stray runs without compose"
check "label values never printed" bash -c "! grep -q s3cr3t <<<\"\$1\"" _ "$out"
check "summary" contains "$out" "Result: 2 error(s), 1 warning(s)."

out=$("$S" check '../etc' 2>&1) && rc=0 || rc=$?
check "invalid stack name refused" [ "$rc" = 1 ]
check "states without any" contains "$("$S" states web)" "no saved states"
out=$("$S" up nope 2>&1) && rc=0 || rc=$?
check "unknown stack refused" contains "$out" "not a compose stack"
finish
