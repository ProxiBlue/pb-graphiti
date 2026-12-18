---
description: Ingest a folder of documents (markdown, text, transcripts) into Graphiti as episodes. Walks the folder, chunks each file, dedupes via state file, and writes via add_memory. Pass --dry-run first to see the plan.
argument-hint: <path-to-folder> [--group-id <id>] [--dry-run]
---

You are about to ingest a folder of documents into the shared Graphiti knowledge graph. Follow this procedure exactly — do not skip steps.

## Step 1 — confirm scope with the user

Output ONE line in this exact form and wait for confirmation:

```
Ingest folder $ARGUMENTS — scope: [fleet | project=<id>]. Reply g / p / correction.
```

- `g` (or `global` / `fleet`) → use `--group-id fleet`.
- `p` (or `project`) → resolve the project id deterministically:
  - prefer `$DDEV_PROJECT` env var if set
  - else `basename $(git rev-parse --show-toplevel 2>/dev/null)` from the user's current cwd
- Any other reply → treat as a correction; re-classify and re-confirm.

Default suggestion: **project**, unless the folder name contains "fleet", "global", "policy", or otherwise reads as cross-project.

## Step 2 — dry-run the plan

Run the ingest script with `--dry-run` so the user sees what would be written before any episodes are created. The plugin ships a Python helper at `${CLAUDE_PLUGIN_ROOT}/scripts/ingest_folder.py`. The MCP URL comes from this plugin's userConfig.

**Always pass `--neo4j-http` (plus `--neo4j-user`/`--neo4j-password`, or the `NEO4J_HTTP_URL`/`NEO4J_USER`/`NEO4J_PASSWORD` env vars) when a Neo4j HTTP endpoint is reachable** — see "Resilience" below for why this isn't optional-in-name-only. Fall back to the plain form only when no Neo4j endpoint is reachable from where the script runs.

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/ingest_folder.py" \
  --url "${user_config.graphiti_url}" \
  --group-id "<resolved-from-step-1>" \
  --path "$ARGUMENTS" \
  --neo4j-http "http://localhost:7474" --neo4j-user neo4j --neo4j-password "$NEO4J_PASSWORD" \
  --dry-run
```

Show the user the plan output (episode count, group_id, first ~10 episode names — each tagged `[new]`/`[changed]`/note the "N confirmed already present" count). Wait for confirmation: "proceed? y/n".

## Step 3 — write

If the user confirmed, re-run without `--dry-run` (same flags). Report the final summary line (`done: wrote N (M replaced), failed F`) to the user.

```bash
python "${CLAUDE_PLUGIN_ROOT}/scripts/ingest_folder.py" \
  --url "${user_config.graphiti_url}" \
  --group-id "<resolved-from-step-1>" \
  --path "$ARGUMENTS" \
  --neo4j-http "http://localhost:7474" --neo4j-user neo4j --neo4j-password "$NEO4J_PASSWORD"
```

## Resilience — why `--neo4j-http` matters

`add_memory` returns as soon as an episode is *queued*, not once it's actually processed — graphiti-mcp's queue is in-memory only and discards (never retries) an episode that fails after that point (a container restart, an exhausted API-credit balance, mid-batch). Without `--neo4j-http`, the dedupe state file only knows "the call didn't raise" and will happily skip an episode that was silently lost — a plain re-run looks clean while the graph is actually missing most of the backlog (this happened for real, 2026-09-06: two separate credit exhaustions each dropped hundreds of already-"submitted" episodes, undetected until someone thought to check Neo4j directly).

With `--neo4j-http`, Neo4j itself — not the local state file — decides what's already there: each run fetches the real (name -> uuid) map for this doc tree and only skips a chunk confirmed present. Anything missing (whatever the reason) gets resubmitted automatically. This also makes a monthly re-ingest incremental almost for free: the local state file tracks each position's last-ingested content hash purely to detect a genuinely CHANGED file, deleting the stale episode before submitting the new content — unchanged files cost nothing to re-run against.

First run migrating an existing doc tree onto `--neo4j-http` (no local per-name hash history yet) treats "present in Neo4j, no local record" as confirmed-done and backfills the hash rather than assuming "changed" — it will NOT delete and re-submit your existing corpus the first time you add this flag.

## Code-heavy doc trees: `--suppress-code-entities`

If the user is ingesting a project's `docs/` tree where the content references many NPM packages, Composer packages, infrastructure components, file paths, and class names (typical of Node.js / PHP backend docs), warn them that without suppression the graph fills with low-value Component nodes (express, body-parser, nginx, php-fpm, file paths, etc.) that duplicate what pb-codegraph already indexes structurally.

Ask: "Is this a code-heavy doc tree where you want code references suppressed? (recommended for Node.js / PHP backend docs; NOT recommended for ADR-style docs that discuss class-X-vs-class-Y decisions)"

If yes, append `--suppress-code-entities` to both the dry-run and the real command. The flag tells the extractor to skip NPM packages, file paths, class names, and generic infra refs — while keeping business vendors (Cliniko, Stripe, Telnyx, etc.) and vendor verdicts intact.

## Notes

- Default file types ingested: `*.md`, `*.markdown`, `*.txt`, `*.rst`. Override with `--include '*.md,*.org'` etc.
- Default chunk size: ~1500 words. Override with `--target-words 1000`.
- State file `.pb-graphiti-ingest.json` is written in the CURRENT working directory. Re-runs from the same cwd skip already-ingested chunks. Pass `--reingest` to force a full re-write.
- Reference time on each episode defaults to file mtime (bi-temporal: Graphiti records both ingestion time AND when the source content was created). Override globally with `--reference-time 2026-01-15T00:00:00Z`.
