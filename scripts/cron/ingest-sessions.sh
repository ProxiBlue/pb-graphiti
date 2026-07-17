#!/usr/bin/env bash
# Cron-friendly wrapper for /pb-graphiti:ingest-sessions.
#
# Condenses Claude Code session transcripts (~/.claude/projects/**/*.jsonl) down
# to their signal layer and ingests them into Graphiti. This is a HOST-side
# channel — transcripts live on the host, not inside DDEV containers — so run it
# from the host crontab, not from a container.
#
# Because one host holds transcripts for MANY projects (each under its own
# mangled project-dir), you run ONE wrapper invocation per project: pair a
# PB_SESSIONS_PROJECT glob with the PB_GRAPHITI_GROUP_ID it maps to.
#
# Defaults (override via env):
#   PB_GRAPHITI_GROUP_ID   REQUIRED. The graphiti scope these sessions belong to
#                          (a project id, or literally 'fleet' for host sessions).
#   PB_SESSIONS_PROJECT    Glob over mangled project-dir names under
#                          ~/.claude/projects (default '*' = every project —
#                          only sensible with GROUP_ID=fleet).
#   PB_SESSIONS_SINCE_DAYS How far back to consider by file mtime (default 7).
#   PB_SESSIONS_SETTLE_MIN Skip sessions modified within N minutes (default 30 —
#                          never half-ingest a live session).
#   PB_SESSIONS_MIN_TURNS  Skip sessions with fewer real user prompts (default 2).
#
# Usage from cron (nightly, per project):
#   30 2 * * * PB_GRAPHITI_GROUP_ID=lcdscreen \
#     PB_SESSIONS_PROJECT='-home-lucas-workspace-ittools-lcdscreen*' \
#     /path/to/pb-graphiti/scripts/cron/ingest-sessions.sh
#
#   45 2 * * * PB_GRAPHITI_GROUP_ID=fleet \
#     PB_SESSIONS_PROJECT='-home-lucas' \
#     /path/to/pb-graphiti/scripts/cron/ingest-sessions.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "$SCRIPT_DIR/_common.sh"

pb_init "ingest-sessions"

: "${PB_SESSIONS_PROJECT:=*}"
: "${PB_SESSIONS_SINCE_DAYS:=7}"
: "${PB_SESSIONS_SETTLE_MIN:=30}"
: "${PB_SESSIONS_MIN_TURNS:=2}"

# Sessions is host-side: git-toplevel fallback in resolve_group_id is meaningless
# here, so require an explicit group id (env var). 'fleet' is a valid value.
GROUP_ID="${PB_GRAPHITI_GROUP_ID:-}"
if [ -z "$GROUP_ID" ]; then
    pb_log "ERROR: set PB_GRAPHITI_GROUP_ID (a project id, or 'fleet') — sessions has no cwd to infer from"
    pb_done 2
fi

# Compute --since as N days ago (GNU date, then BSD date fallback).
if SINCE=$(date -u -d "${PB_SESSIONS_SINCE_DAYS} days ago" +%Y-%m-%d 2>/dev/null); then
    :
elif SINCE=$(date -u -v "-${PB_SESSIONS_SINCE_DAYS}d" +%Y-%m-%d 2>/dev/null); then
    :
else
    pb_log "ERROR: could not compute --since (PB_SESSIONS_SINCE_DAYS=$PB_SESSIONS_SINCE_DAYS)"
    pb_done 2
fi

pb_log "group_id=$GROUP_ID project='$PB_SESSIONS_PROJECT' since=$SINCE settle=${PB_SESSIONS_SETTLE_MIN}m url=$GRAPHITI_URL"

if python3 "$PB_GRAPHITI_ROOT/ingest_sessions.py" \
    --url "$GRAPHITI_URL" \
    --group-id "$GROUP_ID" \
    "--project=$PB_SESSIONS_PROJECT" \
    --since "$SINCE" \
    --settle-minutes "$PB_SESSIONS_SETTLE_MIN" \
    --min-user-turns "$PB_SESSIONS_MIN_TURNS" \
    --state-file "$PB_GRAPHITI_HOME/state/sessions.json"; then
    pb_done 0
else
    rc=$?
    pb_log "ingest_sessions.py exited $rc"
    pb_done "$rc"
fi
