# SPDX-License-Identifier: MIT
"""mcp-host-shell: shell access to a Linux/Docker host for Claude (claude.ai custom connector).

One MCP server, two SSH keys to the same host:
- RW key: full access as the SSH user (usually root), used by run_command / write_file / edit_file.
- RO key: pinned on the host via authorized_keys to `ro-gate`, which runs every command inside a
  read-only systemd sandbox. Used by read_file / list_dir / run_ro. These tools cannot write and
  cannot see the paths you hide (SSH keys, .env files, ...), so a client can safely allow them
  without asking every time.

All settings come from environment variables, see .env.example and README.md.
"""

import asyncio
import logging
import os
import shlex
import time
from asyncio.subprocess import DEVNULL, PIPE
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


SERVER_NAME = os.environ.get("MCP_SERVER_NAME", "host-shell")
SSH_TARGET = os.environ.get("SSH_TARGET", "root@host.internal")
SSH_PORT = os.environ.get("SSH_PORT", "22")
SSH_DIR = os.environ.get("SSH_DIR", "/run/ssh")
RW_KEY = os.environ.get("SSH_RW_KEY", f"{SSH_DIR}/id_ed25519")
RO_KEY = os.environ.get("SSH_RO_KEY", f"{SSH_DIR}/id_ed25519_ro")
KNOWN_HOSTS = os.environ.get("SSH_KNOWN_HOSTS", f"{SSH_DIR}/known_hosts")
MAX_OUTPUT_CHARS = int(os.environ.get("MAX_OUTPUT_CHARS", "100000"))
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 * 1024)))
RUN_RO_MAX_TIMEOUT = int(os.environ.get("RUN_RO_MAX_TIMEOUT", "300"))
RUN_COMMAND_MAX_TIMEOUT = int(os.environ.get("RUN_COMMAND_MAX_TIMEOUT", "3600"))
ENABLE_WRITE_TOOLS = env_bool("ENABLE_WRITE_TOOLS", True)
# Dead-man switch on the host (host/mcp-guard). Every write tool registers with "begin" and "end".
# Empty = disabled. If the command is missing on the host, the wrapped command still runs.
GUARD = os.environ.get("MCP_GUARD_CMD", "/usr/local/bin/mcp-guard")
# Non-interactive shells skip ~/.bashrc. Many hosts keep variables there that compose files need
# (e.g. a domain name), so by default its `export` lines are loaded explicitly. Empty = no prelude.
SHELL_PRELUDE = os.environ.get("SHELL_PRELUDE", "eval \"$(grep -E '^export ' ~/.bashrc 2>/dev/null)\"")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8000"))

DEFAULT_INSTRUCTIONS = """\
Shell access to a Linux host.
Two access classes:
- read_file, list_dir, run_ro: READ ONLY (host sandbox: file system read-only, secrets hidden,
  docker read-only through a proxy). Writes fail.
- run_command, write_file, edit_file: full write access (if enabled).
Check the current state before changing running services; announce destructive steps first.
"""


def load_version() -> str:
    """Version from the VERSION file next to this script (image) or in the repository root."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "VERSION", here.parent / "VERSION"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    return "0.0.0"


__version__ = load_version()


def load_instructions() -> str:
    """Server instructions for the model: MCP_INSTRUCTIONS_FILE > MCP_INSTRUCTIONS > default."""
    path = os.environ.get("MCP_INSTRUCTIONS_FILE", "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8")
    return os.environ.get("MCP_INSTRUCTIONS", "").strip() or DEFAULT_INSTRUCTIONS


log = logging.getLogger("mcp-host-shell")

mcp = MCPServer(name=SERVER_NAME, version=__version__, instructions=load_instructions())


def guarded(cmd: str, label: str, timeout: int) -> str:
    """Wrap a host command in `mcp-guard begin/end` (if the guard is missing, the command still runs)."""
    if not GUARD:
        return cmd
    g = shlex.quote(GUARD)
    return (
        f"__G=$({g} begin {int(timeout)} {shlex.quote(label[:1500])} </dev/null); "
        f"{cmd}; __rc=$?; {g} end \"$__G\" </dev/null; exit $__rc"
    )


def ssh_base(key: str) -> list[str]:
    return [
        "ssh", "-F", "/dev/null",
        "-i", key,
        "-p", SSH_PORT,
        "-o", "IdentitiesOnly=yes",
        "-o", "BatchMode=yes",
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=10",
        "-o", "ServerAliveInterval=30",
        SSH_TARGET,
    ]


async def ssh(remote_cmd: str, stdin: bytes | None = None, timeout: float = 60, key: str = RO_KEY) -> tuple[int, bytes, bytes]:
    proc = await asyncio.create_subprocess_exec(
        *ssh_base(key), remote_cmd,
        stdin=PIPE if stdin is not None else DEVNULL, stdout=PIPE, stderr=PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, b"", f"Timeout after {timeout:.0f}s".encode()
    return proc.returncode, out, err


def truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    half = MAX_OUTPUT_CHARS // 2
    return f"{text[:half]}\n\n[... {len(text) - MAX_OUTPUT_CHARS} characters truncated ...]\n\n{text[-half:]}"


def audit(tool: str, detail: str, code: int, started: float) -> None:
    log.info("%s exit=%d duration=%.1fs %s", tool, code, time.monotonic() - started, detail[:500].replace("\n", "⏎"))


def shell_command(command: str, cwd: str, timeout_seconds: int) -> str:
    inner = f"cd {shlex.quote(cwd)} && {command}"
    if SHELL_PRELUDE:
        inner = f"{SHELL_PRELUDE}; {inner}"
    return f"timeout --kill-after=5 {timeout_seconds} bash -lc {shlex.quote(inner)}"


async def read_remote(path: str, key: str) -> tuple[int, str, str]:
    code, out, err = await ssh(f"head -c {MAX_FILE_BYTES} -- {shlex.quote(path)}", key=key)
    return code, out.decode(errors="replace"), err.decode(errors="replace")


async def write_remote(path: str, content: str, tool: str = "write_file") -> tuple[int, str]:
    p = shlex.quote(path)
    cmd = guarded(f"mkdir -p -- \"$(dirname -- {p})\" && cat > {p}", f"{tool} {path}", 60)
    code, _, err = await ssh(cmd, stdin=content.encode(), timeout=90, key=RW_KEY)
    return code, err.decode(errors="replace")


def format_read(code: int, text: str, err: str, offset: int, limit: int) -> str:
    if code != 0:
        return f"Error (exit {code}): {err.strip()}"
    lines = text.splitlines()
    selected = lines[offset - 1 : offset - 1 + limit]
    body = "\n".join(f"{n:6d}\t{line}" for n, line in enumerate(selected, start=offset))
    shown_to = offset - 1 + len(selected)
    if shown_to < len(lines):
        body += f"\n[... lines {offset}-{shown_to} of {len(lines)}; continue with offset]"
    return body or "(empty file)"


def format_run(code: int, out: bytes, err: bytes, timeout_seconds: int) -> str:
    parts = [f"exit_code: {code}"]
    if code == 124:
        parts.append(f"(timeout after {timeout_seconds}s)")
    if out:
        parts.append(f"--- stdout ---\n{truncate(out.decode(errors='replace'))}")
    if err:
        parts.append(f"--- stderr ---\n{truncate(err.decode(errors='replace'))}")
    return "\n".join(parts)


# --- Read only (RO key, host sandbox ro-gate) ---

@mcp.tool(annotations=ToolAnnotations(title="Read file", read_only_hint=True))
async def read_file(
    path: Annotated[str, Field(description="Absolute path on the host")],
    offset: Annotated[int, Field(ge=1, description="First line (1-based)")] = 1,
    limit: Annotated[int, Field(ge=1, le=10000, description="Maximum number of lines")] = 2000,
) -> str:
    """Read a text file on the host, with line numbers (format: number<TAB>content). Read only; hidden secret paths are not readable."""
    started = time.monotonic()
    code, text, err = await read_remote(path, key=RO_KEY)
    audit("read_file", path, code, started)
    return format_read(code, text, err, offset, limit)


@mcp.tool(annotations=ToolAnnotations(title="List directory", read_only_hint=True))
async def list_dir(
    path: Annotated[str, Field(description="Absolute path on the host")] = "/root",
) -> str:
    """List a directory (ls -la, long-iso timestamps). Read only."""
    started = time.monotonic()
    code, out, err = await ssh(f"ls -la --time-style=long-iso -- {shlex.quote(path)}", key=RO_KEY)
    audit("list_dir", path, code, started)
    if code != 0:
        return f"Error (exit {code}): {err.decode(errors='replace').strip()}"
    return truncate(out.decode(errors="replace")) or "(empty)"


@mcp.tool(annotations=ToolAnnotations(title="Run read-only command", read_only_hint=True))
async def run_ro(
    command: Annotated[str, Field(description="Bash command; runs read-only inside the host sandbox")],
    cwd: Annotated[str, Field(description="Working directory")] = "/root",
    timeout_seconds: Annotated[int, Field(ge=1, le=RUN_RO_MAX_TIMEOUT, description="Abort after this many seconds")] = 120,
) -> str:
    """Run a bash command READ ONLY (host sandbox: file system read-only, secrets hidden, docker read-only through a proxy). For pipes, grep, docker inspect, analysis. Writes fail with 'read-only file system'."""
    started = time.monotonic()
    code, out, err = await ssh(shell_command(command, cwd, timeout_seconds), timeout=timeout_seconds + 15, key=RO_KEY)
    audit("run_ro", f"cwd={cwd} {command}", code, started)
    return format_run(code, out, err, timeout_seconds)


# --- Full write access (RW key) ---

async def run_command(
    command: Annotated[str, Field(description="Bash command; runs on the host as the SSH user")],
    cwd: Annotated[str, Field(description="Working directory")] = "/root",
    timeout_seconds: Annotated[int, Field(ge=1, le=RUN_COMMAND_MAX_TIMEOUT, description="Abort after this many seconds")] = 120,
) -> str:
    """Run a bash command on the host with full rights and return exit code, stdout and stderr.

    Not interactive (no TTY): commands that wait for input run into the timeout.
    """
    started = time.monotonic()
    remote = guarded(shell_command(command, cwd, timeout_seconds), f"run_command cwd={cwd} {command}", timeout_seconds)
    code, out, err = await ssh(remote, timeout=timeout_seconds + 45, key=RW_KEY)
    audit("run_command", f"cwd={cwd} {command}", code, started)
    return format_run(code, out, err, timeout_seconds)


async def write_file(
    path: Annotated[str, Field(description="Absolute path on the host")],
    content: Annotated[str, Field(description="Complete new content")],
) -> str:
    """Write a file on the host (creates missing directories, overwrites existing files)."""
    started = time.monotonic()
    code, err = await write_remote(path, content)
    audit("write_file", f"{path} ({len(content)} chars)", code, started)
    return f"Error (exit {code}): {err.strip()}" if code else f"{path} written ({len(content)} chars)."


async def edit_file(
    path: Annotated[str, Field(description="Absolute path on the host")],
    old_string: Annotated[str, Field(description="Exact text to replace")],
    new_string: Annotated[str, Field(description="New text")],
    replace_all: Annotated[bool, Field(description="Replace all occurrences instead of exactly one")] = False,
) -> str:
    """Replace exact text in a file. Without replace_all, old_string must occur exactly once."""
    started = time.monotonic()
    code, text, err = await read_remote(path, key=RW_KEY)
    if code != 0:
        audit("edit_file", path, code, started)
        return f"Error while reading (exit {code}): {err.strip()}"
    count = text.count(old_string)
    if count == 0 or (count > 1 and not replace_all):
        audit("edit_file", f"{path} ({count} matches, aborted)", 1, started)
        hint = "" if count == 0 else "; make it unique or set replace_all"
        return f"Aborted: old_string occurs {count} times{hint}."
    code, err = await write_remote(path, text.replace(old_string, new_string), tool="edit_file")
    audit("edit_file", f"{path} ({count} replacement(s))", code, started)
    return f"Error while writing (exit {code}): {err.strip()}" if code else f"{count} replacement(s) in {path}."


if ENABLE_WRITE_TOOLS:
    mcp.tool(annotations=ToolAnnotations(title="Run shell command", destructive_hint=True, open_world_hint=True))(run_command)
    mcp.tool(annotations=ToolAnnotations(title="Write file", destructive_hint=True))(write_file)
    mcp.tool(annotations=ToolAnnotations(title="Edit file", destructive_hint=True))(edit_file)


@mcp.custom_route("/guard-health", methods=["GET"])
async def guard_health(request: Request) -> PlainTextResponse:
    """For mcp-guard on the host: "ok" only if the SSH connection to the host works as well."""
    code, _, _ = await ssh("true", timeout=15, key=RO_KEY)
    if code == 0:
        return PlainTextResponse("ok")
    return PlainTextResponse(f"ssh to host failed (exit {code})", status_code=503)


if __name__ == "__main__":
    # own handler: the SDK configures root logging itself, so basicConfig would not apply
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    log.info("mcp-host-shell %s, write tools %s", __version__, "on" if ENABLE_WRITE_TOOLS else "off")
    mcp.run(
        "streamable-http",
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        stateless_http=True,
        json_response=True,
        # Host checking is done by the reverse proxy (host and path rule)
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
