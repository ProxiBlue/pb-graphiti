"""Usage-limit pause flag + private spool for the consolidate hook (host-tickets #20).

When the account is at its Claude usage limit, the headless extractor fails
(the CLI prints e.g. "You've hit your weekly limit · resets 4pm (...)" and
exits 1). Instead of dropping the session, the hook spools its payload here
and drains it after a later extraction proves the limit has cleared.

Pause flag: $CLAUDE_CONFIG_DIR/state/usage-paused ({"resets_at": epoch, ...}),
same file and format as claude-skills-central/scripts/claude-usage-gate.sh, so
cron jobs and this hook share one view per account. Spool items record the
account (config dir) and only that account drains them.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

LIMIT_RE = re.compile(r"hit your ([a-z0-9-]+ )?limit|usage limit reached|limit reached\|[0-9]{9,}", re.I)
PROBE_SECONDS = 1800          # unknown reset time → try again in 30 min
SPOOL_MAX_AGE = 14 * 86400    # older items are dropped (transcripts move on)


def is_limit_text(text: str) -> bool:
    return bool(text and LIMIT_RE.search(text))


def account() -> str:
    return os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")


def flag_path() -> Path:
    return Path(account()) / "state" / "usage-paused"


def paused(now: float | None = None) -> int | None:
    """resets_at epoch while the flag is in force, else None (expired flag removed)."""
    now = time.time() if now is None else now
    p = flag_path()
    try:
        r = int(json.loads(p.read_text()).get("resets_at", 0))
    except (OSError, ValueError, AttributeError):
        return None
    if r > now:
        return r
    try:
        p.unlink()
    except OSError:
        pass
    return None


def mark_limited(text: str) -> int:
    """Set the pause flag (keep a later existing reset). Returns resets_at."""
    now = int(time.time())
    r = now + PROBE_SECONDS
    cur = paused(now)
    if cur and cur > r:
        return cur
    p = flag_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"resets_at": r, "why": f"limit text: {text.strip()[:80]}",
                                   "set_at": now}))
        tmp.replace(p)
    except OSError:
        pass
    return r


def spool_dir() -> Path:
    home = os.environ.get("PB_GRAPHITI_HOME") or str(Path.home() / ".pb-graphiti")
    d = Path(home) / "spool"
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def spool(event: str, payload: dict) -> Path | None:
    try:
        d = spool_dir()
        p = d / f"{time.time_ns()}-{event}.json"
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"event": event, "payload": payload, "account": account(),
                       "spooled_at": int(time.time())}, fh)
        return p
    except OSError:
        return None


def pending() -> list[tuple[Path, dict]]:
    """This account's spooled items, oldest first. Drops stale/broken ones."""
    out: list[tuple[Path, dict]] = []
    try:
        files = sorted(spool_dir().glob("*.json"))
    except OSError:
        return out
    me, now = account(), time.time()
    for p in files:
        try:
            item = json.loads(p.read_text())
        except (OSError, ValueError):
            p.unlink(missing_ok=True)
            continue
        if item.get("account") != me:
            continue
        if now - item.get("spooled_at", 0) > SPOOL_MAX_AGE:
            p.unlink(missing_ok=True)
            continue
        out.append((p, item))
    return out
