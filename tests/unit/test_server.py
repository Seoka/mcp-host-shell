# SPDX-License-Identifier: MIT
"""Unit tests for server/server.py. SSH is replaced by a fake that records every call."""
import asyncio
import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "server"))


def load(monkeypatch, **env):
    for key in ("ENABLE_WRITE_TOOLS", "MCP_GUARD_CMD", "SHELL_PRELUDE", "MAX_OUTPUT_CHARS",
                "MCP_INSTRUCTIONS", "MCP_INSTRUCTIONS_FILE", "MCP_RULES", "MCP_RULES_FILE",
                "MCP_JOBS_CMD", "MCP_STACK_CMD", "MCP_HEALTH_CMD", "MCP_JOURNAL_CMD", "STACKS_DIR",
                "BLOCKLIST", "BLOCKLIST_DISABLE", "BLOCKLIST_FILE", "BLOCKED_WRITE_PATHS", "PROTECTED_DIRS",
                "PROTECTED_PARENTS", "AUDIT_KEEP_HOURS"):
        monkeypatch.delenv(key, raising=False)
    env.setdefault("AUDIT_DIR", "")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    sys.modules.pop("server", None)
    return importlib.import_module("server")


class FakeSSH:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    async def __call__(self, remote_cmd, stdin=None, timeout=60, key=None):
        self.calls.append({"cmd": remote_cmd, "stdin": stdin, "timeout": timeout, "key": key})
        return self.results.pop(0) if self.results else (0, b"", b"")


def run(coro):
    return asyncio.run(coro)


def text(result):
    return result if isinstance(result, str) else result.content[0].text


def tool_names(srv):
    return sorted(t.name for t in run(srv.mcp.list_tools()))


def test_version_matches_file(monkeypatch):
    srv = load(monkeypatch)
    assert srv.__version__ == (ROOT / "VERSION").read_text().strip()


ALL_TOOLS = ["audit_log", "change_show", "change_undo", "changes_list", "container_logs", "edit_file", "find_files",
             "health", "job_kill", "job_list", "job_start", "job_status", "list_dir", "read_file", "read_multiple_files",
             "run_command", "run_ro", "search_text", "stack_check", "stack_rollback", "stack_status", "stack_up",
             "write_file"]
READ_ONLY_TOOLS = ["container_logs", "find_files", "list_dir", "read_file", "read_multiple_files", "run_ro", "search_text"]


def test_all_tools_by_default(monkeypatch, tmp_path):
    srv = load(monkeypatch, AUDIT_DIR=str(tmp_path))
    assert tool_names(srv) == ALL_TOOLS


def test_read_only_mode_has_no_write_tools(monkeypatch):
    srv = load(monkeypatch, ENABLE_WRITE_TOOLS="false", MCP_STACK_CMD="", MCP_HEALTH_CMD="")
    assert tool_names(srv) == READ_ONLY_TOOLS
    srv = load(monkeypatch, ENABLE_WRITE_TOOLS="false")
    assert tool_names(srv) == sorted(READ_ONLY_TOOLS + ["health", "stack_status"])


def test_host_tools_can_be_switched_off(monkeypatch):
    srv = load(monkeypatch, MCP_JOBS_CMD="", MCP_STACK_CMD="", MCP_HEALTH_CMD="", MCP_JOURNAL_CMD="")
    assert tool_names(srv) == sorted(READ_ONLY_TOOLS + ["edit_file", "run_command", "write_file"])
    srv = load(monkeypatch, MCP_JOBS_CMD="")
    names = tool_names(srv)
    assert "job_start" not in names and "stack_up" not in names and "stack_check" in names


@pytest.mark.parametrize("value,expected", [("1", True), ("yes", True), ("ON", True), ("0", False),
                                            ("no", False), ("", True)])
def test_env_bool(monkeypatch, value, expected):
    srv = load(monkeypatch)
    monkeypatch.setenv("X_TEST_BOOL", value)
    assert srv.env_bool("X_TEST_BOOL", True) is expected


def test_annotations(monkeypatch):
    srv = load(monkeypatch)
    tools = {t.name: t for t in run(srv.mcp.list_tools())}
    for name in READ_ONLY_TOOLS + ["health", "stack_status", "stack_check", "job_status", "job_list", "changes_list", "change_show"]:
        assert tools[name].annotations.read_only_hint is True, name
    for name in ("run_command", "write_file", "edit_file", "job_start", "job_kill", "stack_up", "stack_rollback", "change_undo"):
        assert tools[name].annotations.destructive_hint is True, name


def test_read_tools_use_ro_key_and_write_tools_rw_key(monkeypatch):
    srv = load(monkeypatch)
    fake = FakeSSH()
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.read_file("/etc/hostname"))
    run(srv.list_dir("/etc"))
    run(srv.run_ro("uptime"))
    assert [c["key"] for c in fake.calls] == [srv.RO_KEY] * 3
    fake.calls.clear()
    run(srv.run_command("uptime"))
    run(srv.write_file("/tmp/x", "data"))
    assert [c["key"] for c in fake.calls] == [srv.RW_KEY] * 2


def test_write_tools_are_guarded(monkeypatch):
    srv = load(monkeypatch, MCP_GUARD_CMD="/opt/guard", MCP_JOURNAL_CMD="/opt/journal")
    fake = FakeSSH()
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.run_command("touch /x"))
    run(srv.write_file("/tmp/x", "data"))
    for call in fake.calls:
        assert call["cmd"].startswith("__G=$(/opt/guard begin ")
        assert "/opt/guard end" in call["cmd"]
        assert "/opt/journal pre" in call["cmd"] and "/opt/journal post" in call["cmd"]
    assert "post run_command 'cwd=/root touch /x'" in fake.calls[0]["cmd"]
    assert fake.calls[1]["stdin"] == b"data"


def test_guard_can_be_disabled(monkeypatch):
    srv = load(monkeypatch, MCP_GUARD_CMD="", MCP_JOURNAL_CMD="")
    assert srv.guarded("ls", "tool", "label", 10) == "ls"
    srv = load(monkeypatch, MCP_GUARD_CMD="/g", MCP_JOURNAL_CMD="/j")
    assert "/j" not in srv.guarded("ls", "tool", "label", 10, journal=False)


def test_read_tools_are_not_guarded(monkeypatch):
    srv = load(monkeypatch, MCP_GUARD_CMD="/opt/guard")
    fake = FakeSSH()
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.run_ro("ls"))
    assert "/opt/guard" not in fake.calls[0]["cmd"]


def test_shell_command_quotes_cwd_and_prelude(monkeypatch):
    srv = load(monkeypatch, SHELL_PRELUDE="")
    cmd = srv.shell_command("echo hi", "/tmp/a b", 7)
    assert cmd.startswith("timeout --kill-after=5 7 bash -lc ")
    assert "'/tmp/a b'" in cmd or "/tmp/a b" in cmd
    assert "grep -E" not in cmd
    srv = load(monkeypatch)
    assert "~/.bashrc" in srv.shell_command("echo hi", "/", 7)


def test_format_read_paging(monkeypatch):
    srv = load(monkeypatch)
    text = "\n".join(f"line{i}" for i in range(1, 11))
    out = srv.format_read(0, text, "", 3, 2)
    assert out.splitlines()[0] == "     3\tline3"
    assert "lines 3-4 of 10" in out
    assert srv.format_read(0, "", "", 1, 10) == "(empty file)"
    assert srv.format_read(1, "", "no such file", 1, 10) == "Error (exit 1): no such file"


def test_format_run_and_truncate(monkeypatch):
    srv = load(monkeypatch, MAX_OUTPUT_CHARS="1000")
    out = srv.format_run(124, b"x" * 5000, b"err", 5)
    assert "exit_code: 124" in out and "(timeout after 5s - use job_start" in out
    assert "truncated:" in out and "of 5000 characters left out" in out and len(out) <= 1000
    assert "--- stderr ---\nerr" in out
    big = "\n".join(f"l{i}" for i in range(3000))
    read = srv.format_read(0, big, "", 1, 2000)
    assert len(read) <= 1000 and "continue with offset=" in read


def test_edit_file(monkeypatch):
    srv = load(monkeypatch, MCP_GUARD_CMD="")
    fake = FakeSSH([(0, b"a b a", b""), (0, b"", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    res = run(srv.edit_file("/f", "a", "c"))
    assert res.is_error and text(res).startswith("Aborted: old_string occurs 2 times")
    fake = FakeSSH([(0, b"a b a", b""), (0, b"", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert text(run(srv.edit_file("/f", "a", "c", replace_all=True))) == "2 replacement(s) in /f."
    assert fake.calls[1]["stdin"] == b"c b c"
    assert fake.calls[0]["key"] == srv.RW_KEY


def test_edit_file_guard_label(monkeypatch):
    srv = load(monkeypatch, MCP_GUARD_CMD="/opt/guard")
    fake = FakeSSH([(0, b"abc", b""), (0, b"", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.edit_file("/f", "b", "x"))
    assert "begin 60 'edit_file /f'" in fake.calls[1]["cmd"]


def test_edit_file_not_found(monkeypatch):
    srv = load(monkeypatch)
    monkeypatch.setattr(srv, "ssh", FakeSSH([(0, b"abc", b"")]))
    assert text(run(srv.edit_file("/f", "zzz", "c"))) == "Aborted: old_string occurs 0 times."


def test_instructions_from_file(monkeypatch, tmp_path):
    f = tmp_path / "i.md"
    f.write_text("Host notes")
    srv = load(monkeypatch, MCP_INSTRUCTIONS_FILE=str(f))
    assert srv.load_instructions() == "Host notes"
    srv = load(monkeypatch, MCP_INSTRUCTIONS="inline")
    assert srv.load_instructions() == "inline"
    srv = load(monkeypatch, MCP_INSTRUCTIONS_FILE=str(tmp_path / "missing"))
    assert srv.load_instructions() == srv.DEFAULT_INSTRUCTIONS


def test_guard_health(monkeypatch):
    srv = load(monkeypatch)
    monkeypatch.setattr(srv, "ssh", FakeSSH([(0, b"", b"")]))
    assert run(srv.guard_health(None)).body == b"ok"
    monkeypatch.setattr(srv, "ssh", FakeSSH([(255, b"", b"")]))
    res = run(srv.guard_health(None))
    assert res.status_code == 503


def test_ssh_timeout_and_args(monkeypatch, tmp_path):
    srv = load(monkeypatch)
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nfor a in \"$@\"; do echo \"$a\"; done\n[ \"$SLEEP\" ] && sleep 5\nexit 0\n")
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    code, out, _ = run(srv.ssh("echo hi", key="/k"))
    args = out.decode().splitlines()
    assert code == 0
    assert args[args.index("-i") + 1] == "/k"
    assert "StrictHostKeyChecking=yes" in args and "BatchMode=yes" in args
    assert args[-2:] == [srv.SSH_TARGET, "echo hi"]
    monkeypatch.setenv("SLEEP", "1")
    code, _, err = run(srv.ssh("x", timeout=0.5, key="/k"))
    assert code == 124 and b"Timeout" in err
