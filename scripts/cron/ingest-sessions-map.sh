#!/usr/bin/env bash
# One cron line, many projects: loop a project->group map over ingest-sessions.sh
# so every project's Claude Code sessions land in its own graphiti group.
#
# Map file: PB_SESSIONS_MAP (default $PB_GRAPHITI_HOME/sessions.map). One entry per line:
#     <transcript-root>|<project-glob>|<group_id>
#   transcript-root  ~/.claude/projects for host sessions; a DDEV container's are on host
#                    disk at <project>/.ddev/claude-code/.claude/projects. A leading ~
#                    or $HOME is expanded.
#   project-glob     glob over the mangled project-dir names under that root. '*' over
#                    ~/.claude/projects is refused (it would mix projects into one group).
#   group_id         lowercase graphiti group. Each group gets its own state file
#                    $PB_GRAPHITI_HOME/state/sessions-<group_id>.json.
#                    '-' = deliberately not ingested (keeps it out of the UNMAPPED report).
# Blank lines and '#' comments are ignored. Earlier lines are served first; within a
# line, newest sessions first.
#
# Two modes:
#   budget mode (PB_SESSIONS_DEADLINE unset): submit up to PB_SESSIONS_BUDGET chunks and
#     exit. graphiti-mcp processes them afterwards, for as long as that takes.
#   paced mode (PB_SESSIONS_DEADLINE=HH:MM, local time): submit PB_SESSIONS_BATCH chunks,
#     wait until graphiti has processed them, repeat. Stops submitting at the deadline,
#     when the budget is used up, or when a Playwright/e2e run starts (GPU Xid-79 risk).
#     The GPU work therefore ends about one episode after the deadline (p90 ~11 min).
#
# Env:
#   PB_SESSIONS_BUDGET     max NEW chunks per run across ALL lines (default 40; 0 = no cap)
#   PB_SESSIONS_DEADLINE   HH:MM local; set = paced mode (default unset)
#   PB_SESSIONS_BATCH      chunks per submit in paced mode (default 1)
#   PB_SESSIONS_POLL       seconds between queue checks in paced mode (default 20)
#   PB_SESSIONS_GRACE      seconds past the deadline to keep waiting for the last batch
#                          before giving up the wait (default 900; the episode still finishes)
#   PB_SESSIONS_DRY_RUN    1 = plan only, nothing written, state untouched, no waits
#   PB_SESSIONS_IDLE_SCOPE all (default) = paced mode waits until EVERY group is idle before
#                          each batch (keeps a night window to itself). group = only the group
#                          being fed must be idle; a group busy with another writer is skipped
#                          for this run instead of waited on (for all-day runs, where some
#                          other writer is nearly always busy)
#   PB_SESSIONS_SKIP_BUSY  1 (default) = do not start while the graphiti-mcp queue is still
#                          processing (paced mode waits for idle until the deadline instead)
#   PB_SESSIONS_E2E_PATTERN  pgrep -f pattern for a running Playwright/e2e suite
#   PB_SESSIONS_E2E_STOP   1 (default) = skip/stop while that pattern matches. 0 = ignore it
#                          (Ollama on its own headless GPU, ~1 CPU core: nothing for a test run
#                          to collide with; the pattern also matches any Playwright browser,
#                          e.g. a scraper or a screenshot, not only test suites)
#   PB_GRAPHITI_MCP_CONTAINER  docker container for the queue checks (default graphiti-mcp)
#   plus every PB_SESSIONS_* knob of ingest-sessions.sh (SINCE_DAYS, SETTLE_MIN, ...).
#
# Output: one log line per map entry; a BACKLOG line per group (chunks still to ingest);
# an UNMAPPED line per transcript dir no entry covers; a summary JSON at
# $PB_GRAPHITI_HOME/state/sessions-nightly.json. A failing entry does not stop the loop;
# the run exits 1 if any entry failed (so cron-guard alerts), else 0.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
: "${PB_GRAPHITI_HOME:=$HOME/.pb-graphiti}"
: "${PB_SESSIONS_MAP:=$PB_GRAPHITI_HOME/sessions.map}"
: "${PB_SESSIONS_BUDGET:=40}"
: "${PB_SESSIONS_DEADLINE:=}"
: "${PB_SESSIONS_BATCH:=1}"
: "${PB_SESSIONS_POLL:=20}"
: "${PB_SESSIONS_GRACE:=900}"
: "${PB_SESSIONS_DRY_RUN:=0}"
: "${PB_SESSIONS_IDLE_SCOPE:=all}"
: "${PB_SESSIONS_E2E_STOP:=1}"
: "${PB_SESSIONS_SKIP_BUSY:=1}"
: "${PB_SESSIONS_E2E_PATTERN:=ms-playwright/|playwright[^ ]*cli\.js +test|playwright +test|bin/test-parallel}"
: "${PB_GRAPHITI_MCP_CONTAINER:=graphiti-mcp}"
export PB_GRAPHITI_HOME PB_SESSIONS_DRY_RUN

mkdir -p "$PB_GRAPHITI_HOME/logs" "$PB_GRAPHITI_HOME/state"
LOG="$PB_GRAPHITI_HOME/logs/ingest-sessions-map.log"
SUMMARY="$PB_GRAPHITI_HOME/state/sessions-nightly.json"
log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG"; }
trim() { printf '%s' "$1" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'; }

[ -f "$PB_SESSIONS_MAP" ] || { log "ERROR: map not found: $PB_SESSIONS_MAP"; exit 2; }

DRY=0; [ "$PB_SESSIONS_DRY_RUN" = "1" ] && DRY=1
PACED=0; DL=0
if [ -n "$PB_SESSIONS_DEADLINE" ] && [ "$DRY" = 0 ]; then
    PACED=1
    DL=$(date -d "today $PB_SESSIONS_DEADLINE" +%s 2>/dev/null) \
        || { log "ERROR: bad PB_SESSIONS_DEADLINE '$PB_SESSIONS_DEADLINE' (want HH:MM)"; exit 2; }
fi

# --- graphiti queue + host checks ---------------------------------------------------
# Log window for the busy check: the last 48h, but never before the container's current
# start. The queue lives in memory, so an episode that was "Processing" when the container
# stopped (reboot, restart) is gone, not still busy. Without this cut, one episode cut off
# by the 2026-12-07 reboot made every nightly run wait for "idle" until its deadline.
queue_since() {
    local started s
    started=$(docker inspect -f '{{.State.StartedAt}}' "$PB_GRAPHITI_MCP_CONTAINER" 2>/dev/null) \
        && s=$(date -d "$started" +%s 2>/dev/null) \
        && [ $(( $(date +%s) - s )) -lt 172800 ] && { printf '%s' "$started"; return; }
    printf '48h'
}
# Groups whose last queue event in the graphiti-mcp log is "Processing episode".
busy_groups() {
    docker logs --since "$(queue_since)" "$PB_GRAPHITI_MCP_CONTAINER" 2>&1 | awk '
        /services.queue_service/ && /Processing episode .* for group /             { last[$NF]="busy" }
        /services.queue_service/ && /Successfully processed episode .* for group / { last[$NF]="idle" }
        /services.queue_service/ && /Failed to process episode .* for group / {
            s=$0; sub(/.* for group /, "", s); sub(/:.*/, "", s); last[s]="idle" }
        END { for (g in last) if (last[g]=="busy") printf "%s ", g }'
    return "${PIPESTATUS[0]}"
}
# "<ok> <failed>" episode completions for a group since an RFC3339 time.
completions() {
    docker logs --since "$2" "$PB_GRAPHITI_MCP_CONTAINER" 2>&1 | awk -v g="$1" '
        /services.queue_service/ && /Successfully processed episode .* for group / && $NF==g { ok++ }
        /services.queue_service/ && index($0, "Failed to process episode") && index($0, " for group " g ":") { bad++ }
        END { printf "%d %d", ok, bad }'
}
past_deadline() { [ "$PACED" = 1 ] && [ "$(date +%s)" -ge "$DL" ]; }
# A matching process that is not this script or one of its ancestors (whose command
# lines can carry the pattern text, e.g. a shell that set the env var).
e2e_running() {
    local anc=" " p=$$ pid
    while [ -n "$p" ] && [ "$p" -gt 1 ]; do
        anc+="$p "
        p=$(awk '{print $4}' "/proc/$p/stat" 2>/dev/null)
    done
    for pid in $(pgrep -f -- "$PB_SESSIONS_E2E_PATTERN" 2>/dev/null); do
        [[ "$anc" == *" $pid "* ]] || return 0
    done
    return 1
}
# Paced mode: wait (bounded by the deadline) until no group is processing.
wait_idle() {
    local b
    while :; do
        if ! b=$(busy_groups); then log "WARN: busy check failed (docker logs $PB_GRAPHITI_MCP_CONTAINER)"; return 0; fi
        [ -z "$b" ] && return 0
        past_deadline && { log "deadline reached while graphiti busy ($b)"; return 1; }
        sleep "$PB_SESSIONS_POLL"
    done
}
# IDLE_SCOPE=group: is this one group processing (another writer, or our own last batch)?
# A failed check counts as not busy, like wait_idle.
group_busy() {
    local b
    b=$(busy_groups) || { log "WARN: busy check failed (docker logs $PB_GRAPHITI_MCP_CONTAINER)"; return 1; }
    [[ " $b " == *" $1 "* ]]
}
case "$PB_SESSIONS_IDLE_SCOPE" in all|group) ;; *) log "ERROR: PB_SESSIONS_IDLE_SCOPE must be all or group"; exit 2 ;; esac

# --- map -----------------------------------------------------------------------------
M_ROOT=(); M_GLOB=(); M_GROUP=(); failed=0
while IFS='|' read -r root glob group || [ -n "${root:-}" ]; do
    root=$(trim "${root:-}"); glob=$(trim "${glob:-}")
    group=$(trim "${group:-}" | tr '[:upper:]' '[:lower:]')
    case "$root" in ''|'#'*) continue ;; esac
    root="${root/#\~/$HOME}"; root="${root/#\$HOME/$HOME}"
    if [ -z "$glob" ] || [ -z "$group" ]; then
        log "FAIL bad map line: root=$root glob=$glob group=$group"; failed=$((failed+1)); continue
    fi
    if [ "$group" != "-" ] && { [[ ! "$group" =~ ^[a-z0-9][a-z0-9_-]*$ ]] || [ "$group" = default ] || [ "$group" = main ]; }; then
        log "FAIL $group: invalid group id"; failed=$((failed+1)); continue
    fi
    if [ "$glob" = '*' ] && [ "$root" = "$HOME/.claude/projects" ]; then
        log "FAIL $group: glob '*' over ~/.claude/projects mixes projects; name the dirs"; failed=$((failed+1)); continue
    fi
    M_ROOT+=("$root"); M_GLOB+=("$glob"); M_GROUP+=("$group")
done < "$PB_SESSIONS_MAP"

# One wrapper call. Sets CH (chunks planned/submitted), SE (sessions), RC, CAPPED, ERRL.
run_entry() {  # root glob group max_chunks dry
    local out
    out=$(PB_GRAPHITI_GROUP_ID="$3" PB_SESSIONS_ROOT="$1" PB_SESSIONS_PROJECT="$2" \
          PB_SESSIONS_MAX_CHUNKS="$4" PB_SESSIONS_DRY_RUN="$5" \
          PB_SESSIONS_STATE="$PB_GRAPHITI_HOME/state/sessions-$3.json" \
          bash "$SCRIPT_DIR/ingest-sessions.sh" 2>&1 < /dev/null)
    RC=$?
    local n
    n=$(printf '%s\n' "$out" | sed -n 's/.*plan: \([0-9][0-9]*\) chunk(s) from \([0-9][0-9]*\) session.*/\1 \2/p' | tail -1)
    CH=${n%% *}; SE=${n##* }; CH=${CH:-0}; SE=${SE:-0}
    CAPPED=$(printf '%s\n' "$out" | grep -q 'capped by' && echo 1 || echo 0)
    ERRL=$(printf '%s\n' "$out" | grep -E 'ERROR|^ *!' | tail -1)
}

# --- pre-flight ----------------------------------------------------------------------
STOP=""
if [ "$DRY" = 0 ]; then
    if [ "$PB_SESSIONS_E2E_STOP" = 1 ] && e2e_running; then log "SKIP run: Playwright/e2e running (GPU Xid-79 risk)"; exit 0; fi
    if [ "$PACED" = 1 ]; then
        past_deadline && { log "SKIP run: already past deadline $PB_SESSIONS_DEADLINE"; exit 0; }
        if [ "$PB_SESSIONS_IDLE_SCOPE" = all ]; then
            wait_idle || { log "SKIP run: graphiti never went idle before $PB_SESSIONS_DEADLINE"; exit 0; }
        fi
    elif [ "$PB_SESSIONS_SKIP_BUSY" = "1" ]; then
        if b=$(busy_groups); then
            [ -n "$b" ] && { log "SKIP run: graphiti queue still processing for: $b"; exit 0; }
        else
            log "WARN: busy check failed (docker logs $PB_GRAPHITI_MCP_CONTAINER); continuing"
        fi
    fi
fi

remaining=$PB_SESSIONS_BUDGET
budget_left() { [ "$PB_SESSIONS_BUDGET" = "0" ] || [ "$remaining" -gt 0 ]; }
declare -A SUB=() OKC=() BADC=() BACK=()
total=0
log "START map=$PB_SESSIONS_MAP budget=$PB_SESSIONS_BUDGET deadline=${PB_SESSIONS_DEADLINE:-none} dry_run=$PB_SESSIONS_DRY_RUN"

for i in "${!M_ROOT[@]}"; do
    root=${M_ROOT[$i]}; glob=${M_GLOB[$i]}; group=${M_GROUP[$i]}
    [ "$group" = "-" ] && continue
    where="$group ($glob @ $root)"
    [ -d "$root" ] || { log "SKIP $where: root missing"; continue; }
    if [ -n "$STOP" ] || ! budget_left; then log "WAIT $where: ${STOP:-budget used up}, next run"; continue; fi

    if [ "$PACED" = 0 ]; then
        cap=$([ "$PB_SESSIONS_BUDGET" = "0" ] && echo 0 || echo "$remaining")
        run_entry "$root" "$glob" "$group" "$cap" "$PB_SESSIONS_DRY_RUN"
        if [ "$RC" -ne 0 ]; then
            failed=$((failed+1)); log "FAIL $where: rc=$RC, $CH chunk(s) planned; $ERRL"
        else
            log "OK   $where: $CH chunk(s) from $SE session(s)$([ "$CAPPED" = 1 ] && echo ' (capped)')"
        fi
        total=$((total+CH)); SUB[$group]=$(( ${SUB[$group]:-0} + CH ))
        [ "$PB_SESSIONS_BUDGET" != "0" ] && remaining=$((remaining-CH))
        continue
    fi

    # paced: batch, wait for graphiti to finish it, repeat
    s=0; ok=0; bad=0; why=""; note=""
    while :; do
        past_deadline && { STOP="deadline $PB_SESSIONS_DEADLINE"; break; }
        budget_left || break
        [ "$PB_SESSIONS_E2E_STOP" = 1 ] && e2e_running && { STOP="Playwright/e2e started"; break; }
        if [ "$PB_SESSIONS_IDLE_SCOPE" = group ]; then
            group_busy "$group" && { note="group busy with another writer, next run"; break; }
        else
            wait_idle || { STOP="deadline $PB_SESSIONS_DEADLINE"; break; }
        fi
        cap=$PB_SESSIONS_BATCH
        [ "$PB_SESSIONS_BUDGET" != "0" ] && [ "$remaining" -lt "$cap" ] && cap=$remaining
        since=$(date -u +%Y-%m-%dT%H:%M:%S.%NZ)   # ns: a completion in the same second as the submit must not count
        run_entry "$root" "$glob" "$group" "$cap" 0
        if [ "$RC" -ne 0 ]; then failed=$((failed+1)); why="rc=$RC $ERRL"; s=$((s+CH)); break; fi
        [ "$CH" -eq 0 ] && break          # entry fully ingested
        s=$((s+CH)); total=$((total+CH))
        [ "$PB_SESSIONS_BUDGET" != "0" ] && remaining=$((remaining-CH))
        while :; do
            read -r o b < <(completions "$group" "$since")
            [ $((o+b)) -ge "$CH" ] && break
            if [ "$(date +%s)" -ge $((DL + PB_SESSIONS_GRACE)) ]; then
                STOP="deadline $PB_SESSIONS_DEADLINE (last batch still processing)"; break
            fi
            sleep "$PB_SESSIONS_POLL"
        done
        ok=$((ok+o)); bad=$((bad+b))
        [ -n "$STOP" ] && break
    done
    SUB[$group]=$(( ${SUB[$group]:-0} + s )); OKC[$group]=$(( ${OKC[$group]:-0} + ok )); BADC[$group]=$(( ${BADC[$group]:-0} + bad ))
    if [ -n "$why" ]; then
        log "FAIL $where: submitted $s, processed $ok, failed $bad; $why"
    else
        log "OK   $where: submitted $s, processed $ok, failed $bad${note:+; skipped: $note}${STOP:+; stopped: $STOP}"
    fi
done

# --- backlog per group (dry pass, no cap) -------------------------------------------
for i in "${!M_ROOT[@]}"; do
    group=${M_GROUP[$i]}; [ "$group" = "-" ] && continue; [ -d "${M_ROOT[$i]}" ] || continue
    run_entry "${M_ROOT[$i]}" "${M_GLOB[$i]}" "$group" 0 1
    BACK[$group]=$(( ${BACK[$group]:-0} + CH ))
done
for g in $(printf '%s\n' "${!BACK[@]}" | sort); do
    log "BACKLOG $g: ${BACK[$g]} chunk(s) left; this run $([ "$DRY" = 1 ] && echo planned || echo submitted) ${SUB[$g]:-0}, processed ${OKC[$g]:-0}, failed ${BADC[$g]:-0}"
done

# --- UNMAPPED report -----------------------------------------------------------------
declare -A ROOTS=()
for r in "${M_ROOT[@]}"; do ROOTS["$r"]=1; done
for r in "${!ROOTS[@]}"; do
    [ -d "$r" ] || continue
    for d in "$r"/*/; do
        name=$(basename "$d"); hit=0
        for i in "${!M_ROOT[@]}"; do
            # shellcheck disable=SC2053  # glob match on purpose
            [ "${M_ROOT[$i]}" = "$r" ] && [[ "$name" == ${M_GLOB[$i]} ]] && { hit=1; break; }
        done
        [ "$hit" = 1 ] && continue
        nj=$(find "$d" -maxdepth 1 -name '*.jsonl' | wc -l)
        [ "$nj" -gt 0 ] && log "UNMAPPED $r/$name ($nj session file(s)); add a map line or '|-'"
    done
done

# --- summary -------------------------------------------------------------------------
if [ "$DRY" = 0 ]; then
    { for g in "${!BACK[@]}"; do printf '%s %s %s %s %s\n' "$g" "${SUB[$g]:-0}" "${OKC[$g]:-0}" "${BADC[$g]:-0}" "${BACK[$g]}"; done; } \
    | STOP="$STOP" python3 -c '
import json, os, sys, datetime
rows = [l.split() for l in sys.stdin if l.strip()]
json.dump({"finished_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
           "stopped": os.environ.get("STOP") or None,
           "groups": {g: {"submitted": int(s), "processed": int(o), "failed": int(b), "backlog": int(k)}
                      for g, s, o, b, k in rows}}, open(sys.argv[1], "w"), indent=1, sort_keys=True)
' "$SUMMARY"
fi

log "END $total chunk(s) $([ "$DRY" = 1 ] && echo planned || echo submitted), $failed failed entr$([ "$failed" = 1 ] && echo y || echo ies)${STOP:+, stopped: $STOP}"
[ "$failed" -eq 0 ]
