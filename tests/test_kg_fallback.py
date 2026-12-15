"""Offline contract tests. No model, repository, or publishing access."""
import json
import os
import subprocess
import tempfile
import sys
from types import ModuleType
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from core import claude_code as client
from core import spend_guard


def result(value, code=0):
    return subprocess.CompletedProcess([], code, json.dumps(value), "unrelated warning")


def quota():
    return result({"is_error": True, "result": "You've hit your weekly limit · resets Fri",
                   "usage": "x" * 2500}, 1)


def review(passed=True):
    return json.dumps({"verdict": "pass" if passed else "revise",
                       "reason": "" if passed else "unsupported detail"})


class Fallback(unittest.TestCase):
    def setUp(self):
        for p in [patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "1", "SUBSCRIPTION_DISPATCH_TOKEN": "dummy", "RELAY_SOURCE_TOKEN": "dummy", "GITHUB_JOB": "test",
                                          "CLAUDE_CODE_OAUTH_TOKEN": "dummy", "ANTHROPIC_API_KEY": "dummy",
                                          "OPENAI_API_KEY": "dummy", "POSTFORME_API_KEY": "dummy"}),
                  patch.object(Path, "is_file", return_value=True),
                  # spend guard state: in memory only, never the release (no network in tests)
                  patch.object(spend_guard, "_load", return_value={}),
                  patch.object(spend_guard, "_save", return_value=True),
                  patch.dict(spend_guard._cooldown_cache, {"until": 0.0})]:
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(subprocess, "run")
        self.call = p.start()
        self.addCleanup(p.stop)

        relay = ModuleType("core.private_relay")
        self.ask = relay.ask = Mock()
        p = patch.dict(sys.modules, {"core.private_relay": relay})
        p.start()
        self.addCleanup(p.stop)
        self.call.return_value = quota()

    def test_primary(self):
        self.call.return_value = result({"result": "usage limit explained"})
        self.assertEqual(client.run("p"), "usage limit explained")
        self.assertEqual(self.call.call_count, 1)

    def test_quota_and_isolated_environment(self):
        self.ask.side_effect = ["ok", review()]
        self.assertEqual(client.run("p"), "ok")
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(self.ask.call_count, 2)
        self.assertNotIn("SUBSCRIPTION_DISPATCH_TOKEN", self.call.call_args.kwargs["env"])
        self.assertNotIn("RELAY_SOURCE_TOKEN", self.call.call_args.kwargs["env"])
        self.assertTrue(all(not c.kwargs["search"] for c in self.ask.call_args_list))

    def test_bad_login_timeout_and_rate_limit_do_not_switch(self):
        for flag in ("1", None):
            with patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": flag or ""}):
                for error in [result({"result": "invalid login"}, 1), result({"result": "rate_limit"}, 1),
                              result({"is_error": True, "result": "429 Too Many Requests"}, 1),
                              result({"is_error": True, "result": "authentication_error"}, 0),
                              subprocess.TimeoutExpired("claude", 1)]:
                    self.call.reset_mock()
                    self.call.side_effect = [error]
                    with self.assertRaises(client.ClaudeCodeError):
                        client.run("p", paid_fallback=True)
                    self.assertEqual(self.call.call_count, 1)
        self.ask.assert_not_called()                      # a non-limit failure never goes to the backup
        self.assertEqual(spend_guard._cooldown_cache["until"], 0.0)   # and starts no cooldown

    def test_paid_key_is_never_used_even_when_set(self):
        extra = {"ANTHROPIC_API_KEY": "sk-ant-dummy", "ANTHROPIC_AUTH_TOKEN": "dummy"}
        for flag in ("1", ""):
            with patch.dict(os.environ, dict(extra, KG_SUBSCRIPTION_ONLY=flag)):
                self.call.reset_mock()
                self.call.side_effect = [result({"result": "invalid login"}, 1)]
                with self.assertRaises(client.ClaudeCodeError):
                    client.run("p", model="opus", paid_fallback=True, api_fallback_model="sonnet")
                self.assertEqual(self.call.call_count, 1)           # no second, paid attempt
                env, cmd = self.call.call_args.kwargs["env"], self.call.call_args.args[0]
                for name in extra:
                    self.assertNotIn(name, env)
                self.assertEqual(env["CLAUDE_CODE_OAUTH_TOKEN"], "dummy")
                self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        # With no subscription token in the cloud there is no attempt at all, never the key.
        with patch.dict(os.environ, dict(extra, CLAUDE_CODE_OAUTH_TOKEN="", GITHUB_ACTIONS="true")):
            self.call.reset_mock()
            with self.assertRaisesRegex(client.ClaudeCodeError, "subscription token"):
                client.run("p")
            self.call.assert_not_called()
        import ast
        for root in ("core", "agents", "tools"):
            for file in Path(root).rglob("*.py"):
                src = file.read_text(encoding="utf8")
                self.assertNotIn("ANTHROPIC_API_KEY", src.replace('"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"', ""), file)
                for node in ast.walk(ast.parse(src)):
                    if isinstance(node, (ast.Import, ast.ImportFrom)):
                        names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
                        self.assertFalse(any(n.split(".")[0] == "anthropic" for n in names), file)

    def test_quota_goes_to_backup_without_the_flag(self):
        del os.environ["KG_SUBSCRIPTION_ONLY"]
        self.ask.side_effect = ["ok", review()]
        self.assertEqual(client.run("p", paid_fallback=True), "ok")
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(self.ask.call_count, 2)
        self.assertEqual(client.last_provider(), client.BACKUP_PROVIDER)
        self.assertGreater(spend_guard._cooldown_cache["until"], 0)

    def test_thumbnail_vision_runs_on_the_subscription(self):
        from core import vision
        verdict = {"relevant": 8, "scroll_stopping": 6, "issues": [], "verdict": "good"}
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules, {"anthropic": None}):
            image = Path(tmp) / "thumb.jpg"
            image.write_bytes(b"jpeg")
            self.call.return_value = result({"result": json.dumps(verdict)})
            out = vision.judge_thumbnail(image, topic="fixture")
            self.assertEqual((out["relevant"], out["model"]), (8.0, "claude-haiku-4-5"))
            cmd, env = self.call.call_args.args[0], self.call.call_args.kwargs["env"]
            self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "Read")
            self.assertEqual(cmd[cmd.index("--model") + 1], "claude-haiku-4-5")
            self.assertIn(str(image.resolve()), self.call.call_args.kwargs["input"])
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            # A confirmed limit sends the same image to the reviewed backup as an attachment.
            self.call.reset_mock()
            self.call.return_value = quota()
            self.ask.side_effect = [json.dumps(verdict), review()]
            out = vision.rate_character_render(image, subject="fixture")
            self.assertEqual(out["model"], client.BACKUP_PROVIDER)
            self.assertEqual(self.call.call_count, 1)
            self.assertEqual([c.kwargs["images"] for c in self.ask.call_args_list],
                             [(str(image.resolve()),)] * 2)

    def test_vision_failure_uses_openai_only_outside_subscription_only(self):
        from core import vision
        self.call.return_value = result({"result": "invalid login"}, 1)
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(vision, "_judge_openai", return_value={"relevant": 5}) as openai_judge:
            image = Path(tmp) / "thumb.jpg"
            image.write_bytes(b"jpeg")
            with patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": ""}):
                out = vision.judge_thumbnail(image, topic="fixture")
            self.assertEqual(out["model"], vision.OPENAI_MODEL)
            openai_judge.assert_called_once()
            self.ask.assert_not_called()

    def test_subscription_only_vision_never_calls_paid_openai(self):
        from core import vision
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(vision, "_judge_openai", side_effect=AssertionError("paid OpenAI")), \
                patch("core.openai_client.client", side_effect=AssertionError("paid OpenAI")):
            image = Path(tmp) / "thumb.jpg"
            image.write_bytes(b"jpeg")
            for reply in (result({"result": "invalid login"}, 1), result({"result": "no json here"})):
                self.call.return_value = reply
                self.assertIsNone(vision.judge_thumbnail(image, topic="fixture"))
                self.assertIsNone(vision.rate_character_render(image, subject="fixture"))
            self.ask.side_effect = RuntimeError("worker run failed")   # Claude capped, backup down
            self.call.return_value = quota()
            self.assertIsNone(vision.judge_thumbnail(image, topic="fixture"))

    def test_limit_detector_separates_quota_from_rate_limits(self):
        for text in ["You've hit your limit · resets 1pm", "5-hour limit reached ∙ resets 3am",
                     "Weekly usage limit reached", "Claude AI usage limit reached|1765400000",
                     "You've hit your weekly limit · resets Fri"]:
            self.assertTrue(client._LIMIT.search(text), text)
        for text in ["You have reached your rate limit. Try again later.", "You hit your rate limit",
                     "You've hit your API rate limit", "rate limit · resets in 30s",
                     "429 Too Many Requests", "rate_limit_error"]:
            self.assertFalse(client._LIMIT.search(text), text)
            self.call.reset_mock()
            self.call.side_effect = [result({"is_error": True, "result": text}, 1)]
            with self.assertRaises(client.ClaudeCodeError):
                client.run("p")
        self.ask.assert_not_called()

    def test_local_setup_error_does_not_mark_the_backup_down(self):
        setup = type("RelaySetupError", (RuntimeError,), {"setup": True})
        self.ask.side_effect = setup("Missing encrypted attachment transport")
        with patch.object(spend_guard, "record_relay_failure") as record:
            with self.assertRaisesRegex(client.ClaudeCodeError, "could not be prepared"):
                client.run("p")
            record.assert_not_called()
            self.assertEqual(spend_guard.relay_down_remaining_minutes(), 0.0)
            self.ask.side_effect = RuntimeError("worker run failed")      # a real outage
            with self.assertRaises(client.ClaudeCodeError):
                client.run("p")
            record.assert_called_once()

    def test_anthropic_writer_provider_runs_on_the_subscription(self):
        from core import claude_client
        with patch.dict(sys.modules, {"anthropic": None}):
            self.call.return_value = result({"result": " caption "})
            self.assertEqual(claude_client.write("prompt", system="voice"), "caption")
        self.assertIn("voice", self.call.call_args.kwargs["input"])
        self.assertNotIn("ANTHROPIC_API_KEY", self.call.call_args.kwargs["env"])

    def test_verified_research(self):
        self.ask.side_effect = ["ok", review()]
        self.assertEqual(client.run("p", web=True), "ok")
        self.assertEqual([c.kwargs["search"] for c in self.ask.call_args_list], [True, True])

    def test_no_search_no_verdict(self):
        self.ask.side_effect = RuntimeError("missing required search")
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p", web=True)
        self.assertEqual(self.ask.call_count, 1)

    def test_missing_dispatch(self):
        del os.environ["SUBSCRIPTION_DISPATCH_TOKEN"]
        with self.assertRaisesRegex(client.ClaudeCodeError, "not configured"):
            client.run("p")
        self.ask.assert_not_called()

    def test_images_are_explicit(self):
        self.ask.side_effect = ["ok", review()]
        with patch.object(Path, "resolve", return_value=Path("frame.jpg")):
            self.assertEqual(client.run("p", allowed_tools="Read", images=["frame.jpg"]), "ok")
        self.assertEqual([c.kwargs["images"] for c in self.ask.call_args_list],
                         [("frame.jpg",), ("frame.jpg",)])

    def test_failed_backup_does_not_retry_paid(self):
        self.ask.side_effect = RuntimeError("do not echo private details")
        with self.assertRaises(client.ClaudeCodeError) as ctx:
            client.run("p")
        self.assertNotIn("private details", str(ctx.exception))
        self.assertEqual(self.call.call_count, 1)
        self.assertEqual(self.ask.call_count, 1)

    def test_separate_review(self):
        self.ask.side_effect = ["original", review()]
        self.assertEqual(client.run("p"), "original")
        writer, critic = self.ask.call_args_list
        self.assertNotEqual(writer.args[0], critic.args[0])
        self.assertIn("independent editorial reviewer", critic.args[0])
        self.assertIn('"candidate": "original"', critic.args[0])

    def test_fresh_review_after_one_revision(self):
        self.ask.side_effect = ["draft", review(False), "edited", review()]
        self.assertEqual(client.run("p"), "edited")
        self.assertIn("unsupported detail", self.ask.call_args_list[-2].args[0])
        self.assertNotIn("unsupported detail", self.ask.call_args.args[0])
        self.assertEqual(self.ask.call_count, 4)

    def test_second_rejection_stops(self):
        self.ask.side_effect = ["draft", review(False), "edited", review(False)]
        with self.assertRaises(client._ReviewFailed):
            client.run("p")
        self.assertEqual(self.ask.call_count, 4)

    def test_reviewer_needs_own_search(self):
        self.ask.side_effect = ["ok", RuntimeError("missing required search")]
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p", web=True)
        self.assertTrue(self.ask.call_args.kwargs["search"])

    def test_review_rejects_malformed_or_missing_verdict(self):
        for text in ["pass", "{}", '{"verdict":"pass","reason":"unverified"}', 'null']:
            self.ask.side_effect = ["ok", text]
            with self.assertRaises(client._ReviewFailed):
                client.run("p")

    def test_both_unavailable_telegram_deduplicated(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "GITHUB_JOB": "reel", "GITHUB_REPOSITORY": "example/test", "GITHUB_RUN_ID": "41",
                "RUNNER_TEMP": tmp}), patch("core.notify.telegram", return_value=True) as send:
            for _ in range(2):
                self.ask.side_effect = RuntimeError("relay unavailable")
                with self.assertRaises(client.ClaudeCodeError):
                    client.run("not for logs")
            self.assertEqual(send.call_count, 2)
            self.assertIn("Trying the private backup (Grok, then Codex)", send.call_args_list[0].args[0])
            self.assertIn("No paid retry", send.call_args_list[1].args[0])
            self.assertNotIn("not for logs", str(send.call_args_list))
            self.assertEqual(self.ask.call_count, 1)              # no second dispatch
            self.assertEqual(self.call.call_count, 1)             # and no paid or Claude retry

    def test_down_backup_alerts_once_per_limit_window(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "GITHUB_JOB": "reel", "GITHUB_REPOSITORY": "example/test", "RUNNER_TEMP": tmp}), \
                patch("core.notify.telegram", return_value=True) as send:
            self.ask.side_effect = RuntimeError("worker run failed")
            for run_id in ("51", "52", "53"):                    # three separate runs
                with patch.dict(os.environ, {"GITHUB_RUN_ID": run_id}):
                    with self.assertRaises(client.ClaudeCodeError):
                        client.run("p")
            self.assertEqual(self.ask.call_count, 1)
            spend_guard._cooldown_cache["relay_until"] = 0.0    # an hour later: one more try
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "54"}):
                with self.assertRaises(client.ClaudeCodeError):
                    client.run("p")
            self.assertEqual(self.ask.call_count, 2)
            alerts = [c.args[0] for c in send.call_args_list]
            self.assertEqual(sum("could not complete" in a for a in alerts), 1)
            self.assertEqual(self.call.call_count, 1)             # Claude itself only once

    def test_no_smoke_or_normal_alerts(self):
        with patch("core.notify.telegram") as send:
            self.ask.side_effect = ["ok", review()]
            self.assertEqual(client.run("p"), "ok")
            spend_guard._cooldown_cache["until"] = 0.0     # the limit passed; Claude is back
            with patch.dict(os.environ, {"GITHUB_JOB": "reel"}):
                self.call.side_effect = [result({"result": "ordinary"})]
                self.assertEqual(client.run("p"), "ordinary")
            send.assert_not_called()

    def test_reviewer_unavailable_withholds_candidate(self):
        self.ask.side_effect = ["ok", RuntimeError("reviewer unavailable")]
        with self.assertRaises(client.ClaudeCodeError):
            client.run("p")
        self.assertEqual(self.ask.call_count, 2)

    def test_relay_jobs_are_main_only_and_serialized(self):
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
            setup, = [step for step in job["steps"] if step.get("uses") == "./.github/actions/kg-codex"]
            self.assertIn("refs/heads/main", setup["if"])
            self.assertTrue(setup["continue-on-error"])
            callers = [step for step in job["steps"] if "RELAY_SOURCE_TOKEN" in step.get("env", {})]
            self.assertTrue(callers, f.stem)
            for step in callers:
                for key in ["SUBSCRIPTION_DISPATCH_TOKEN", "RELAY_SOURCE_TOKEN"]:
                    self.assertIn("refs/heads/main", step["env"][key])
                    self.assertIn("cloudstrive6/kiwinoy-social-posting", step["env"][key])
                self.assertIn("github.token", step["env"]["RELAY_SOURCE_TOKEN"])
            self.assertIn("cryptography", src)
            if f.stem == "ig-poller":
                self.assertIn("steps.check.outputs", setup["if"])
            if f.stem == "analysis-shorts-release":
                self.assertIn("fallback_slot != ''", setup["if"])
        self.assertEqual(names, expected)

    def test_public_workflows_never_load_subscription_credentials(self):
        action = Path(".github/actions/kg-codex/action.yml").read_text(encoding="utf8")
        self.assertIn('if [ -n "$SUBSCRIPTION_DISPATCH_TOKEN" ]', action)
        self.assertNotIn("gh secret", action)
        for src in [action] + [p.read_text(encoding="utf8") for p in Path(".github/workflows").glob("*.yml")]:
            for blocked in ("CODEX_AUTH", "auth.json", "@openai/codex", "CODEX_HOME"):
                self.assertNotIn(blocked, src)

    def test_unseeded_normal_claude_remains_available(self):
        del os.environ["KG_SUBSCRIPTION_ONLY"]
        del os.environ["SUBSCRIPTION_DISPATCH_TOKEN"]
        self.call.return_value = result({"result": "normal"})
        self.assertEqual(client.run("p"), "normal")
        self.assertEqual(self.call.call_count, 1)
        self.assertNotIn("ANTHROPIC_API_KEY", self.call.call_args.kwargs["env"])

    def test_every_claude_workflow_is_subscription_only(self):
        seen = 0
        for f in Path(".github/workflows").glob("*.yml"):
            src = f.read_text(encoding="utf8")
            self.assertNotIn("ANTHROPIC_API_KEY", src, f.stem)
            for name, job in yaml.safe_load(src)["jobs"].items():
                envs = [job.get("env") or {}] + [s.get("env") or {} for s in job.get("steps", [])]
                if not any("CLAUDE_CODE_OAUTH_TOKEN" in e for e in envs):
                    continue
                seen += 1
                self.assertTrue(any(e.get("KG_SUBSCRIPTION_ONLY") == "1" for e in envs), f"{f.stem}:{name}")
                tokens = [e["SUBSCRIPTION_DISPATCH_TOKEN"] for e in envs if "SUBSCRIPTION_DISPATCH_TOKEN" in e]
                self.assertTrue(tokens, f"{f.stem}:{name}")
                for token in tokens:
                    guarded = "refs/heads/main" in token or "refs/heads/main" in str(job.get("if", ""))
                    self.assertTrue(guarded, f"{f.stem}:{name}")
        self.assertGreaterEqual(seen, 21)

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

    def test_analysis_workflow_keeps_blob_permission_isolated(self):
        cfg = yaml.safe_load(Path(".github/workflows/analysis-longform.yml").read_text(encoding="utf8"))
        checks, downstream = cfg["jobs"]["claims"], cfg["jobs"]["run"]
        self.assertEqual(cfg["permissions"], {"contents":"read"})
        self.assertEqual(checks["permissions"], {"contents":"write"})
        self.assertFalse(checks["steps"][0]["with"]["persist-credentials"])
        self.assertIn("refs/heads/main", checks["if"])
        self.assertIn("cloudstrive6/kiwinoy-social-posting", checks["if"])
        self.assertEqual(downstream["needs"], "claims")
        self.assertNotIn("RELAY_SOURCE_TOKEN", str(downstream))
        self.assertNotIn("SUBSCRIPTION_DISPATCH_TOKEN", str(downstream))
        self.assertNotIn("ANTHROPIC_API_KEY", str(checks))
        self.assertNotIn("ELEVENLABS_API_KEY", str(checks))
        self.assertNotIn("analysis_narrate.py "+chr(34), str(checks))
        self.assertNotIn("analysis_render.py", str(checks))
        judge, = [step for step in checks["steps"] if "SUBSCRIPTION_DISPATCH_TOKEN" in step.get("env", {})]
        self.assertEqual(judge["env"]["KG_SUBSCRIPTION_ONLY"], "1")
        self.assertIn("github.token", judge["env"]["RELAY_SOURCE_TOKEN"])
        self.assertIn('--only "$ONLY"', judge["run"])

    def test_claims_relay_and_reviewer_see_identical_ordered_evidence(self):
        from tools import claims_check as claims
        import footage_check
        from unittest.mock import Mock
        case = {"id":"p1","text":"fixture","shots":[{"clip":"1","in":0,"out":1}]}
        clips = {"1":{"key":"fixture","seconds":10}}
        evidence = Mock()
        evidence.__truediv__ = Mock(return_value=Mock(read_text=Mock(return_value="dialogue")))
        evidence.glob.side_effect = [[Path("sheet2.jpg"), Path("sheet1.jpg")],
                                     [Path("hud1.jpg"), Path("hud2.jpg")]]
        self.ask.side_effect = [json.dumps({"claims":[{"kind":"footage","text":"fixture","verdict":"unclear"}]}),
                                review()]
        with patch.object(footage_check, "run_check", return_value=evidence), \
                patch.object(claims, "log_excerpt", return_value=""), \
                patch.object(claims, "footage_facts", return_value=""), \
                patch.object(claims, "beat_sig", return_value="fixture"), \
                patch.object(Path, "resolve", lambda p, **kw:p):
            result = claims.judge("game", case, clips)
        self.assertEqual(result["claims"][0]["verdict"], "unclear")
        self.assertEqual(result["model"], "private-backup-reviewed")
        self.assertEqual(self.ask.call_count, 2)
        for call in self.ask.call_args_list:
            self.assertEqual(call.kwargs["images"], ("sheet1.jpg","sheet2.jpg","hud1.jpg","hud2.jpg"))
            self.assertFalse(call.kwargs["search"])
        spend_guard._cooldown_cache["until"] = 0.0         # the limit passed; Claude is back
        self.call.return_value = subprocess.CompletedProcess([], 0, '{"result":"ok"}', "")
        self.assertEqual(client.run("fixture"), "ok")
        self.assertIsNone(client.last_provider())

    def test_incomplete_frame_evidence_cannot_be_approved(self):
        from tools import claims_check as claims
        import footage_check
        from unittest.mock import Mock
        case = {"id":"p1","text":"fixture","shots":[{"clip":"1","in":0,"out":1}]}
        evidence = Mock()
        evidence.__truediv__ = Mock(return_value=Mock(read_text=Mock(return_value="dialogue")))
        evidence.glob.side_effect = [[Path("sheet1.jpg")], []]
        with patch.object(footage_check, "run_check", return_value=evidence), \
                patch.object(claims, "log_excerpt", return_value=""):
            result = claims.judge("game", case, {"1":{"key":"fixture","seconds":10}})
        self.assertIn("incomplete", result["error"])
        self.call.assert_not_called()
        self.ask.assert_not_called()

    def test_workflow(self):
        job = yaml.safe_load(Path(".github/workflows/reels.yml").read_text(encoding="utf8"))["jobs"]["reel"]
        self.assertEqual(job["env"]["KG_SUBSCRIPTION_ONLY"], "1")
        self.assertNotIn("ANTHROPIC_API_KEY", job["env"])
        self.assertNotIn("OPENAI_API_KEY", job["env"])
        self.assertEqual(job["if"], "inputs.fallback_smoke != true")
        smoke = yaml.safe_load(Path(".github/workflows/reels.yml").read_text(encoding="utf8"))["jobs"]["fallback-smoke"]
        self.assertIn("refs/heads/main", smoke["if"])
        self.assertEqual(smoke["permissions"], {"contents": "read"})
        self.assertFalse(smoke["steps"][0]["with"]["persist-credentials"])
        self.assertNotIn("python run.py", str(smoke))
        self.assertNotIn("RELAY_SOURCE_TOKEN", str(smoke))
        self.assertIn("SUBSCRIPTION_DISPATCH_TOKEN", str(smoke))


class RelayClient(unittest.TestCase):
    """The real core/private_relay.py with every network call replaced."""
    def setUp(self):
        sys.modules.pop("core.private_relay", None)
        import core.private_relay as relay
        self.relay = relay

    def test_local_problems_are_setup_errors(self):
        with patch.dict(os.environ, {"SUBSCRIPTION_DISPATCH_TOKEN": ""}):
            with self.assertRaises(self.relay.RelaySetupError):
                self.relay.ask("p")
        with patch.dict(os.environ, {"SUBSCRIPTION_DISPATCH_TOKEN": "dummy", "GITHUB_REPOSITORY": "other/repo"}), \
                patch.object(self.relay, "_prepare", return_value=(None, b"k", "x" * 70000)), \
                patch.object(self.relay, "api", side_effect=AssertionError("network")):
            with self.assertRaisesRegex(self.relay.RelaySetupError, "attachment transport"):
                self.relay.ask("p")
        with patch.dict(os.environ, {"SUBSCRIPTION_DISPATCH_TOKEN": "dummy"}), \
                patch.object(self.relay, "api", side_effect=AssertionError("network")):
            with self.assertRaises(self.relay.RelaySetupError):
                self.relay.ask("p", images=("missing-frame.jpg",))

    def test_poll_is_capped_by_the_caller_timeout_and_cancels(self):
        clock = [0.0]
        calls = []

        def api(repo, path, token, payload=None, download=False):
            calls.append(path)
            return {"workflow_run_id": 7} if path.endswith("dispatches") else {"status": "queued"}
        with patch.dict(os.environ, {"SUBSCRIPTION_DISPATCH_TOKEN": "dummy"}), \
                patch.object(self.relay, "_prepare", return_value=(None, b"k", "x")), \
                patch.object(self.relay, "api", side_effect=api), \
                patch.object(self.relay.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(self.relay.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            for timeout, limit in ((600, 600), (60, self.relay.MIN_WAIT), (9999, self.relay.MAX_WAIT)):
                clock[0], calls[:] = 0.0, []
                with self.assertRaisesRegex(RuntimeError, "timeout"):
                    self.relay.ask("p", timeout=timeout)
                self.assertLess(clock[0], limit + 10)
                self.assertGreaterEqual(clock[0], limit)
                self.assertEqual(calls[-1], "/actions/runs/7/cancel")
