# Security

This project hands a shell on your server to an AI model. Please read the security model in the
[README](README.md#security-model) before running it.

## Reporting a vulnerability

Please do **not** open a public issue for security problems. Use GitHub's private
vulnerability reporting instead: repository → **Security** → **Report a vulnerability**.

Especially interesting:
- ways for the read-only tools (`read_file`, `list_dir`, `run_ro`) to write, to read a path
  listed in `ro-gate.conf`, or to reach the network,
- ways to reach the MCP endpoint without the secret path, the bearer header or an allowed IP,
- ways to make `mcp-guard` delete data or roll back something it should not,
- ways for `change_undo`, `stack_rollback` or the job tools to touch files outside what they report,
- secrets that show up in tool output although they are listed in `ro-gate.conf` or masked by
  `change_show`.

The command blocklist is a safety net against mistakes, not a security boundary; ways around it
are known in principle and are not vulnerabilities on their own.

Never include real tokens, keys or host names in a report.
