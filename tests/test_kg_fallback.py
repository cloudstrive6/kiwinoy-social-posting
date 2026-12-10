"""Offline contract tests. No model, repository, or publishing access."""
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from core import claude_code as client


def result(value, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(value), "unrelated warning")


def quota():
    return result({"is_error": True, "result": "You've hit your weekly limit · resets Fri",
                   "usage": "x" * 2500}, 1)


def reply(search=False):
    records = []
    if search:
        records.append({"type": "item.completed", "item": {"type": "web_search", "query": "check"}})
    records.extend([{"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
                    {"type": "turn.completed"}])
    return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, records)), "")


class Fallback(unittest.TestCase):
    def setUp(self):
        for p in [patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "1", "KG_CODEX_HOME": "/test",
                                          "CLAUDE_CODE_OAUTH_TOKEN": "dummy", "ANTHROPIC_API_KEY": "dummy",
                                          "OPENAI_API_KEY": "dummy", "POSTFORME_API_KEY": "dummy"}),
                  patch.object(Path, "is_file", return_value=True)]:
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(subprocess, "run")
        self.call = p.start()
        self.addCleanup(p.stop)

    def test_primary(self):
        self.call.return_value = result({"result": "usage limit explained"})
        self.assertEqual(client.run("p"), "usage limit explained")
        self.assertEqual(self.call.call_count, 1)

    def test_quota_and_isolated_environment(self):
        self.call.side_effect = [quota(), reply()]
        self.assertEqual(client.run("p"), "ok")
        cmd = self.call.call_args.args[0]
        self.assertIn("read-only", cmd)
        self.assertIn('web_search="disabled"', cmd)
        self.assertIn("features.shell_tool=false", cmd)
        self.assertEqual(set(self.call.call_args.kwargs["env"]), {"HOME", "CODEX_HOME", "PATH", "LANG"})

    def test_bad_login_timeout_and_rate_limit_do_not_switch(self):
        for error in [result({"result": "invalid login"}, 1), result({"result": "rate_limit"}, 1),
                      subprocess.TimeoutExpired("claude", 1)]:
            self.call.reset_mock()
            self.call.side_effect = [error]
            with self.assertRaises(client.ClaudeCodeError):
                client.run("p")
            self.assertEqual(self.call.call_count, 1)

    def test_verified_research(self):
        self.call.side_effect = [quota(), reply(True)]
        self.assertEqual(client.run("p", web=True), "ok")
        self.assertIn('web_search="live"', self.call.call_args.args[0])

    def test_no_search_no_verdict(self):
        self.call.side_effect = [quota(), reply()]
        with self.assertRaisesRegex(client.ClaudeCodeError, "missing required search"):
            client.run("p", web=True)

    def test_missing_login(self):
        del os.environ["KG_CODEX_HOME"]
        self.call.side_effect = [quota()]
        with self.assertRaisesRegex(client.ClaudeCodeError, "CODEX_AUTH_KG"):
            client.run("p")

    def test_images_are_explicit(self):
        self.call.side_effect = [quota(), reply()]
        with patch.object(Path, "resolve", return_value=Path("frame.jpg")):
            self.assertEqual(client.run("p", allowed_tools="Read", images=["frame.jpg"]), "ok")
        self.assertIn("--image", self.call.call_args.args[0])

    def test_failed_backup_does_not_retry_paid(self):
        self.call.side_effect = [quota(), result({}, 1)]
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p")
        self.assertEqual(self.call.call_count, 2)

    def test_workflow(self):
        job = yaml.safe_load(Path(".github/workflows/reels.yml").read_text(encoding="utf8"))["jobs"]["reel"]
        self.assertEqual(job["env"]["KG_SUBSCRIPTION_ONLY"], "1")
        self.assertNotIn("ANTHROPIC_API_KEY", job["env"])
        self.assertNotIn("OPENAI_API_KEY", job["env"])
        self.assertNotIn("CODEX_AUTH_KG", job["env"])
        self.assertEqual(job["if"], "inputs.fallback_smoke != true")
        smoke = yaml.safe_load(Path(".github/workflows/reels.yml").read_text(encoding="utf8"))["jobs"]["fallback-smoke"]
        self.assertIn("refs/heads/main", smoke["if"])
        self.assertEqual(smoke["permissions"], {"contents": "read"})
        self.assertFalse(smoke["steps"][0]["with"]["persist-credentials"])
        self.assertNotIn("python run.py", str(smoke))
        self.assertNotIn("CODEX_AUTH_WRITE_TOKEN", str(smoke))
