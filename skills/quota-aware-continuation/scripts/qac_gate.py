#!/usr/bin/env python3
"""UserPromptSubmit hook for quota-aware-continuation (stdlib only).

Runs before a prompt reaches the model. It only looks at scheduled heartbeat
prompts that carry the TICK marker; everything else passes through untouched.
For a tick it reads the checkpoint and blocks the prompt when there is nothing
to do, so idle heartbeats cost no model usage:

  status: done                    -> block (task finished)
  status: hold                    -> block (user stopped it; waits for "continue")
  resume_after in the future      -> block (waiting for a 5-hour or weekly reset)
  in_progress, updated < lock     -> block (another run is active)
  anything else                   -> allow

Every decision is appended to <checkpoint dir>/gate.log.
Install with: python qac.py install-hook
"""
import json
import os
import re
import sys
from datetime import datetime, timezone

MARKER = "quota-aware-continuation, TICK mode"
DEFAULT_LOCK_MINUTES = 20


def parse_fields(text):
    """Fields from the header only (before the first '## ' section); the first occurrence wins,
    so a 'status:' line quoted in Done / Next action can never override the real one."""
    header = re.split(r"^##\s", text, maxsplit=1, flags=re.M)[0]
    fields = {}
    for k, v in re.findall(r"^([a-z_]+):[ \t]*(.*?)\s*$", header, re.M):
        fields.setdefault(k, v)
    return fields


def read_text(path):
    """Checkpoint text; tolerates a BOM and stray non-UTF-8 bytes instead of crashing the hook."""
    with open(path, "rb") as f:
        return f.read().decode("utf-8-sig", errors="replace")


def checkpoint_path(prompt):
    """The path after 'Checkpoint:' (rest of the line; spaces allowed; quotes/backticks stripped)."""
    m = re.search(r"Checkpoint:[ \t]*(.+)", prompt)
    if not m:
        return None
    return m.group(1).strip().strip("`\"'").strip()


def parse_time(value):
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.astimezone()


def decide(fields, now):
    """Return (allow, reason)."""
    status = fields.get("status", "")
    if status == "done":
        return False, "task is done"
    if status == "hold":
        return False, "held by the user; say 'continue' in a session to resume"
    resume_after = fields.get("resume_after", "").strip()
    if resume_after and resume_after != "none":
        try:
            if parse_time(resume_after) > now:
                return False, "waiting for usage reset until %s" % resume_after
        except ValueError:
            pass
    if status == "in_progress" and fields.get("updated"):
        try:
            lock = float(fields.get("lock_minutes") or DEFAULT_LOCK_MINUTES)
            age = (now - parse_time(fields["updated"])).total_seconds() / 60
            if age < lock:
                return False, "another run is active (updated %.0f min ago)" % age
        except ValueError:
            pass
    return True, "go"


def main():
    try:
        # Claude Code sends UTF-8. sys.stdin would decode it with the locale code page
        # (GBK on Chinese Windows) and mangle non-ASCII paths, so read the raw bytes.
        event = json.loads(sys.stdin.buffer.read().decode("utf-8-sig", errors="replace"))
    except ValueError:
        return 0
    prompt = event.get("prompt") or ""
    if MARKER not in prompt:
        return 0
    path = checkpoint_path(prompt)
    if not path or not os.path.isfile(path):
        return 0  # let the model report the missing checkpoint
    now = datetime.now(timezone.utc)
    allow, reason = decide(parse_fields(read_text(path)), now)
    try:
        with open(os.path.join(os.path.dirname(path), "gate.log"), "a", encoding="utf-8") as f:
            f.write("%s | %s | %s\n" % (now.astimezone().replace(microsecond=0).isoformat(),
                                        "allow" if allow else "block", reason))
    except OSError:
        pass
    if not allow:
        print(json.dumps({"decision": "block", "reason": "quota-aware-continuation: " + reason}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # never break the user's prompts because of the gate
        sys.exit(0)
