#!/usr/bin/env python3
"""
Ingest pb-chatroom threads into Graphiti. One episode per qualifying thread.

Unlike ingest_tickets.py / ingest_email.py this is NOT single-group-id per
run — chatroom threads span the whole fleet (host + every container), so
group_id is resolved PER THREAD from thread metadata, not passed on the CLI.

Runs on the HOST only (chatroom REST server binds 127.0.0.1) — one sweep
covers every project, instead of N containers each re-ingesting the same
shared threads.

Selection:
  - status == "acked" only (an open/unanswered thread isn't "done" yet)
  - subject doesn't match a default noise-exclusion list (digests,
    reminders, status checks, routine tooling-release summaries, probes)
  - hash-based dedup against a state file (same convention as ingest_tickets)

No LLM call happens in this script — Graphiti's own backend does entity/fact
extraction server-side when add_memory is called (same as every other
ingest_*.py here). Relevance and scope are both decided by plain, auditable
rules below, per the fleet's graphiti-usage rule that non-interactive
ingestion must resolve scope deterministically, not by asking or guessing.

Scope resolution (in order):
  1. Zero non-host/host-auto participants involved -> scope "host"
  2. Exactly one container-<project> participant, and the subject/body does
     NOT carry a fleet-wide signal -> that project's group id (bare id, e.g.
     "pdftovec"; worktree ticket containers like pvcpipesupplies-380 fold into
     "pvcpipesupplies"). 0.16.0 fix: this used to return the literal label
     "project=<id>", which graphiti-mcp rejects, so every single-project thread
     was dropped while the dedupe state marked it done.
  3. More than one distinct project participant, OR a fleet-wide signal
     phrase in subject/body -> scope "fleet"
  4. Anything else (shouldn't happen given 1-3 are exhaustive) -> "host"
     (safe fallback — never guess into a project's own graph)

Usage:
    python ingest_chatroom.py \\
        --url http://localhost:8765/mcp \\
        --chatroom-url http://127.0.0.1:7476 \\
        --participant host \\
        [--priority-file /path/to/queue.txt] \\
        [--exclude-subject 'extra pattern'] \\
        [--include-code-entities] \\
        [--dry-run] [--reingest]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from graphiti_client import GraphitiClient, GraphitiError

STATE_FILE = ".pb-graphiti-chatroom-ingest.json"
MAX_EPISODE_CHARS = 60000

# Subject substrings (case-insensitive) that mark a thread as routine noise,
# skipped by default even if acked. A thread that genuinely contains a
# decision inside one of these gets caught by whoever files it under a
# clearer subject next time — this list trades a rare miss for not flooding
# the graph with digests.
DEFAULT_NOISE_PATTERNS = [
    "morning digest",
    "bank reconciliation reminder",
    "status check",
    "fleet drift",
    "reminder:",
    "probe",
    " released — tooling impact summary",
    "pin re-eval due",
]

# Phrases that promote a single-project thread to fleet scope even when only
# one container participated — catches "found here, worth telling everyone"
# findings before they've actually been ported to a second project yet.
FLEET_SIGNAL_RE = re.compile(
    r"fleet[- ]wide|fleet finding|fleet suggestion|ported (the )?(fix|change|pattern)|"
    r"applied fleet-wide|recommend.{0,20}fleet",
    re.IGNORECASE,
)

CONTAINER_RE = re.compile(r"^container-(.+)$")


def load_state(state_path: Path) -> dict[str, list[str]]:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text())
        except json.JSONDecodeError:
            print(f"WARN: corrupt state file {state_path}, starting fresh", file=sys.stderr)
    return {}


def save_state(state_path: Path, state: dict[str, list[str]]) -> None:
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True))


def chatroom_get(base_url: str, path: str, participant: str) -> Any:
    req = urllib.request.Request(
        f"{base_url}{path}",
        headers={"X-PB-Chatroom-Participant": participant},
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def is_noise_subject(subject: str, extra_patterns: list[str]) -> bool:
    s = subject.lower()
    return any(p.lower() in s for p in DEFAULT_NOISE_PATTERNS + extra_patterns)


def project_group(pid: str) -> str:
    """container-<pid> -> graphiti group id: lowercase, worktree-per-ticket suffix
    (-<digits>) dropped so ticket worktrees share the project graph, pps alias."""
    pid = re.sub(r"-\d+$", "", pid.lower())
    return {"pps": "pvcpipesupplies"}.get(pid, pid)


def resolve_scope(thread: dict) -> str:
    """Return 'host', 'fleet' or a project group id. See module docstring."""
    participants: set[str] = set()
    participants.add(thread.get("created_by", ""))
    participants.update(thread.get("recipients", []) or [])
    for m in thread.get("messages", []):
        participants.add(m.get("from_participant", ""))
        participants.add(m.get("to_participant", ""))

    projects: set[str] = set()
    for p in participants:
        if p in ("host", "host-auto", ""):
            continue
        m = CONTAINER_RE.match(p)
        if m:
            # Fleet convention: container ids are already lowercased project
            # ids (feedback_graphiti_lowercase_group_ids.md) — no alias
            # table needed.
            projects.add(project_group(m.group(1)))

    haystack = thread.get("subject", "") + " " + " ".join(
        m.get("body", "") for m in thread.get("messages", [])
    )
    fleet_signal = bool(FLEET_SIGNAL_RE.search(haystack))

    if not projects:
        return "host"
    if len(projects) == 1 and not fleet_signal:
        return next(iter(projects))
    return "fleet"


def build_episode_body(thread: dict) -> str:
    lines: list[str] = []
    lines.append(f"Chatroom thread: {thread.get('subject', '(no subject)')}")
    lines.append(f"Status: {thread.get('status', '?')}")
    lines.append(f"Created by: {thread.get('created_by', '?')}  Recipients: {', '.join(thread.get('recipients', []) or [])}")
    lines.append("")
    lines.append("## Messages")
    for m in thread.get("messages", []):
        when = (m.get("created_at") or "").split("T", 1)[0]
        lines.append(
            f"\n### {m.get('from_participant', '?')} -> {m.get('to_participant', '?')} "
            f"· {m.get('kind', 'message')} · {when}"
        )
        lines.append((m.get("body") or "").strip())

    body_text = "\n".join(lines).strip()
    if len(body_text) > MAX_EPISODE_CHARS:
        body_text = body_text[:MAX_EPISODE_CHARS] + f"\n\n[... truncated to {MAX_EPISODE_CHARS} chars from {len(body_text)} total ...]"
    return body_text


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="Graphiti MCP URL")
    ap.add_argument("--chatroom-url", default="http://127.0.0.1:7476")
    ap.add_argument("--participant", default="host", help="X-PB-Chatroom-Participant header value")
    ap.add_argument("--priority-file", default=None,
                     help="Optional file of newline-separated thread ids (from the chat-ack "
                          "queue nudge) to process even if this run's normal listing would "
                          "otherwise miss them. Consumed (truncated) after a successful run.")
    ap.add_argument("--exclude-subject", action="append", default=[],
                     help="Additional subject substring to treat as noise (repeatable)")
    ap.add_argument("--include-code-entities", action="store_true",
                     help="Allow Graphiti to extract file paths / class names as Component entities. Default OFF.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only-hashes", default=None,
                    help="JSON file {group: [hash, ...]}: plan ONLY threads whose dedupe hash is listed "
                         "(recovery of threads the dedupe state marked done but graphiti never got).")
    ap.add_argument("--max-threads", type=int, default=0,
                    help="Cap threads written this run (0 = no cap); the rest go to the next run.")
    ap.add_argument("--reingest", action="store_true")
    ap.add_argument("--state-file", default=STATE_FILE)
    args = ap.parse_args()

    state_path = Path(args.state_file).resolve()
    state = {} if args.reingest else load_state(state_path)
    seen_by_group: dict[str, set[str]] = {g: set(h) for g, h in state.items()}

    print(f"fetching acked threads from {args.chatroom_url} (participant={args.participant})...", file=sys.stderr)
    try:
        threads = chatroom_get(args.chatroom_url, "/api/threads", args.participant)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"ERROR: chatroom fetch failed: {e}", file=sys.stderr)
        return 2
    except json.JSONDecodeError as e:
        print(f"ERROR: chatroom returned malformed JSON: {e}", file=sys.stderr)
        return 2

    priority_ids: set[str] = set()
    if args.priority_file and Path(args.priority_file).exists():
        priority_ids = {
            line.strip() for line in Path(args.priority_file).read_text().splitlines() if line.strip()
        }

    candidates = [
        t for t in threads
        if t.get("status") == "acked"
        and (t.get("id") in priority_ids or not is_noise_subject(t.get("subject", ""), args.exclude_subject))
    ]
    print(f"  {len(candidates)}/{len(threads)} acked thread(s) survive the noise filter", file=sys.stderr)

    only: set[str] | None = None
    if args.only_hashes:
        only = {h for hs in json.loads(Path(args.only_hashes).read_text()).values() for h in hs}

    plan: list[dict] = []
    skipped_dedup = 0
    for t in candidates:
        tid = t.get("id")
        try:
            full = chatroom_get(args.chatroom_url, f"/api/threads/{tid}", args.participant)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            print(f"  WARN: full-thread fetch failed for {tid}: {type(e).__name__}: {e}", file=sys.stderr)
            continue

        scope = resolve_scope(full)
        body = build_episode_body(full)
        h = hashlib.sha256(f"{tid}:{body[:500]}".encode("utf-8")).hexdigest()[:16]

        if only is not None and h not in only:
            continue
        if h in seen_by_group.get(scope, set()):
            skipped_dedup += 1
            continue

        plan.append({
            "hash": h,
            "group_id": scope,
            "name": full.get("subject", "(no subject)")[:150],
            "body": body,
            "source_description": f"chatroom:{tid}",
            "reference_time": full.get("created_at"),
        })

    if args.max_threads and len(plan) > args.max_threads:
        print(f"  capped by --max-threads {args.max_threads}; {len(plan) - args.max_threads} left for the next run")
        plan = plan[: args.max_threads]
    if skipped_dedup:
        print(f"  {skipped_dedup} already ingested (dedup)", file=sys.stderr)

    print(f"plan: {len(plan)} thread(s) to write")
    if args.dry_run:
        for ep in plan[:15]:
            print(f"  - [{ep['group_id']}] {ep['name']} ({len(ep['body'])} chars)")
        if len(plan) > 15:
            print(f"  ... +{len(plan) - 15} more")
        return 0

    if not plan:
        print("nothing to do (all up to date)")
        if args.priority_file and Path(args.priority_file).exists():
            Path(args.priority_file).write_text("")
        return 0

    client = GraphitiClient(args.url)
    try:
        client.initialize()
    except GraphitiError as e:
        print(f"ERROR initializing MCP session: {e}", file=sys.stderr)
        return 1

    extract_kwargs: dict = {}
    if not args.include_code_entities:
        extract_kwargs["excluded_entity_types"] = ["Component"]
        extract_kwargs["custom_extraction_instructions"] = (
            "Extract ALL domain knowledge from this chatroom thread. Be thorough — "
            "this graph is the project/fleet brain. Capture:\n"
            "- Incidents: root cause, how it was diagnosed, how it was fixed\n"
            "- Corrections: what was wrong in a prior assumption/memory, what the "
            "corrected understanding is now\n"
            "- Decisions and directives, and who made them\n"
            "- Fleet-wide findings and which projects they were applied to\n"
            "- Follow-up items still open at the end of the thread\n"
            "DO NOT extract as entities: PHP class names (anything resembling "
            "Magento\\Foo\\Bar or Vendor\\Module\\Class), file paths "
            "(*.php, *.phtml, *.ini, paths with slashes), function/method names. "
            "Those belong in pb-codegraph, not Graphiti."
        )

    written = 0
    failed = 0
    for ep in plan:
        try:
            client.add_memory(
                group_id=ep["group_id"],
                name=ep["name"],
                episode_body=ep["body"],
                source="text",
                source_description=ep["source_description"],
                reference_time=ep["reference_time"],
                **extract_kwargs,
            )
            seen_by_group.setdefault(ep["group_id"], set()).add(ep["hash"])
            written += 1
            print(f"  + [{ep['group_id']}] {ep['name']}")
            state.update({g: sorted(h) for g, h in seen_by_group.items()})
            save_state(state_path, state)
        except GraphitiError as e:
            failed += 1
            print(f"  ! [{ep['group_id']}] {ep['name']}: {e}", file=sys.stderr)

    print(f"\ndone: wrote {written}, failed {failed}")

    if args.priority_file and Path(args.priority_file).exists():
        Path(args.priority_file).write_text("")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
