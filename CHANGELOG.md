# Changelog

## 0.17.0

- Fixed: at the Claude usage limit the consolidate hook logged only stderr ("claude exited 1: ") and then "nothing worth saving", so the session was lost. The CLI puts its limit line on stdout. Now the hook reads both streams (host-tickets #20).
- Added: usage-limit spool. On a limit, or while `$CLAUDE_CONFIG_DIR/state/usage-paused` is in force, the payload goes to `~/.pb-graphiti/spool/` (dir 0700, files 0600) and the log says "deferred (limit)". The next successful extraction drains up to 3 spooled sessions of the same account. Same pause flag as claude-skills-central `claude-usage-gate.sh`.
- Changed: a failed extraction logs "extraction failed (...)", not "nothing worth saving".

## 0.16.0

- Added: `scripts/cron/ingest-sessions-map.sh`, one cron line for many projects. It loops a `<transcript-root>|<project-glob>|<group_id>` map over `ingest-sessions.sh`, with a state file per group, a per-run chunk budget (`PB_SESSIONS_BUDGET`), one log line per entry, failures that don't stop the loop, a skip while the graphiti queue is still processing, and an UNMAPPED report for transcript dirs no entry covers. Group `-` skips an entry on purpose.
- Added: paced mode (`PB_SESSIONS_DEADLINE=HH:MM`). It submits `PB_SESSIONS_BATCH` chunks, waits until graphiti-mcp has processed them (completion lines in its log, ns-precise `--since`), and repeats. It stops submitting at the deadline, at the budget, or when a Playwright/e2e run appears (Xid-79). This keeps GPU work inside a time window. Per-group `BACKLOG` lines and `state/sessions-nightly.json` show the trend.
- Added: `ingest-sessions.sh` takes `PB_SESSIONS_ROOT` (DDEV container transcripts on host disk), `PB_SESSIONS_STATE`, `PB_SESSIONS_MAX_CHUNKS` and `PB_SESSIONS_DRY_RUN`, and lowercases the group id.
- Added: `ingest_sessions.py --max-chunks N`. Sessions are now taken newest first.
- Fixed: `--max-sessions` counted fully-ingested sessions, so a capped backfill re-read the same sessions every run and never advanced. Only sessions with new chunks count now.
- Changed: docs map host-shell sessions to `host`, not `fleet`.
- Fixed: `ingest_chatroom.py` sent the literal scope label `project=<id>` as the group_id. graphiti-mcp rejects that, so every single-project chatroom thread was dropped (97 on this host) while the dedupe state marked it done. It now sends the bare id. Worktree ticket containers (`<project>-<digits>`) fold into the project and `pps` maps to `pvcpipesupplies`. Existing state keys need `project=X` renamed to `X`, or every lost thread re-ingests at once.
- Added: `ingest_chatroom.py --only-hashes FILE` (plan only the listed dedupe hashes, for recovering dropped threads with their own `--state-file`) and `--max-threads N`.

## 0.15.4

- Fixed: a git repo at `$HOME` (dotfiles) made host sessions started in `~` resolve to group `lucas` (the home dir basename) in both `consolidate_hook.py` and `session_start_recall.py`. A toplevel equal to `$HOME` now means host scope (`host` for writes, `[host, fleet]` for recall). Harmless before 0.15.3 because host SessionEnd never wrote.

## 0.15.3

- Fixed: SessionEnd consolidation never wrote on the host. Claude Code caps SessionEnd hooks at max(1.5s, largest settings-file SessionEnd timeout) and ignores plugin hook timeouts, so the 5s+ `claude -p` extraction was always cancelled. `consolidate_hook.py` now re-execs itself as a detached child (new session, stdio off the hook pipes) and returns in about 30ms. Applies to PreCompact and TaskCompleted too.
- Added: `${PB_GRAPHITI_HOME:-~/.pb-graphiti}/logs/consolidate.log` (rotated at 1MB) for the detached worker; `PB_GRAPHITI_CONSOLIDATE_SYNC=1` runs in-process.

## 0.15.2

- Changed: docs/help strings reference pb-codegraph, GitNexus retired. No behaviour change.
