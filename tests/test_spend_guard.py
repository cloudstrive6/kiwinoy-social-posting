"""Offline tests for the spend guard. Every model, network, subprocess and Telegram call is
blocked; state lives in a dict."""
import json
import os
import socket
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from core import claude_code as client
from core import postforme, spend_guard as sg
from core.config import CONFIG

REAL_INVOKE = client._invoke
ROOT = Path(__file__).resolve().parents[1]


def fail(*a, **k):
    raise AssertionError("a real network, model or subprocess call was attempted")


class Base(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.sent = []
        for p in [
            patch.object(sg, "_load", side_effect=lambda: json.loads(json.dumps(self.state))),
            patch.object(sg, "_save", side_effect=lambda s: self.state.update(
                json.loads(json.dumps(s))) or True),
            patch.object(sg, "_telegram", side_effect=self.sent.append),
            patch.dict(sg._cooldown_cache, {}, clear=True),
            patch.object(subprocess, "run", side_effect=fail),
            patch.object(socket, "create_connection", side_effect=fail),
            patch("requests.get", side_effect=fail),
            patch("requests.post", side_effect=fail),
            patch("requests.put", side_effect=fail),
            patch.dict(os.environ, {"GITHUB_JOB": "test"}),
        ]:
            p.start()
            self.addCleanup(p.stop)


def accounts(*platforms, status="connected"):
    return lambda: [{"id": f"spc_{p}", "platform": p, "status": status} for p in platforms]


def raises(exc):
    def f():
        raise exc
    return f


BAD_KEY = postforme.PostForMeError("list_accounts failed [401]: invalid_key")


class Preflight(Base):
    def test_bad_key_stops_before_ai_and_alerts_once(self):
        self.assertTrue(sg.preflight_pfm("instagram", list_accounts=raises(BAD_KEY)))
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Bearer", self.sent[0])
        for _ in range(3):   # later runs and the backup cron skip quietly
            self.assertTrue(sg.preflight_pfm("instagram", list_accounts=raises(BAD_KEY)))
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.state["blocks"]["key"]["status"], "key_rejected")

    def test_fixed_key_clears_state_by_itself(self):
        sg.preflight_pfm("instagram", list_accounts=raises(BAD_KEY))
        self.assertIsNone(sg.preflight_pfm("instagram", list_accounts=accounts("instagram")))
        self.assertEqual(self.state["blocks"], {})
        self.assertEqual(len(self.sent), 2)   # one failure alert, one recovery line
        self.assertIsNone(sg.preflight_pfm("instagram", list_accounts=accounts("instagram")))
        self.assertEqual(len(self.sent), 2)   # a healthy run is silent

    def test_missing_key(self):
        err = postforme.PostForMeError("POSTFORME_API_KEY is not set. Add it")
        self.assertTrue(sg.preflight_pfm("instagram", list_accounts=raises(err)))
        self.assertEqual(self.state["blocks"]["key"]["status"], "key_missing")

    def test_tiktok_account_missing_blocks_only_tiktok(self):
        fetch = accounts("instagram", "facebook")
        self.assertTrue(sg.preflight_pfm("tiktok", list_accounts=fetch))
        self.assertTrue(sg.preflight_pfm("tiktok", list_accounts=fetch))
        self.assertEqual(len(self.sent), 1)
        self.assertIsNone(sg.preflight_pfm("instagram", list_accounts=fetch))
        self.assertIn("account:tiktok", self.state["blocks"])
        self.assertIsNone(sg.preflight_pfm("tiktok", list_accounts=accounts("tiktok")))
        self.assertEqual(self.state["blocks"], {})

    def test_disconnected_account_does_not_count(self):
        self.assertTrue(sg.preflight_pfm(
            "instagram", list_accounts=accounts("instagram", status="disconnected")))

    def test_outage_retries_once_then_goes_ahead_without_block_or_alert(self):
        for err in (postforme.PostForMeError("list_accounts failed [503]: x"),
                    postforme.PostForMeError("list_accounts failed [429]: x"), TimeoutError()):
            calls = Mock(side_effect=err)
            with patch.object(sg.time, "sleep") as nap:
                self.assertIsNone(sg.preflight_pfm("instagram", list_accounts=calls))
            self.assertEqual(calls.call_count, 2)
            nap.assert_called_once_with(30.0)
        self.assertEqual((self.sent, self.state), ([], {}))

    def test_outage_that_clears_on_retry_is_a_normal_pass(self):
        calls = Mock(side_effect=[TimeoutError(), accounts("instagram")()])
        with patch.object(sg.time, "sleep"):
            self.assertIsNone(sg.preflight_pfm("instagram", list_accounts=calls))

    def test_bad_key_does_not_wait_or_retry(self):
        calls = Mock(side_effect=BAD_KEY)
        with patch.object(sg.time, "sleep") as nap:
            self.assertTrue(sg.preflight_pfm("instagram", list_accounts=calls))
        self.assertEqual(calls.call_count, 1)
        nap.assert_not_called()

    def test_dry_run_never_calls_out(self):
        self.assertIsNone(sg.preflight_pfm("instagram", dry_run=True, list_accounts=fail))

    def test_check_uses_only_the_account_listing(self):
        with patch.object(postforme, "list_accounts", return_value=[{"platform": "instagram"}]) as ls:
            self.assertEqual(sg.check_pfm("instagram")[0], "ok")
        ls.assert_called_once()


class Gate(Base):
    """run.py: the gate runs before any track function, so no AI is reached."""

    def setUp(self):
        super().setUp()
        import run
        self.run = run
        self.track = Mock()
        for name in ("run_reel_slot", "run_gameplay_reel", "run_threads", "run_commentary_reel",
                     "run_quote_card", "run_carousel_slot", "run_ready_reel"):
            p = patch.object(run, name, self.track)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(sys, "argv", ["run.py"])
        p.start()
        self.addCleanup(p.stop)
        patch("tools.prune_output.prune", return_value=None).start()
        self.addCleanup(patch.stopall)

    def go(self, *argv, fetch=None):
        sys.argv[1:] = list(argv)
        with patch.object(postforme, "list_accounts", side_effect=fetch or raises(BAD_KEY)):
            return self.run.main()

    def test_reels_bad_key_exits_clean_with_no_work(self):
        self.assertEqual(self.go("--reel", "--slot", "1"), 0)
        self.track.assert_not_called()
        self.assertEqual(len(self.sent), 1)

    def test_tiktok_without_account_exits_clean(self):
        with patch.dict(CONFIG.raw()["reels"]["tiktok"], {"enabled": True}):
            with patch.object(CONFIG, "game_allowed", return_value=True):
                self.assertEqual(self.go("--tiktok", fetch=accounts("instagram")), 0)
        self.track.assert_not_called()
        self.assertIn("tiktok", self.sent[0])

    def test_paused_kinds_spend_nothing_and_do_not_even_call_post_for_me(self):
        for argv, section in ((("--quote",), "quotes"), (("--threads",), "threads_posts"),
                              (("--commentary",), "reels.commentary")):
            with patch.dict(CONFIG.raw(), clear=False):
                node = CONFIG.raw()
                for part in section.split("."):
                    node = node[part]
                with patch.dict(node, {"enabled": False}):
                    self.assertEqual(self.go(*argv, fetch=fail), 0)
        self.track.assert_not_called()
        self.assertEqual(self.sent, [])

    def test_longform_auto_disabled_spends_nothing(self):
        self.assertFalse(sg.kind_enabled("longform_auto", CONFIG.raw()))
        with patch("agents.longform_auto.run_once", Mock()) as once:
            self.assertEqual(self.go("--longform-auto", fetch=fail), 0)
        once.assert_not_called()

    def test_healthy_key_lets_the_track_run(self):
        self.track.return_value = {"published": False}
        self.assertEqual(self.go("--reel", "--slot", "1", fetch=accounts("instagram")), 0)
        self.track.assert_called()

    def test_every_pause_flag_exists_in_config(self):
        raw = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        for kind, (section, key) in sg.PAUSE_FLAGS.items():
            node = raw
            for part in section.split("."):
                node = node[part]
            self.assertIn(key, node, f"{kind}: {section}.{key} missing from config.yaml")


class BackupCron(Base):
    def setUp(self):
        super().setUp()
        import run
        self.run = run
        self.gh = patch("core.gh_release.minutes_since_post", return_value=None).start()
        patch("core.gh_release.mark_posted", return_value=True).start()
        self.addCleanup(patch.stopall)

    def test_backup_skips_a_slot_the_primary_attempted_even_after_a_failure(self):
        primary = Mock(side_effect=RuntimeError("create-upload-url failed [401] invalid_key"))
        self.assertEqual(self.run._with_backup("tiktok", "TikTok draft", False, False, primary), 1)
        backup = Mock()
        self.assertEqual(self.run._with_backup("tiktok", "TikTok draft", True, False, backup), 0)
        backup.assert_not_called()

    def test_backup_still_covers_a_dropped_primary(self):
        backup = Mock(return_value=None)
        with patch("core.notify.telegram", return_value=True):
            self.assertEqual(self.run._with_backup("tiktok", "TikTok draft", True, False, backup), 0)
        backup.assert_called_once()

    def test_attempt_older_than_the_window_does_not_block(self):
        self.state["attempts"] = {"tiktok": time.time() - 3600 * 9}
        backup = Mock(return_value=None)
        with patch("core.notify.telegram", return_value=True):
            self.run._with_backup("tiktok", "TikTok draft", True, False, backup)
        backup.assert_called_once()

    def test_soft_lore_skip_stays_makeable(self):
        self.run._with_backup("youtube_reel", "YouTube reel", False, False,
                              lambda: {"skipped": "lore_refused"})
        self.assertIsNone(sg.minutes_since_attempt("youtube_reel"))


def limit_result():
    return subprocess.CompletedProcess(
        [], 1, json.dumps({"is_error": True, "result": "You've hit your weekly limit · resets Fri"}), "")


class Cooldown(Base):
    def setUp(self):
        super().setUp()
        for p in [patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "1", "CLAUDE_CODE_OAUTH_TOKEN": "dummy",
                                          "SUBSCRIPTION_DISPATCH_TOKEN": "dummy"}),
                  patch.object(client, "_backup", return_value="from-relay"),
                  patch.object(client, "_workflow_alert"),
                  patch.object(sys, "argv", ["x"])]:
            p.start()
            self.addCleanup(p.stop)
        self.cli = Mock(side_effect=fail)
        p = patch.object(client, "_invoke", self.cli)
        p.start()
        self.addCleanup(p.stop)

    def review_ok(self):
        return patch.object(client, "_reviewed_backup", return_value="from-relay")

    def test_confirmed_limit_stores_reset_and_later_calls_skip_claude(self):
        self.cli.side_effect = client._Quota("limit")
        with self.review_ok():
            self.assertEqual(client.run("p"), "from-relay")
        self.assertEqual(self.cli.call_count, 1)
        self.assertGreater(self.state["claude_cooldown_until"], time.time() + 4.9 * 3600)
        self.assertLess(self.state["claude_cooldown_until"], time.time() + 5.1 * 3600)
        sg._cooldown_cache.clear()          # a later process reads it back from the state
        with self.review_ok() as relay:
            client.run("p")
        self.assertEqual(self.cli.call_count, 1)          # Claude was not called again
        self.assertFalse(relay.call_args.kwargs.get("announce", True))

    def test_cooldown_goes_to_the_backup_never_the_paid_key(self):
        self.state["claude_cooldown_until"] = time.time() + 3600
        with patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "0", "ANTHROPIC_API_KEY": "dummy"}), \
                self.review_ok() as relay:
            self.assertEqual(client.run("p", paid_fallback=True), "from-relay")
        self.cli.assert_not_called()                     # no Claude call and no API-key call
        self.assertFalse(relay.call_args.kwargs.get("announce", True))

    def test_cooldown_with_the_backup_down_raises_without_calling_anything(self):
        self.state["claude_cooldown_until"] = time.time() + 3600
        self.state["relay_down_until"] = time.time() + 600
        with patch.dict(os.environ, {"KG_SUBSCRIPTION_ONLY": "0", "ANTHROPIC_API_KEY": "dummy"}):
            with self.assertRaises(client.ClaudeCodeError):
                client.run("p")
        self.cli.assert_not_called()
        client._backup.assert_not_called()

    def test_backup_outage_is_stored_once_per_limit_window(self):
        window = time.time() + 7200
        self.state["claude_cooldown_until"] = window
        self.assertTrue(sg.record_relay_failure())
        self.assertFalse(sg.record_relay_failure())
        self.assertLessEqual(self.state["relay_down_until"], time.time() + 3601)
        sg._cooldown_cache.clear()          # a later run reads it back from the state
        self.assertGreater(sg.relay_down_remaining_minutes(), 59)
        self.assertFalse(sg.record_relay_failure())
        self.state["claude_cooldown_until"] = window + 3600          # a new limit window
        sg._cooldown_cache.clear()
        self.assertTrue(sg.record_relay_failure())

    def test_backup_outage_write_is_locked_and_never_from_an_empty_read(self):
        import threading
        self.state.update(claude_cooldown_until=time.time() + 7200, attempts={"reel": 1})
        saves = []
        sg._save.side_effect = lambda s: saves.append(s) or self.state.update(s) or True
        barrier = threading.Barrier(8)
        firsts = []

        def fail_once():
            barrier.wait()
            firsts.append(sg.record_relay_failure())
        threads = [threading.Thread(target=fail_once) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(firsts.count(True), 1)
        self.assertEqual(len(saves), 1)                         # one write, not eight
        self.assertEqual(self.state["attempts"], {"reel": 1})   # nothing else was lost
        # A failed or empty read (asset not found) must never overwrite the stored state.
        sg._cooldown_cache.clear()
        saves.clear()
        with patch.object(sg, "_load", return_value={}):
            sg.record_relay_failure()
        self.assertEqual(saves, [])
        self.assertGreater(sg.relay_down_remaining_minutes(), 0)   # still skipped in-process

    def test_reset_epoch_in_the_message_is_used(self):
        t = int(time.time()) + 7200
        self.assertEqual(client._reset_epoch(f"limit reached|{t}"), t)
        self.assertIsNone(client._reset_epoch("You've hit your weekly limit · resets Fri"))
        self.assertIsNone(client._reset_epoch("limit reached|1000000000"))      # long past
        limit = subprocess.CompletedProcess(
            [], 1, json.dumps({"is_error": True, "result": f"Claude AI usage limit reached|{t}"}), "")
        with patch.object(client, "_invoke", REAL_INVOKE), \
                patch.object(subprocess, "run", return_value=limit), \
                patch.object(client, "_exe", return_value="claude"), self.review_ok():
            client.run("p")
        self.assertEqual(self.state["claude_cooldown_until"], t)

    def test_expired_cooldown_calls_claude_again(self):
        self.state["claude_cooldown_until"] = time.time() - 60
        self.cli.side_effect = None
        self.cli.return_value = "ok"
        self.assertEqual(client.run("p"), "ok")

    def test_rate_limit_and_plain_errors_are_not_a_quota(self):
        for err in (client.ClaudeCodeError("rate_limit"), client.ClaudeCodeError("invalid login")):
            self.cli.side_effect = err
            with self.assertRaises(client.ClaudeCodeError):
                client.run("p")
        self.assertNotIn("claude_cooldown_until", self.state)

    def test_real_limit_text_is_detected_by_the_existing_detector(self):
        with patch.object(client, "_invoke", REAL_INVOKE), \
                patch.object(subprocess, "run", return_value=limit_result()), \
                patch.object(client, "_exe", return_value="claude"), \
                self.review_ok():
            client.run("p")
        self.assertIn("claude_cooldown_until", self.state)

    def test_dry_run_never_sets_a_cooldown(self):
        self.cli.side_effect = client._Quota("limit")
        with patch.object(sys, "argv", ["run.py", "--dry-run"]), self.review_ok():
            client.run("p")
        self.assertNotIn("claude_cooldown_until", self.state)


class TrendsAndLore(Base):
    def test_not_new_topic_never_reaches_the_card_build(self):
        from tools import trend_post as tp
        pick = {"topic": "Brand new thing", "angle": "a", "stage": "rising"}
        direct = Mock()
        with patch.object(sys, "argv", ["trend_post.py", "--count", "1"]), \
                patch.object(tp, "_load_posted", return_value=[]), \
                patch.object(tp.trends, "scout", return_value=[{"title": "x"}]), \
                patch.object(tp.trends, "analyze", return_value=[pick]), \
                patch.object(tp.trends, "novelty_check", return_value={"new": False, "known_since": "2024"}), \
                patch.object(tp.pd, "direct", direct), \
                patch.object(tp.notify, "telegram"), \
                patch.object(tp, "_autopost_cfg", return_value={"enabled": False}), \
                patch("core.trailer_watch.update", return_value={}), \
                patch("core.trailer_watch.brief", return_value=""):
            tp.main()
        direct.assert_not_called()


class WorkflowsGate(unittest.TestCase):
    def test_native_backup_crons_pass_the_backup_flag(self):
        reels = (ROOT / ".github/workflows/reels.yml").read_text(encoding="utf-8")
        tiktok = (ROOT / ".github/workflows/tiktok.yml").read_text(encoding="utf-8")
        self.assertIn('BACKUP="true"', reels)
        self.assertIn('--backup', tiktok)


if __name__ == "__main__":
    unittest.main()
