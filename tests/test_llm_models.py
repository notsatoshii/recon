"""Retired models (2026-12-29): the real reason is reported and the next model of the family takes over."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from recon import llm  # noqa: E402

GONE = json.dumps({"type": "error", "message": '{"status":400,"error":{"code":"model_not_found"}}'})


class Models(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        slugs = ["gpt-6-sol", "gpt-6.2-sol", "gpt-6.10-sol", "gpt-6-luna"]
        (Path(self.d.name) / "models_cache.json").write_text(json.dumps(
            {"models": [{"slug": s, "visibility": "list"} for s in slugs] + [{"slug": "gpt-9-sol", "visibility": "hide"}]}))
        env = {"CODEX_HOME": self.d.name, "RECON_LLM_PROVIDER": "codex", "RECON_MODEL_SYNTH": "gpt-5.6-sol",
               "RECON_MODEL_ANALYST": "gpt-5.6-terra"}
        self.p = [mock.patch.dict(os.environ, env), mock.patch.object(llm, "LOG_FILE", Path(self.d.name) / "l.log"),
                  mock.patch.object(llm.time, "sleep", lambda s: None), mock.patch.dict(llm._REPLACED, clear=True)]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in reversed(self.p):
            p.stop()
        self.d.cleanup()

    def test_newest_of_family_by_number_then_luna(self):
        self.assertEqual(llm.replacement_model("gpt-5.6-sol"), "gpt-6.10-sol")
        self.assertEqual(llm.replacement_model("gpt-5.6-terra"), "gpt-6-luna")

    def test_retired_model_switches_on_the_retry(self):
        used = []

        def run(cmd, **k):
            model = cmd[cmd.index("--model") + 1]
            used.append(model)
            if model == "gpt-5.6-sol":
                return subprocess.CompletedProcess(cmd, 1, GONE, "")
            Path(cmd[cmd.index("-o") + 1]).write_text("fine")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        with mock.patch.object(llm.subprocess, "run", run):
            self.assertEqual(llm.ask("hi", tier="synth"), "fine")
        self.assertEqual(used, ["gpt-5.6-sol", "gpt-6.10-sol"])
        self.assertEqual(llm.codex_model("lens")[0], "gpt-6.10-sol")

    def test_reason_comes_from_the_events(self):
        ev = json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}})
        with mock.patch.object(llm.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, ev, "")):
            with self.assertRaisesRegex(llm.LLMError, "usage limit reached"):
                llm._call_codex("x", "synth", None)


if __name__ == "__main__":
    unittest.main()
