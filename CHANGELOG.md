# Changelog

All notable changes. Versions follow [Semantic Versioning](https://semver.org/).
Longer explanations per release: [RELEASE_NOTES.md](RELEASE_NOTES.md).

## Unreleased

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
