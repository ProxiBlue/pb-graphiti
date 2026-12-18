#!/usr/bin/env python3
"""
Ingest a folder of documents into Graphiti as episodes.

Walks the folder, chunks each document (markdown by ## headings; plain text
by paragraph cluster, ≤target_words per chunk), and posts each chunk to the
MCP server's add_memory tool.

Dedupe / resilience: add_memory returns as soon as the episode is QUEUED,
not once it's actually processed (the server processes episodes in the
background — see graphiti_mcp_server.py's add_memory docstring). A dedupe
state file that only records "the call didn't raise" therefore lies the
moment anything downstream fails after that point: a container restart, an
exhausted API-credit balance, or graphiti-mcp's queue itself (which discards
a failed item rather than retrying it) all silently drop episodes that a
plain re-run would then skip, believing them already done.

--neo4j-http (recommended) fixes this by making Neo4j itself — not the local
state file — the source of truth for "is this episode actually in the
graph". Each run fetches the existing (name -> uuid) map for this doc tree
directly from Neo4j and only skips a chunk if its name is confirmed present;
anything missing (never submitted, or submitted-then-lost) gets (re)submitted
automatically, no manual state surgery required. This also gives incremental
updates almost for free: the local state file (keyed by episode name, not a
flat hash set) remembers each position's last-ingested content hash purely
to detect a CHANGED file — when a position's hash differs from last time,
the stale episode(s) are deleted (via delete_episode) before the new content
is submitted, so a monthly re-run only touches what actually changed instead
of re-submitting (or worse, duplicating) the whole corpus.

Without --neo4j-http, the script falls back to the original hash-only local
dedupe (unchanged behavior — existing callers that haven't set this up yet
are not affected).

Reference time: file mtime is used unless --reference-time is given.

Usage:
    python ingest_folder.py \\
        --url http://localhost:8765/mcp \\
        --group-id myproject \\
        --path ./docs \\
        --neo4j-http http://localhost:7474 --neo4j-user neo4j --neo4j-password *** \\
        [--dry-run] [--reingest] [--target-words 1500] \\
        [--include '*.md,*.txt'] [--source-prefix 'doc:']
"""

from __future__ import annotations

import argparse
import base64
import datetime
import fnmatch
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterable

from graphiti_client import GraphitiClient, GraphitiError

DEFAULT_INCLUDE = ("*.md", "*.markdown", "*.txt", "*.rst")
STATE_FILE = ".pb-graphiti-ingest.json"


def load_state(state_path: Path) -> dict:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text())
        except json.JSONDecodeError:
            print(f"WARN: corrupt state file {state_path}, starting fresh", file=sys.stderr)
    return {}


def save_state(state_path: Path, state: dict) -> None:
    state_path.write_text(json.dumps(state, indent=2, sort_keys=True))


def content_hash_map(state: dict, group_id: str) -> dict[str, str]:
    """Per-episode-name -> last-known content hash, for change detection.
    Auto-migrates the legacy flat-list-of-hashes schema (pre-neo4j-verify) to
    an empty map — safe: with --neo4j-http, "is it done" is re-verified
    against Neo4j regardless of what this map says; without it, the caller
    is on the legacy path and this function is never consulted."""
    raw = state.get(group_id)
    if isinstance(raw, dict):
        return dict(raw)
    return {}


def chunk_hash(file_rel: str, chunk_index: int, body: str) -> str:
    h = hashlib.sha256()
    h.update(file_rel.encode("utf-8"))
    h.update(str(chunk_index).encode("utf-8"))
    h.update(body.encode("utf-8"))
    return h.hexdigest()[:16]


def chunk_markdown(text: str, target_words: int) -> list[tuple[str, str]]:
    """Split markdown on ## (and lower) headings. Falls back to paragraph clusters if no headings.
    Returns list of (heading_or_first_line, body) tuples."""
    parts = re.split(r"^(#{2,6}\s+.*)$", text, flags=re.MULTILINE)
    out: list[tuple[str, str]] = []
    if len(parts) <= 1:
        return chunk_paragraphs(text, target_words)
    # parts alternates: preamble, heading, body, heading, body, ...
    preamble = parts[0].strip()
    if preamble:
        out.extend(chunk_paragraphs(preamble, target_words, title_prefix="(preamble)"))
    for i in range(1, len(parts), 2):
        heading = parts[i].strip().lstrip("#").strip()
        body = parts[i + 1] if i + 1 < len(parts) else ""
        if not body.strip():
            continue
        # If the section is still too big, recursively split it.
        for sub_title, sub_body in chunk_paragraphs(body, target_words, title_prefix=heading):
            out.append((sub_title, sub_body))
    return out


def merge_small_sections(chunks: list[tuple[str, str]], target_words: int) -> list[tuple[str, str]]:
    """Coalesce adjacent (title, body) chunks — same file, in document order —
    up to target_words, for doc trees with many small ## sections (a reference
    page with one heading per XML tag, say) that would otherwise mint one
    tiny episode per heading regardless of size. Off by default (see
    --merge-sections) since it changes chunk boundaries/hashes and would
    make a bare re-run of an existing ingest re-ingest everything as "new".
    Each merged-in chunk's own heading is kept as a literal '## title' line
    at the top of its slice, so section context survives the merge."""
    out: list[tuple[str, str]] = []
    buf_titles: list[str] = []
    buf_bodies: list[str] = []
    word_count = 0
    for title, body in chunks:
        body_words = len(body.split())
        if word_count + body_words > target_words and buf_bodies:
            out.append((buf_titles[0], "\n\n".join(buf_bodies)))
            buf_titles, buf_bodies, word_count = [], [], 0
        # Re-attach the heading once this section is folded into a merged
        # slice (first section in a buffer keeps its title as the episode
        # name already, so only prefix from the 2nd section onward).
        piece = body if not buf_bodies else f"## {title}\n\n{body}"
        buf_titles.append(title)
        buf_bodies.append(piece)
        word_count += body_words
    if buf_bodies:
        out.append((buf_titles[0], "\n\n".join(buf_bodies)))
    return out


def chunk_paragraphs(text: str, target_words: int, title_prefix: str = "") -> list[tuple[str, str]]:
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    chunks: list[tuple[str, str]] = []
    buf: list[str] = []
    word_count = 0
    for para in paragraphs:
        para_words = len(para.split())
        if word_count + para_words > target_words and buf:
            body = "\n\n".join(buf)
            title = title_prefix or buf[0][:80]
            chunks.append((title, body))
            buf = []
            word_count = 0
        buf.append(para)
        word_count += para_words
    if buf:
        body = "\n\n".join(buf)
        title = title_prefix or buf[0][:80]
        chunks.append((title, body))
    return chunks


def iter_files(root: Path, patterns: Iterable[str]) -> Iterable[Path]:
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if any(fnmatch.fnmatch(p.name, pat) for pat in patterns):
            yield p


class Neo4jHttpError(Exception):
    pass


def neo4j_cypher(http_url: str, user: str, password: str, statement: str, params: dict) -> list[dict]:
    """POST one Cypher statement to Neo4j's HTTP transaction endpoint
    (/db/neo4j/tx/commit) and return its `data` rows. stdlib-only, matching
    graphiti_client.py's own no-dependencies style."""
    url = http_url.rstrip("/") + "/db/neo4j/tx/commit"
    body = json.dumps({"statements": [{"statement": statement, "parameters": params}]}).encode("utf-8")
    auth = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
    req = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Basic {auth}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as e:
        raise Neo4jHttpError(f"Neo4j HTTP request failed: {e}")
    if payload.get("errors"):
        raise Neo4jHttpError(f"Neo4j returned errors: {payload['errors']}")
    return payload["results"][0]["data"]


def neo4j_existing_episodes(
    http_url: str, user: str, password: str, group_id: str, root_prefix: str
) -> dict[str, list[str]]:
    """name -> [uuid, ...] for every Episodic node already in the graph for
    this group_id whose source_description starts with this ingest's file://
    root — i.e. the ground truth for what THIS doc tree has actually landed,
    independent of any local state file."""
    rows = neo4j_cypher(
        http_url, user, password,
        "MATCH (e:Episodic) WHERE e.group_id = $group_id "
        "AND e.source_description STARTS WITH $prefix "
        "RETURN e.name AS name, e.uuid AS uuid",
        {"group_id": group_id, "prefix": root_prefix},
    )
    existing: dict[str, list[str]] = {}
    for row in rows:
        name, uuid = row["row"]
        existing.setdefault(name, []).append(uuid)
    return existing


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True, help="Graphiti MCP URL (e.g. http://localhost:8765/mcp)")
    ap.add_argument("--group-id", required=True, help="Graphiti group_id (use 'fleet' or your project id)")
    ap.add_argument("--path", required=True, help="Folder to ingest")
    ap.add_argument("--include", default=",".join(DEFAULT_INCLUDE), help="Comma-separated glob patterns (default: *.md,*.markdown,*.txt,*.rst)")
    ap.add_argument("--target-words", type=int, default=1500, help="Target words per chunk")
    ap.add_argument("--merge-sections", action="store_true", help="Coalesce adjacent small ## sections up to target-words instead of one episode per heading (off by default — changes chunk hashes, see merge_small_sections docstring)")
    ap.add_argument("--source-prefix", default="", help="Optional prefix prepended to source_description (default: file:// URI of absolute path; with prefix becomes <prefix><file://...>)")
    ap.add_argument("--reference-time", default=None, help="ISO timestamp for all episodes (default: file mtime)")
    ap.add_argument("--suppress-code-entities", action="store_true",
                    help="Tell Graphiti NOT to extract NPM packages, file paths, infrastructure components, "
                         "and other code-structural refs as entities. Opt-in (default OFF) because ADRs / "
                         "architecture docs may legitimately treat code refs as concepts. Turn ON when "
                         "ingesting code-heavy doc trees (e.g. a Node.js project's docs/) where you'd "
                         "otherwise drown the graph in 'express', 'body-parser', 'nginx' nodes that "
                         "duplicate what pb-codegraph already indexes structurally.")
    ap.add_argument("--dry-run", action="store_true", help="Plan only, do not write")
    ap.add_argument("--reingest", action="store_true", help="Ignore dedupe state, re-write everything")
    ap.add_argument("--state-file", default=STATE_FILE, help=f"Dedupe state file (default: {STATE_FILE} in CWD)")
    ap.add_argument("--neo4j-http", default=os.environ.get("NEO4J_HTTP_URL"),
                    help="Neo4j HTTP endpoint (e.g. http://localhost:7474) — when given, Neo4j itself is "
                         "the source of truth for what's already ingested (resilient to lost/failed "
                         "episodes and enables incremental re-ingest on content change). Falls back to "
                         "env var NEO4J_HTTP_URL. Omit to keep the legacy hash-only local-state behavior.")
    ap.add_argument("--neo4j-user", default=os.environ.get("NEO4J_USER", "neo4j"))
    ap.add_argument("--neo4j-password", default=os.environ.get("NEO4J_PASSWORD"))
    args = ap.parse_args()

    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        print(f"ERROR: not a directory: {root}", file=sys.stderr)
        return 2

    verify = bool(args.neo4j_http)
    if verify and not args.neo4j_password:
        print("ERROR: --neo4j-http given but no password (--neo4j-password or $NEO4J_PASSWORD)", file=sys.stderr)
        return 2

    patterns = [p.strip() for p in args.include.split(",") if p.strip()]
    state_path = Path(args.state_file).resolve()
    state = {} if args.reingest else load_state(state_path)

    # Legacy path (no --neo4j-http): flat hash-seen set, exactly as before.
    seen = set() if verify else set(
        state.get(args.group_id, []) if not isinstance(state.get(args.group_id), dict) else []
    )
    # Verified path: name -> last-known content hash, for change detection only.
    last_hash = {} if not verify else content_hash_map(state, args.group_id)

    root_prefix = f"file://{root}"
    existing: dict[str, list[str]] = {}
    if verify:
        try:
            existing = neo4j_existing_episodes(
                args.neo4j_http, args.neo4j_user, args.neo4j_password, args.group_id, root_prefix
            )
        except Neo4jHttpError as e:
            print(f"ERROR verifying against Neo4j: {e}", file=sys.stderr)
            return 1
        print(f"neo4j: {len(existing)} episode(s) already present for this tree in group_id={args.group_id!r}")

    # Build the full plan: one entry per chunk, tagged with the action to take.
    # action: "skip" (confirmed present, unchanged), "new" (not present yet),
    #         "changed" (present under a different content hash — replace it).
    plan: list[dict] = []
    for f in iter_files(root, patterns):
        rel = str(f.relative_to(root))
        abs_path = str(f.resolve())
        file_uri = f"file://{abs_path}"
        text = f.read_text(encoding="utf-8", errors="replace")
        chunks = chunk_markdown(text, args.target_words) if f.suffix.lower() in {".md", ".markdown"} else chunk_paragraphs(text, args.target_words)
        if args.merge_sections:
            chunks = merge_small_sections(chunks, args.target_words)
        if not chunks:
            continue
        mtime = datetime.datetime.fromtimestamp(f.stat().st_mtime, tz=datetime.timezone.utc).isoformat()
        for idx, (title, body) in enumerate(chunks):
            h = chunk_hash(rel, idx, body)
            name = f"{rel}#{idx} — {title}"[:120]

            if verify:
                prior_hash = last_hash.get(name)
                present_uuids = existing.get(name, [])
                if present_uuids and prior_hash is None:
                    # Exists in Neo4j but we have no local hash history for
                    # it — either the very first run under --neo4j-http
                    # (migrating off the legacy flat-hash state), or state
                    # was lost/reset independently of the graph. Either way,
                    # presence in Neo4j is itself the proof this content was
                    # ingested; backfill the hash rather than assuming
                    # "changed" and paying to delete+resubmit identical
                    # content.
                    action = "skip"
                    last_hash[name] = h
                elif present_uuids and prior_hash == h:
                    action = "skip"
                elif present_uuids:
                    action = "changed"
                else:
                    action = "new"
            else:
                if h in seen:
                    continue
                action = "new"

            if action == "skip":
                continue

            # Embed the source URI in the episode body too, so when Graphiti
            # extracts entities, the source link is preserved as part of the
            # extracted facts' provenance (the entity summary can reference it).
            cited_body = f"Source: {file_uri} (chunk {idx})\n\n{body}"
            plan.append({
                "hash": h,
                "name": name,
                "body": cited_body,
                "source_description": f"{args.source_prefix}{file_uri}",
                "reference_time": args.reference_time or mtime,
                "action": action,
                "stale_uuids": existing.get(name, []) if action == "changed" else [],
            })

    if verify and not args.dry_run:
        # Persist any hashes backfilled during the skip-with-no-local-history
        # case above, even if every chunk in this tree turns out to need no
        # writes at all this run (the loop below never executes then).
        state[args.group_id] = last_hash
        save_state(state_path, state)

    n_new = sum(1 for e in plan if e["action"] == "new")
    n_changed = sum(1 for e in plan if e["action"] == "changed")
    print(f"plan: {len(plan)} episode(s) to write to group_id={args.group_id!r} from {root} "
          f"({n_new} new, {n_changed} changed" + (f", {len(existing) - n_changed} confirmed already present)" if verify else ")"))
    if args.dry_run:
        for ep in plan[:10]:
            print(f"  - [{ep['action']}] {ep['name']} ({len(ep['body'].split())} words)")
        if len(plan) > 10:
            print(f"  ... +{len(plan) - 10} more")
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

    # Folder docs (meeting transcripts, ADRs, runbooks, PRDs) are precisely
    # where deployment procedures, sequence constraints, and design decisions
    # live. By default we do NOT suppress Component entities because folder
    # docs may legitimately treat code references as concepts (e.g., an ADR
    # explaining why class X was chosen over class Y). For code-heavy doc
    # trees where Component extraction creates noise (e.g. a Node.js
    # project's docs/), opt in via --suppress-code-entities.
    extract_instructions = (
        "Extract ALL domain knowledge from this document. Be thorough — "
        "this graph is the project brain. Capture:\n"
        "- People: authors, contributors, decision-makers, clients\n"
        "- Vendors and third-party services\n"
        "- Business features and product decisions with their rationale\n"
        "- Root causes of bugs and incidents, and how they were resolved\n"
        "- Client/customer requirements and preferences\n"
        "- Deployment procedures, sequencing constraints, and prerequisites "
        "(e.g. 'module must be disabled before running migration', "
        "'run X before enabling Y or Z will break')\n"
        "- Operational runbooks: specific commands, flags, and the order they "
        "must be run in\n"
        "- Warnings and 'do this before that' constraints\n"
        "- Rollback procedures and known failure modes\n"
        "- Configuration decisions: which config keys, what values, why\n"
        "- Integration decisions: which systems talk to which, in what order\n"
        "- Scope decisions: what was explicitly included or excluded and why\n"
        "- Architectural rationale: why this approach was chosen over alternatives"
    )

    extract_kwargs: dict = {"custom_extraction_instructions": extract_instructions}
    if args.suppress_code_entities:
        extract_kwargs["excluded_entity_types"] = ["Component"]
        extract_kwargs["custom_extraction_instructions"] = extract_instructions + (
            "\n\nDO NOT extract as entities any of the following — they belong "
            "in a code-graph index (pb-codegraph), not in the domain knowledge graph:\n"
            "- NPM / Composer / pip package names (express, body-parser, lodash, "
            "  axios, react, debug, dotenv, etc.)\n"
            "- Generic infrastructure runtime references (Node.js, php-fpm, nginx, "
            "  Apache, systemd, Docker, etc.) UNLESS the document is making a "
            "  business decision ABOUT one of them\n"
            "- File paths (anything ending in .js, .ts, .php, .py, .json, .xml; "
            "  anything containing slashes that looks like a relative path)\n"
            "- Class names / function names / method names\n"
            "- Environment variable names treated as standalone entities (DEBUG, "
            "  NODE_ENV, PATH, etc.)\n"
            "- Generic HTTP status codes, error messages, or shell commands\n\n"
            "DO still extract: the project's KEY business vendors (e.g. Cliniko, "
            "Stripe, Telnyx, Retell AI), client/customer references, vendor "
            "VERDICTS (e.g. 'we chose Honeycomb over Datadog because...'). "
            "The distinction is intent vs. mechanism — a tool used incidentally "
            "is noise; a tool with a decision attached is signal."
        )

    written = 0
    replaced = 0
    failed = 0
    for ep in plan:
        # Content changed at this position — remove the stale episode(s)
        # first so the graph doesn't accumulate superseded doc versions.
        # Best-effort: a delete failure is logged but does not block the
        # (re)submission — an orphaned stale episode is a minor cleanup
        # item, not a reason to leave the update out of the graph.
        for stale_uuid in ep.get("stale_uuids", []):
            try:
                client.call_tool("delete_episode", {"uuid": stale_uuid})
            except GraphitiError as e:
                print(f"  ! could not delete stale episode {stale_uuid} for {ep['name']}: {e}", file=sys.stderr)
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
            if ep["action"] == "changed":
                replaced += 1
            written += 1
            print(f"  + [{ep['action']}] {ep['name']}")
            if verify:
                last_hash[ep["name"]] = ep["hash"]
                state[args.group_id] = last_hash
            else:
                state[args.group_id] = sorted(seen)
            # Flush state after every write so a Ctrl-C doesn't re-ingest the world.
            save_state(state_path, state)
        except GraphitiError as e:
            failed += 1
            print(f"  ! {ep['name']}: {e}", file=sys.stderr)

    print(f"\ndone: wrote {written} ({replaced} replaced), failed {failed}")
    if verify and failed:
        print("note: failed submissions are NOT recorded as done — the next run "
              "will see them as still missing from Neo4j and retry automatically.")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
