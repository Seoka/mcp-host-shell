# SPDX-License-Identifier: MIT
"""mcp-host-shell: shell access to a Linux/Docker host for Claude (claude.ai custom connector).

One MCP server, two SSH keys to the same host:
- RW key: full access as the SSH user (usually root). Used by the write tools and by the host
  tools that need root (jobs, stacks, change journal).
- RO key: pinned on the host via authorized_keys to `ro-gate`, which runs every command inside a
  read-only systemd sandbox. Used by the read-only tools. They cannot write and cannot see the
  paths you hide (SSH keys, .env files, ...), so a client can safely allow them without asking.

Optional host tools (installed by install.sh, each one can be switched off with an empty command):
- mcp-jobs     background jobs: claude.ai aborts every tool call after about 240 s
- mcp-stack    docker compose up with guard rails (duplicate Traefik names, saved state, rollback)
- mcp-health   one-call health check of the host
- mcp-journal  change journal: every write is a commit in a local git repository, undo one change
- mcp-guard    dead-man switch: rolls back changes that make this server unreachable

All settings come from environment variables, see .env.example and README.md.
"""

import asyncio
import functools
import json
import logging
import os
import re
import secrets
import shlex
import string
import time
from asyncio.subprocess import DEVNULL, PIPE
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from mcp_types import CallToolResult, TextContent
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.responses import PlainTextResponse


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def env_cmd(name: str, default: str) -> str:
    """Path of a host script; set the variable to an empty value to switch the feature off."""
    return os.environ.get(name, default).strip()


def env_list(name: str, default: str = "", sep: str = ":") -> list[str]:
    return [x.strip() for x in os.environ.get(name, default).split(sep) if x.strip()]


SERVER_NAME = os.environ.get("MCP_SERVER_NAME", "host-shell")
SSH_TARGET = os.environ.get("SSH_TARGET", "root@host.internal")
SSH_PORT = os.environ.get("SSH_PORT", "22")
SSH_DIR = os.environ.get("SSH_DIR", "/run/ssh")
RW_KEY = os.environ.get("SSH_RW_KEY", f"{SSH_DIR}/id_ed25519")
RO_KEY = os.environ.get("SSH_RO_KEY", f"{SSH_DIR}/id_ed25519_ro")
KNOWN_HOSTS = os.environ.get("SSH_KNOWN_HOSTS", f"{SSH_DIR}/known_hosts")
# Upper bound for EVERY tool answer as a whole (not per stream). The default of 5,000 characters is roughly
# 1,500 tokens: an unfiltered log or file costs little, and the truncation note points to grep/tail/offset.
MAX_OUTPUT_CHARS = int(os.environ.get("MAX_OUTPUT_CHARS", "5000"))
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(10 * 1024 * 1024)))
# claude.ai waits at most 240 s for a tool result; anything longer belongs in job_start.
RUN_RO_MAX_TIMEOUT = int(os.environ.get("RUN_RO_MAX_TIMEOUT", "230"))
RUN_COMMAND_MAX_TIMEOUT = int(os.environ.get("RUN_COMMAND_MAX_TIMEOUT", "230"))
ENABLE_WRITE_TOOLS = env_bool("ENABLE_WRITE_TOOLS", True)
# Dead-man switch on the host (host/mcp-guard). Every write tool registers with "begin" and "end".
# Empty = disabled. If the command is missing on the host, the wrapped command still runs.
GUARD = env_cmd("MCP_GUARD_CMD", "/usr/local/bin/mcp-guard")
JOURNAL = env_cmd("MCP_JOURNAL_CMD", "/usr/local/bin/mcp-journal")
JOBS = env_cmd("MCP_JOBS_CMD", "/usr/local/bin/mcp-jobs")
STACK = env_cmd("MCP_STACK_CMD", "/usr/local/bin/mcp-stack")
HEALTH = env_cmd("MCP_HEALTH_CMD", "/usr/local/bin/mcp-health")
# Directory with one sub-directory per compose stack (must match STACKS_DIR in mcp-stack.conf)
STACKS_DIR = os.environ.get("STACKS_DIR", "/opt/stacks").rstrip("/") or "/"
# Audit log: one JSONL file per hour inside the container (mount a host directory there).
# Empty = only the container log.
AUDIT_DIR = os.environ.get("AUDIT_DIR", "/audit").strip()
AUDIT_KEEP_HOURS = int(os.environ.get("AUDIT_KEEP_HOURS", "48"))
# Non-interactive shells skip ~/.bashrc. Many hosts keep variables there that compose files need
# (e.g. a domain name), so by default its `export` lines are loaded explicitly. Empty = no prelude.
SHELL_PRELUDE = os.environ.get("SHELL_PRELUDE", "eval \"$(grep -E '^export ' ~/.bashrc 2>/dev/null)\"")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8000"))

HAS_JOBS = ENABLE_WRITE_TOOLS and bool(JOBS)
HAS_STACKS = bool(STACK)
HAS_JOURNAL = ENABLE_WRITE_TOOLS and bool(JOURNAL)
HAS_AUDIT = bool(AUDIT_DIR)

DEFAULT_INSTRUCTIONS = """\
Shell access to a Linux host.
Two access classes:
- READ ONLY (host sandbox: file system read-only, secrets hidden, docker read-only through a proxy):
  read_file, read_multiple_files, list_dir, search_text, find_files, run_ro, container_logs, stack_status, audit_log.
- Full write access (if enabled): run_command, write_file, edit_file, job_start, job_kill, stack_up, stack_rollback,
  change_undo. (health, stack_check, job_status, job_list, changes_list, change_show only read, but use the root key.)
Every tool call is aborted by claude.ai after about 240 s: start anything that can take longer (pull, build,
backups, scans, large downloads) with job_start and look at it with job_status.
Start or update compose stacks with stack_up (checks duplicate Traefik names, saves the state, waits for healthy);
undo with stack_rollback. Every write is recorded in a change journal: changes_list, change_show, change_undo.
Check the current state before changing running services (health, stack_status); announce destructive steps first.
Every answer is limited to MAX_OUTPUT_CHARS characters (default about 1,500 tokens). Never print unbounded output
(cat, docker logs, journalctl): use tail -n 50, head, grep, --since or offset/limit; when an answer says
"truncated", ask for the part you need.
A blocklist refuses some dangerous commands (deleting volumes, prune, disks, flushing the firewall, changing this
server's SSH access ...). If such a command is really needed, ask the server owner; do not work around it.
"""

DEFAULT_RULES = """\
House rules for this host (replace with your own in rules.md):
- One compose stack per service in its own directory; persistent data in bind mounts, not anonymous volumes.
- Containers: restart: unless-stopped, security_opt no-new-privileges:true; read_only and cap_drop where possible.
- Traefik: unique router, middleware and service names per stack (never redefine a shared name like `default`);
  set traefik.docker.network when a service is in more than one network.
- Pin image versions; read the release notes before a major update.
- Never mount the Docker socket directly; use a socket proxy.
- Back up a file before changing it: <file>.bak-<date>[-reason].
- Test containers NEVER get Traefik labels; remove them right after the test.
- Never delete volumes or data directories through this server.
- Start and update stacks with stack_up, undo with stack_rollback.
"""


def load_version() -> str:
    """Version from the VERSION file next to this script (image) or in the repository root."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "VERSION", here.parent / "VERSION"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8").strip()
    return "0.0.0"


__version__ = load_version()


def _load_text(file_var: str, inline_var: str, default: str) -> str:
    path = os.environ.get(file_var, "").strip()
    if path and Path(path).is_file():
        return Path(path).read_text(encoding="utf-8")
    return os.environ.get(inline_var, "").strip() or default


def load_instructions() -> str:
    """Server instructions for the model: MCP_INSTRUCTIONS_FILE > MCP_INSTRUCTIONS > default."""
    return _load_text("MCP_INSTRUCTIONS_FILE", "MCP_INSTRUCTIONS", DEFAULT_INSTRUCTIONS)


def load_rules() -> str:
    """House rules for prompts and the rules resource: MCP_RULES_FILE > MCP_RULES > default."""
    return _load_text("MCP_RULES_FILE", "MCP_RULES", DEFAULT_RULES)


log = logging.getLogger("mcp-host-shell")

mcp = MCPServer(name=SERVER_NAME, version=__version__, instructions=load_instructions())


def ro(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, read_only_hint=True, open_world_hint=False)


def rw(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, read_only_hint=False, destructive_hint=True, open_world_hint=True)


def guarded(cmd: str, tool: str, detail: str, timeout: int, journal: bool = True) -> str:
    """Wrap a host command in the change journal (mcp-journal pre/post) and the dead-man switch
    (mcp-guard begin/end). Missing scripts on the host do not stop the command."""
    if JOURNAL and journal:
        j = shlex.quote(JOURNAL)
        cmd = (f"{j} pre >/dev/null 2>&1 </dev/null; {cmd}; __jrc=$?; "
               f"{j} post {shlex.quote(tool)} {shlex.quote(detail[:1500])} >/dev/null 2>&1 </dev/null; exit $__jrc")
        cmd = f"( {cmd} )"
    if GUARD:
        g = shlex.quote(GUARD)
        cmd = (f"__G=$({g} begin {int(timeout)} {shlex.quote((tool + ' ' + detail)[:1500])} </dev/null); "
               f"{cmd}; __rc=$?; {g} end \"$__G\" </dev/null; exit $__rc")
    return cmd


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
    except asyncio.CancelledError:
        # the client gave up: do not leave the ssh process behind
        proc.kill()
        raise
    return proc.returncode, out, err


TRUNCATION_NOTE = ("\n\n[... truncated: {n} of {total} characters left out (answers are limited to {max} characters). "
                   "Ask for what you need: grep, tail -n, head -n, sed -n 'a,bp', --since or offset/limit ...]\n\n")


def truncate(text: str, limit: int | None = None) -> str:
    """Cut to at most `limit` characters including the note: start and end, at line boundaries."""
    limit = MAX_OUTPUT_CHARS if limit is None else limit
    if len(text) <= limit:
        return text
    probe = TRUNCATION_NOTE.format(n=len(text), total=len(text), max=MAX_OUTPUT_CHARS)
    room = max(limit - len(probe), 200)
    head_n, tail_n = room * 2 // 5, room - room * 2 // 5   # the end gets more room: errors are usually there
    head, tail = text[:head_n], text[len(text) - tail_n:]
    if "\n" in head[head_n // 2:]:
        head = head[: head.rfind("\n")]
    if "\n" in tail[: tail_n // 2]:
        tail = tail[tail.find("\n") + 1:]
    note = TRUNCATION_NOTE.format(n=len(text) - len(head) - len(tail), total=len(text), max=MAX_OUTPUT_CHARS)
    return f"{head}{note}{tail}"


def limit_result(result):
    """Safety net for every tool answer: all text content together stays within MAX_OUTPUT_CHARS."""
    if isinstance(result, str):
        return truncate(result)
    if isinstance(result, CallToolResult):
        texts = [c for c in result.content if isinstance(c, TextContent)]
        if sum(len(c.text) for c in texts) > MAX_OUTPUT_CHARS:
            share = MAX_OUTPUT_CHARS // max(len(texts), 1)
            content = [TextContent(text=truncate(c.text, share)) if isinstance(c, TextContent) else c
                       for c in result.content]
            result = result.model_copy(update={"content": content})
    return result


def tool(annotations: ToolAnnotations):
    """Like mcp.tool, but every answer goes through limit_result(). structured_output=False sends the text
    once (otherwise a str result is also sent as {"result": ...}, which doubles the tokens)."""
    def deco(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            return limit_result(await fn(*args, **kwargs))
        return mcp.tool(annotations=annotations, structured_output=False)(wrapper)
    return deco


def txt(text: str, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(text=text)], is_error=error)


# --- Audit log (one file per hour, files older than AUDIT_KEEP_HOURS are deleted) ---

_last_prune = 0.0


def _audit_prune(force: bool = False) -> None:
    global _last_prune
    if not force and time.time() - _last_prune < 600:
        return
    _last_prune = time.time()
    limit = datetime.now() - timedelta(hours=AUDIT_KEEP_HOURS + 1)
    for f in Path(AUDIT_DIR).glob("*.jsonl"):
        try:
            if datetime.strptime(f.stem, "%Y%m%d-%H") < limit:
                f.unlink()
        except (ValueError, OSError):
            pass


def audit(tool: str, detail: str, code: int, started: float, write: bool = False, **extra) -> None:
    duration = time.monotonic() - started
    log.info("%s exit=%d duration=%.1fs %s", tool, code, duration, detail[:500].replace("\n", "⏎"))
    if not HAS_AUDIT:
        return
    entry = {"time": datetime.now().isoformat(timespec="seconds"), "tool": tool, "write": write,
             "exit": code, "duration_s": round(duration, 1), "detail": detail[:4000], **extra}
    try:
        Path(AUDIT_DIR).mkdir(parents=True, exist_ok=True)
        with open(Path(AUDIT_DIR) / f"{datetime.now():%Y%m%d-%H}.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        _audit_prune()
    except OSError as e:
        log.warning("audit log not writable: %s", e)


def audit_entries(hours: float) -> list[dict]:
    since = datetime.now() - timedelta(hours=hours)
    out: list[dict] = []
    for f in sorted(Path(AUDIT_DIR).glob("*.jsonl")):
        try:
            if datetime.strptime(f.stem, "%Y%m%d-%H") < since - timedelta(hours=1):
                continue
            lines = f.read_text(encoding="utf-8").splitlines()
        except (ValueError, OSError):
            continue
        for line in lines:
            try:
                e = json.loads(line)
                if datetime.fromisoformat(e["time"]) >= since:
                    out.append(e)
            except (ValueError, KeyError, TypeError):
                continue
    return out


# --- Blocklist: a safety net against mistakes, NOT a security boundary ---
# (name, regex, reason). Switch single rules off with BLOCKLIST_DISABLE=name1,name2, add your own
# with BLOCKLIST_FILE (lines "name | regex | reason"), switch everything off with BLOCKLIST=false.

DEFAULT_BLOCKLIST: list[tuple[str, str, str]] = [
    ("volume-delete", r"\bdocker\s+volume\s+(rm|remove|prune)\b",
     "never delete Docker volumes through this server (data loss; network-backed volumes can delete remote data)."),
    ("system-prune", r"\bdocker\s+(system|network)\s+prune\b",
     "prune removes unused networks, volumes and images, including those of stopped stacks."),
    ("image-prune-all", r"\bdocker\s+(image|images)\s+prune\b[^;&|\n]*(\s-a\b|\s-[a-z]*a[a-z]*\b|--all)",
     "removes rollback images and images that are only used by cron jobs or scripts."),
    ("compose-down-volumes", r"\bdocker[ -]compose\b[^;&|\n]*\bdown\b[^;&|\n]*(\s-v\b|--volumes|\s-[a-z]*v[a-z]*\b)",
     "down -v deletes the volumes of the stack."),
    ("container-rm-volumes", r"\bdocker\s+(container\s+)?rm\b[^;&|\n]*\s-[a-z]*v[a-z]*\b",
     "docker rm -v deletes the anonymous volumes of the container as well."),
    ("traefik-labels-test-container", r"\bdocker\s+(container\s+)?(run|create)\b[^;&|\n]*\btraefik\.",
     "test containers never get Traefik labels (a duplicate router or middleware name can take every site down)."),
    ("disks", r"\b(mkfs(\.\w+)?|wipefs|sfdisk|sgdisk|fdisk|parted|blkdiscard)\b|\bdd\b[^;&|\n]*\bof=/dev/(sd|nvme|vd|xvd|md|dm-|mapper|disk)",
     "formatting or overwriting disks."),
    ("firewall-flush", r"\b(ip6?tables)\b[^;&|\n]*\s(-F|--flush|-X)\b|\bnft\s+(flush\s+ruleset|delete\s+table)\b",
     "flushing the firewall opens every port or breaks Docker's rules."),
    ("stop-docker-ssh", r"\bsystemctl\s+(stop|disable|mask|kill)\b[^;&|\n]*\b(docker|containerd|sshd?)(\.service|\.socket)?\b",
     "without Docker or SSH this server (and everything else) is gone."),
    ("stop-mcp-guard", r"\bsystemctl\s+(stop|disable|mask)\b[^;&|\n]*\bmcp-guard\b",
     "do not switch off the dead-man switch; for planned outages use `mcp-guard pause <minutes>`."),
    ("backup-delete", r"\bborg\s+(delete|prune|recreate|compact)\b|\brestic\b[^;&|\n]*\b(forget|prune)\b",
     "backup archives are only deleted by the server owner."),
    ("crontab-remove", r"\bcrontab\s+(-[a-z]*r|-r)\b", "deletes the whole crontab (backups!)."),
    ("recursive-permissions-system", r"\b(chmod|chown)\s+(-[a-zA-Z]*R[a-zA-Z]*|--recursive)\s+(\S+\s+)?(/|/etc|/root|/srv|/usr|/var|/var/lib|/var/lib/docker|/home|/opt)/?(\s|$|;)",
     "recursive permission changes on system directories break SSH, Docker and services."),
]
BLOCKLIST_ENABLED = env_bool("BLOCKLIST", True)
BLOCKED_WRITE_PATHS = [p.rstrip("/") + "/" for p in env_list("BLOCKED_WRITE_PATHS", "/root/.ssh/")]
PROTECTED_DIRS = {"/", "/root", "/srv", "/etc", "/var", "/var/lib", "/var/lib/docker", "/usr", "/boot", "/home",
                  "/mnt", "/opt", "/bin", "/lib", "/sbin", STACKS_DIR} | {p.rstrip("/") or "/" for p in env_list("PROTECTED_DIRS")}
# whole sub-directories of these are protected as well (one stack, one data directory)
PROTECTED_PARENTS = {STACKS_DIR, "/var/lib/docker", "/mnt"} | {p.rstrip("/") or "/" for p in env_list("PROTECTED_PARENTS")}
_WRITE_OP = re.compile(r">|\btee\b|\bsed\s+(-[a-z]*i|--in-place)|\b(rm|mv|cp|truncate|chmod|chown|install|shred|ln)\b")


def load_blocklist() -> list[tuple[str, str, str]]:
    if not BLOCKLIST_ENABLED:
        return []
    disabled = set(env_list("BLOCKLIST_DISABLE", sep=","))
    rules = [r for r in DEFAULT_BLOCKLIST if r[0] not in disabled]
    path = os.environ.get("BLOCKLIST_FILE", "").strip()
    if path and Path(path).is_file():
        for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(" | ", 2)]
            if len(parts) != 3:
                log.warning("%s:%d: expected 'name | regex | reason', ignored", path, n)
                continue
            try:
                re.compile(parts[1])
            except re.error as e:
                log.warning("%s:%d: invalid regex (%s), ignored", path, n, e)
                continue
            rules.append((parts[0], parts[1], parts[2]))
    return rules


BLOCKLIST = load_blocklist()
_ACCESS = re.compile("|".join([r"authorized_keys", r"/root/\.ssh/id_"] + [re.escape(p) for p in BLOCKED_WRITE_PATHS]))


def _rm_blocked(command: str) -> str | None:
    """rm -r on system directories, whole stack/data directories or globs in them."""
    for seg in re.split(r"[;&|\n]+|\$\(|`", command):
        try:
            toks = shlex.split(seg, comments=True)
        except ValueError:
            toks = seg.split()
        while toks and toks[0] in ("sudo", "nice", "ionice", "time", "command", "exec", "xargs"):
            toks = toks[1:]
        if not toks or os.path.basename(toks[0]) != "rm":
            continue
        args = toks[1:]
        recursive = any(a == "--recursive" or (a.startswith("-") and not a.startswith("--") and "r" in a.lower()) for a in args)
        if not recursive:
            continue
        for a in args:
            if a.startswith("-"):
                continue
            p = a.rstrip("/") or "/"
            base = p.split("*", 1)[0].rstrip("/") or "/"
            if "*" in p and base in PROTECTED_DIRS:
                return f"rm -r with a glob in {base}"
            if p in PROTECTED_DIRS:
                return f"rm -r on {p}"
            if os.path.dirname(p) in PROTECTED_PARENTS:
                return f"rm -r on the whole directory {p}"
    return None


def check_blocklist(command: str) -> str | None:
    """Reason if the command is on the blocklist, else None."""
    if not BLOCKLIST_ENABLED:
        return None
    flat = re.sub(r"\\\n", " ", command)
    for name, pattern, reason in BLOCKLIST:
        if re.search(pattern, flat, re.IGNORECASE):
            return f"{name}: {reason}"
    if _ACCESS.search(flat) and _WRITE_OP.search(flat):
        return "mcp-access: changing authorized_keys or the SSH keys of this server can cut off access for good."
    r = _rm_blocked(flat)
    if r:
        return f"rm-system: {r} (data loss; never delete whole stack or data directories through this server)."
    return None


def path_blocked(path: str) -> str | None:
    if not BLOCKLIST_ENABLED:
        return None
    p = os.path.normpath(path)
    for b in BLOCKED_WRITE_PATHS:
        if (p + "/").startswith(b):
            return f"mcp-access: {b} is blocked (SSH keys / authorized_keys; a mistake cuts off access)."
    return None


def blocked_result(tool: str, detail: str, reason: str, started: float) -> CallToolResult:
    audit(tool, detail, -1, started, write=True, blocked=reason)
    return txt(f"BLOCKED (blocklist of the MCP server): {reason}\n"
               "Nothing was run. If this is really needed, ask the server owner: they can run it themselves "
               "or change the blocklist. Do not work around it.", True)


# --- Command results ---
# Text only, no structured_content: some clients (Claude Code) show only structured_content when it is
# present, and sending the output twice would halve the answer limit.

def run_result(code: int, out: bytes, err: bytes, timeout_seconds: int, started: float) -> CallToolResult:
    so, se = out.decode(errors="replace"), err.decode(errors="replace")
    head = f"exit_code: {code}, duration: {time.monotonic() - started:.1f}s, stdout {len(so)} / stderr {len(se)} characters"
    if code == 124:
        head += f"\n(timeout after {timeout_seconds}s" + (" - use job_start for longer commands)" if HAS_JOBS else ")")
    budget = MAX_OUTPUT_CHARS - len(head) - 40
    # stderr gets at most a third when stdout needs the rest; room one stream does not use goes to the other
    te = truncate(se, max(budget - len(so), budget // 3)) if se else ""
    to = truncate(so, budget - len(te)) if so else ""
    parts = [head]
    if to:
        parts.append(f"--- stdout ---\n{to}")
    if te:
        parts.append(f"--- stderr ---\n{te}")
    return CallToolResult(content=[TextContent(text="\n".join(parts))])


def format_run(code: int, out: bytes, err: bytes, timeout_seconds: int) -> str:
    """Plain-text form of a command result (kept for scripts that import this module)."""
    return run_result(code, out, err, timeout_seconds, time.monotonic()).content[0].text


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
    cmd = guarded(f"mkdir -p -- \"$(dirname -- {p})\" && cat > {p}", tool, path, 60)
    code, _, err = await ssh(cmd, stdin=content.encode(), timeout=90, key=RW_KEY)
    return code, err.decode(errors="replace")


def format_read(code: int, text: str, err: str, offset: int, limit: int) -> str:
    if code != 0:
        return f"Error (exit {code}): {err.strip()}"
    lines = text.splitlines()
    selected = lines[offset - 1 : offset - 1 + limit]
    # line by line up to the answer limit; very long single lines are cut
    budget, rows = MAX_OUTPUT_CHARS - 200, []
    for n, line in enumerate(selected, start=offset):
        row = f"{n:6d}\t{line[:1000]}" + (f" [... line cut, {len(line)} characters]" if len(line) > 1000 else "")
        if budget - len(row) - 1 < 0 and rows:
            break
        budget -= len(row) + 1
        rows.append(row)
    body = "\n".join(rows)
    shown_to = offset - 1 + len(rows)
    if shown_to < len(lines):
        body += (f"\n[... lines {offset}-{shown_to} of {len(lines)} (answer limit {MAX_OUTPUT_CHARS} characters); "
                 f"continue with offset={shown_to + 1} or search with search_text/grep]")
    return body or "(empty file)"


async def host_text(cmd: str, key: str, timeout: int = 120) -> tuple[int, str]:
    code, out, err = await ssh(cmd, timeout=timeout, key=key)
    text = out.decode(errors="replace")
    e = err.decode(errors="replace").strip()
    if e:
        text += ("\n" if text else "") + f"--- stderr ---\n{e}"
    return code, truncate(text)


# --- Read only (RO key, host sandbox ro-gate) ---

@tool(ro("Read file"))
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


@tool(ro("Read several files"))
async def read_multiple_files(
    paths: Annotated[list[str], Field(min_length=1, max_length=30, description="Absolute paths (at most 30)")],
    limit: Annotated[int, Field(ge=1, le=5000, description="Maximum number of lines per file")] = 400,
) -> str:
    """Read several text files in one call (with line numbers, at most `limit` lines each). Read only."""
    started = time.monotonic()
    marker = "@@MCP-" + secrets.token_hex(8) + "@@"
    script = "; ".join(
        f"echo {marker}; head -c 2000000 -- {shlex.quote(p)} 2>&1 | head -n {limit + 1}; __rc=${{PIPESTATUS[0]}}; "
        f"echo; echo \"{marker}rc=$__rc\""
        for p in paths
    )
    code, out, err = await ssh(script, key=RO_KEY, timeout=120)
    audit("read_multiple_files", " ".join(paths), code, started)
    chunks = out.decode(errors="replace").split(marker + "\n")[1:]
    parts = []
    per_file = max(MAX_OUTPUT_CHARS // len(paths) - 80, 300)
    for p, chunk in zip(paths, chunks, strict=False):
        body, _, rc = chunk.rpartition("\n" + marker + "rc=")
        rc = rc.strip()
        body = body[:-1] if body.endswith("\n") else body
        if rc != "0":
            parts.append(f"===== {p} =====\nError (exit {rc}): {body.strip()}")
            continue
        lines = body.splitlines()
        rows, room = [], per_file
        for n, line in enumerate(lines[:limit], start=1):
            row = f"{n:6d}\t{line[:500]}"
            if room - len(row) - 1 < 0 and rows:
                break
            room -= len(row) + 1
            rows.append(row)
        shown = "\n".join(rows)
        if len(rows) < len(lines):
            shown += f"\n[... cut after {len(rows)} lines (answer limit); read the rest with read_file(offset={len(rows) + 1})]"
        parts.append(f"===== {p} =====\n{shown or '(empty file)'}")
    if len(chunks) < len(paths):
        parts.append(f"Error: only {len(chunks)} of {len(paths)} files read. {err.decode(errors='replace').strip()}")
    return truncate("\n\n".join(parts))


@tool(ro("List directory"))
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


EXCLUDE_DIRS = ["node_modules", ".git", "__pycache__", "target", "venv", ".venv"]


@tool(ro("Search text in files"))
async def search_text(
    pattern: Annotated[str, Field(description="Regular expression (grep -E)")],
    path: Annotated[str, Field(description="File or directory (recursive)")] = STACKS_DIR,
    file_glob: Annotated[str | None, Field(description="Only files whose name matches, e.g. '*.yml'")] = None,
    ignore_case: Annotated[bool, Field(description="Ignore case")] = False,
    files_only: Annotated[bool, Field(description="Only print the names of matching files")] = False,
    max_matches: Annotated[int, Field(ge=1, le=2000)] = 200,
) -> str:
    """Search files recursively for a pattern (grep -rnIE; skips binary files, .git, node_modules, *.bak*). Read only."""
    started = time.monotonic()
    opts = ["-rIE", "-l" if files_only else "-n", "--exclude=*.bak-*", "--exclude=*.bak"]
    opts += [f"--exclude-dir={d}" for d in EXCLUDE_DIRS]
    if ignore_case:
        opts.append("-i")
    if file_glob:
        opts.append(f"--include={file_glob}")
    cmd = (f"timeout 100 grep {' '.join(shlex.quote(o) for o in opts)} -e {shlex.quote(pattern)} -- {shlex.quote(path)} 2>/dev/null"
           f" | cut -c1-500 | head -n {max_matches + 1}")
    code, out, _ = await ssh(cmd, key=RO_KEY, timeout=120)
    audit("search_text", f"{pattern} in {path}", code, started)
    lines = out.decode(errors="replace").splitlines()
    if not lines:
        return "No matches."
    text = "\n".join(lines[:max_matches])
    if len(lines) > max_matches:
        text += f"\n[... more than {max_matches} matches; narrow the search]"
    return truncate(text)


@tool(ro("Find files"))
async def find_files(
    name: Annotated[str, Field(description="Name pattern, e.g. '*.yml' or 'docker-compose*'")],
    path: Annotated[str, Field(description="Start directory")] = STACKS_DIR,
    max_depth: Annotated[int, Field(ge=1, le=20)] = 6,
    max_matches: Annotated[int, Field(ge=1, le=2000)] = 300,
) -> str:
    """Find files and directories by name (find -iname), with size and modification time. Read only."""
    started = time.monotonic()
    prune = " -o ".join(f"-name {shlex.quote(d)}" for d in EXCLUDE_DIRS)
    cmd = (f"timeout 100 find {shlex.quote(path)} -maxdepth {max_depth} \\( {prune} \\) -prune -o -iname {shlex.quote(name)} "
           f"-printf '%TY-%Tm-%Td %TH:%TM  %10s  %p%y\\n' 2>/dev/null | sed 's/d$/\\//; s/[fl]$//' | head -n {max_matches + 1}")
    code, out, _ = await ssh(cmd, key=RO_KEY, timeout=120)
    audit("find_files", f"{name} in {path}", code, started)
    lines = out.decode(errors="replace").splitlines()
    if not lines:
        return "Nothing found."
    text = "\n".join(lines[:max_matches])
    if len(lines) > max_matches:
        text += f"\n[... more than {max_matches} matches]"
    return text


@tool(ro("Run read-only command"))
async def run_ro(
    command: Annotated[str, Field(description="Bash command; runs read-only inside the host sandbox")],
    cwd: Annotated[str, Field(description="Working directory")] = "/root",
    timeout_seconds: Annotated[int, Field(ge=1, le=RUN_RO_MAX_TIMEOUT, description="Abort after this many seconds")] = 120,
) -> CallToolResult:
    """Run a bash command READ ONLY (host sandbox: file system read-only, secrets hidden, docker read-only through a proxy). For pipes, grep, docker inspect, analysis. Writes fail with 'read-only file system'."""
    started = time.monotonic()
    code, out, err = await ssh(shell_command(command, cwd, timeout_seconds), timeout=timeout_seconds + 15, key=RO_KEY)
    audit("run_ro", f"cwd={cwd} {command}", code, started)
    return run_result(code, out, err, timeout_seconds, started)


@tool(ro("Container logs"))
async def container_logs(
    container: Annotated[str, Field(description="Container name")],
    since: Annotated[str, Field(description="Period like 10m, 2h, 1d or a time like 2026-12-04T10:00")] = "1h",
    filter: Annotated[str | None, Field(description="Only lines matching this pattern (grep -iE)")] = None,
    max_lines: Annotated[int, Field(ge=1, le=5000, description="The last N (matching) lines; the answer is limited anyway")] = 50,
) -> str:
    """Show the logs of a container (stdout and stderr, with timestamps), optionally filtered. Read only."""
    started = time.monotonic()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", container):
        return "Invalid container name."
    if not re.fullmatch(r"\d+[smhd]|\d{4}-\d\d-\d\d(T[\d:]+)?", since):
        return "Invalid 'since' (e.g. 30m, 2h, 1d, 2026-12-04T10:00)."
    s = f"{int(since[:-1]) * 24}h" if since.endswith("d") else since
    cmd = f"docker logs --timestamps --since {shlex.quote(s)} {container} 2>&1"
    if filter:
        cmd += f" | grep -iE -- {shlex.quote(filter)}"
    cmd += f" | tail -n {max_lines} | cut -c1-2000"
    code, text = await host_text(cmd, RO_KEY)
    audit("container_logs", f"{container} since={since} filter={filter}", code, started)
    return text or "(no lines)"


async def stack_status(
    stack: Annotated[str | None, Field(description="Stack name (directory in the stacks directory); empty = overview of all stacks")] = None,
) -> str:
    """Overview of the compose stacks (running/total containers and problems), or the containers of one stack. Read only."""
    started = time.monotonic()
    if stack and not valid_name(stack):
        return "Invalid stack name."
    code, text = await host_text(f"{shlex.quote(STACK)} status {shlex.quote(stack) if stack else ''}", RO_KEY)
    audit("stack_status", stack or "(all)", code, started)
    return text


async def audit_log(
    hours: Annotated[float, Field(gt=0, le=max(AUDIT_KEEP_HOURS, 1))] = 24,
    writes_only: Annotated[bool, Field(description="Only actions with write access (including blocked attempts)")] = True,
    tool: Annotated[str | None, Field(description="Only this tool, e.g. run_command")] = None,
    search: Annotated[str | None, Field(description="Only entries whose detail contains this text")] = None,
    max_entries: Annotated[int, Field(ge=1, le=1000)] = 150,
) -> str:
    """Show what was done through this MCP server in the last hours, also from earlier conversations. Read only."""
    entries = audit_entries(hours)
    if writes_only:
        entries = [e for e in entries if e.get("write")]
    if tool:
        entries = [e for e in entries if e.get("tool") == tool]
    if search:
        entries = [e for e in entries if search.lower() in str(e.get("detail", "")).lower()]
    if not entries:
        return f"No matching entries in the last {hours:g} h."
    total = len(entries)
    entries = entries[-max_entries:]
    lines = []
    for e in entries:
        flag = " BLOCKED" if e.get("blocked") else ""
        job = f" job={e['job']}" if e.get("job") else ""
        lines.append(f"{e.get('time')} {e.get('tool')} exit={e.get('exit')} {e.get('duration_s')}s{flag}{job}: "
                     f"{str(e.get('detail', ''))[:600]}")
    head = f"{total} entries" + (f", the last {len(entries)}:" if total > len(entries) else ":")
    return truncate(head + "\n" + "\n".join(lines))


async def health() -> str:
    """Health check of the host in one call: load, memory, disks, pending reboot, failed systemd units, containers (unhealthy, restart loop, stopped with error), Traefik errors in the last hour, certificates, last backup (if configured), mcp-guard and running jobs."""
    started = time.monotonic()
    key = RW_KEY if ENABLE_WRITE_TOOLS else RO_KEY
    code, text = await host_text(f"timeout 150 {shlex.quote(HEALTH)}", key, timeout=170)
    audit("health", "", code, started)
    return text


async def stack_check(
    stack: Annotated[str, Field(description="Stack name (directory in the stacks directory)")],
) -> str:
    """Check a stack without changing anything: compose file valid, no Traefik router/middleware/service defined with a different configuration than in running containers (such a duplicate makes Traefik drop both, and every router that uses it returns 404), traefik.docker.network set where needed. Prints names only, never label values."""
    started = time.monotonic()
    if not valid_name(stack):
        return "Invalid stack name."
    code, text = await host_text(f"{shlex.quote(STACK)} check {shlex.quote(stack)}", RW_KEY)
    audit("stack_check", stack, code, started)
    return text


# --- Full write access (RW key) ---

async def run_command(
    command: Annotated[str, Field(description="Bash command; runs on the host as the SSH user")],
    cwd: Annotated[str, Field(description="Working directory")] = "/root",
    timeout_seconds: Annotated[int, Field(ge=1, le=RUN_COMMAND_MAX_TIMEOUT, description="Abort after this many seconds")] = 120,
) -> CallToolResult:
    """Run a bash command on the host with full rights and return exit code, stdout and stderr.

    Not interactive (no TTY): commands that wait for input run into the timeout.
    Anything that can take longer than about 3 minutes (pull, build, backup, scans): use job_start.
    Dangerous commands (blocklist) are refused.
    """
    started = time.monotonic()
    reason = check_blocklist(command)
    if reason:
        return blocked_result("run_command", f"cwd={cwd} {command}", reason, started)
    remote = guarded(shell_command(command, cwd, timeout_seconds), "run_command", f"cwd={cwd} {command}", timeout_seconds)
    code, out, err = await ssh(remote, timeout=timeout_seconds + 45, key=RW_KEY)
    audit("run_command", f"cwd={cwd} {command}", code, started, write=True)
    return run_result(code, out, err, timeout_seconds, started)


async def write_file(
    path: Annotated[str, Field(description="Absolute path on the host")],
    content: Annotated[str, Field(description="Complete new content")],
) -> CallToolResult:
    """Write a file on the host (creates missing directories, overwrites existing files)."""
    started = time.monotonic()
    reason = path_blocked(path)
    if reason:
        return blocked_result("write_file", path, reason, started)
    code, err = await write_remote(path, content)
    audit("write_file", f"{path} ({len(content)} chars)", code, started, write=True)
    return txt(f"Error (exit {code}): {err.strip()}", True) if code else txt(f"{path} written ({len(content)} chars).")


async def edit_file(
    path: Annotated[str, Field(description="Absolute path on the host")],
    old_string: Annotated[str, Field(description="Exact text to replace")],
    new_string: Annotated[str, Field(description="New text")],
    replace_all: Annotated[bool, Field(description="Replace all occurrences instead of exactly one")] = False,
) -> CallToolResult:
    """Replace exact text in a file. Without replace_all, old_string must occur exactly once."""
    started = time.monotonic()
    reason = path_blocked(path)
    if reason:
        return blocked_result("edit_file", path, reason, started)
    code, text, err = await read_remote(path, key=RW_KEY)
    if code != 0:
        audit("edit_file", path, code, started, write=True)
        return txt(f"Error while reading (exit {code}): {err.strip()}", True)
    count = text.count(old_string)
    if count == 0 or (count > 1 and not replace_all):
        audit("edit_file", f"{path} ({count} matches, aborted)", 1, started, write=True)
        hint = "" if count == 0 else "; make it unique or set replace_all"
        return txt(f"Aborted: old_string occurs {count} times{hint}.", True)
    code, err = await write_remote(path, text.replace(old_string, new_string), tool="edit_file")
    audit("edit_file", f"{path} ({count} replacement(s))\n- {old_string[:1500]}\n+ {new_string[:1500]}", code, started, write=True)
    return txt(f"Error while writing (exit {code}): {err.strip()}", True) if code else txt(f"{count} replacement(s) in {path}.")


# --- Background jobs (host/mcp-jobs, systemd units mcp-job-<id>) ---

class JobResult(BaseModel):
    id: str
    state: str = Field(description="running | done | aborted | unknown")
    exit_code: int | None = None
    duration_s: int | None = None
    output: str = ""
    output_bytes: int = 0
    output_from: int = Field(0, description="byte position where `output` starts")


# job output per answer, leaving room for the header lines (answer limit MAX_OUTPUT_CHARS)
JOB_BYTES = max(MAX_OUTPUT_CHARS - 500, 500)


def new_job_id() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return datetime.now().strftime("%Y%m%d-%H%M%S-") + "".join(secrets.choice(alphabet) for _ in range(4))


def valid_job_id(job_id: str) -> bool:
    return re.fullmatch(r"\d{8}-\d{6}-[a-z0-9]{4}", job_id) is not None


def valid_name(name: str) -> bool:
    return re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) is not None


async def job_info(job_id: str, offset: int, max_bytes: int) -> JobResult | str:
    code, out, err = await ssh(f"{shlex.quote(JOBS)} status {job_id}", key=RW_KEY, timeout=30)
    if code != 0:
        return f"Error: {(err or out).decode(errors='replace').strip()}"
    kv = dict(line.split("=", 1) for line in out.decode(errors="replace").splitlines() if "=" in line)
    size = int(kv.get("output_bytes") or 0)
    start = max(0, size + offset) if offset < 0 else min(offset, size)
    _, o, _ = await ssh(f"{shlex.quote(JOBS)} output {job_id} {start} {max_bytes}", key=RW_KEY, timeout=30)
    exit_s, dur_s = kv.get("exit", ""), kv.get("duration_s", "")
    return JobResult(
        id=job_id, state=kv.get("state", "unknown"),
        exit_code=int(exit_s) if exit_s.lstrip("-").isdigit() else None,
        duration_s=int(dur_s) if dur_s.isdigit() else None,
        output=o.decode(errors="replace"), output_bytes=size, output_from=start,
    )


def job_text(j: JobResult) -> str:
    head = f"Job {j.id}: {j.state}"
    if j.exit_code is not None:
        head += f", exit {j.exit_code}"
    if j.duration_s is not None:
        head += f", {j.duration_s} s"
    head += f", output {j.output_bytes} bytes"
    if j.output_from > 0:
        head += f" (shown from byte {j.output_from})"
    if j.state == "running":
        head += f"\nStill running; look again with job_status(id=\"{j.id}\", wait_s=...)."
    end = j.output_from + len(j.output.encode())
    tail = f"\n[... more output from byte {end}: job_status(offset={end})]" if end < j.output_bytes else ""
    return f"{head}\n--- output ---\n{j.output}{tail}" if j.output else head + tail


async def job_wait(job_id: str, wait_s: int, offset: int, max_bytes: int) -> CallToolResult:
    deadline = time.monotonic() + wait_s
    while True:
        info = await job_info(job_id, offset, max_bytes)
        if isinstance(info, str):
            return txt(info, True)
        if info.state != "running" or time.monotonic() >= deadline:
            return txt(job_text(info))
        await asyncio.sleep(min(3.0, max(0.5, deadline - time.monotonic())))


async def start_job(command: str, cwd: str, timeout_minutes: int, wait_s: int, tool: str, detail: str) -> CallToolResult:
    started = time.monotonic()
    job_id = new_job_id()
    code, out, err = await ssh(f"{shlex.quote(JOBS)} start {job_id} {timeout_minutes * 60} {shlex.quote(cwd)}",
                               stdin=command.encode(), key=RW_KEY, timeout=30)
    audit(tool, detail, code, started, write=True, job=job_id)
    if code != 0:
        return txt(f"Starting the job failed (exit {code}): {(err or out).decode(errors='replace').strip()}", True)
    return await job_wait(job_id, wait_s, -JOB_BYTES, JOB_BYTES)


async def job_start(
    command: Annotated[str, Field(description="Bash command (with full rights, like run_command)")],
    cwd: Annotated[str, Field(description="Working directory")] = "/root",
    timeout_minutes: Annotated[int, Field(ge=1, le=720, description="Hard runtime limit")] = 60,
    wait_s: Annotated[int, Field(ge=0, le=200, description="Wait this long for the end before answering")] = 20,
) -> CallToolResult:
    """Start a command as a background job (systemd unit mcp-job-<id>) that keeps running independently of this call. For anything that can take longer than about 3 minutes (claude.ai aborts tool calls after 240 s). Returns the job id and, if it ends within wait_s, the result. Jobs register with mcp-guard and the change journal; output is kept for 48 h."""
    started = time.monotonic()
    reason = check_blocklist(command)
    if reason:
        return blocked_result("job_start", f"cwd={cwd} {command}", reason, started)
    return await start_job(command, cwd, timeout_minutes, wait_s, "job_start", f"cwd={cwd} timeout={timeout_minutes}m {command}")


async def job_status(
    id: Annotated[str, Field(description="Job id from job_start or job_list")],
    wait_s: Annotated[int, Field(ge=0, le=200, description="Wait up to this long if the job is still running")] = 0,
    offset: Annotated[int, Field(description="Output from this byte; negative = the last N bytes")] = -4500,
    max_bytes: Annotated[int, Field(ge=1, le=120000, description="Capped to the answer limit (MAX_OUTPUT_CHARS - 500)")] = 4500,
) -> CallToolResult:
    """State, exit code and output of a background job (by default the last ~4.5 kB; answers are limited, fetch older output with offset)."""
    started = time.monotonic()
    if not valid_job_id(id):
        return txt("Invalid job id.", True)
    max_bytes = min(max_bytes, JOB_BYTES)
    if offset < 0:
        offset = max(offset, -JOB_BYTES)
    res = await job_wait(id, wait_s, offset, max_bytes)
    audit("job_status", id, 0, started)
    return res


async def job_list() -> str:
    """List the background jobs of the last 48 h (running and finished)."""
    started = time.monotonic()
    code, text = await host_text(f"{shlex.quote(JOBS)} list", RW_KEY, timeout=30)
    audit("job_list", "", code, started)
    return text


async def job_kill(
    id: Annotated[str, Field(description="Job id")],
) -> str:
    """Stop a running background job (systemctl stop, whole process group)."""
    started = time.monotonic()
    if not valid_job_id(id):
        return "Invalid job id."
    code, text = await host_text(f"{shlex.quote(JOBS)} kill {id}", RW_KEY, timeout=60)
    audit("job_kill", id, code, started, write=True)
    return text


# --- Stacks with guard rails (host/mcp-stack; up and rollback run as jobs) ---

async def stack_up(
    stack: Annotated[str, Field(description="Stack name (directory in the stacks directory)")],
    build: Annotated[bool, Field(description="Rebuild images (--build)")] = False,
    pull: Annotated[bool, Field(description="Pull images again (--pull always)")] = False,
    services: Annotated[list[str] | None, Field(description="Only these services; empty = all")] = None,
    wait_s: Annotated[int, Field(ge=0, le=200)] = 180,
) -> CallToolResult:
    """docker compose up -d with guard rails: 1) stack_check (duplicate Traefik names, network label, valid compose file), abort on errors; 2) save the current state (files and images, for stack_rollback); 3) up -d; 4) wait up to 90 s for running/healthy; 5) show new Traefik errors. Runs as a job; if it takes longer than wait_s, look with job_status."""
    if not valid_name(stack) or any(not valid_name(s) for s in (services or [])):
        return txt("Invalid stack or service name.", True)
    args = [stack] + (["--build"] if build else []) + (["--pull"] if pull else []) + list(services or [])
    return await start_job(f"{shlex.quote(STACK)} up {' '.join(args)}", "/", 30, wait_s, "stack_up", " ".join(args))


async def stack_rollback(
    stack: Annotated[str, Field(description="Stack name")],
    state: Annotated[str | None, Field(description="State id (empty = the state before the last stack_up)")] = None,
    list_only: Annotated[bool, Field(description="Only show the saved states, change nothing")] = False,
    wait_s: Annotated[int, Field(ge=0, le=200)] = 180,
) -> CallToolResult:
    """Reset a stack to the state before a stack_up: files in the stack directory (current ones kept as .bak-<date>-stack_rollback) and images, then up -d without build or pull. With list_only=true the saved states (the last 5 per stack) are shown."""
    started = time.monotonic()
    if not valid_name(stack) or (state and not re.fullmatch(r"\d{8}-\d{6}", state)):
        return txt("Invalid stack name or state.", True)
    if list_only:
        code, text = await host_text(f"{shlex.quote(STACK)} states {stack}", RW_KEY, timeout=30)
        audit("stack_rollback", f"{stack} (list)", code, started)
        return txt(text)
    cmd = f"{shlex.quote(STACK)} rollback {stack} {state or ''}".strip()
    return await start_job(cmd, "/", 30, wait_s, "stack_rollback", f"{stack} {state or '(last)'}")


# --- Change journal (host/mcp-journal, local git repository over the tracked config paths) ---

def valid_change(cid: str) -> bool:
    return re.fullmatch(r"[0-9a-f]{7,64}", cid) is not None


async def changes_list(
    hours: Annotated[int, Field(ge=1, le=24 * 365)] = 48,
    search: Annotated[str | None, Field(description="Only changes whose description contains this text")] = None,
) -> str:
    """List the changes to tracked config files with id, time, command and number of changed files. Every write through this server is one change; changes made outside (by hand, cron, packages) show up as 'external'."""
    started = time.monotonic()
    q = f" {shlex.quote(search)}" if search else ""
    code, text = await host_text(f"{shlex.quote(JOURNAL)} list {hours}{q}", RW_KEY, timeout=60)
    audit("changes_list", f"{hours}h {search or ''}", code, started)
    return text or f"No changes in the last {hours} h."


async def change_show(
    id: Annotated[str, Field(description="Change id from changes_list")],
) -> str:
    """Show exactly what a change did (diff; values in .env and secret files are masked)."""
    started = time.monotonic()
    if not valid_change(id):
        return "Invalid id."
    code, text = await host_text(f"{shlex.quote(JOURNAL)} show {id}", RW_KEY, timeout=60)
    audit("change_show", id, code, started)
    return text


async def change_undo(
    id: Annotated[str, Field(description="Change id from changes_list")],
    files: Annotated[list[str] | None, Field(description="Only these files (absolute paths); empty = all files of the change")] = None,
    dry_run: Annotated[bool, Field(description="Only check whether it applies cleanly; change nothing")] = False,
) -> str:
    """Undo exactly one change to files (everything else stays). Only works if the same lines were not changed again since then. Current versions are kept as .bak-<date>-undo-<id>. Containers are NOT restarted; use stack_up afterwards if needed."""
    started = time.monotonic()
    if not valid_change(id) or any(not f.startswith("/") or ".." in f.split("/") for f in (files or [])):
        return "Invalid id or file (absolute paths without ..)."
    detail = f"{id} {' '.join(files or [])}".strip()
    cmd = f"{shlex.quote(JOURNAL)} undo {' '.join([id] + (['--dry-run'] if dry_run else []) + [shlex.quote(f) for f in files or []])}"
    if not dry_run:
        # mcp-guard only: mcp-journal records the undo itself
        cmd = guarded(cmd, "change_undo", detail, 120, journal=False)
    code, text = await host_text(cmd, RW_KEY, timeout=150)
    audit("change_undo", detail + (" (dry run)" if dry_run else ""), code, started, write=not dry_run)
    return text


# --- registration (which tools exist depends on the configuration) ---

if HAS_AUDIT:
    tool(ro("Audit log"))(audit_log)
if HAS_STACKS:
    tool(ro("Stack status"))(stack_status)
if HEALTH:
    tool(ro("Health check"))(health)
if ENABLE_WRITE_TOOLS:
    tool(rw("Run shell command"))(run_command)
    tool(rw("Write file"))(write_file)
    tool(rw("Edit file"))(edit_file)
    if HAS_STACKS:
        tool(ro("Check stack"))(stack_check)
if HAS_JOBS:
    tool(rw("Start background job"))(job_start)
    tool(ro("Job status"))(job_status)
    tool(ro("List jobs"))(job_list)
    tool(rw("Stop job"))(job_kill)
    if HAS_STACKS:
        tool(rw("Start or update stack"))(stack_up)
        tool(rw("Roll back stack"))(stack_rollback)
if HAS_JOURNAL:
    tool(ro("List changes"))(changes_list)
    tool(ro("Show change"))(change_show)
    tool(rw("Undo change"))(change_undo)


# --- Prompts (fixed procedures, using the house rules from MCP_RULES_FILE) ---

@mcp.prompt(title="Add a new service")
def new_service(
    name: Annotated[str, Field(description="Short name; becomes the stack directory and usually the subdomain")],
    image: Annotated[str, Field(description="Docker image or project URL")] = "",
    access: Annotated[str, Field(description="public | login | login+2fa")] = "login",
) -> str:
    """Add a new service following the house rules (stack, network, reverse proxy, login, backup)."""
    return f"""Add the new service "{name}" to this host{f' (image/project: {image})' if image else ''}, access: {access}.

{load_rules()}
Procedure:
1. Look at health and stack_status; check that {STACKS_DIR}/{name} and the host name are still free.
2. Write the compose file (and .env if needed); keep persistent data in bind mounts. Pin the image version.
3. stack_check {name}, then stack_up {name}.
4. Set up login and access as the house rules say ({access}).
5. Verify from outside: HTTP status without login, certificate, container logs.
6. Add the data paths to the backup if the house rules say how.
7. Summarise for the owner: address, access, what is backed up, how to remove it again.
Announce every step that touches running services before doing it."""


@mcp.prompt(title="Investigate an outage")
def investigate_outage(
    service: Annotated[str, Field(description="Affected service or address; empty = in general")] = "",
) -> str:
    """Systematic troubleshooting of an outage: read first, change things only after announcing them."""
    target = f"the service {service}" if service else "this host in general"
    return f"""Investigate an outage of {target}. Only read at first, change nothing.

1. Call health and note errors and warnings.
2. audit_log (last 24 h, writes) and job_list: what was changed recently? Does the outage line up in time?
3. `mcp-guard status` (run_command): did the dead-man switch roll something back?
4. stack_status{f' {service}' if service else ''}; container_logs of the service and of the reverse proxy since the
   start of the outage (filter error|warn).
5. Check from outside: curl -sSI https://<host> (with --resolve to this host's IP), certificate, login redirect.
6. If many sites return 404 from Traefik: first look for "defined multiple times" in its log and for containers
   without compose that carry Traefik labels.
7. Summarise the cause with evidence (log lines, times) and propose a repair with a way back.
Repair only once the cause is clear; use stack_up/stack_rollback and .bak copies."""


@mcp.prompt(title="Update a service")
def update_service(
    stack: Annotated[str, Field(description="Stack name")],
) -> str:
    """Update a stack to new images, with a saved state and a way back."""
    return f"""Update the stack {stack}.

1. stack_status {stack} and container_logs of its services (1 h): is everything clean? Otherwise clear that up first.
2. Look at the image versions in {STACKS_DIR}/{stack}. For pinned versions read the release notes of the new
   version (breaking changes, migrations, database upgrades) and show them to the owner before a major jump.
3. Data: is the last backup recent (health)? Otherwise wait for it.
4. Change the version (keep a .bak copy), then stack_up {stack} with pull=true (build=true for own images).
5. Check the result: healthy, logs, website from outside. On problems stack_rollback {stack}.
6. Report briefly: old -> new version, anything unusual."""


# --- Resources ---

@mcp.resource("host://rules", name="rules", title="House rules", mime_type="text/markdown")
def res_rules() -> str:
    """The house rules for stacks, networks, reverse proxy, login and safety (MCP_RULES_FILE)."""
    return load_rules()


if HAS_STACKS:
    @mcp.resource("host://stacks", name="stacks", title="Stack overview (live)", mime_type="text/plain")
    async def res_stacks() -> str:
        """All compose stacks with running containers and problems, live from the host."""
        _, text = await host_text(f"{shlex.quote(STACK)} status", RO_KEY)
        return text

if HAS_AUDIT:
    @mcp.resource("host://changes", name="changes", title="Writes in the last 24 h", mime_type="text/plain")
    async def res_changes() -> str:
        """Write actions through this server in the last 24 h (from the audit log)."""
        return await audit_log(hours=24, writes_only=True, tool=None, search=None, max_entries=200)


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
    log.info("mcp-host-shell %s, write tools %s, %d tools", __version__, "on" if ENABLE_WRITE_TOOLS else "off",
             len(asyncio.run(mcp.list_tools())))
    mcp.run(
        "streamable-http",
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        stateless_http=True,
        json_response=True,
        # Host checking is done by the reverse proxy (host and path rule)
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
