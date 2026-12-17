# SPDX-License-Identifier: MIT
"""Unit tests for the extended tools: blocklist, audit log, jobs, stacks, change journal, prompts, resources."""
import json
from datetime import datetime, timedelta

import pytest
from test_server import FakeSSH, load, run, text

BLOCKED = [
    "docker volume rm data",
    "docker volume prune -f",
    "docker system prune -af",
    "docker network prune",
    "docker image prune -a",
    "docker image prune --all -f",
    "cd /opt/stacks/app && docker compose down -v",
    "docker-compose down --volumes",
    "docker rm -fv test",
    "docker run -d -l traefik.enable=true nginx",
    "mkfs.ext4 /dev/sdb1",
    "dd if=/dev/zero of=/dev/nvme0n1 bs=1M",
    "iptables -F",
    "nft flush ruleset",
    "systemctl stop docker",
    "systemctl disable sshd.service",
    "systemctl stop mcp-guard.timer",
    "borg prune --keep-daily 7 /backup",
    "restic -r /r forget --keep-last 1",
    "crontab -r",
    "chmod -R 777 /etc",
    "echo key >> /root/.ssh/authorized_keys",
    "rm -rf /",
    "rm -rf /opt/stacks",
    "rm -rf /opt/stacks/app",
    "rm -r /var/lib/docker/*",
    "sudo rm -fr /etc/",
    "ls; rm -rf /srv",
]
ALLOWED = [
    "docker volume ls",
    "docker image prune -f",
    "docker compose down",
    "docker compose up -d",
    "docker rm -f test",
    "docker run --rm alpine true",
    "dd if=/dev/zero of=/tmp/file bs=1M count=1",
    "iptables -L -n",
    "systemctl restart nginx",
    "systemctl status docker",
    "borg list /backup",
    "crontab -l",
    "chmod -R 755 /opt/stacks/app/config",
    "cat /root/.ssh/authorized_keys",
    "rm -rf /opt/stacks/app/cache",
    "rm /etc/motd",
    "rm -rf /tmp/build",
    "grep -r password /etc",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_blocklist_blocks(monkeypatch, command):
    srv = load(monkeypatch)
    assert srv.check_blocklist(command), command


@pytest.mark.parametrize("command", ALLOWED)
def test_blocklist_allows(monkeypatch, command):
    srv = load(monkeypatch)
    assert srv.check_blocklist(command) is None, command


def test_blocklist_config(monkeypatch, tmp_path):
    rules = tmp_path / "rules"
    rules.write_text("# own rules\nno-reboot | \\breboot\\b | not during the day\nbroken line\nbad | ( | x\n")
    srv = load(monkeypatch, BLOCKLIST_FILE=str(rules), BLOCKLIST_DISABLE="crontab-remove",
               PROTECTED_DIRS="/data", STACKS_DIR="/srv/stacks")
    assert srv.check_blocklist("reboot").startswith("no-reboot: not during the day")
    assert srv.check_blocklist("crontab -r") is None
    assert srv.check_blocklist("rm -rf /data")
    assert srv.check_blocklist("rm -rf /srv/stacks/app")
    srv = load(monkeypatch, BLOCKLIST="false")
    assert srv.check_blocklist("docker volume prune") is None
    assert srv.path_blocked("/root/.ssh/authorized_keys") is None


def test_blocked_write_paths(monkeypatch):
    srv = load(monkeypatch, BLOCKED_WRITE_PATHS="/root/.ssh/:/srv/keys")
    assert srv.path_blocked("/root/.ssh/authorized_keys")
    assert srv.path_blocked("/srv/keys")
    assert srv.path_blocked("/srv/keys/../keys/id_ed25519")
    assert srv.path_blocked("/srv/keysx") is None
    assert srv.check_blocklist("cp x /srv/keys/known_hosts")


def test_blocked_commands_are_not_run(monkeypatch, tmp_path):
    srv = load(monkeypatch, AUDIT_DIR=str(tmp_path))
    fake = FakeSSH()
    monkeypatch.setattr(srv, "ssh", fake)
    for res in (run(srv.run_command("docker volume prune -f")), run(srv.job_start("docker system prune")),
                run(srv.write_file("/root/.ssh/authorized_keys", "x")), run(srv.edit_file("/root/.ssh/config", "a", "b"))):
        assert res.is_error and text(res).startswith("BLOCKED")
    assert fake.calls == []
    entries = srv.audit_entries(1)
    assert len(entries) == 4 and all(e["blocked"] and e["write"] for e in entries)


def test_audit_log(monkeypatch, tmp_path):
    srv = load(monkeypatch, AUDIT_DIR=str(tmp_path), AUDIT_KEEP_HOURS="48")
    monkeypatch.setattr(srv, "ssh", FakeSSH())
    run(srv.read_file("/etc/hostname"))
    run(srv.run_command("echo hi"))
    out = run(srv.audit_log(hours=1))
    assert "run_command exit=0" in out and "read_file" not in out
    out = run(srv.audit_log(hours=1, writes_only=False, tool="read_file"))
    assert "read_file exit=0" in out and "run_command" not in out
    assert "No matching entries" in run(srv.audit_log(hours=1, search="nothing-like-this"))
    assert "the last 1:" in run(srv.audit_log(hours=1, writes_only=False, max_entries=1))
    # old files are pruned, broken lines skipped
    old = tmp_path / f"{datetime.now() - timedelta(hours=60):%Y%m%d-%H}.jsonl"
    old.write_text("{}\n")
    (tmp_path / f"{datetime.now():%Y%m%d-%H}.jsonl").open("a").write("not json\n{\"time\": 1}\n")
    srv._audit_prune(force=True)
    assert not old.exists()
    assert len(srv.audit_entries(1)) == 2
    assert run(srv.res_changes()).startswith("1 entries")


def test_audit_disabled(monkeypatch, tmp_path):
    srv = load(monkeypatch, AUDIT_DIR="")
    srv.audit("x", "y", 0, 0.0)
    assert list(tmp_path.iterdir()) == []


def test_run_result_limited(monkeypatch):
    srv = load(monkeypatch, MAX_OUTPUT_CHARS="1000")
    out = "\n".join(f"line {i}" for i in range(2000)).encode()
    res = srv.run_result(0, out, b"E" * 5000, 5, 0.0)
    t = res.content[0].text
    assert res.structured_content is None
    assert t.startswith("exit_code: 0") and f"stdout {len(out)} / stderr 5000 characters" in t
    assert len(t) <= 1000 and "truncated:" in t and "--- stderr ---" in t
    assert "line 1999" in t   # the end of the output is kept


def test_every_tool_answer_is_limited(monkeypatch):
    srv = load(monkeypatch, MAX_OUTPUT_CHARS="1000")
    tools = run(srv.mcp.list_tools())
    assert all(not getattr(t, "output_schema", None) and not getattr(t, "outputSchema", None) for t in tools)
    big = "x" * 50000
    assert len(srv.limit_result(big)) <= 1000
    res = srv.limit_result(srv.txt(big))
    assert len(res.content[0].text) <= 1000 and "truncated:" in res.content[0].text


def test_read_multiple_files(monkeypatch):
    srv = load(monkeypatch)
    fake = FakeSSH()

    async def answer(remote_cmd, stdin=None, timeout=60, key=None):
        marker = remote_cmd.split("echo ", 1)[1].split(";", 1)[0]
        out = (f"{marker}\na\nb\nc\n\n{marker}rc=0\n{marker}\nhead: cannot open\n\n{marker}rc=1\n"
               f"{marker}\n\n{marker}rc=0\n")
        fake.calls.append({"cmd": remote_cmd, "key": key})
        return 0, out.encode(), b""

    monkeypatch.setattr(srv, "ssh", answer)
    out = run(srv.read_multiple_files(["/a", "/missing", "/empty"], limit=2))
    assert "===== /a =====\n     1\ta\n     2\tb\n[... cut after 2 lines" in out
    assert "===== /missing =====\nError (exit 1): head: cannot open" in out
    assert "===== /empty =====\n(empty file)" in out
    assert "PIPESTATUS[0]" in fake.calls[0]["cmd"] and fake.calls[0]["key"] == srv.RO_KEY


def test_search_and_find(monkeypatch):
    srv = load(monkeypatch, STACKS_DIR="/srv/stacks")
    fake = FakeSSH([(0, b"a:1:x\nb:2:y\nc:3:z\n", b""), (1, b"", b""), (0, b"2026-12-12 04:00  1  /srv/stacks/a/\n", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    out = run(srv.search_text("x", max_matches=2, ignore_case=True, file_glob="*.yml"))
    assert out.endswith("[... more than 2 matches; narrow the search]")
    assert "-i" in fake.calls[0]["cmd"] and "--include=*.yml" in fake.calls[0]["cmd"] and "/srv/stacks" in fake.calls[0]["cmd"]
    assert run(srv.search_text("nothing")) == "No matches."
    assert "/srv/stacks/a/" in run(srv.find_files("a"))
    assert all(c["key"] == srv.RO_KEY for c in fake.calls)


def test_container_logs(monkeypatch):
    srv = load(monkeypatch)
    fake = FakeSSH([(0, b"line\n", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert run(srv.container_logs("bad name;rm")) == "Invalid container name."
    assert run(srv.container_logs("web", since="yesterday")).startswith("Invalid 'since'")
    assert run(srv.container_logs("web-1", since="2d", filter="err|warn")) == "line\n"
    assert "--since 48h web-1" in fake.calls[0]["cmd"] and "grep -iE -- 'err|warn'" in fake.calls[0]["cmd"]


def test_health_and_stacks(monkeypatch):
    srv = load(monkeypatch, MCP_HEALTH_CMD="/h", MCP_STACK_CMD="/s")
    fake = FakeSSH([(0, b"OK all", b""), (1, b"", b"boom"), (0, b"web 1/1", b""), (0, b"Result: 0", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert run(srv.health()) == "OK all"
    assert run(srv.stack_status()) == "--- stderr ---\nboom"
    assert run(srv.stack_status("web")) == "web 1/1"
    assert run(srv.stack_check("web")) == "Result: 0"
    assert [c["key"] for c in fake.calls] == [srv.RW_KEY, srv.RO_KEY, srv.RO_KEY, srv.RW_KEY]
    assert fake.calls[0]["cmd"] == "timeout 150 /h" and fake.calls[3]["cmd"] == "/s check web"
    assert run(srv.stack_check("../x")) == "Invalid stack name."
    assert run(srv.stack_status("a b")) == "Invalid stack name."
    srv = load(monkeypatch, ENABLE_WRITE_TOOLS="false", MCP_HEALTH_CMD="/h")
    fake = FakeSSH()
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.health())
    assert fake.calls[0]["key"] == srv.RO_KEY


def job_status_answer(state="done", exit_code="0", size=5):
    return (0, f"id=x\nstate={state}\nexit={exit_code}\nduration_s=3\noutput_bytes={size}\n".encode(), b"")


def test_job_start_and_status(monkeypatch, tmp_path):
    srv = load(monkeypatch, MCP_JOBS_CMD="/j", AUDIT_DIR=str(tmp_path))
    fake = FakeSSH([(0, b"", b""), job_status_answer(), (0, b"hello", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    res = run(srv.job_start("make all", cwd="/src", timeout_minutes=2, wait_s=0))
    start = fake.calls[0]
    assert start["cmd"].startswith("/j start ") and start["cmd"].endswith(" 120 /src") and start["stdin"] == b"make all"
    job_id = start["cmd"].split()[2]
    assert srv.valid_job_id(job_id)
    assert "done, exit 0" in text(res)
    assert "--- output ---\nhello" in text(res)
    assert fake.calls[2]["cmd"] == f"/j output {job_id} 0 {srv.JOB_BYTES}"
    assert srv.audit_entries(1)[0]["job"] == job_id


def test_job_status_running_and_paging(monkeypatch):
    srv = load(monkeypatch, MCP_JOBS_CMD="/j")
    fake = FakeSSH([job_status_answer("running", "", 100), (0, b"abc", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    res = run(srv.job_status("20261212-040000-ab12", offset=10, max_bytes=3))
    t = text(res)
    assert "running" in t and "Still running" in t and "shown from byte 10" in t and "more output from byte 13" in t
    assert "exit" not in t.split("\n")[0]
    assert text(run(srv.job_status("nope"))) == "Invalid job id."
    monkeypatch.setattr(srv, "ssh", FakeSSH([(3, b"", b"job not found")]))
    res = run(srv.job_status("20261212-040000-ab12"))
    assert res.is_error and "job not found" in text(res)


def test_job_wait_polls(monkeypatch):
    srv = load(monkeypatch, MCP_JOBS_CMD="/j")
    fake = FakeSSH([job_status_answer("running"), (0, b"", b""), job_status_answer(), (0, b"ok", b"")])
    monkeypatch.setattr(srv, "ssh", fake)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(srv.asyncio, "sleep", no_sleep)
    res = run(srv.job_status("20261212-040000-ab12", wait_s=30))
    assert "done" in text(res) and len(fake.calls) == 4


def test_job_start_failure_list_kill(monkeypatch):
    srv = load(monkeypatch, MCP_JOBS_CMD="/j")
    monkeypatch.setattr(srv, "ssh", FakeSSH([(1, b"", b"systemd-run failed")]))
    res = run(srv.job_start("x"))
    assert res.is_error and "systemd-run failed" in text(res)
    fake = FakeSSH([(0, b"ID STATE", b""), (0, b"job stopped.", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert run(srv.job_list()) == "ID STATE"
    assert run(srv.job_kill("20261212-040000-ab12")) == "job stopped."
    assert run(srv.job_kill("x")) == "Invalid job id."


def test_stack_up_and_rollback(monkeypatch):
    srv = load(monkeypatch, MCP_JOBS_CMD="/j", MCP_STACK_CMD="/s")
    fake = FakeSSH([(0, b"", b""), job_status_answer(), (0, b"", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    run(srv.stack_up("web", build=True, pull=True, services=["app"], wait_s=0))
    assert fake.calls[0]["stdin"] == b"/s up web --build --pull app"
    assert text(run(srv.stack_up("web", services=["a;b"]))) == "Invalid stack or service name."
    fake = FakeSSH([(0, b"20261212-040000 files: yes", b""), (0, b"", b""), job_status_answer(), (0, b"", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert "files: yes" in text(run(srv.stack_rollback("web", list_only=True)))
    run(srv.stack_rollback("web", state="20261212-040000", wait_s=0))
    assert fake.calls[1]["stdin"] == b"/s rollback web 20261212-040000"
    assert text(run(srv.stack_rollback("web", state="latest"))) == "Invalid stack name or state."


def test_change_journal_tools(monkeypatch):
    srv = load(monkeypatch, MCP_JOURNAL_CMD="/jr", MCP_GUARD_CMD="/g")
    fake = FakeSSH([(0, b"", b""), (0, b"diff", b""), (0, b"Dry run", b""), (0, b"Undone", b"")])
    monkeypatch.setattr(srv, "ssh", fake)
    assert run(srv.changes_list(hours=5, search="nginx conf")) == "No changes in the last 5 h."
    assert fake.calls[0]["cmd"] == "/jr list 5 'nginx conf'"
    assert run(srv.change_show("abc1234")) == "diff"
    assert run(srv.change_show("xyz")) == "Invalid id."
    assert run(srv.change_undo("abc1234", dry_run=True)) == "Dry run"
    assert fake.calls[2]["cmd"] == "/jr undo abc1234 --dry-run" and "/g" not in fake.calls[2]["cmd"]
    assert run(srv.change_undo("abc1234", files=["/etc/a b"])) == "Undone"
    undo = fake.calls[3]["cmd"]
    assert "/g begin" in undo and "/jr undo abc1234 '/etc/a b'" in undo and "/jr pre" not in undo
    assert run(srv.change_undo("abc1234", files=["relative"])).startswith("Invalid id or file")
    assert run(srv.change_undo("abc1234", files=["/etc/../root/x"])).startswith("Invalid id or file")


def test_prompts_and_resources(monkeypatch, tmp_path):
    rules = tmp_path / "rules.md"
    rules.write_text("My house rules")
    srv = load(monkeypatch, MCP_RULES_FILE=str(rules), STACKS_DIR="/srv/stacks", AUDIT_DIR=str(tmp_path / "a"))
    prompts = {p.name for p in run(srv.mcp.list_prompts())}
    assert prompts == {"new_service", "investigate_outage", "update_service"}
    assert {str(r.uri) for r in run(srv.mcp.list_resources())} == {"host://rules", "host://stacks", "host://changes"}
    p = srv.new_service("wiki", image="example/wiki:1", access="public")
    assert "My house rules" in p and "/srv/stacks/wiki" in p and "example/wiki:1" in p
    assert "the service web" in srv.investigate_outage("web") and "this host in general" in srv.investigate_outage()
    assert "/srv/stacks/web" in srv.update_service("web")
    assert srv.res_rules() == "My house rules"
    monkeypatch.setattr(srv, "ssh", FakeSSH([(0, b"web 1/1", b"")]))
    assert run(srv.res_stacks()) == "web 1/1"
    srv = load(monkeypatch, MCP_RULES="inline rules")
    assert srv.load_rules() == "inline rules"
    srv = load(monkeypatch)
    assert srv.load_rules() == srv.DEFAULT_RULES


def test_prompt_through_mcp(monkeypatch):
    srv = load(monkeypatch)
    res = run(srv.mcp.get_prompt("update_service", {"stack": "web"}))
    assert "Update the stack web" in json.dumps(res.model_dump())


def test_ssh_cancel_kills_process(monkeypatch, tmp_path):
    srv = load(monkeypatch)
    fake_ssh = tmp_path / "ssh"
    fake_ssh.write_text("#!/bin/sh\nsleep 5\n")
    fake_ssh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")

    async def cancel():
        import asyncio
        task = asyncio.create_task(srv.ssh("x", key="/k"))
        await asyncio.sleep(0.3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(cancel())
