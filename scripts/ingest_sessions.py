#!/usr/bin/env python3
"""
Ingest Claude Code session transcripts into Graphiti as episodes.

Claude Code stores every session as an append-only JSONL under
~/.claude/projects/<mangled-cwd>/<session-uuid>.jsonl. A single session file is
mostly noise: tool_use / tool_result payloads, thinking blocks, hook-injected
context, slash-command wrappers and command stdout. In a real 56 MB session
only a few hundred lines are actual conversation.

This script does NOT dump raw transcripts (that would flood the graph with
grep-echoes and restatements of CLAUDE.md — exactly what the graphiti-usage
rule forbids). Instead it *condenses* each session down to its signal layer —
real user prompts + assistant prose + a one-line marker of what tools each turn
ran — and hands that to Graphiti's add_memory. Graphiti's own extraction then
pulls the decisions, incidents, root-causes and verdicts out of the prose.

What is dropped when condensing:
  - thinking blocks
  - tool_use arguments and tool_result bodies (collapsed to `[tools: ...]`)
  - isMeta messages, hook-injected <system-reminder>/<pb-chatroom-inbox> blocks
  - slash-command wrappers (<command-name>...) and <local-command-stdout>
  - sidechain (subagent) turns, unless --include-sidechains

Dedupe: every (session_id, chunk_index, body) triple is hashed and recorded in
.pb-graphiti-ingest.json next to the CWD (shared with the other ingest scripts,
namespaced per group_id). Re-runs skip already-ingested chunks. Because
transcripts are append-only, a growing session simply contributes new chunks on
the next run.

Safety: sessions modified within --settle-minutes (default 30) are skipped so a
live, still-being-written session is never half-ingested; the session named by
$CLAUDE_SESSION_ID (the current one) is always skipped.

Reference time: the first real user-prompt timestamp of the session.

Usage:
    python ingest_sessions.py \\
        --url http://localhost:8765/mcp \\
        --group-id myproject \\
        --project '-home-lucas-workspace*' \\
        [--since 2026-07-01] [--min-user-turns 2] \\
        [--dry-run] [--reingest] [--include-sidechains] \\
        [--keep-code-entities]

The --project glob matches the mangled project-dir names under
~/.claude/projects (Claude Code replaces '/' with '-'). Omit it to consider
every project. Pair one --group-id with one --project in cron so each project's
transcripts land in that project's graphiti scope; use --group-id fleet only for
host-level (~/.claude/projects/-home-lucas) sessions.
"""

from __future__ import annotations

import argparse
import datetime
import fnmatch
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable

from graphiti_client import GraphitiClient, GraphitiError

DEFAULT_TRANSCRIPT_ROOT = "~/.claude/projects"
STATE_FILE = ".pb-graphiti-ingest.json"

# Blocks that Claude Code / hooks inject into user-role messages. None of these
# are things the human typed; all are noise for a domain knowledge graph.
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
_STRIP_BLOCK_RE = re.compile(
    r"<system-reminder>.*?</system-reminder>"
    r"|<pb-chatroom-inbox>.*?</pb-chatroom-inbox>"
    r"|<local-command-stdout>.*?</local-command-stdout>"
    r"|<local-command-caveat>.*?</local-command-caveat>"
    r"|<command-name>.*?</command-name>"
    r"|<command-message>.*?</command-message>"
    r"|<command-args>.*?</command-args>"
    r"|<command-contents>.*?</command-contents>",
    re.DOTALL,
)
# A user turn that, after stripping the above, is one of these standalone
# machine markers carries no human intent — drop it entirely.
_HOOK_LINE_RE = re.compile(
    r"^\s*(system\s+SessionStart hook|UserPromptSubmit hook|PreToolUse hook"
    r"|PostToolUse hook|The following deferred tools|Caveat: The messages below)",
    re.IGNORECASE,
)


def load_state(state_path: Path) -> dict[str, list[str]]:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text())
        except json.JSONDecodeError:
            print(f"WARN: corrupt state file {state_path}, starting fresh", file=sys.stderr)
    return {}


def save_state(state_path: Path, state: dict[str, list[str]]) -> None:
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True))


def chunk_hash(session_id: str, chunk_index: int, body: str) -> str:
    h = hashlib.sha256()
    h.update(session_id.encode("utf-8"))
    h.update(str(chunk_index).encode("utf-8"))
    h.update(body.encode("utf-8"))
    return h.hexdigest()[:16]


def clean_user_text(raw: str) -> str:
    """Strip hook/command noise from a user-role string. Returns '' if nothing
    human remains."""
    txt = _ANSI_RE.sub("", raw)
    txt = _STRIP_BLOCK_RE.sub("", txt)
    txt = txt.strip()
    if not txt:
        return ""
    if _HOOK_LINE_RE.match(txt):
        return ""
    return txt


def summarize_tools(blocks: list[dict]) -> str:
    """Collapse a turn's tool_use blocks into a compact one-liner marker."""
    labels: list[str] = []
    for b in blocks:
        name = b.get("name", "tool")
        # Compress verbose MCP tool names (mcp__server__tool -> mcp:tool).
        if name.startswith("mcp__"):
            name = "mcp:" + name.rsplit("__", 1)[-1]
        inp = b.get("input", {}) if isinstance(b.get("input"), dict) else {}
        detail = ""
        if name == "Bash":
            detail = str(inp.get("description") or inp.get("command", ""))[:60]
        elif name in {"Read", "Edit", "Write", "NotebookEdit"}:
            fp = str(inp.get("file_path", ""))
            detail = os.path.basename(fp) if fp else ""
        elif name in {"Grep", "Glob"}:
            detail = str(inp.get("pattern", ""))[:40]
        elif name == "Task" or name == "Agent":
            detail = str(inp.get("description", ""))[:50]
        elif name == "Skill":
            detail = str(inp.get("skill", ""))
        labels.append(f"{name}({detail})" if detail else name)
    # Deduplicate consecutive identical labels into name×N form.
    counts = Counter(labels)
    parts = [f"{lbl}×{n}" if n > 1 else lbl for lbl, n in counts.items()]
    return "[tools: " + ", ".join(parts) + "]"


def condense_session(
    path: Path, include_sidechains: bool
) -> tuple[list[str], str | None, int]:
    """Read a session JSONL and return (turns, first_user_ts, n_user_turns).

    `turns` is an ordered list of condensed turn strings ready to be packed into
    chunks. Each turn is either 'USER: ...', 'ASSISTANT: ...' or a bare
    '[tools: ...]' marker line.
    """
    turns: list[str] = []
    first_user_ts: str | None = None
    n_user_turns = 0

    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            o = json.loads(line)
        except json.JSONDecodeError:
            continue

        typ = o.get("type")
        if typ not in ("user", "assistant"):
            continue
        if o.get("isMeta"):
            continue
        if o.get("isSidechain") and not include_sidechains:
            continue

        msg = o.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")

        if typ == "user":
            text = ""
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                # Real user text can appear as text blocks; tool_result blocks
                # are downstream noise and are dropped.
                text = "\n".join(
                    b.get("text", "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                )
            cleaned = clean_user_text(text)
            if not cleaned:
                continue
            if first_user_ts is None:
                first_user_ts = o.get("timestamp")
            n_user_turns += 1
            turns.append(f"USER: {cleaned}")

        else:  # assistant
            if not isinstance(content, list):
                continue
            texts = [
                b.get("text", "").strip()
                for b in content
                if isinstance(b, dict) and b.get("type") == "text" and b.get("text", "").strip()
            ]
            tool_blocks = [
                b for b in content if isinstance(b, dict) and b.get("type") == "tool_use"
            ]
            if texts:
                turns.append("ASSISTANT: " + "\n".join(texts))
            if tool_blocks:
                turns.append(summarize_tools(tool_blocks))

    return turns, first_user_ts, n_user_turns


def pack_chunks(turns: list[str], target_words: int) -> list[str]:
    """Pack whole turns into chunks of <= target_words each (never splits a
    turn — a long single turn becomes its own oversized chunk)."""
    chunks: list[str] = []
    buf: list[str] = []
    words = 0
    for turn in turns:
        tw = len(turn.split())
        if words + tw > target_words and buf:
            chunks.append("\n\n".join(buf))
            buf = []
            words = 0
        buf.append(turn)
        words += tw
    if buf:
        chunks.append("\n\n".join(buf))
    return chunks


def iter_sessions(root: Path, project_glob: str | None) -> Iterable[tuple[str, Path]]:
    """Yield (project_dir_name, jsonl_path) for each session transcript,
    newest (by mtime) first, so a capped run (--max-chunks / --max-sessions)
    always takes the freshest material and the backlog trickles in after."""
    found: list[tuple[float, str, Path]] = []
    for proj in root.iterdir():
        if not proj.is_dir():
            continue
        if project_glob and not fnmatch.fnmatch(proj.name, project_glob):
            continue
        for f in proj.glob("*.jsonl"):
            if f.is_file():
                found.append((f.stat().st_mtime, proj.name, f))
    for _mtime, name, f in sorted(found, key=lambda t: (t[0], t[2].name), reverse=True):
        yield name, f


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="Graphiti MCP URL (e.g. http://localhost:8765/mcp)")
    ap.add_argument("--group-id", required=True, help="Graphiti group_id (use 'fleet' or your project id)")
    ap.add_argument("--transcript-root", default=DEFAULT_TRANSCRIPT_ROOT,
                    help=f"Root of Claude Code project transcripts (default: {DEFAULT_TRANSCRIPT_ROOT})")
    ap.add_argument("--project", default=None,
                    help="Glob over mangled project-dir names under the root "
                         "(e.g. '-home-lucas-workspace*'). Omit = all projects.")
    ap.add_argument("--since", default=None,
                    help="ISO date (YYYY-MM-DD). Skip sessions last modified before this.")
    ap.add_argument("--min-user-turns", type=int, default=2,
                    help="Skip sessions with fewer than N real user prompts (default: 2)")
    ap.add_argument("--target-words", type=int, default=1200, help="Target words per chunk")
    ap.add_argument("--settle-minutes", type=int, default=30,
                    help="Skip sessions modified within the last N minutes (avoid live sessions)")
    ap.add_argument("--include-sidechains", action="store_true",
                    help="Also condense subagent (sidechain) turns. Default OFF — more noise.")
    ap.add_argument("--keep-code-entities", action="store_true",
                    help="Do NOT suppress code-structural entity extraction. Default is to "
                         "SUPPRESS (excluded_entity_types=['Component']) because session "
                         "transcripts are dense with file paths, class names and package refs "
                         "that pb-codegraph already indexes — extracting them here just floods the "
                         "domain graph. Pass this only if you specifically want them.")
    ap.add_argument("--max-sessions", type=int, default=0,
                    help="Cap sessions that contribute NEW chunks this run (0 = no cap). "
                         "Fully-ingested sessions do not count, so a capped backfill advances.")
    ap.add_argument("--max-chunks", type=int, default=0,
                    help="Cap NEW chunks submitted this run (0 = no cap). Newest sessions first; "
                         "the rest is picked up by later runs via the dedupe state.")
    ap.add_argument("--dry-run", action="store_true", help="Plan only, do not write")
    ap.add_argument("--reingest", action="store_true", help="Ignore dedupe state, re-write everything")
    ap.add_argument("--state-file", default=STATE_FILE, help=f"Dedupe state file (default: {STATE_FILE} in CWD)")
    args = ap.parse_args()

    root = Path(args.transcript_root).expanduser().resolve()
    if not root.is_dir():
        print(f"ERROR: transcript root not found: {root}", file=sys.stderr)
        return 2

    since_dt: datetime.datetime | None = None
    if args.since:
        try:
            since_dt = datetime.datetime.fromisoformat(args.since).replace(tzinfo=datetime.timezone.utc)
        except ValueError:
            print(f"ERROR: bad --since date: {args.since!r} (want YYYY-MM-DD)", file=sys.stderr)
            return 2

    now = datetime.datetime.now(tz=datetime.timezone.utc)
    settle = datetime.timedelta(minutes=args.settle_minutes)
    current_session = os.environ.get("CLAUDE_SESSION_ID", "")

    state_path = Path(args.state_file).resolve()
    state = {} if args.reingest else load_state(state_path)
    seen = set(state.get(args.group_id, []))

    plan: list[dict] = []
    skipped_live = skipped_small = skipped_old = skipped_done = 0
    sessions_considered = 0
    capped = ""

    for proj_name, f in iter_sessions(root, args.project):
        session_id = f.stem
        if session_id == current_session:
            skipped_live += 1
            continue
        mtime = datetime.datetime.fromtimestamp(f.stat().st_mtime, tz=datetime.timezone.utc)
        if now - mtime < settle:
            skipped_live += 1
            continue
        if since_dt and mtime < since_dt:
            skipped_old += 1
            continue

        turns, first_ts, n_user = condense_session(f, args.include_sidechains)
        if n_user < args.min_user_turns:
            skipped_small += 1
            continue

        chunks = pack_chunks(turns, args.target_words)
        new_chunks = []
        for idx, body in enumerate(chunks):
            h = chunk_hash(session_id, idx, body)
            if h not in seen:
                new_chunks.append((idx, body, h))
        if not new_chunks:
            skipped_done += 1
            continue
        if args.max_sessions and sessions_considered >= args.max_sessions:
            capped = f"--max-sessions {args.max_sessions}"
            break
        if args.max_chunks and len(plan) >= args.max_chunks:
            capped = f"--max-chunks {args.max_chunks}"
            break
        sessions_considered += 1

        ref_time = first_ts or mtime.isoformat()
        source_uri = f"claude-session://{proj_name}/{session_id}"
        for idx, body, h in new_chunks:
            if args.max_chunks and len(plan) >= args.max_chunks:
                capped = f"--max-chunks {args.max_chunks}"
                break
            cited_body = f"Source: {source_uri} (chunk {idx})\n\n{body}"
            # A readable, stable name: project + short session id + chunk.
            name = f"session {session_id[:8]} @ {proj_name}#{idx}"[:120]
            plan.append({
                "hash": h,
                "name": name,
                "body": cited_body,
                "source_description": source_uri,
                "reference_time": ref_time,
            })
        if capped:
            break

    print(
        f"plan: {len(plan)} chunk(s) from {sessions_considered} session(s) "
        f"-> group_id={args.group_id!r}"
    )
    print(
        f"  skipped: {skipped_live} live/settling, {skipped_small} too-small, "
        f"{skipped_old} before --since, {skipped_done} already ingested"
    )
    if capped:
        print(f"  capped by {capped}; remaining chunks go to the next run")
    if args.dry_run:
        for ep in plan[:12]:
            print(f"  - {ep['name']} ({len(ep['body'].split())} words)")
        if len(plan) > 12:
            print(f"  ... +{len(plan) - 12} more")
        return 0

    if not plan:
        print("nothing to do (all up to date)")
        return 0

    client = GraphitiClient(args.url)
    try:
        client.initialize()
    except GraphitiError as e:
        print(f"ERROR initializing MCP session: {e}", file=sys.stderr)
        return 1

    extract_instructions = (
        "This is a CONDENSED transcript of a Claude Code working session — real "
        "user prompts, assistant prose, and one-line markers of the tools each "
        "turn ran. Extract only DURABLE domain knowledge worth remembering across "
        "sessions. Capture:\n"
        "- Decisions with their rationale ('chose X over Y because Z')\n"
        "- Root causes of bugs/incidents discovered, and how they were resolved\n"
        "- Vendor / module / library verdicts ('blocked A', 'B is fine for C')\n"
        "- Client / project requirements, preferences and constraints stated\n"
        "- Runbook steps that worked: specific commands, flags, ordering\n"
        "- Scope decisions: what was explicitly included or excluded and why\n"
        "- 'Do this before that' sequencing constraints and known failure modes\n\n"
        "IGNORE and do NOT extract: exploratory dead-ends, restatements of "
        "instructions/CLAUDE.md, ephemeral task-tracking, the mechanics of which "
        "file was grepped or read, and anything that is just the assistant "
        "narrating what it is about to do. Signal is a conclusion reached, not a "
        "step taken."
    )

    extract_kwargs: dict = {"custom_extraction_instructions": extract_instructions}
    if not args.keep_code_entities:
        extract_kwargs["excluded_entity_types"] = ["Component"]
        extract_kwargs["custom_extraction_instructions"] = extract_instructions + (
            "\n\nDO NOT extract as entities: file paths, class/function/method "
            "names, NPM/Composer/pip package names, environment-variable names, "
            "shell commands, or generic infra runtimes (nginx, php-fpm, Docker) "
            "UNLESS a business decision is being made ABOUT one. Those belong in "
            "the code-graph index (pb-codegraph), not the domain graph. DO still "
            "extract key business vendors and any tool that has a VERDICT attached."
        )

    written = 0
    failed = 0
    for ep in plan:
        try:
            client.add_memory(
                group_id=args.group_id,
                name=ep["name"],
                episode_body=ep["body"],
                source="text",
                source_description=ep["source_description"],
                reference_time=ep["reference_time"],
                **extract_kwargs,
            )
            seen.add(ep["hash"])
            written += 1
            print(f"  + {ep['name']}")
            state[args.group_id] = sorted(seen)
            save_state(state_path, state)
        except GraphitiError as e:
            failed += 1
            print(f"  ! {ep['name']}: {e}", file=sys.stderr)

    print(f"\ndone: wrote {written}, failed {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
