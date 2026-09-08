#!/usr/bin/env bash
# Cron-friendly wrapper for /pb-graphiti:ingest-chatroom.
#
# HOST ONLY — the chatroom REST server binds 127.0.0.1, so this must run on
# the host, never inside a DDEV container. One sweep covers every project;
# group_id is resolved per-thread by ingest_chatroom.py, not passed here.
#
# Drains the ack-nudge priority queue (thread ids appended by pb-chatroom's
# chat-ack skill) on every run, in addition to its own normal listing pass —
# see docs/ddev-cron-executor.md and the chat-ack skill for the nudge side.
#
# Usage from cron (every 6 hours):
#   0 */6 * * * /path/to/pb-graphiti/scripts/cron/ingest-chatroom.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=_common.sh
source "$SCRIPT_DIR/_common.sh"

pb_init "ingest-chatroom"

: "${PB_CHATROOM_REST_URL:=http://127.0.0.1:7476}"
: "${PB_CHATROOM_PRIORITY_FILE:=$PB_GRAPHITI_HOME/state/chatroom-priority-queue.txt}"

pb_log "chatroom-url=$PB_CHATROOM_REST_URL priority-file=$PB_CHATROOM_PRIORITY_FILE url=$GRAPHITI_URL"

if python3 "$PB_GRAPHITI_ROOT/ingest_chatroom.py" \
    --url "$GRAPHITI_URL" \
    --chatroom-url "$PB_CHATROOM_REST_URL" \
    --participant host \
    --priority-file "$PB_CHATROOM_PRIORITY_FILE" \
    --state-file "$PB_GRAPHITI_HOME/state/chatroom.json"; then
    pb_done 0
else
    rc=$?
    pb_log "ingest_chatroom.py exited $rc"
    pb_done "$rc"
fi
