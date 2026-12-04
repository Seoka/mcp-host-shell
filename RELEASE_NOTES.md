# Release notes

## Unreleased – First packaged release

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
  writes, hidden paths, no network), docker through the read-only proxy, all six tools and the
  read-only mode.

### Upgrade

Nothing to migrate. If you built from source before: set `MCP_VERSION` in `.env` and run
`docker compose pull && docker compose up -d`; run `./install.sh` from the new release to update
`ro-gate` and `mcp-guard` (your configs stay).
