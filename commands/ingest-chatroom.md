---
description: Ingest pb-chatroom threads into Graphiti. One episode per acked thread. Scope (host/project/fleet) is resolved per-thread from participant metadata, not asked interactively — this pairs with the automated cron sweep, which must resolve scope deterministically. Pairs with the tickets/email ingests — chatroom threads carry cross-session incidents, corrections, and fleet findings the other sources don't see.
argument-hint: [--dry-run] [--reingest]
---

You are about to ingest pb-chatroom threads into Graphiti as cross-session episodes. Follow this procedure. This is HOST-ONLY — the chatroom REST server binds 127.0.0.1, so never run this from inside a DDEV container.

## Step 1 — confirm

```
Ingest acked chatroom threads into Graphiti — group_id resolved per-thread
(host / project=<id> / fleet, see script docstring for the exact rule).
State file: ~/.pb-graphiti/state/chatroom.json. Proceed? y/n
```

## Step 2 — dry-run

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/ingest_chatroom.py" \
  --url "${user_config.graphiti_url}" \
  --chatroom-url http://127.0.0.1:7476 \
  --participant host \
  --state-file ~/.pb-graphiti/state/chatroom.json \
  --dry-run
```

Show the thread count + first ~15 entries with their resolved `[scope]` tag and size. If a thread's scope looks wrong, that's a signal to tighten `FLEET_SIGNAL_RE` or `DEFAULT_NOISE_PATTERNS` in the script — not to hand-override this run (scope must stay deterministic and reproducible for the unattended cron sweep to be trustworthy).

Wait for confirmation: "proceed? y/n".

## Step 3 — write

Same command, no `--dry-run`. Script flushes state after every successful write — Ctrl-C safe.

## What each episode looks like

ONE episode per acked thread:
- Subject as the episode name
- Full message transcript (`from -> to · kind · date` + body, chronological)
- `source_description` = `chatroom:<thread_id>` — citable back to the exact thread via the REST API
- `reference_time` = the thread's `created_at`

## Selection rules (deterministic — see the script docstring for the full rationale)

- Only `status == "acked"` threads (an open thread isn't "done" yet)
- Default noise exclusions: digests, reminders, status checks, routine tooling-release summaries, probes — override/extend with `--exclude-subject '<substring>'` (repeatable)
- No LLM classification call in this script — Graphiti's own backend extracts entities/facts server-side on `add_memory`, same as every other `ingest_*.py` here. Relevance and scope are both plain rule-matching, auditable and reproducible.

## Scope resolution

1. No `container-*` participant involved → `host`
2. Exactly one `container-<project>` participant, no fleet-wide signal phrase in subject/body → `project=<project>`
3. More than one project participant, OR a fleet-wide signal phrase ("fleet-wide", "fleet finding", "ported the fix", etc.) → `fleet`
4. Fallback → `host` (never guess into a project's own graph)

Container ids are already lowercase project ids fleet-wide (see `feedback_graphiti_lowercase_group_ids` memory) — no alias table needed.

## Cron / near-real-time nudge

- Scheduled sweep: `scripts/cron/ingest-chatroom.sh`, recommended every 6 hours via `/pb-graphiti:automate`.
- pb-chatroom's `chat-ack` skill appends the newly-acked thread id to `~/.pb-graphiti/state/chatroom-priority-queue.txt` on every ack. The cron wrapper passes this as `--priority-file` — a queued thread is processed on the very next sweep even if its subject would otherwise be filtered as noise (the ack was itself a signal that a human/agent found it worth closing), and the file is drained (truncated) after a successful run.

## Notes

- Suppresses `Component` entity extraction by default (chat threads reference file paths/class names heavily; those belong in GitNexus/pb-codegraph). Override with `--include-code-entities`.
- Dedupe state file: `.pb-graphiti-chatroom-ingest.json` by default (cron wrapper points it at `~/.pb-graphiti/state/chatroom.json`). Hash includes thread id + a body-prefix slice — a thread that gets a new reply after being re-acked produces a new episode (intentional, same as tickets).
- A project with graphiti disabled (e.g. ntotankm1 at time of writing) fails that one `add_memory` call with `GraphitiError`, logged and skipped — the run continues, doesn't abort.
