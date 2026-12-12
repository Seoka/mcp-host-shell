#!/bin/bash
# SPDX-License-Identifier: MIT
# mcp-jobs with a fake systemd-run that runs the job right away and a fake systemctl.
# shellcheck source=tests/shell/lib.sh
. "$(dirname "$0")/lib.sh"

mkdir -p "$WORK/bin" "$WORK/jobs"
cat > "$WORK/bin/systemd-run" <<'X'
#!/bin/bash
# last argument pair is "/bin/bash <run.sh>"; StandardOutput=append:<file>
out=""
for a in "$@"; do case "$a" in StandardOutput=append:*) out=${a#StandardOutput=append:} ;; esac; done
script=${*: -1}
bash "$script" >> "$out" 2>&1
X
cat > "$WORK/bin/systemctl" <<'X'
#!/bin/bash
exit 3
X
cat > "$WORK/bin/fake-guard" <<X
#!/bin/bash
echo "guard \$*" >> "$WORK/guard.calls"; [ "\$1" = begin ] && echo G1; exit 0
X
cat > "$WORK/bin/fake-journal" <<X
#!/bin/bash
echo "journal \$*" >> "$WORK/journal.calls"
X
chmod +x "$WORK"/bin/*
cat > "$WORK/conf" <<X
JOBS_DIR=$WORK/jobs
GUARD_CMD=$WORK/bin/fake-guard
JOURNAL_CMD=$WORK/bin/fake-journal
SOURCE_BASHRC_EXPORTS=0
X
export PATH="$WORK/bin:$PATH" MCP_JOBS_CONF="$WORK/conf"
J="$ROOT/host/mcp-jobs"
ID=20261212-040000-ab12

out=$("$J" start bad-id 10 / </dev/null 2>&1) && rc=0 || rc=$?
check "invalid id refused" [ "$rc" = 2 ]
check "invalid id message" contains "$out" "invalid job id"

out=$(printf 'echo hello; echo oops >&2; exit 3' | "$J" start "$ID" 30 "$WORK")
check "start prints the id" [ "$out" = "$ID" ]
st=$("$J" status "$ID")
check "state done" contains "$st" "state=done"
check "exit code kept" contains "$st" "exit=3"
check "output size" contains "$st" "output_bytes="
out=$("$J" output "$ID" 0 1000)
check "stdout in output" contains "$out" "hello"
check "stderr in output" contains "$out" "oops"
check "output from offset" [ "$("$J" output "$ID" 0 3)" = "hel" ]
check "negative offset = tail" contains "$("$J" output "$ID" -5 100)" "oops"
check "registered with mcp-guard" grep -q "guard begin 30 job $ID: echo hello" "$WORK/guard.calls"
check "guard end" grep -q "guard end G1" "$WORK/guard.calls"
check "journal pre and post" bash -c "grep -q 'journal pre' '$WORK/journal.calls' && grep -q 'journal post job job $ID' '$WORK/journal.calls'"
check "list shows the job" contains "$("$J" list)" "$ID"
check "kill of a finished job" contains "$("$J" kill "$ID")" "is not running"
out=$("$J" status 20261212-040000-zz99 2>&1) && rc=0 || rc=$?
check "unknown job -> exit 3" [ "$rc" = 3 ]

# timeout
ID2=20261212-040001-cd34
printf 'sleep 5' | "$J" start "$ID2" 1 "$WORK" >/dev/null
check "timeout exit 124" contains "$("$J" status "$ID2")" "exit=124"
check "timeout noted" contains "$("$J" output "$ID2" 0 1000)" "timeout after 1 s"

# prune: old finished jobs go, KEEP_HOURS=0 in the config
echo "KEEP_HOURS=0" >> "$WORK/conf"
touch -d '2 hours ago' "$WORK/jobs/$ID"/* 
"$J" prune
check "old job pruned" [ ! -d "$WORK/jobs/$ID" ]
finish
