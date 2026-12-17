"""host-tickets #20: consolidate hook vs the Claude usage limit.

A SessionEnd that lands while the account is at its limit used to log
"claude exited 1: " then "nothing worth saving" and drop the session. Now:
limit → spool the payload privately + set the pause flag; plain error →
"extraction failed"; empty → "nothing worth saving"; after the limit clears a
successful run drains the spool.

Run: python3 -m unittest discover -s tests   (from the plugin root)
"""
from __future__ import annotations

import io
import json
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

LIMIT_OUT = "You've hit your weekly limit · resets 4pm (Australia/Perth)"
EPISODES = json.dumps([{"name": "a fact", "episode_body": "body", "group_id": "fleet"}])


class FakeClient:
    writes: list[dict] = []

    def __init__(self, url):
        pass

    def initialize(self):
        pass

    def add_memory(self, **kw):
        FakeClient.writes.append(kw)


fake_mod = types.ModuleType("graphiti_client")
fake_mod.GraphitiClient = FakeClient
fake_mod.GraphitiError = RuntimeError
sys.modules["graphiti_client"] = fake_mod

import consolidate_hook as ch  # noqa: E402
import usage_spool as us  # noqa: E402


class LimitSpoolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = {
            "PB_GRAPHITI_HOME": str(self.tmp / "pbg"),
            "CLAUDE_CONFIG_DIR": str(self.tmp / "acct-a"),
            "PATH": f"{self.tmp / 'bin'}:{os.environ['PATH']}",
        }
        self._old = {k: os.environ.get(k) for k in [*self.env, "PB_GRAPHITI_HOOK_ACTIVE",
                                                     "PB_GRAPHITI_CONSOLIDATE_HEADLESS"]}
        os.environ.update(self.env)
        os.environ.pop("PB_GRAPHITI_HOOK_ACTIVE", None)
        os.environ.pop("PB_GRAPHITI_CONSOLIDATE_HEADLESS", None)
        (self.tmp / "bin").mkdir()
        self.calls = self.tmp / "calls"
        self.fake_claude("", 0)
        FakeClient.writes = []
        self.n = 0

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def fake_claude(self, out: str, rc: int):
        p = self.tmp / "bin" / "claude"
        p.write_text("#!/bin/sh\n"
                     f"echo x >> '{self.calls}'\n"
                     f"cat <<'OUT'\n{out}\nOUT\n"
                     f"exit {rc}\n")
        p.chmod(0o755)

    def ncalls(self) -> int:
        return len(self.calls.read_text().splitlines()) if self.calls.exists() else 0

    def fire(self, event="session-end") -> str:
        self.n += 1
        tr = self.tmp / f"t{self.n}.jsonl"
        tr.write_text(json.dumps({"type": "user", "message": {"role": "user",
                      "content": f"decided thing {self.n}"}}) + "\n")
        os.environ[ch.PAYLOAD_ENV] = json.dumps(
            {"transcript_path": str(tr), "session_id": f"sess{self.n}xxxx", "cwd": str(self.tmp)})
        buf = io.StringIO()
        with redirect_stdout(buf):
            ch.main(event, detached=True)
        return buf.getvalue()

    def spooled(self) -> list[Path]:
        d = self.tmp / "pbg" / "spool"
        return sorted(d.glob("*.json")) if d.exists() else []

    def flag(self) -> Path:
        return self.tmp / "acct-a" / "state" / "usage-paused"

    # --- cases -------------------------------------------------------------
    def test_limit_text_spools_and_flags(self):
        self.fake_claude(LIMIT_OUT, 1)
        log = self.fire()
        self.assertIn("deferred (limit)", log)
        self.assertNotIn("nothing worth saving", log)
        self.assertEqual(len(self.spooled()), 1)
        self.assertTrue(self.flag().exists())
        self.assertGreater(json.loads(self.flag().read_text())["resets_at"], time.time())

    def test_spool_is_private(self):
        self.fake_claude(LIMIT_OUT, 1)
        self.fire()
        f = self.spooled()[0]
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(f.parent.stat().st_mode), 0o700)

    def test_live_flag_skips_claude_call(self):
        self.flag().parent.mkdir(parents=True)
        self.flag().write_text(json.dumps({"resets_at": int(time.time()) + 600, "why": "five_hour"}))
        self.fake_claude(EPISODES, 0)
        log = self.fire()
        self.assertEqual(self.ncalls(), 0)
        self.assertIn("deferred (limit)", log)
        self.assertEqual(len(self.spooled()), 1)

    def test_plain_error_is_not_nothing_worth_saving(self):
        self.fake_claude("boom: auth broke", 1)
        log = self.fire()
        self.assertIn("extraction failed", log)
        self.assertIn("boom", log)
        self.assertNotIn("nothing worth saving", log)
        self.assertEqual(self.spooled(), [])
        self.assertFalse(self.flag().exists())

    def test_empty_result_still_nothing_worth_saving(self):
        self.fake_claude("[]", 0)
        self.assertIn("nothing worth saving", self.fire())

    def test_drain_after_reset(self):
        self.fake_claude(LIMIT_OUT, 1)
        self.fire()
        self.fire()
        self.assertEqual(len(self.spooled()), 2)
        # limit clears: flag expired, claude works again
        self.flag().write_text(json.dumps({"resets_at": int(time.time()) - 5}))
        self.fake_claude(EPISODES, 0)
        log = self.fire()
        self.assertEqual(self.spooled(), [])
        self.assertEqual(len(FakeClient.writes), 3)   # new session + 2 drained
        self.assertIn("drained 2", log)

    def test_drain_stops_on_new_limit(self):
        self.fake_claude(LIMIT_OUT, 1)
        self.fire()
        self.flag().unlink()
        # now: the new session extracts fine, but the drained one hits the limit
        script = self.tmp / "bin" / "claude"
        script.write_text("#!/bin/sh\n"
                          f"echo x >> '{self.calls}'\n"
                          f"n=$(wc -l < '{self.calls}')\n"
                          f"if [ \"$n\" -le 2 ]; then echo '{EPISODES}'; exit 0; fi\n"
                          f"echo \"{LIMIT_OUT}\"; exit 1\n")
        script.chmod(0o755)
        log = self.fire()
        self.assertEqual(len(self.spooled()), 1, log)   # kept for next time
        self.assertTrue(self.flag().exists())

    def test_other_account_items_not_drained(self):
        self.fake_claude(LIMIT_OUT, 1)
        self.fire()
        self.flag().unlink()
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "acct-b")
        self.fake_claude(EPISODES, 0)
        self.fire()
        self.assertEqual(len(self.spooled()), 1)   # acct-a item waits for acct-a
        self.assertEqual(len(FakeClient.writes), 1)

    def test_limit_text_classifier(self):
        for s in (LIMIT_OUT, "You've hit your session limit · resets 3am",
                  "Claude AI usage limit reached|1797522976"):
            self.assertTrue(us.is_limit_text(s), s)
        self.assertFalse(us.is_limit_text("rate of change limit exceeded in parser"))


if __name__ == "__main__":
    unittest.main()
