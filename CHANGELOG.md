# Changelog

All notable changes. Versions follow [Semantic Versioning](https://semver.org/).
Longer explanations per release: [RELEASE_NOTES.md](RELEASE_NOTES.md).

## Unreleased

- GitHub releases are always created as pre-releases.

## 0.1.0

- Every tool answer is limited to `MAX_OUTPUT_CHARS` as a whole (new default 5,000 characters,
  about 1,500 tokens; was 100,000 per stream). The truncation note points to grep/tail/offset;
  `read_file` and `read_multiple_files` cut at whole lines, `job_status` reads at most the limit,
  `container_logs` shows the last 50 lines by default.
- Tool answers are plain text only (no `structured_content`, no output schema), so clients that
  prefer structured content still see the output, and nothing is sent twice.
- First packaged release.
- Container image on GitHub Container Registry (`ghcr.io/seoka/mcp-host-shell`, amd64 and
  arm64); `docker-compose.yml` uses it, `--build` still builds from source.
- `install.sh` installs the host part (`ro-gate`, `mcp-guard`, configs, systemd timer); configs
  are never overwritten; `--uninstall`, `--no-guard`, `--prefix`, `--destdir`.
- Server reports its version (MCP `serverInfo`, log line at start).
- `edit_file` is recorded as `edit_file` (not `write_file`) in the `mcp-guard` journal.
- `mcp-guard`: `VERIFY_TRIES` / `VERIFY_SLEEP` for the check after a rollback.
- Tests: unit tests for the server and the version tool (coverage at least 85 %), shell tests for
  `ro-gate`, `mcp-guard` and `install.sh`, end-to-end test on a real systemd host (SSH, sandbox,
  docker proxy, all tools).
- CI (lint, secret scan, tests, arm64 build), git flow check, develop guard, automatic merge
  main → develop, release workflow (image, tag, GitHub release with host package and checksums),
  Dependabot.
- Versioning with `tools/version.py` (`-develop` suffix on develop).
- New read-only tools: `read_multiple_files`, `search_text`, `find_files`, `container_logs`,
  `stack_status`, `audit_log`, `health`.
- Background jobs (`job_start`, `job_status`, `job_list`, `job_kill`, host script `mcp-jobs`):
  commands that take longer than the client's 240 s limit run as systemd units.
- Compose stacks with guard rails (`stack_check`, `stack_up`, `stack_rollback`, host script
  `mcp-stack`): refuses duplicate Traefik names with a different configuration, saves files and
  images before every `up`, waits for healthy, shows new Traefik errors.
- Change journal (`changes_list`, `change_show`, `change_undo`, host script `mcp-journal`): every
  write is a commit in a local git repository; undo exactly one change.
- Audit log of every tool call (JSONL per hour, kept `AUDIT_KEEP_HOURS`, default 48).
- Blocklist for dangerous commands and write paths (configurable: `BLOCKLIST`,
  `BLOCKLIST_DISABLE`, `BLOCKLIST_FILE`, `BLOCKED_WRITE_PATHS_EXTRA`).
- Health check `mcp-health` (load, memory, disks, reboot, failed units, containers, Traefik,
  certificates, optional backup age and fail2ban, mcp-guard, jobs).
- Prompts `new_service`, `investigate_outage`, `update_service` and resources `host://rules`,
  `host://stacks`, `host://changes`; house rules from `rules.md` (`RULES_FILE`).
- Structured results for `run_command`, `run_ro` and the job tools; write tools report errors with
  `isError`.
- `run_command` and `run_ro` are limited to 230 s by default (was 3600 s / 300 s): claude.ai aborts
  longer calls anyway; use `job_start`.
- `ro-gate`: `--expand-environment=no` where systemd supports it, so `${VAR}` in commands reaches
  bash instead of being replaced by systemd with an empty string.
- `ssh`: the SSH process is killed when the client cancels a call.
