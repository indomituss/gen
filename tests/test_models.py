import json
import subprocess
import unittest
from unittest.mock import patch
from indomitus import models

class CodexTests(unittest.TestCase):
    def result(self, events, code=0):
        return subprocess.CompletedProcess([], code, "\n".join(json.dumps(e) for e in events), "")

    @patch("indomitus.models.shutil.which", return_value="codex.cmd")
    @patch("indomitus.models.subprocess.run")
    def test_stdin_and_usage(self, run, which):
        run.return_value = self.result([
            {"type": "item.completed", "item": {"type": "agent_message", "text": '["ok"]'}},
            {"type": "turn.completed", "usage": {"input_tokens": 11, "output_tokens": 4}}])
        prompt = 'quotes "hello" and \u0939\u093f\u0928\u094d\u0926\u0940'
        self.assertEqual(models._astra(prompt), '["ok"]')
        self.assertTrue(run.call_args.kwargs["input"].endswith(prompt))
        self.assertIn("gpt-6-astra", run.call_args.args[0])
        self.assertEqual(models.LAST_USAGE, {"tin": 11, "tout": 4})

    @patch("indomitus.models.shutil.which", return_value="codex.cmd")
    @patch("indomitus.models.subprocess.run")
    def test_failure_clears_usage(self, run, which):
        models.LAST_USAGE.update(tin=99, tout=99)
        run.return_value = self.result([{"type": "turn.failed", "error": {"message": "unavailable"}}])
        with self.assertRaises(RuntimeError):
            models._astra("test")
        self.assertEqual(models.LAST_USAGE, {"tin": 0, "tout": 0})

    def test_failed_result_is_not_cached(self):
        import tempfile
        from pathlib import Path
        from indomitus.pipeline import _cached
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prompts.json"
            def fail():
                raise ValueError("invalid")
            with self.assertRaises(ValueError):
                _cached(path, fail)
            self.assertFalse(path.exists())


class AstraFallbackTests(unittest.TestCase):
    def test_text_falls_back_to_claude_when_astra_limited(self):
        from unittest import mock
        with mock.patch.object(models, "_astra", side_effect=RuntimeError("You've hit your usage limit")), \
             mock.patch.object(models, "claude", return_value="from-claude") as cl:
            models._ASTRA_DOWN_UNTIL = 0
            self.assertEqual(models.codex("hi"), "from-claude")
            cl.assert_called_once()
            self.assertGreater(models._ASTRA_DOWN_UNTIL, 0)  # Astra skipped for a while after a usage limit
        models._ASTRA_DOWN_UNTIL = 0
