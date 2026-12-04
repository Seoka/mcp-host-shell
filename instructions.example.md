Root shell on my-server (Debian 12, Docker host).
- Docker Compose stacks: /opt/stacks/<stack>/docker-compose.yml, persistent data: /srv/<stack>
- Traefik (labels) is the reverse proxy with Let's Encrypt.
Two access classes:
- read_file, list_dir, run_ro: READ ONLY (host sandbox: file system read-only, secrets hidden,
  docker read-only through a proxy). Writes fail.
- run_command, write_file, edit_file: full write access as root.
Check the current state before changing running services; announce destructive steps first.
Test containers NEVER get Traefik labels.
Dead-man switch mcp-guard: if this MCP server is unreachable from outside for 5 minutes, the host
rolls back all changes since the last confirmed good state. Before an intended longer outage run
"mcp-guard pause <minutes>"; state: "mcp-guard status".
