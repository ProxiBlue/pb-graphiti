#!/usr/bin/env python3
"""
pb-graphiti consolidation hook — command-hook write path.

Replaces the former ``type: agent`` PreCompact / SessionEnd / TaskCompleted
hooks. Those agent hooks instructed the spawned agent to call the graphiti
MCP tool ``add_memory``, but agent-type hooks run in an isolated context with
NO MCP tools (a documented gap between the SDK — which supports mcpServers on
an AgentDefinition — and the CLI hooks system, which exposes no tools/mcp
field on a hook). When such a hook fired in a subagent context it looped on
the impossible instruction and burned tokens (observed ~300k during a single
plan-orchestrate, 2026-07-27).

Design (why this is a command hook, not an agent hook):
  * Judgment — "what, if anything, is worth saving" — is delegated to a
    headless ``claude -p`` invocation. A top-level claude session HAS its
    full toolset, unlike a hook-spawned agent. Here it is used purely as a
    text-in/JSON-out extractor: this script condenses the transcript and
    passes the text inline, so the headless call needs NO tools at all.
  * The WRITE is deterministic: this script POSTs each returned episode to
    Graphiti over HTTP via graphiti_client.py (the same client the
    SessionStart recall hook uses). No MCP dependency anywhere in the hook.

Recursion guard: the headless ``claude -p`` session itself fires SessionStart
/ SessionEnd hooks — SessionEnd would re-invoke THIS script and spawn another
claude, ad infinitum. Before spawning we export PB_GRAPHITI_HOOK_ACTIVE=1;
the nested fire sees it and exits immediately.

Never blocks: any error path exits 0. This runs non-interactively at session
teardown / compaction; a failure to consolidate must never wedge the session.

Detached worker (0.15.3): the hook process only reads the stdin payload,
re-execs this script as a detached child (new session, stdio off the hook's
pipes, payload passed in an env var) and exits 0 at once. The child does the
extraction + write. Reason: Claude Code's SessionEnd limit is
max(1500ms, min(largest SessionEnd timeout from SETTINGS-FILE hooks, 60s)).
Plugin hook timeouts are not counted, so with no settings-file SessionEnd hook
(the host) the in-process run was cancelled at 1.5s every time and nothing was
ever written. SessionEnd also fires on /clear and resume. PreCompact and
TaskCompleted detach too, so compaction no longer waits on the extractor.
Child output goes to ${PB_GRAPHITI_HOME:-~/.pb-graphiti}/logs/consolidate.log
(hook stdout is discarded at exit). PB_GRAPHITI_CONSOLIDATE_SYNC=1 runs the
old in-process path (debugging).

Usage (from hooks.json, exec form — shell-form with an inline
GRAPHITI_URL="${user_config.graphiti_url}" prefix is rejected by newer
claude-code CLI builds because the substituted value would be re-parsed by
a shell):
    command: python3
    args: ["${CLAUDE_PLUGIN_ROOT}/scripts/consolidate_hook.py", <event>,
           "--url", "${user_config.graphiti_url}"]

where <event> is one of: precompact | session-end | task-completed
Hook input JSON arrives on stdin.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import usage_spool  # noqa: E402  (host-tickets #20: limit pause + spool)

DRAIN_MAX = 3                     # spooled sessions caught up per successful run

DEFAULT_URL = "http://localhost:8765/mcp"
DEFAULT_MODEL = "sonnet"          # override via PB_GRAPHITI_CONSOLIDATION_MODEL
CLAUDE_TIMEOUT = 150              # seconds for the headless extraction call
TRANSCRIPT_CHAR_BUDGET = 45000    # keep the most-recent slice of the transcript

# Per-event tuning: (episode cap, source_description tag).
EVENTS = {
    "precompact":     (8, "precompact"),
    "session-end":    (8, "session-end"),
    "task-completed": (3, "task-completed"),
}


DETACHED_FLAG = "--detached-child"
PAYLOAD_ENV = "PB_GRAPHITI_DETACHED_PAYLOAD"
LOG_NAME = "consolidate.log"
LOG_MAX_BYTES = 1_000_000         # rotate to consolidate.log.1 past this

_LOG_CTX = ""


def log(msg: str) -> None:
    """One terse status line to stdout. In the hook process the runtime may
    surface it; in the detached child stdout is the consolidate log."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} [pb-graphiti consolidate{_LOG_CTX}] {msg}", flush=True)


def log_file() -> Path | None:
    """${PB_GRAPHITI_HOME:-~/.pb-graphiti}/logs/consolidate.log, created and
    rotated once past LOG_MAX_BYTES. None when the dir is not writable."""
    home = os.environ.get("PB_GRAPHITI_HOME") or str(Path.home() / ".pb-graphiti")
    path = Path(home) / "logs" / LOG_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_name(LOG_NAME + ".1"))
        return path
    except OSError:
        return None


def spawn_detached(event: str, raw_payload: str) -> tuple[int, Path | None] | None:
    """Re-exec this script as a detached child that outlives the hook.
    Returns (child pid, log path), or None when the spawn failed."""
    path = log_file()
    env = {**os.environ, PAYLOAD_ENV: raw_payload}
    try:
        out = open(path, "ab") if path else subprocess.DEVNULL
    except OSError:
        path, out = None, subprocess.DEVNULL
    try:
        child = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), event, DETACHED_FLAG],
            stdin=subprocess.DEVNULL, stdout=out, stderr=out,
            env=env, start_new_session=True, close_fds=True,
        )
    except OSError as exc:
        log(f"detach failed ({exc}); running inline")
        return None
    finally:
        if out is not subprocess.DEVNULL:
            out.close()
    return child.pid, path


def resolve_group_id(cwd: str | None) -> str:
    """DDEV_PROJECT > git toplevel basename > 'host'. Mirrors recall hook."""
    # group_ids are always lowercased — mixed-case ids fragment the graph
    env_pid = os.environ.get("DDEV_PROJECT")
    if env_pid:
        return env_pid.lower()
    if cwd:
        try:
            r = subprocess.run(
                ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
                capture_output=True, text=True, timeout=2,
            )
            top = r.stdout.strip()
            # A git repo AT $HOME (dotfiles) is the host shell, not a project.
            if r.returncode == 0 and top and Path(top) != Path.home():
                return Path(top).name.lower()
        except (subprocess.SubprocessError, FileNotFoundError):
            pass
    return "host"


HEADLESS_MIN_TOOL_USES = 5


def headless_skip(path: str) -> tuple[bool, str]:
    """(True, reason) when the transcript is a headless `claude -p` session
    that did no real work. Reads the file once; fails open (False) on any error."""
    try:
        entry = None
        tool_uses = 0
        with open(path, errors="replace") as fh:
            for line in fh:
                if entry is None and '"entrypoint"' in line:
                    try:
                        entry = json.loads(line).get("entrypoint")
                    except json.JSONDecodeError:
                        pass
                if '"tool_use"' in line:
                    tool_uses += line.count('"type": "tool_use"') + line.count('"type":"tool_use"')
        if entry != "sdk-cli":
            return False, ""
        if tool_uses >= HEADLESS_MIN_TOOL_USES:
            return False, ""
        return True, f"entrypoint=sdk-cli, tool_uses={tool_uses}<{HEADLESS_MIN_TOOL_USES}"
    except OSError:
        return False, ""


def condense_transcript(path: str) -> str:
    """Reduce a JSONL transcript to its signal layer: user prompts, assistant
    prose, and tool-call markers (names only). Drop tool results / thinking /
    hook noise. Return the most-recent TRANSCRIPT_CHAR_BUDGET characters."""
    try:
        raw = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return ""
    out: list[str] = []
    for line in raw:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        role = rec.get("role") or (rec.get("message") or {}).get("role") or rec.get("type")
        content = rec.get("content")
        if content is None:
            content = (rec.get("message") or {}).get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "text":
                    parts.append(block.get("text", ""))
                elif btype == "tool_use":
                    parts.append(f"[tool:{block.get('name', '?')}]")
                # skip tool_result, thinking, images, etc.
            text = "\n".join(p for p in parts if p)
        else:
            continue
        text = text.strip()
        if not text:
            continue
        tag = {"user": "USER", "assistant": "ASSISTANT"}.get(role, role or "MSG")
        out.append(f"### {tag}\n{text}")
    joined = "\n\n".join(out)
    if len(joined) > TRANSCRIPT_CHAR_BUDGET:
        joined = "...[earlier transcript truncated]...\n\n" + joined[-TRANSCRIPT_CHAR_BUDGET:]
    return joined


def build_prompt(event: str, cap: int, group_id: str, transcript: str,
                 task_meta: dict | None) -> str:
    task_block = ""
    if task_meta:
        task_block = (
            "\nThe completed task metadata:\n"
            f"  subject: {task_meta.get('subject') or task_meta.get('description') or '?'}\n"
        )
    return f"""You are a non-interactive consolidation extractor for the Graphiti knowledge graph. Output MACHINE-READABLE JSON ONLY — no prose, no markdown fences, no commentary.

Event: {event}. Default group_id for this context: "{group_id}".
{task_block}
From the condensed session transcript below, extract long-term facts worth remembering. Write an episode for ANY of: a decision with rationale, a non-obvious project quirk, an incident root cause, a vendor/module verdict, a client preference, a repeatable runbook step.

DO NOT write: ephemeral session state, in-progress task lists, restatements of CLAUDE.md, anything obtainable from git log/blame or current file state, or facts already surfaced in this session's SessionStart recall.

group_id rule: use "{group_id}" unless the fact is TRUE cross-project methodology (organisation-wide rule, vendor verdict that applies everywhere, tool-use convention ALL projects follow) — only then use "fleet". Do NOT silently elevate to fleet.

Cap: at most {cap} episodes. If nothing qualifies, output exactly: []

Output a JSON array. Each element:
{{"name": "<short noun phrase>", "episode_body": "<the fact + Why + How-to-apply>", "group_id": "<{group_id}|fleet>"}}

=== CONDENSED TRANSCRIPT ===
{transcript}
=== END TRANSCRIPT ==="""


def run_claude(prompt: str) -> tuple[str, str]:
    """Headless extraction. Recursion-guarded so the nested session's own
    hooks cannot re-invoke this script. Returns (status, text): status is
    ok | limited | error. On a non-zero exit the CLI often puts its message
    on STDOUT (the usage-limit line does), so both streams are checked."""
    model = os.environ.get("PB_GRAPHITI_CONSOLIDATION_MODEL", DEFAULT_MODEL)
    env = {**os.environ, "PB_GRAPHITI_HOOK_ACTIVE": "1"}
    try:
        r = subprocess.run(
            ["claude", "-p", prompt, "--model", model],
            capture_output=True, text=True, timeout=CLAUDE_TIMEOUT, env=env,
        )
    except FileNotFoundError:
        return "error", "claude binary not on PATH"
    except subprocess.TimeoutExpired:
        return "error", "extraction timed out"
    if r.returncode != 0:
        msg = " | ".join(x for x in (r.stderr.strip(), r.stdout.strip()) if x)
        if usage_spool.is_limit_text(msg):
            return "limited", msg[:200]
        return "error", f"claude exited {r.returncode}: {msg[:200]}"
    return "ok", r.stdout.strip()


def parse_episodes(text: str) -> list[dict]:
    """Pull the first JSON array out of the model output and validate it."""
    if not text:
        return []
    m = re.search(r"\[.*\]", text, re.DOTALL)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    good: list[dict] = []
    for e in data:
        if isinstance(e, dict) and e.get("name") and e.get("episode_body"):
            good.append(e)
    return good


def main(event: str, detached: bool = False) -> int:
    global _LOG_CTX
    # --- recursion guard: a nested headless claude must not re-consolidate ---
    if os.environ.get("PB_GRAPHITI_HOOK_ACTIVE"):
        return 0

    if event not in EVENTS:
        log(f"unknown event {event!r}")
        return 0

    if detached:
        # Pop it so the nested `claude -p` does not inherit the payload.
        raw = os.environ.pop(PAYLOAD_ENV, "")
    else:
        try:
            raw = sys.stdin.read()
        except (OSError, ValueError):
            raw = ""
        if not os.environ.get("PB_GRAPHITI_CONSOLIDATE_SYNC"):
            spawned = spawn_detached(event, raw)
            if spawned:
                pid, path = spawned
                log(f"{event}: detached worker pid {pid}; log {path or 'discarded'}")
                return 0
            # spawn failed: fall through and run inline (old behaviour)

    if detached:
        # Pop it so the nested `claude -p` does not inherit the payload.
        raw = os.environ.pop(PAYLOAD_ENV, "")
    else:
        try:
            raw = sys.stdin.read()
        except (OSError, ValueError):
            raw = ""
        if not os.environ.get("PB_GRAPHITI_CONSOLIDATE_SYNC"):
            spawned = spawn_detached(event, raw)
            if spawned:
                pid, path = spawned
                log(f"{event}: detached worker pid {pid}; log {path or 'discarded'}")
                return 0
            # spawn failed: fall through and run inline (old behaviour)

    try:
        payload = json.loads(raw or "{}")
    except (json.JSONDecodeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}

    _LOG_CTX = f" {event} {str(payload.get('session_id', 'unknown'))[:8]} pid {os.getpid()}"
    if detached:
        log(f"start (reason={payload.get('reason', '-')})")

    # --- usage limit (host-tickets #20) ---------------------------------------
    # While the account is paused, do not call claude at all: spool and leave.
    resets = usage_spool.paused()
    if resets:
        defer(event, payload, f"flag until {fmt_ts(resets)}")
        return 0

    status = consolidate(event, payload)
    if status == "limited":
        return 0
    if status in ("written", "empty"):
        drain()
    return 0


def fmt_ts(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def defer(event: str, payload: dict, why: str) -> None:
    if not payload.get("transcript_path"):
        log(f"deferred (limit) {why}; no transcript, nothing spooled")
        return
    p = usage_spool.spool(event, payload)
    log(f"deferred (limit) {why}; spooled {p.name if p else 'FAILED'}")


def drain() -> None:
    """Catch up sessions spooled while the account was limited. Runs only
    after an extraction succeeded, i.e. the limit has cleared."""
    global _LOG_CTX
    items = usage_spool.pending()
    if not items:
        return
    ctx, done = _LOG_CTX, 0
    for path, item in items[:DRAIN_MAX]:
        ev, payload = item.get("event"), item.get("payload") or {}
        if ev not in EVENTS:
            path.unlink(missing_ok=True)
            continue
        _LOG_CTX = f" {ev} {str(payload.get('session_id', 'unknown'))[:8]} pid {os.getpid()} drain"
        status = consolidate(ev, payload, spooled=True)
        if status == "limited":
            break                     # flag set again; file stays for next time
        path.unlink(missing_ok=True)
        done += 1
    _LOG_CTX = ctx
    left = len(items) - done
    log(f"drained {done} spooled session(s); {left} left")


def consolidate(event: str, payload: dict, spooled: bool = False) -> str:
    """Extract + write one session. Returns written | empty | limited |
    error | skipped. On limited the payload is spooled (unless it already is)
    and the pause flag is set."""
    cap, tag = EVENTS[event]
    transcript_path = payload.get("transcript_path")
    session_id = payload.get("session_id", "unknown")
    _LOG_CTX = f" {event} {str(session_id)[:8]} pid {os.getpid()}"
    if detached:
        log(f"start (reason={payload.get('reason', '-')})")
    cwd = payload.get("cwd") or os.getcwd()
    task_meta = payload.get("task") if event == "task-completed" else None

    if not transcript_path or not Path(transcript_path).is_file():
        log("no transcript available; nothing to consolidate")
        return "skipped"

    # --- headless-session gate (2026-09-26) ------------------------------------
    # Every `claude -p` run (chatroom cron ticks, scheduled extractors) is a
    # session and fires SessionEnd. Over 26 Aug–26 Sep 2026 that was 1,767
    # sonnet extraction calls on pps+lcd, nearly all against one-prompt tick
    # sessions whose reply was "SKIP". Skip sessions whose transcript declares
    # entrypoint sdk-cli unless they actually did work (>= HEADLESS_MIN_TOOL_USES
    # tool calls) or the operator forces it via PB_GRAPHITI_CONSOLIDATE_HEADLESS=1.
    if not os.environ.get("PB_GRAPHITI_CONSOLIDATE_HEADLESS"):
        skip, why = headless_skip(transcript_path)
        if skip:
            log(f"skipping headless session ({why})")
            return "skipped"

    transcript = condense_transcript(transcript_path)
    if not transcript:
        log("transcript empty after condense")
        return "skipped"

    group_id = resolve_group_id(cwd)
    prompt = build_prompt(event, cap, group_id, transcript, task_meta)
    status, text = run_claude(prompt)
    if status == "limited":
        resets = usage_spool.mark_limited(text)
        if spooled:
            log(f"deferred (limit) until {fmt_ts(resets)}; stays spooled")
        else:
            defer(event, payload, f"until {fmt_ts(resets)}: {text[:80]}")
        return "limited"
    if status == "error":
        log(f"extraction failed ({text})")
        return "error"
    episodes = parse_episodes(text)

    if not episodes:
        log("nothing worth saving")
        return "empty"

    # --- deterministic write over HTTP -----------------------------------
    try:
        from graphiti_client import GraphitiClient, GraphitiError
    except ImportError:
        log("graphiti_client import failed; cannot write")
        return "error"

    url = os.environ.get("GRAPHITI_URL", DEFAULT_URL)
    client = GraphitiClient(url)
    try:
        client.initialize()  # opens the MCP session (captures Mcp-Session-Id)
    except GraphitiError as exc:
        log(f"graphiti unreachable ({exc}); {len(episodes)} episode(s) dropped")
        return "error"
    now_iso = datetime.now(timezone.utc).isoformat()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if event == "task-completed" and task_meta:
        task_id = task_meta.get("id", "?")
        src = f"claude-code-session://{session_id} [{tag} {task_id} {today}]"
    else:
        src = f"claude-code-session://{session_id} [{tag} {today}]"

    written = 0
    groups: set[str] = set()
    for e in episodes[:cap]:
        # The extractor may only route to THIS context's group or 'fleet'.
        # Anything else (a hallucinated / wrong project id) is coerced back to
        # the deterministically-resolved group to prevent cross-project leakage.
        gid = e.get("group_id")
        if gid not in (group_id, "fleet"):
            gid = group_id
        try:
            client.add_memory(
                group_id=gid,
                name=str(e["name"])[:200],
                episode_body=str(e["episode_body"]),
                source="text",
                source_description=src,
                reference_time=now_iso,
            )
            written += 1
            groups.add(gid)
        except GraphitiError as exc:
            log(f"write failed for {e.get('name')!r}: {exc}")

    if written:
        log(f"consolidated {written} episode(s) to {', '.join(sorted(groups))}")
    else:
        log("extraction produced episodes but all writes failed")
        return "error"
    return "written"


if __name__ == "__main__":
    ev = sys.argv[1] if len(sys.argv) > 1 else ""
    # Optional "--url VALUE" (exec-form hooks.json passes it as a plain argv
    # pair instead of a shell-interpolated GRAPHITI_URL env assignment).
    if "--url" in sys.argv:
        i = sys.argv.index("--url")
        if i + 1 < len(sys.argv) and sys.argv[i + 1]:
            os.environ["GRAPHITI_URL"] = sys.argv[i + 1]
    try:
        sys.exit(main(ev, detached=DETACHED_FLAG in sys.argv[2:]))
    except Exception as exc:  # never wedge the session
        log(f"unexpected error: {exc}")
        sys.exit(0)
