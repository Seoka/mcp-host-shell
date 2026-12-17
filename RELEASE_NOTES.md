# Release notes

## 0.1.0 – First packaged release

mcp-host-shell gives Claude (claude.ai custom connector) shell access to your own Linux/Docker
host: read-only tools in a systemd sandbox that hides your secrets, optional write tools, and the
dead-man switch `mcp-guard` that rolls back changes if they make the server unreachable.

### New

- **Ready-made image** for amd64 and arm64: `ghcr.io/seoka/mcp-host-shell:<version>`. Set
  `MCP_VERSION` in `.env` to pin a version.
- **Host package** `mcp-host-shell-<version>.tar.gz` attached to every release, with
  `install.sh` for the host part. Existing configuration files are never overwritten; a new
  template is placed next to them as `*.new`.
- **Tested end to end** on Ubuntu in CI: real SSH with both keys, the read-only sandbox (no
  writes, hidden paths, no network), docker through the read-only proxy, all 23 tools and the
  read-only mode.

### Host tools

Many more tools (23 in total), all optional and configurable:

- **Background jobs** for anything that takes longer than claude.ai's 240 s per tool call
  (pulls, builds, backups, scans).
- **Stacks with guard rails**: `stack_up` refuses a stack that would define a Traefik router,
  middleware or service under a name another container already uses with a different
  configuration (Traefik then drops both and the routers using it return 404), saves the state,
  waits for healthy and shows new Traefik errors; `stack_rollback` goes back.
- **Change journal**: every write is one commit in a local git repository on the host; look at any
  change and undo exactly that one.
- **Audit log** (48 h), **health check**, **search** and **multi-file read** tools, container logs.
- **Blocklist** for dangerous commands (deleting volumes, prune, disks, firewall flush, stopping
  Docker/SSH, changing this server's SSH access, ...). A safety net, not a security boundary.
- **Prompts** for adding a service, investigating an outage and updating a service, using your
  house rules from `rules.md`.
- **Small answers**: every tool answer is limited to `MAX_OUTPUT_CHARS` (default 5,000 characters,
  about 1,500 tokens). Long output keeps its start and end with a note that points the model to
  `grep`, `tail` or `offset`; answers are plain text only, so every client sees the output once.

### Upgrade

If you built from source before: set `MCP_VERSION` in `.env` and run
`docker compose pull && docker compose up -d`; run `./install.sh` from the new release to update
`ro-gate` and `mcp-guard` and to install the host tools (your configs stay).

New since the first source version:

- copy `docker-compose.yml` again (audit volume, rules file, host tool settings) and add
  `STACKS_DIR` and `AUDIT_HOST_DIR` to `.env` (see `.env.example`); `cp rules.example.md rules.md`;
  `install -d -m 700 /srv/mcp-host-shell/audit`.
- set `STACKS_DIR` in `/etc/mcp-host-shell/mcp-stack.conf` and `mcp-journal.conf`, and
  `TRACK_PATHS` in `mcp-journal.conf`.
- add `/var/lib/mcp-journal`, `/var/lib/mcp-jobs`, `/var/lib/mcp-stack` and the audit directory
  to `/etc/mcp-host-shell/ro-gate.conf`.
- `run_command`/`run_ro` now stop after 230 s by default; raise `RUN_COMMAND_MAX_TIMEOUT` /
  `RUN_RO_MAX_TIMEOUT` if your client waits longer.
- `MAX_OUTPUT_CHARS` now limits the whole answer and defaults to 5,000 (was 100,000 per stream);
  set it in `.env` if you want more.
- start a new conversation in claude.ai so it loads the new tool list.
