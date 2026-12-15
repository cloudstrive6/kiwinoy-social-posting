"""Spend guard: stop wasting Claude time on runs that cannot finish.

Added 2026-12-15 after Auto-Reels and TikTok spent 10 to 65 minutes of Claude per run and
then failed at the very last step on a bad Post for Me key (or a missing TikTok account),
and a backup cron repeated the whole AI run.

What lives here, all with no AI and no media work:
  1. Post for Me PREFLIGHT: a cheap read-only account listing that confirms the key is
     accepted and the platform's account is connected. A failure ends the job cleanly.
  2. Alert-once state: the first failure of a kind sends ONE Telegram alert and is stored;
     later runs (including the backup cron) skip quietly. The next passing preflight
     clears the state by itself.
  3. Attempt markers: the backup cron skips a slot its primary already attempted.
  4. Claude usage-limit cooldown: after a CONFIRMED limit, later runs skip Claude until
     the stored reset time (now + 5 h when the reset is unknown).
  5. Private backup outage: when the backup (Grok, then Codex) also fails during a
     limit, later calls skip it for up to an hour and Telegram hears about it once.

State is one small JSON asset on the existing 'footage' GitHub release, the same
mechanism as the last-posted markers in core/gh_release.py. Every read or write fails
open (a state problem must never stop posting, only the spend does).
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Optional

STATE_ASSET = "_spend_guard.json"
DEFAULT_COOLDOWN_HOURS = 5.0
RETRY_SECONDS = 30.0

# Config switch names (reels.* and top level) that pause a whole kind of post.
# Verified by tests/test_spend_guard.py against config.yaml.
PAUSE_FLAGS = {
    "reel": ("reels", "enabled"),
    "tiktok": ("reels.tiktok", "enabled"),
    "commentary": ("reels.commentary", "enabled"),
    "ready_reel": ("reels.ready_reels", "enabled"),
    "carousel": ("carousels", "enabled"),
    "quote": ("quotes", "enabled"),
    "threads": ("threads_posts", "enabled"),
    "threads_image": ("threads_posts", "enabled"),
    "threads_footage": ("threads_footage", "enabled"),
    "photopost": ("photoposts", "enabled"),
    "longform_auto": ("longform_auto", "enabled"),
}

# Which Post for Me platform a track needs connected.
TRACK_PLATFORM = {
    "reel": "instagram",
    "tiktok": "tiktok",
    "commentary": "facebook",
    "ready_reel": "facebook",
    "carousel": "instagram",
    "quote": "facebook",
    "threads": "threads",
    "threads_image": "threads",
    "threads_footage": "threads",
    "photopost": "facebook",
}


# ------------------------------------------------------------------ state store
def _load() -> dict:
    try:
        from core import gh_release
        return gh_release._read_json_asset(STATE_ASSET) or {}
    except Exception:
        return {}


def _save(state: dict) -> bool:
    try:
        from core import gh_release
        return bool(gh_release._write_json_asset(STATE_ASSET, state))
    except Exception:
        return False


def _telegram(text: str) -> None:
    try:
        from core import notify
        notify.telegram(text)
    except Exception:
        pass


# --------------------------------------------------------------- enabled flags
def section_enabled(raw: dict, dotted: str, key: str = "enabled") -> bool:
    """True unless the config section exists and has `key` set false."""
    node: Any = raw
    for part in dotted.split("."):
        node = (node or {}).get(part, {}) if isinstance(node, dict) else {}
    if not isinstance(node, dict):
        return bool(node)
    return bool(node.get(key, True))


def kind_enabled(kind: str, raw: dict) -> bool:
    flag = PAUSE_FLAGS.get(kind)
    if not flag:
        return True
    return section_enabled(raw, flag[0], flag[1])


# ------------------------------------------------------------ Post for Me check
def check_pfm(platform: str, list_accounts=None) -> tuple[str, str]:
    """Return (status, detail). status is one of:
    ok | key_missing | key_rejected | no_account | unreachable.
    Read-only: it only lists the connected social accounts."""
    from core import postforme
    fetch = list_accounts or postforme.list_accounts
    try:
        accounts = fetch() or []
    except postforme.PostForMeError as e:
        text = str(e)
        if "is not set" in text:
            return "key_missing", "POSTFORME_API_KEY is not set"
        m = re.search(r"\[(\d{3})\]", text)
        code = int(m.group(1)) if m else 0
        if code in (401, 403):
            return "key_rejected", f"Post for Me rejected the API key (HTTP {code})"
        return "unreachable", f"Post for Me answered HTTP {code or '?'}"
    except Exception as e:  # network trouble, timeouts
        return "unreachable", f"Post for Me not reachable ({type(e).__name__})"
    want = platform.lower()
    for a in accounts:
        if str(a.get("platform", "")).lower() != want:
            continue
        if str(a.get("status", "connected")).lower() in ("disconnected", "expired", "revoked"):
            continue
        return "ok", ""
    return "no_account", f"no connected {want} account in Post for Me"


def preflight_pfm(platform: str, *, dry_run: bool = False, list_accounts=None) -> Optional[str]:
    """Run before any AI. Returns None when the job may go on, else a one-line reason
    (the job must then exit cleanly with code 0). Alerts once per failure kind."""
    if dry_run:
        return None
    status, detail = check_pfm(platform, list_accounts)
    if status == "unreachable":
        # A passing outage must not drop the slot: wait once and look again.
        print(f"[preflight] {detail}. Retrying once in {RETRY_SECONDS:.0f}s.", flush=True)
        time.sleep(RETRY_SECONDS)
        status, detail = check_pfm(platform, list_accounts)
    state = _load()
    blocks = dict(state.get("blocks") or {})
    block_key = "key" if status in ("key_missing", "key_rejected") else f"account:{platform}"
    if status == "ok":
        stale = [k for k in blocks if k == "key" or k == f"account:{platform}"]
        if stale:
            for k in stale:
                blocks.pop(k, None)
            state["blocks"] = blocks
            _save(state)
            _telegram(f"Post for Me works again ({platform}). KG posting resumes.")
            print(f"[preflight] Post for Me OK again, cleared {stale}.", flush=True)
        else:
            print(f"[preflight] Post for Me OK ({platform} connected).", flush=True)
        return None
    if status == "unreachable":
        # Still unreachable: carry on exactly as before the guard (no block, no alert).
        print(f"[preflight] {detail}. Still unreachable, going ahead as before.", flush=True)
        return None
    prev = blocks.get(block_key)
    if prev and prev.get("status") == status:
        print(f"[preflight] {detail}. Already reported since {prev.get('since')}; "
              f"skipping quietly, no AI spent.", flush=True)
        return detail
    blocks[block_key] = {"status": status, "detail": detail,
                         "since": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())}
    state["blocks"] = blocks
    _save(state)
    _telegram(f"KG posting is paused before any AI: {detail}. One alert only; every run "
              f"skips quietly until it is fixed (the next run clears this by itself).")
    print(f"[preflight] {detail}. Alerted once, stored, skipping before any AI.", flush=True)
    return detail


# ------------------------------------------------------------ attempt markers
def mark_attempt(track: str) -> None:
    state = _load()
    attempts = dict(state.get("attempts") or {})
    attempts[str(track)] = time.time()
    state["attempts"] = attempts
    _save(state)


def clear_attempt(track: str) -> None:
    """Forget an attempt that ended in a deliberate soft skip meant to be made up later."""
    state = _load()
    attempts = dict(state.get("attempts") or {})
    if attempts.pop(str(track), None) is not None:
        state["attempts"] = attempts
        _save(state)


def minutes_since_attempt(track: str) -> Optional[float]:
    ts = (_load().get("attempts") or {}).get(str(track))
    try:
        return max(0.0, (time.time() - float(ts)) / 60.0) if ts else None
    except Exception:
        return None


def attempted_within(track: str, window_minutes: float) -> bool:
    mins = minutes_since_attempt(track)
    return mins is not None and mins < window_minutes


# ------------------------------------------------------------ Claude cooldown
_cooldown_cache: dict = {}


def set_claude_cooldown(reset_epoch: Optional[float] = None) -> float:
    """Store the time Claude may be used again. Call ONLY for a confirmed usage limit."""
    until = float(reset_epoch) if reset_epoch else time.time() + DEFAULT_COOLDOWN_HOURS * 3600
    state = _load()
    state["claude_cooldown_until"] = until
    _save(state)
    _cooldown_cache["until"] = until
    return until


def claude_cooldown_remaining_minutes() -> float:
    """Minutes of cooldown left (0 when none). The stored value is read once per process,
    so many Claude calls in one run cost one lookup."""
    if "until" not in _cooldown_cache:
        try:
            _cooldown_cache["until"] = float(_load().get("claude_cooldown_until") or 0)
        except Exception:
            _cooldown_cache["until"] = 0.0
    return max(0.0, (_cooldown_cache["until"] - time.time()) / 60.0)


# ------------------------------------------- private backup (Grok, then Codex) outage
# Added 2026-12-15: while Claude is capped every call goes to the private backup. When
# that backup is down too, later calls must not dispatch again and again (one alert per
# Claude limit window, no retry storm, and never a paid retry).
RELAY_RETRY_MINUTES = 60.0
_relay_lock = threading.Lock()      # parallel claims checks may fail at the same moment


def record_relay_failure() -> bool:
    """Store that the private backup failed while Claude is capped: later calls skip it
    for up to RELAY_RETRY_MINUTES (never past the Claude cooldown). Returns True only
    for the first failure in the current Claude limit window, so the caller alerts once.

    The state asset is written only when this process does not already know the backup
    is down, and only when the read actually found the asset: an empty or failed read
    must never overwrite the cooldown, attempt markers or alert blocks."""
    with _relay_lock:
        now = time.time()
        if float(_cooldown_cache.get("relay_until") or 0) > now:
            return False                                # already recorded (another thread)
        claude_cooldown_remaining_minutes()             # loads the limit window once
        window = float(_cooldown_cache.get("until") or 0)
        state = _load()
        known = _cooldown_cache.get("relay_alerted_for", state.get("relay_alerted_for"))
        first = known is None or float(known) != window
        until = now + RELAY_RETRY_MINUTES * 60
        if window > now:
            until = min(until, window)
        _cooldown_cache["relay_until"] = until
        _cooldown_cache["relay_alerted_for"] = window
        if state:
            state["relay_down_until"] = until
            state["relay_alerted_for"] = window
            _save(state)
        return first


def relay_down_remaining_minutes() -> float:
    """Minutes left before the private backup may be tried again (0 when it may)."""
    if "relay_until" not in _cooldown_cache:
        try:
            _cooldown_cache["relay_until"] = float(_load().get("relay_down_until") or 0)
        except Exception:
            _cooldown_cache["relay_until"] = 0.0
    return max(0.0, (_cooldown_cache["relay_until"] - time.time()) / 60.0)
