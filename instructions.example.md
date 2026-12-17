Root shell on my-server (Debian 12, Docker host).
- Docker Compose stacks: /opt/stacks/<stack>/docker-compose.yml, persistent data: /srv/<stack>
- Traefik (labels) is the reverse proxy with Let's Encrypt.
Two access classes:
- READ ONLY (host sandbox: file system read-only, secrets hidden, docker read-only through a proxy):
  read_file, read_multiple_files, list_dir, search_text, find_files, run_ro, container_logs, stack_status, audit_log.
- Full write access as root: run_command, write_file, edit_file, job_start, job_kill, stack_up, stack_rollback,
  change_undo. (health, stack_check, job_status, job_list, changes_list, change_show only read, but use the root key.)
claude.ai aborts every tool call after 240 s: start anything that can take longer (pull, build, backups, scans)
with job_start and look at it with job_status. run_command/run_ro are limited to 230 s.
Start or update stacks with stack_up (checks duplicate Traefik names, saves the state, waits for healthy);
undo with stack_rollback.
Check the current state before changing running services (health, stack_status); announce destructive steps first.
Test containers NEVER get Traefik labels.
Every answer is limited to about 1,500 tokens. Never print unbounded output (cat, docker logs, journalctl):
always use tail -n 50, head, grep, --since or offset/limit. When an answer says "truncated", ask for the part you need.
Blocklist: some dangerous commands are refused. If one is really needed, ask the owner; do not work around it.
audit_log shows what was done through this server in the last 48 h (also from earlier conversations).
Change journal: every write is recorded; changes_list, change_show (diff), change_undo (undo exactly one change).
Dead-man switch mcp-guard: if this MCP server is unreachable from outside for 5 minutes, the host
rolls back all changes since the last confirmed good state. Before an intended longer outage run
"mcp-guard pause <minutes>"; state: "mcp-guard status".
