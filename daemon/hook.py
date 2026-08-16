#!/usr/bin/env python3
"""Claude Code hook -> Clawdmeter active-session counter.

Reads a hook payload from stdin and maintains the set of currently
"responding" session IDs in /tmp/clawdmeter-active.json. The daemon
reads this file each poll and forwards the count to the device.

Wired up in ~/.claude/settings.json under three events:
- UserPromptSubmit: the user just sent a prompt -> session is responding
- Stop:             Claude finished the turn       -> session is idle
- SessionEnd:       the session was closed         -> session is gone

Failure is silent — a broken hook must never block Claude Code.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

STATE_PATH = Path("/tmp/clawdmeter-active.json")

# How long a session may go WITHOUT any heartbeat event before it's treated as
# dead and dropped. With PreToolUse/PostToolUse heartbeats (below), a live turn
# refreshes constantly — so this only needs to cover the largest plausible gap
# between events inside one active turn (a single long tool call, or a long
# tool-less generation). 300s avoids flicker yet reaps a crashed session in ~5
# min instead of 10.  ← the tuning knob; shorter = snappier ghost-reaping.
STALE_AFTER_S = 300

# ── Event policy: what counts as "actively responding"? ──────────────────────
# REFRESH events stamp a session alive-now (heartbeat); RETIRE events remove it.
# Heartbeats turn "active" from a fragile single-Stop assumption into a liveness
# probe: lose the Stop (crash/kill) and the session simply ages out.
REFRESH_EVENTS = {"UserPromptSubmit", "PreToolUse", "PostToolUse"}
RETIRE_EVENTS = {"Stop", "SessionEnd"}


def _load() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sessions": {}}


def _save_atomic(state: dict) -> None:
    # Write to a temp file in /tmp and atomically rename. Avoids torn writes
    # if two hooks fire concurrently (each rename is atomic on the same fs).
    fd, tmp = tempfile.mkstemp(prefix=".clawdmeter-active.", dir="/tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(state, f)
        os.replace(tmp, STATE_PATH)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _gc(state: dict, now: float) -> None:
    state["sessions"] = {
        sid: ts for sid, ts in state["sessions"].items()
        if now - ts < STALE_AFTER_S
    }


def main() -> None:
    try:
        evt = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    name = evt.get("hook_event_name", "")
    sid = evt.get("session_id", "")
    if not sid:
        sys.exit(0)

    now = time.time()
    state = _load()
    _gc(state, now)

    if name in REFRESH_EVENTS:
        state["sessions"][sid] = now
    elif name in RETIRE_EVENTS:
        state["sessions"].pop(sid, None)
    else:
        sys.exit(0)

    try:
        _save_atomic(state)
    except OSError:
        pass

    sys.exit(0)


if __name__ == "__main__":
    main()
