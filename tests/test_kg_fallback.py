"""Offline contract tests. No model, repository, or publishing access."""
import json
import os
import subprocess
import tempfile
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


def reply(search=False, text="ok"):
    records = []
    if search:
        records.append({"type": "item.completed", "item": {"type": "web_search", "query": "check"}})
    records.extend([{"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                    {"type": "turn.completed"}])
    return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, records)), "")


def review(search=False, passed=True):
    return reply(search, json.dumps({"verdict": "pass" if passed else "revise",
                                     "reason": "" if passed else "unsupported detail"}))


class Fallback(unittest.TestCase):
    def setUp(self):
        for p in [patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "1", "KG_CODEX_HOME": "/test", "GITHUB_JOB": "test",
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
        self.call.side_effect = [quota(), reply(), review()]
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
        self.call.side_effect = [quota(), reply(True), review(True)]
        self.assertEqual(client.run("p", web=True), "ok")
        self.assertIn('web_search="live"', self.call.call_args.args[0])

    def test_no_search_no_verdict(self):
        self.call.side_effect = [quota(), reply(), review()]
        with self.assertRaisesRegex(client.ClaudeCodeError, "missing required search"):
            client.run("p", web=True)

    def test_missing_login(self):
        del os.environ["KG_CODEX_HOME"]
        self.call.side_effect = [quota()]
        with self.assertRaisesRegex(client.ClaudeCodeError, "CODEX_AUTH_KG"):
            client.run("p")

    def test_images_are_explicit(self):
        self.call.side_effect = [quota(), reply(), review()]
        with patch.object(Path, "resolve", return_value=Path("frame.jpg")):
            self.assertEqual(client.run("p", allowed_tools="Read", images=["frame.jpg"]), "ok")
        self.assertIn("--image", self.call.call_args.args[0])

    def test_failed_backup_does_not_retry_paid(self):
        self.call.side_effect = [quota(), result({}, 1)]
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p")
        self.assertEqual(self.call.call_count, 2)

    def test_separate_review(self):
        self.call.side_effect = [quota(), reply(text="original"), review()]
        self.assertEqual(client.run("p"), "original")
        writer, critic = self.call.call_args_list[-2:]
        self.assertNotEqual(writer.kwargs["cwd"], critic.kwargs["cwd"])
        self.assertIn("--ephemeral", critic.args[0])
        self.assertIn("independent editorial reviewer", critic.kwargs["input"])
        self.assertIn('"candidate": "original"', critic.kwargs["input"])

    def test_fresh_review_after_one_revision(self):
        self.call.side_effect = [quota(), reply(text="draft"), review(passed=False),
                                 reply(text="edited"), review()]
        self.assertEqual(client.run("p"), "edited")
        self.assertIn("unsupported detail", self.call.call_args_list[-2].kwargs["input"])
        self.assertNotIn("unsupported detail", self.call.call_args.kwargs["input"])
        self.assertEqual(self.call.call_count, 5)

    def test_second_rejection_stops(self):
        self.call.side_effect = [quota(), reply(), review(passed=False), reply(), review(passed=False)]
        with self.assertRaises(client._ReviewFailed):
            client.run("p")
        self.assertEqual(self.call.call_count, 5)

    def test_reviewer_needs_own_search(self):
        self.call.side_effect = [quota(), reply(True), review(False)]
        with self.assertRaisesRegex(client.ClaudeCodeError, "missing required search"):
            client.run("p", web=True)

    def test_review_rejects_malformed_or_missing_verdict(self):
        for text in ["pass", "{}", '{"verdict":"pass","reason":"unverified"}', 'null']:
            self.call.side_effect = [quota(), reply(), reply(text=text)]
            with self.assertRaises(client._ReviewFailed):
                client.run("p")

    def test_both_unavailable_telegram_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "GITHUB_JOB": "reel", "GITHUB_REPOSITORY": "example/test", "GITHUB_RUN_ID": "41",
                "RUNNER_TEMP": tmp}), patch("core.notify.telegram", return_value=True) as send:
            for _ in range(2):
                self.call.side_effect = [quota(), subprocess.TimeoutExpired("codex", 20)]
                with self.assertRaises(client.ClaudeCodeError):
                    client.run("not for logs")
            self.assertEqual(send.call_count, 2)
            self.assertIn("Trying Codex", send.call_args_list[0].args[0])
            self.assertIn("No paid retry", send.call_args_list[1].args[0])
            self.assertNotIn("not for logs", str(send.call_args_list))

    def test_no_smoke_or_normal_alerts(self):
        with patch("core.notify.telegram") as send:
            self.call.side_effect = [quota(), reply(), review()]
            self.assertEqual(client.run("p"), "ok")
            with patch.dict(os.environ, {"GITHUB_JOB": "reel"}):
                self.call.side_effect = [result({"result": "ordinary"})]
                self.assertEqual(client.run("p"), "ordinary")
            send.assert_not_called()

    def test_reviewer_unavailable_withholds_candidate(self):
        self.call.side_effect = [quota(), reply(), result({}, 1)]
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p")
        self.assertEqual(self.call.call_count, 3)

    def test_dedicated_jobs_have_separate_logins_and_serialization(self):
        expected = set("""analysis-shorts-release carousels commentary fact-topup ff7
            footage-log frame-test ig-poller longform post quotes ready-reels site-articles
            threads-footage threads-image threads tiktok trends twitch-clips""".split())
        names, groups = set(), set()
        for f in Path(".github/workflows").glob("*.yml"):
            src = f.read_text(encoding="utf8")
            if "./.github/actions/kg-codex" not in src:
                continue
            names.add(f.stem)
            workflow = yaml.safe_load(src)
            group = workflow["concurrency"]["group"]
            self.assertNotIn("$", group)
            self.assertNotIn(group, groups)
            self.assertFalse(workflow["concurrency"]["cancel-in-progress"])
            groups.add(group)
            job, = workflow["jobs"].values()
            setup, save = [step for step in job["steps"] if step.get("uses") == "./.github/actions/kg-codex"]
            key = "CODEX_AUTH_KG_" + f.stem.upper().replace("-", "_")
            self.assertEqual(setup["with"]["login"], "$"+"{{ secrets." + key + " }}")
            self.assertNotIn("CODEX_AUTH_WRITE_TOKEN", str(setup))
            self.assertEqual(save["with"], {"rotate": "true"})
            self.assertIn("env.KG_CODEX_HOME != ''", save["if"])
            self.assertIn("refs/heads/main", setup["if"])
            self.assertIn("refs/heads/main", save["if"])
            self.assertTrue(setup["continue-on-error"])
            self.assertTrue(save["continue-on-error"])
            self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", str(job))
            if f.stem == "footage-log":
                self.assertLess(src.index("rotate: 'true'"), src.index("gh workflow run footage-log.yml"))
            if f.stem == "ig-poller":
                self.assertIn("steps.check.outputs", setup["if"])
            if f.stem == "analysis-shorts-release":
                self.assertIn("fallback_slot != ''", setup["if"])
        self.assertEqual(names, expected)

    def test_unseeded_composite_does_not_install_or_enable(self):
        path = Path(".github/actions/kg-codex/action.yml")
        validate, install, save = yaml.safe_load(path.read_text(encoding="utf8"))["runs"]["steps"]
        self.assertIn("inputs.login != ''", validate["if"])
        self.assertLess(validate["run"].index("exit 0"), validate["run"].index("KG_SUBSCRIPTION_ONLY=1"))
        self.assertIn('auth_mode == "chatgpt"', validate["run"])
        self.assertIn("env.KG_CODEX_HOME != ''", install["if"])
        self.assertIn("inputs.rotate == 'true'", save["if"])
        self.assertNotIn("GH_TOKEN", str(validate))

    def test_unseeded_normal_claude_remains_available(self):
        del os.environ["KG_SUBSCRIPTION_ONLY"]
        del os.environ["KG_CODEX_HOME"]
        self.call.return_value = result({"result": "normal"})
        self.assertEqual(client.run("p"), "normal")
        self.assertEqual(self.call.call_count, 1)

    def test_new_vision_paths_attach_explicit_images(self):
        import ast
        for file in ("agents/photopost.py", "agents/quote.py", "core/frames.py",
                     "tools/footage_log.py", "agents/longform_auto.py"):
            tree = ast.parse(Path(file).read_text(encoding="utf8"))
            calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                     and ast.unparse(n.func) == "claude_code.run"
                     and any(k.arg == "allowed_tools" for k in n.keywords)]
            self.assertTrue(calls, file)
            for call in calls:
                self.assertIn("images", [k.arg for k in call.keywords], file)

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
