"""CLI entrypoint for the KiwinoyGamer social posting team.

Image posts:
  python run.py --slot 1            # run image slot 1, publish now
  python run.py --slot 2 --dry-run  # research+write+image, do NOT publish
  python run.py --auto              # pick the image slot closest to now
  python run.py --all --dry-run     # run all image slots without publishing

Reels (add --reel to use the reels schedule + reel pipeline):
  python run.py --reel --slot 1            # render + publish reel slot 1
  python run.py --reel --slot 1 --dry-run  # render reel, do NOT publish
  python run.py --reel --all --dry-run     # render all reels without publishing

Carousels (add --carousel for the 3-5 image multi-photo track):
  python run.py --carousel --slot 1            # build + publish carousel slot 1
  python run.py --carousel --slot 1 --dry-run  # build slides, do NOT publish

In GitHub Actions the cron passes --slot N (post.yml) or --reel --slot N
(reels.yml).
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from core.config import CONFIG
from orchestrator import (
    run_commentary_reel,
    run_gameplay_reel,
    run_quote_card,
    run_ready_reel,
    run_carousel_slot,
    run_reel_slot,
    run_slot,
    run_threads,
    run_threads_footage,
    run_threads_image,
    run_youtube_longform,
    run_youtube_short,
)


def _slots_for(track: str) -> list[dict]:
    if track == "reel":
        return CONFIG.reels.get("schedule", {}).get("slots", [])
    if track == "carousel":
        return CONFIG.carousels.get("schedule", {}).get("slots", [])
    return CONFIG.schedule["slots"]


def _closest_slot_now(track: str) -> int:
    """Return the slot id whose HH:MM is nearest to the current UTC time."""
    now = datetime.now(timezone.utc)
    now_min = now.hour * 60 + now.minute
    best_id, best_d = None, 10**9
    for s in _slots_for(track):
        hh, mm = (int(x) for x in str(s["time"]).split(":"))
        smin = hh * 60 + mm
        d = min(abs(now_min - smin), 1440 - abs(now_min - smin))
        if d < best_d:
            best_id, best_d = int(s["id"]), d
    return best_id


def _backup_window(track_key: str) -> int:
    """The make-up staleness window for a track = that track's SLOT INTERVAL (minutes).
    Per-track because a flat window mis-fires when GitHub runs the backup schedule hours
    late: window must exceed 'time since a SUCCESSFUL same-cycle post' yet stay under a
    real miss (>= 1 interval). See config reels.backup.window_minutes_by_track."""
    bk = (CONFIG.reels.get("backup", {}) or {})
    by = (bk.get("window_minutes_by_track", {}) or {})
    return int(by.get(track_key, bk.get("window_minutes", 480)))


def _with_backup(track_key: str, label: str, backup: bool, dry_run: bool, fn) -> int:
    """Run a single-post track with backup-trigger self-heal + Telegram-on-catch.

    When backup=True (the native backup schedule fired): if a post for track_key
    already happened within this track's window (= its slot interval), the primary
    trigger worked -> SKIP silently. Otherwise the primary was dropped -> run fn() (the
    make-up) and Telegram that a miss was covered. Any successful (non-dry) run stamps
    the last-posted marker so the guard always has fresh data. Returns an exit code."""
    from core import gh_release as _ghr
    from core import spend_guard as _sg
    window = _backup_window(track_key)
    if backup and not dry_run:
        # Never redo a slot the primary already ATTEMPTED, whatever happened to it
        # (2026-12-15: the backup cron repeated whole AI runs that had failed on a bad key).
        if _sg.attempted_within(track_key, window):
            print(f"[backup] {label}: the primary already attempted this slot "
                  f"({_sg.minutes_since_attempt(track_key):.0f} min ago), skipping, no AI.",
                  flush=True)
            return 0
        mins = _ghr.minutes_since_post(track_key)
        if mins is not None and mins < window:
            print(f"[backup] {label}: a post {mins:.0f} min ago (< {window}m) — "
                  f"primary trigger worked, skipping.", flush=True)
            return 0
        print(f"[backup] {label}: no recent post — posting the make-up.", flush=True)
    if not dry_run:
        _sg.mark_attempt(track_key)
    try:
        res = fn()
    except Exception as e:
        print(f"[{label}] ERROR: {e}", file=sys.stderr, flush=True)
        return 1
    # A SKIPPED slot (e.g. the lore-only YouTube track when no card passes the fact-check)
    # posted nothing: do not stamp it as posted, so the next backup trigger makes it up
    # (and never Telegram "posted the make-up" for a post that did not happen). 2026-11-12.
    # YouTube track only: the other tracks skip on purpose (disabled, empty queue) and must
    # keep stamping the marker, or every backup fire would re-run them.
    if (track_key == "youtube_reel" and isinstance(res, dict)
            and res.get("skipped") in ("lore_refused", "no_media")):
        print(f"[{label}] slot skipped ({res.get('skipped')}) — not marked as posted, "
              f"so the backup trigger can make it up.", flush=True)
        if not dry_run:
            _sg.clear_attempt(track_key)     # a soft skip is made up on purpose
        return 0
    if not dry_run:
        try:
            _ghr.mark_posted(track_key)
            if backup:
                from core import notify as _n
                _n.telegram(
                    f"⚠️→✅ Backup trigger: the scheduled {label} was MISSED by the "
                    f"primary (a cron→GitHub hiccup). I've posted the make-up now — "
                    f"no post was lost, you're covered.")
        except Exception as _e:
            print(f"[backup] marker/notify step failed: {_e!r}", flush=True)
    return 0


def _youtube_fallback(args) -> int:
    """FACT CARD Short for a voiceover slot that had no voiceover Short ready (Bryce, 2026-11-20:
    "if there are no voiceover format reels to posted when the schedule comes up, then do the
    fact format"). Records the fill in data/analysis/slot_fills.json so the release job never posts
    a second Short into the slot. Does NOT stamp the youtube_reel backup marker, so the 00:00 UTC
    fact card slot's own make-up logic is untouched. A refused card posts nothing and records
    nothing, so the release job's next run for the slot tries again."""
    import datetime as _dt
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent / "tools"))
    import analysis_release as ar
    slot = ar.parse(args.fallback_slot)
    if not slot:
        print(f"[youtube-fallback] bad --fallback-slot {args.fallback_slot!r}", flush=True)
        return 1
    st = ar.settings()
    now = _dt.datetime.now(_dt.timezone.utc)
    if now - slot > _dt.timedelta(hours=float(st["window_hours"])) or slot > now + _dt.timedelta(minutes=5):
        print(f"[youtube-fallback] slot {ar.iso(slot)} is outside its window; nothing posted.", flush=True)
        return 0
    got = ar.slot_filled(ar.load_packs(st["games"]), slot)
    if not got and not args.dry_run:
        try:
            got = ar.youtube_filled(slot, int(st["longform_min_seconds"]))
        except Exception as e:
            print(f"[youtube-fallback] could not check recent uploads ({e!r}); posting anyway.", flush=True)
    if got:
        print(f"[youtube-fallback] slot {ar.iso(slot)} already filled by {got}; nothing posted.", flush=True)
        return 0
    print(f"[youtube-fallback] slot {ar.iso(slot)}: no voiceover Short, posting a fact card.", flush=True)
    res = run_gameplay_reel(args.slot or 1, dry_run=args.dry_run, youtube_only=True,
                            layout_override=args.layout, hook_override=args.hook,
                            caption_override=args.caption)
    if isinstance(res, dict) and res.get("published") and not args.dry_run:
        gap = res.get("layout") == "gap_fill"
        vid = res.get("video_id") or res.get("youtube_id") or ""
        url = res.get("url") or (f"https://youtu.be/{vid}" if vid else "")
        ar.record_fill(slot, {"kind": "gap_fill" if gap else "fact_card", "video_id": vid,
                              "url": url, "posted_at": ar.iso(now)})
        print(f"[youtube-fallback] {'gap fill' if gap else 'fact card'} filled {ar.iso(slot)}: {url}", flush=True)
        return 0
    why = res.get("skipped") if isinstance(res, dict) else res
    print(f"[youtube-fallback] no fact card posted ({why}); the next release run retries.", flush=True)
    if not args.dry_run:
        ar.last_chance_alert(now, slot, st, f"no voiceover Short was ready and the fact card did not post ({why})")
    return 0


def _spend_gate(args) -> Optional[int]:
    """Before any AI or media work (2026-12-15): a paused kind spends nothing, and a track that
    posts through Post for Me first proves the key works and its account is connected.
    Returns an exit code to stop with, or None to carry on."""
    if args.dry_run:
        return None
    from core import spend_guard as sg
    if args.threads_image:
        kind = "threads_image"
    elif args.threads_footage:
        kind = "threads_footage"
    elif args.threads:
        kind = "threads"
    elif args.ready_reel:
        kind = "ready_reel"
    elif args.commentary:
        kind = "commentary"
    elif args.tiktok:
        kind = "tiktok"
    elif args.longform_auto:
        kind = "longform_auto"
    elif args.quote:
        kind = "quote"
    elif args.photopost:
        kind = "photopost"
    elif args.carousel:
        kind = "carousel"
    elif args.reel and not args.youtube_reel:
        kind = "reel"
    else:
        return None           # youtube tracks post through the YouTube API, not Post for Me
    if not sg.kind_enabled(kind, CONFIG.raw()):
        print(f"[spend-guard] {kind} is paused in config. No AI, no work.", flush=True)
        return 0
    platform = sg.TRACK_PLATFORM.get(kind)
    if platform and sg.preflight_pfm(platform):
        return 0
    return None


def main() -> int:
    p = argparse.ArgumentParser(description="KiwinoyGamer social posting team")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--slot", type=int, help="schedule slot id (1-6)")
    g.add_argument("--auto", action="store_true", help="run the slot closest to now")
    g.add_argument("--all", action="store_true", help="run every slot (testing)")
    g.add_argument(
        "--threads",
        action="store_true",
        help="run the dedicated Threads sports track (no slot needed)",
    )
    g.add_argument(
        "--threads-image",
        dest="threads_image",
        action="store_true",
        help="run a Threads IMAGE post (designed photo + headline)",
    )
    g.add_argument(
        "--threads-footage",
        dest="threads_footage",
        action="store_true",
        help="run a Threads FOOTAGE post (landscape graded gameplay + hook caption)",
    )
    g.add_argument(
        "--photopost",
        metavar="BUCKET",
        help="run an image-set post for a bucket (e.g. ff7)",
    )
    g.add_argument(
        "--ready-reel",
        dest="ready_reel",
        action="store_true",
        help="post the next of YOUR queued finished reels (ready-reels Release)",
    )
    g.add_argument(
        "--commentary",
        action="store_true",
        help="render + publish a game commentary reel (Taglish VO over b-roll, FB only)",
    )
    g.add_argument(
        "--quote",
        action="store_true",
        help="render + publish a motivational gaming quote CARD (FB only)",
    )
    g.add_argument(
        "--youtube",
        action="store_true",
        help="LOCAL: concat the --parts 4K/60 HDR files into a full-game video + upload to YouTube",
    )
    g.add_argument(
        "--youtube-short",
        dest="youtube_short",
        action="store_true",
        help="LOCAL: render one 4K/60 HDR Short (classic<->triptych alternating) from the pool + upload via the Data API",
    )
    g.add_argument(
        "--tiktok",
        action="store_true",
        help="dedicated TikTok reel: one TLOU2 gameplay clip (classic<->triptych), posts ONLY to TikTok via Zernio",
    )
    g.add_argument(
        "--youtube-reel",
        dest="youtube_reel",
        action="store_true",
        help="dedicated YouTube Shorts reel (decoupled from the FB/IG feed): posts ONLY to YouTube, "
             "picking clips not-yet-on-YouTube (incl. the FB/IG/TikTok backlog)",
    )
    g.add_argument("--longform-auto", dest="longform_auto", action="store_true",
                   help="4K60 long-form track: upload the next queued B2 file into the next "
                        "publish slot (or resume one); --dry-run analyses + writes metadata only")
    g.add_argument("--longform-cleanup", dest="longform_cleanup", action="store_true",
                   help="4K60 long-form: delete B2 sources N days after a confirmed upload")
    g.add_argument("--longform-prioritise", dest="longform_prioritise", metavar="GAME",
                   help="4K60 long-form: put a game folder first in the queue ('clear' resets)")
    p.add_argument("--key", default=None,
                   help="(with --longform-auto) force one B2 key, e.g. 4k60fps/wolverine/parts/x.mp4")
    p.add_argument("--reel", action="store_true", help="use the reels track")
    p.add_argument("--backup", action="store_true",
                   help="backup trigger: only post if the primary missed this slot "
                        "(self-heals a dropped cron->GitHub trigger; Telegrams if it covers a miss)")
    p.add_argument(
        "--carousel", action="store_true",
        help="use the carousel track (3-5 image multi-photo post)",
    )
    p.add_argument(
        "--type",
        choices=["update", "prediction", "poll"],
        help="Threads post type (with --threads); default = auto by UTC hour",
    )
    p.add_argument(
        "--quote-theme",
        choices=["auto", "story", "life", "gameplay"],
        default="auto",
        help="quote theme (with --quote): story=real attributed game quote, life=original; "
             "'auto' lets the daily ledger balance the mix",
    )
    p.add_argument("--dry-run", action="store_true", help="skip publishing")
    p.add_argument(
        "--schedule-at",
        default=None,
        help="ISO time to schedule the post (default: publish now)",
    )
    p.add_argument(
        "--parts",
        help="(with --youtube) folder of, or path to, the labelled 4K/60 HDR PART files",
    )
    p.add_argument("--game", help="(with --youtube/--youtube-short) game key")
    p.add_argument("--layout", default=None,
                   help="(with --youtube-short) force 'classic' or 'triptych' (else alternates)")
    p.add_argument("--fallback-slot", dest="fallback_slot", default="",
                   help="(with --youtube-reel) post a FACT CARD Short for this empty voiceover slot "
                        "(ISO UTC); fired by analysis-shorts-release.yml, records the fill")
    p.add_argument("--clip", default=None,
                   help="(with --youtube-short) explicit 4K HDR clip file (else fresh-first from the pool)")
    p.add_argument("--hook", default=None,
                   help="(with --reel/--tiktok/--youtube-reel) force the ON-SCREEN hook text")
    p.add_argument("--caption", default=None,
                   help="(with --reel/--tiktok/--youtube-reel) force the caption BODY "
                        "(the game-title line + hashtags are still appended)")
    p.add_argument("--title", help="(with --youtube) explicit video title (overrides the auto title)")
    p.add_argument("--description", help="(with --youtube) explicit description (overrides the auto one)")
    p.add_argument("--thumb-text", help="(with --youtube) thumbnail overlay words, e.g. 'SEPHIROTH BOSS' (default FULL GAME)")
    p.add_argument("--tags", help="(with --youtube) comma-separated tags")
    p.add_argument("--thumb-image", help="(with --youtube) explicit thumbnail base image (overrides the game pool)")
    p.add_argument(
        "--publish-at", default=None,
        help="(with --youtube) RFC3339 UTC time to schedule the video, e.g. 2026-07-01T12:00:00Z",
    )
    p.add_argument(
        "--public", action="store_true",
        help="(with --youtube) publish PUBLIC immediately (overrides the private default)",
    )
    p.add_argument(
        "--privacy", default=None,
        help="(with --youtube) explicit privacy: public | unlisted | private",
    )
    args = p.parse_args()

    # Auto-prune stale video renders from output/ so local scratch never balloons
    # (it once hit 184 GB). Fail-open + quiet — cleanup must never block a run.
    try:
        from tools.prune_output import prune as _prune_output
        _prune_output(quiet=False)
    except Exception:
        pass

    _stop = _spend_gate(args)
    if _stop is not None:
        return _stop

    # Threads track has no slots — one independent run per invocation.
    if args.threads:
        # One Threads cron fires per slot; route by UTC hour -> footage on the footage
        # hours (default 3/9/15/21), caption otherwise. The backup guard checks the
        # marker for whichever sub-track this hour maps to (text vs footage).
        import datetime as _dt
        tf = CONFIG.raw().get("threads_footage", {}) or {}
        foot_hours = {int(h) for h in (tf.get("hours") or [3, 9, 15, 21])}
        is_footage = tf.get("enabled", True) and _dt.datetime.now(_dt.timezone.utc).hour in foot_hours
        if is_footage:
            return _with_backup(
                "threads_footage", "Threads footage post", args.backup, args.dry_run,
                lambda: run_threads_footage(dry_run=args.dry_run, scheduled_at=args.schedule_at))
        return _with_backup(
            "threads_text", "Threads text post", args.backup, args.dry_run,
            lambda: run_threads(dry_run=args.dry_run, scheduled_at=args.schedule_at,
                                post_type=args.type))

    if args.threads_footage:
        return _with_backup(
            "threads_footage", "Threads footage post", args.backup, args.dry_run,
            lambda: run_threads_footage(dry_run=args.dry_run, scheduled_at=args.schedule_at))

    if args.threads_image:
        try:
            run_threads_image(dry_run=args.dry_run, scheduled_at=args.schedule_at)
            return 0
        except Exception as e:
            print(f"[threads-image] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    if args.ready_reel:
        try:
            run_ready_reel(dry_run=args.dry_run, scheduled_at=args.schedule_at)
            return 0
        except Exception as e:
            print(f"[ready-reel] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    # Commentary track: no slot — one run, length auto-varied per config.
    if args.commentary:
        try:
            run_commentary_reel(dry_run=args.dry_run, scheduled_at=args.schedule_at)
            return 0
        except Exception as e:
            print(f"[commentary] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    # Dedicated TikTok track: TLOU2-only gameplay reel, posts ONLY to TikTok (Zernio).
    if args.tiktok:
        tk = (CONFIG.reels.get("tiktok", {}) or {})
        if not tk.get("enabled", True):
            print("[tiktok] reels.tiktok.enabled is false — TikTok track paused, skipping.", flush=True)
            return 0
        if not CONFIG.game_allowed(tk.get("game", "")):
            print(f"[tiktok] {tk.get('game')} is paused by reels.games_only, skipping.", flush=True)
            return 0
        return _with_backup(
            "tiktok", "TikTok draft", args.backup, args.dry_run,
            lambda: run_gameplay_reel(args.slot or 1, dry_run=args.dry_run,
                                      scheduled_at=args.schedule_at,
                                      game=str(tk.get("game", "thelastofus2")), tiktok_only=True,
                                      layout_override=args.layout, clip_override=args.clip,
                                      hook_override=args.hook, caption_override=args.caption))

    # Dedicated YouTube Shorts track (decoupled from the FB/IG feed, per user 2026-07-30):
    # posts ONLY to YouTube, picking clips fresh on YouTube (works the FB/IG/TikTok backlog).
    if args.youtube_reel:
        if not (CONFIG.reels.get("youtube", {}) or {}).get("enabled", False):
            print("[youtube-reel] reels.youtube.enabled is false — skipping.", flush=True)
            return 0
        if args.fallback_slot:
            return _youtube_fallback(args)
        _yslots = [str(s) for s in ((CONFIG.reels.get("youtube", {}) or {}).get("slots_utc") or [])]
        if _yslots and not args.clip:  # lore Shorts on chosen slots only (Bryce, 2026-11-19: 1 lore + 1 voiceover a day)
            import datetime as _dt
            _now = _dt.datetime.now(_dt.timezone.utc)
            _win = float((CONFIG.reels.get("youtube", {}) or {}).get("window_hours", 3))
            _ok = False
            for _s in _yslots:
                _h, _m = map(int, _s.split(":"))
                _t = _now.replace(hour=_h, minute=_m, second=0, microsecond=0)
                if _t > _now:
                    _t -= _dt.timedelta(days=1)
                if (_now - _t).total_seconds() <= _win * 3600:
                    _ok = True
            if not _ok:
                print(f"[youtube-reel] not a YouTube lore slot ({', '.join(_yslots)} UTC) — skipping.", flush=True)
                return 0

        def _run_yt():
            clip, lay = args.clip, args.layout
            # A PINNED next clip (e.g. a re-post) overrides the random pick — consumed once,
            # and NOT on a dry run. Resolved here so the backup wrapper only consumes it when
            # it actually posts (a missed slot), never on a primary that already posted.
            if not clip and not args.dry_run:
                from core import gh_release as _g
                pin = _g.take_next_clip("youtube_reel")
                if pin and pin.get("clip"):
                    clip = pin["clip"]
                    lay = lay or pin.get("layout")
                    print(f"[youtube-reel] using PINNED clip: {clip} (layout={lay or 'auto'})", flush=True)
            return run_gameplay_reel(args.slot or 1, dry_run=args.dry_run,
                                     scheduled_at=args.schedule_at, youtube_only=True,
                                     layout_override=lay, clip_override=clip,
                                     hook_override=args.hook, caption_override=args.caption)

        return _with_backup("youtube_reel", "YouTube reel", args.backup, args.dry_run, _run_yt)

    # LOCAL long-form YouTube: --parts <folder/file> [--game <key>] [--publish-at <iso>]
    if args.youtube:
        if not args.parts:
            print("[youtube] --parts is required (folder of, or path to, the 4K HDR part files)",
                  file=sys.stderr)
            return 2
        try:
            tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
            privacy = args.privacy or ("public" if args.public else None)
            run_youtube_longform(args.parts, game=args.game, title=args.title,
                                 description=args.description, thumb_text=args.thumb_text,
                                 tags=tags, thumb_image=args.thumb_image,
                                 publish_at=args.publish_at, privacy=privacy,
                                 dry_run=args.dry_run)
            return 0
        except Exception as e:
            print(f"[youtube] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    # LOCAL 4K/60 HDR YouTube Short (classic<->triptych alternating) via the Data API.
    if args.youtube_short:
        try:
            privacy = args.privacy or ("public" if args.public else None)
            run_youtube_short(game=args.game, clip=args.clip, layout=args.layout,
                              privacy=privacy, publish_at=args.publish_at,
                              dry_run=args.dry_run)
            return 0
        except Exception as e:
            print(f"[yt-short] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    # 4K60 long-form YouTube track (agents/longform_auto.py).
    if args.longform_auto:
        from agents import longform_auto
        try:
            longform_auto.run_once(dry_run=args.dry_run, only_key=args.key)
            return 0
        except Exception as e:
            print(f"[longform] ERROR: {e}", file=sys.stderr, flush=True)
            return 1
    if args.longform_cleanup:
        from agents import longform_auto
        longform_auto.cleanup(dry_run=args.dry_run)
        return 0
    if args.longform_prioritise is not None:
        from agents import longform_auto
        from core import notify
        msg = longform_auto.set_priority(args.longform_prioritise)
        print(f"[longform] {msg}", flush=True)
        notify.telegram(f"🎬 {msg}")
        return 0

    # Motivational quote card -> Facebook.
    if args.quote:
        return _with_backup(
            "quotes", "Quote card", args.backup, args.dry_run,
            lambda: run_quote_card(dry_run=args.dry_run, scheduled_at=args.schedule_at,
                                   theme=args.quote_theme))

    if args.photopost:
        from agents import photopost
        try:
            photopost.run(bucket=args.photopost, dry_run=args.dry_run,
                          scheduled_at=args.schedule_at)
            return 0
        except Exception as e:
            print(f"[photopost] ERROR: {e}", file=sys.stderr, flush=True)
            return 1

    track = "reel" if args.reel else ("carousel" if args.carousel else "post")
    if track == "reel" and not CONFIG.reels.get("enabled", True):
        print("[reel] reels.enabled is false — FB/IG feed reels paused, skipping.", flush=True)
        return 0
    if args.all:
        slot_ids = [int(s["id"]) for s in _slots_for(track)]
    elif args.auto:
        slot_ids = [_closest_slot_now(track)]
    else:
        slot_ids = [args.slot]

    runner = {"reel": run_reel_slot, "carousel": run_carousel_slot}.get(track, run_slot)
    label = track if track != "post" else "slot"

    # Backup-trigger self-heal (reels only): a 2nd cron fires ~15 min after each slot
    # with --backup. If a reel already posted recently the primary trigger worked, so
    # skip; otherwise the primary was dropped (cron->GitHub 503) — post the make-up and
    # Telegram that a miss was covered. The marker is written on EVERY successful reel
    # post (below), so the guard always has fresh data.
    backup = bool(getattr(args, "backup", False)) and track == "reel" and not args.dry_run
    if backup:
        from core import gh_release as _ghr
        from core import spend_guard as _sg
        window = _backup_window("reels_feed")
        if _sg.attempted_within("reels_feed", window):
            print("[backup] the primary already attempted this reel slot, skipping, no AI.",
                  flush=True)
            return 0
        mins = _ghr.minutes_since_post("reels_feed")
        if mins is not None and mins < window:
            print(f"[backup] a reel already posted {mins:.0f} min ago (< {window}m) — "
                  f"primary trigger worked, backup skipping.", flush=True)
            return 0
        print(f"[backup] no recent reel post (last: "
              f"{'never' if mins is None else f'{mins:.0f}m ago'}) — posting the make-up.",
              flush=True)

    if track == "reel" and not args.dry_run:
        from core import spend_guard as _sg
        _sg.mark_attempt("reels_feed")
    failures = 0
    posted_any = False
    for sid in slot_ids:
        try:
            kw = {}
            if track == "reel":          # only the gameplay reel runner takes these overrides
                kw = {"layout_override": args.layout, "clip_override": args.clip,
                      "hook_override": args.hook, "caption_override": args.caption}
            res = runner(sid, dry_run=args.dry_run, scheduled_at=args.schedule_at, **kw)
            if isinstance(res, dict) and res.get("published"):
                posted_any = True
        except Exception as e:  # keep going on the other slots
            failures += 1
            print(f"[{label} {sid}] ERROR: {e}", file=sys.stderr, flush=True)

    # Stamp the reel-post marker (feeds the backup guard) + notify on a backup catch.
    if track == "reel" and posted_any and not args.dry_run:
        try:
            from core import gh_release as _ghr, notify as _notify
            _ghr.mark_posted("reels_feed")
            if backup:
                _notify.telegram(
                    "⚠️→✅ Backup trigger: the scheduled gameplay reel was "
                    "MISSED by the primary (a cron→GitHub hiccup). I've posted the make-up "
                    "reel just now — no post was lost, you're covered.")
        except Exception as _e:
            print(f"[backup] marker/notify step failed: {_e!r}", flush=True)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
