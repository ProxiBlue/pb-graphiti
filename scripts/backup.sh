#!/usr/bin/env bash
# Back up the Graphiti Neo4j database to a single-file dump on the host.
#
# Defaults — override via env vars:
#   BACKUP_DIR        Where to write dumps (default: $HOME/backups/graphiti)
#   RETENTION_DAYS    Delete dumps older than this (default: 30; 0 = keep all)
#   CONTAINER         Neo4j container name (default: graphiti-neo4j)
#   DUMP_PREFIX       Filename prefix; suffix is appended as -YYYY-MM-DD.dump (default: graphiti)
#
# Usage:
#   ./backup.sh                                  # use defaults
#   BACKUP_DIR=/mnt/nas/backups ./backup.sh      # custom directory
#   RETENTION_DAYS=90 ./backup.sh                # longer retention
#
# Cron example (nightly at 02:00, with 30-day rotation):
#   0 2 * * * /path/to/pb-graphiti/scripts/backup.sh >> $HOME/.local/state/graphiti-backup.log 2>&1
#
# Exit codes:
#   0  success
#   1  container not running
#   2  neo4j-admin dump failed
#   3  copy out of container failed

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/graphiti}"
RETENTION_DAYS="${RETENTION_DAYS:-30}"
CONTAINER="${CONTAINER:-graphiti-neo4j}"
DUMP_PREFIX="${DUMP_PREFIX:-graphiti}"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }

if ! docker ps --filter "name=^${CONTAINER}$" --format '{{.Names}}' | grep -q "^${CONTAINER}$"; then
    log "ERROR: container '${CONTAINER}' is not running"
    log "       check 'docker ps' and start the stack before running backup"
    exit 1
fi

mkdir -p "$BACKUP_DIR"

TIMESTAMP=$(date +%F-%H%M%S)
DUMP_FILE="${BACKUP_DIR}/${DUMP_PREFIX}-${TIMESTAMP}.dump"

# Neo4j COMMUNITY edition cannot STOP DATABASE via cypher (Enterprise-only —
# first test run 2026-08-01 failed with 'Unsupported administration command').
# Community offline dump: stop the whole container, run neo4j-admin from a
# throwaway helper container on the same data volume, then restart. The
# restart is guaranteed by a trap even if the dump step dies. Downtime is the
# container stop/start window (~15-40s).
IMAGE=$(docker inspect "$CONTAINER" --format '{{.Config.Image}}')
DATA_VOL=$(docker inspect "$CONTAINER" --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}')
if [ -z "$IMAGE" ] || [ -z "$DATA_VOL" ]; then
    log "ERROR: could not resolve image/data volume from container '$CONTAINER'"
    exit 2
fi
log "image=$IMAGE data-volume=$DATA_VOL"

restart_neo4j() {
    log "restarting container '$CONTAINER' ..."
    if ! docker start "$CONTAINER" >/dev/null; then
        log "ERROR: docker start $CONTAINER failed — manual intervention needed"
    fi
}

log "stopping container '$CONTAINER' (offline dump window begins) ..."
if ! docker stop "$CONTAINER" >/dev/null; then
    log "ERROR: docker stop failed"
    exit 2
fi
trap restart_neo4j EXIT

# Dump INTO the data volume (writable by the container's neo4j uid) — a host
# bind-mount is not (AccessDeniedException, found in testing 2026-08-01).
DUMP_OK=1
if ! docker run --rm -v "${DATA_VOL}:/data" \
        "$IMAGE" neo4j-admin database dump neo4j --to-path=/data/backups --overwrite-destination=true; then
    log "ERROR: neo4j-admin dump failed"
    DUMP_OK=0
fi

restart_neo4j
trap - EXIT

if [ "$DUMP_OK" -ne 1 ]; then
    exit 2
fi

log "copying dump to host: $DUMP_FILE"
if ! docker cp "${CONTAINER}:/data/backups/neo4j.dump" "$DUMP_FILE"; then
    log "ERROR: docker cp out of container failed"
    exit 3
fi
docker exec "$CONTAINER" rm -f /data/backups/neo4j.dump 2>/dev/null || true

SIZE=$(du -h "$DUMP_FILE" | cut -f1)
log "backup OK: $DUMP_FILE ($SIZE)"

if [ "$RETENTION_DAYS" -gt 0 ]; then
    DELETED=$(find "$BACKUP_DIR" -maxdepth 1 -name "${DUMP_PREFIX}-*.dump" -mtime +"$RETENTION_DAYS" -print -delete 2>/dev/null | wc -l)
    if [ "$DELETED" -gt 0 ]; then
        log "rotation: deleted ${DELETED} dump(s) older than ${RETENTION_DAYS} day(s)"
    fi
fi

# Show the most recent few so cron logs are useful
log "recent dumps:"
ls -lh "$BACKUP_DIR"/${DUMP_PREFIX}-*.dump 2>/dev/null | tail -5 | sed 's/^/  /'
