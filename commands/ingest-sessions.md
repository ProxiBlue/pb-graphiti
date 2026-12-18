---
description: Ingest Claude Code session transcripts into Graphiti as episodes. Condenses each session to its signal layer (real prompts + assistant prose + tool markers), drops the tool/thinking/hook noise, dedupes via state file, and writes via add_memory. Pass --dry-run first.
argument-hint: [--project <glob>] [--group-id <id>] [--since YYYY-MM-DD] [--dry-run]
---

You are about to ingest Claude Code **session transcripts** into the shared Graphiti knowledge graph. These live on the host at `~/.claude/projects/<mangled-cwd>/<session-uuid>.jsonl`. A raw transcript is ~90% noise (tool payloads, thinking, hook-injected context); the script condenses each session to real user prompts + assistant prose + one-line tool markers, then lets Graphiti's extraction pull the durable facts. Follow this procedure exactly.

## Step 1 — confirm scope with the user

Session transcripts are keyed by the project cwd they ran in, so scope is almost always the matching project. Output ONE line and wait:

```
Ingest sessions for <project-glob> — scope: [fleet | project=<id>]. Reply g / p / correction.
```

- `p` (or `project`) → resolve the project id: prefer `$DDEV_PROJECT`, else `basename $(git rev-parse --show-toplevel)`. Map it to the transcript project-dir glob (Claude Code replaces `/` with `-`, e.g. `~/workspace/ittools/lcdscreen` → `-home-lucas-workspace-ittools-lcdscreen*`).
- `g` (or `global` / `fleet`) → use `--group-id fleet`. Reserve this for host-level sessions under `~/.claude/projects/-home-lucas` (no project cwd), NOT for project work — project sessions belong in their project scope.
- Any other reply → correction; re-classify and re-confirm.

**Never ingest every project into one scope.** One `--project` glob ↔ one `--group-id`, or you cross-contaminate scopes (project A's decisions leak into project B).

## Step 2 — dry-run the plan

The helper is at `${CLAUDE_PLUGIN_ROOT}/scripts/ingest_sessions.py`. MCP URL comes from this plugin's userConfig.

**The `--project` value begins with `-`, so it MUST use the `=` form** (`--project=-home-...`) — a space-separated value trips argparse's option parser.

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/ingest_sessions.py" \
  --url "${user_config.graphiti_url}" \
  --group-id "<resolved-from-step-1>" \
  "--project=<mangled-project-glob>" \
  --since 2026-07-01 \
  --dry-run
```

Show the user the plan (chunk count, session count, skip breakdown, first ~12 names). The skip line tells them how many sessions were held back as live/settling, too-small, or before `--since`. Wait for "proceed? y/n".

## Step 3 — write

If confirmed, re-run without `--dry-run`. State is flushed after every write, so Ctrl-C is safe — resume by re-running.

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/ingest_sessions.py" \
  --url "${user_config.graphiti_url}" \
  --group-id "<resolved-from-step-1>" \
  "--project=<mangled-project-glob>" \
  --since 2026-07-01
```

Report the final `done: wrote N, failed M` line.

## What gets kept vs dropped when condensing

Kept: real user prompts, assistant text replies, a compact `[tools: Bash(desc), Edit(file), mcp:search_nodes×2]` marker per turn.
Dropped: thinking blocks, tool_use arguments, tool_result bodies, `isMeta` messages, hook-injected `<system-reminder>` / `<pb-chatroom-inbox>` blocks, slash-command wrappers, `<local-command-stdout>`, and (by default) subagent sidechain turns.

## Safety defaults (already on)

- **Live-session guard:** sessions modified within `--settle-minutes` (default 30) are skipped, and `$CLAUDE_SESSION_ID` (the current session) is always skipped — a still-being-written transcript is never half-ingested.
- **Triviality filter:** sessions with fewer than `--min-user-turns` (default 2) real prompts are skipped.
- **Code-entity suppression is ON by default** (`excluded_entity_types=['Component']`) — transcripts are dense with file paths, class names and package refs that pb-codegraph already indexes. Pass `--keep-code-entities` only if you specifically want them in the domain graph.

## Notes

- `--include-sidechains` also condenses subagent turns (more coverage, more noise). Default OFF.
- `--target-words` default 1200 per chunk; whole turns are never split across chunks.
- Reference time on each episode = the first real user-prompt timestamp of that session (bi-temporal: when the work actually happened, not when ingested).
- State file `.pb-graphiti-ingest.json` in the CURRENT cwd, keyed by group_id. `--reingest` forces a full re-write. `--max-chunks N` / `--max-sessions N` cap the NEW work in a run (newest sessions first; already-ingested sessions do not count).
- For unattended runs use the cron wrapper at `${CLAUDE_PLUGIN_ROOT}/scripts/cron/ingest-sessions.sh` (host crontab only — transcripts are host-side), or `ingest-sessions-map.sh` for many projects from one cron line.
