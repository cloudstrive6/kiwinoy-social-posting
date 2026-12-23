"""Orchestrator — runs the pipeline for one scheduled slot, with a fact-check gate.

Each factual post is independently fact-checked before publishing. On a fail it
regenerates once; if it still fails, the post is skipped (nothing is published)
and the reason is logged. Polls are not fact-checked (pure opinion).

Every run writes an audit trail to output/<timestamp>_.../ (brief.json,
caption.txt / threads.txt, image.png / reel.mp4, result.json).
"""
from __future__ import annotations

import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path        # module-level: --clip (local file) raised NameError without it
from typing import Any, Optional, Sequence

from agents import (
    carousel,
    content,
    factcheck,
    image,
    media,
    narration,
    publisher,
    reel_composer,
    reel_ffmpeg,
    reel_script,
    reel_topics,
    research,
    threads_research,
    threads_writer,
)
from core import b2_store, elevenlabs, ffmpeg
from core.config import CONFIG, OUTPUT_DIR, ROOT


def _reel_logo() -> Optional[Any]:
    """Resolve the channel logo file path for ffmpeg overlays (or None)."""
    cfg = CONFIG.reels.get("brand_logo")
    if not cfg:
        return None
    p = ROOT / cfg
    return p if p.exists() else None


def _anim_logo() -> Optional[tuple]:
    """(rgb_mp4, alpha_mp4) paths for the animated lower-third logo, or None.
    Disabled globally per user (2026-06-27) — return None so no reel/video overlays
    it. Flip reels.logo_animated.enabled back to true to bring it back."""
    a = CONFIG.reels.get("logo_animated", {}) or {}
    if not a.get("enabled", True):
        return None
    rgb, alpha = a.get("rgb"), a.get("alpha")
    if rgb and alpha and (ROOT / rgb).exists() and (ROOT / alpha).exists():
        return (ROOT / rgb, ROOT / alpha)
    return None


def _game_logo(game: Optional[str]) -> Optional[Any]:
    """The game's logo PNG for the top-centre reel overlay, matched by filename
    keyword to the game's universe/key. Drop new PNGs in reels/assets/game-logo/
    named for the game (e.g. '...Spider-Man...'); returns None if none matches so
    the reel just renders without a game logo."""
    from core import game_quotes
    if not game:
        return None
    gcfg = CONFIG.reels.get("game_logo", {}) or {}
    folder = ROOT / gcfg.get("dir", "reels/assets/game-logo")
    if not folder.exists():
        return None
    # Explicit game-key -> filename map wins (unambiguous for FF7 original vs Remake).
    mapped = (gcfg.get("map", {}) or {}).get(game)
    if mapped and (folder / mapped).exists():
        return folder / mapped
    norm = lambda s: "".join(c for c in s.lower() if c.isalnum())
    pngs = [(p, norm(p.stem)) for p in sorted(folder.iterdir())
            if p.suffix.lower() == ".png"]
    # Match most-specific first: the game KEY (e.g. 'spidermanmilesmorales'), then its
    # DISPLAY name (so a short key like 'ff7' still finds a 'Final Fantasy VII Remake'
    # logo), then the broader universe logo. Keys <3 chars are skipped so 're' doesn't
    # match everything with 're' in it (its 'Resident Evil' display name is used instead).
    gnames = CONFIG.reels.get("game_names", {}) or {}
    for key in (norm(game), norm(gnames.get(game, "")),
                norm(game_quotes.universe_for_game(game) or "")):
        if len(key) < 3:
            continue
        for p, nm in pngs:
            if key in nm:
                return p
    return None


def _game_art(game: Optional[str], alt: Optional[int] = None) -> Optional[Any]:
    """A key-art image for the 3-panel reel's bottom band. Drop image files in
    reels/assets/game-art/<game>/ (named by the footage folder key, e.g. spider-man1 /
    spider-man-miles-morales; the game's universe is also tried). Returns None if none
    exist so the reel falls back to the classic layout.

    `alt` = deterministically CYCLE the (sorted) art files instead of random — pass an
    incrementing index so successive triptychs ALTERNATE the art (e.g. main <-> art 1)."""
    from core import game_quotes
    if not game:
        return None
    base = ROOT / (CONFIG.reels.get("gameplay", {}) or {}).get(
        "art_dir", "reels/assets/game-art")
    exts = {".png", ".jpg", ".jpeg", ".webp"}
    for key in (str(game), game_quotes.universe_for_game(game) or ""):
        d = base / key if key else None
        if d and d.is_dir():
            arts = [p for p in sorted(d.iterdir())
                    if p.is_file() and p.suffix.lower() in exts]
            if arts:
                return arts[alt % len(arts)] if alt is not None else random.choice(arts)
    return None


def _game_art_footage(game: Optional[str], alt: Optional[int] = None,
                      track: str = "all") -> Optional[Any]:
    """A looping TITLE-SCREEN art VIDEO for the triptych's BOTTOM panel — OVERRIDES the
    static _game_art image when present. Videos live on B2 under ``art-footage/<game>/``
    (uploaded via tools/art_footage.py; ~5 min title-screen recordings with the game
    logo). Rotates PER TRACK (`track` = facebook/instagram/tiktok/youtube) so each platform
    cycles its own loops; an explicit `alt` index overrides (4K Shorts). Returns a
    downloaded local Path, or None -> the caller falls back to the static _game_art image."""
    if not game:
        return None
    try:
        from core import b2_store, game_quotes
        if not b2_store.enabled():
            return None
        cache = ROOT / "reels/assets/game-art-footage/.cache"
        for key in (str(game), game_quotes.universe_for_game(game) or ""):
            if not key:
                continue
            items = sorted(b2_store.list_art_footage(key), key=lambda c: c["name"])
            if items:
                if alt is not None:                    # explicit cycle index (4K Shorts track)
                    pick, how = items[alt % len(items)], f"alt {alt}"
                else:
                    # LEAST-RECENTLY-USED across ALL tracks -> strict A,B,C,A rotation
                    # (was random.choice: repeats ~1 in 3 and could starve a loop).
                    from core import gh_release as _g
                    nm = _g.next_art_footage(key, [c["name"] for c in items], track)
                    pick = next((c for c in items if c["name"] == nm), None)
                    how = f"{track} rotation"
                    if pick is None:
                        pick, how = random.choice(items), "random (rotation state unavailable)"
                print(f"[art-footage] {key}: {pick['name']} ({how}; {len(items)} loop(s))",
                      flush=True)
                return b2_store.download_footage(pick, cache)
    except Exception as e:
        print(f"[art-footage] resolve failed ({e!r}) — using the static art image.", flush=True)
    return None


def _game_character(game: Optional[str]) -> Optional[Any]:
    """A random TRANSPARENT character cutout PNG for the thumbnail's prominent
    foreground subject. Drop hero renders (Cloud, Master Chief, ...) in
    reels/assets/game-character/<game>/ (matched by the footage key, then the game's
    universe). PNG only (they need transparency). None if none exist -> the thumbnail
    falls back to the subject-in-the-background look."""
    from core import game_quotes
    if not game:
        return None
    base = ROOT / (CONFIG.reels.get("thumbnail", {}) or {}).get(
        "character_dir", "reels/assets/game-character")
    for key in (str(game), game_quotes.universe_for_game(game) or ""):
        d = base / key if key else None
        if d and d.is_dir():
            pngs = [p for p in sorted(d.iterdir())
                    if p.is_file() and p.suffix.lower() in (".png", ".webp")]  # both carry alpha
            if pngs:
                return random.choice(pngs)
    return None


def _curated_renders(game: Optional[str]) -> list:
    from core import game_quotes
    if not game:
        return []
    base = ROOT / (CONFIG.reels.get("thumbnail", {}) or {}).get(
        "character_dir", "reels/assets/game-character")
    for key in (str(game), game_quotes.universe_for_game(game) or ""):
        d = base / key if key else None
        if d and d.is_dir():
            r = [p for p in sorted(d.iterdir())
                 if p.is_file() and p.suffix.lower() in (".png", ".webp")]
            if r:
                return r
    return []


def _best_curated_character(game: Optional[str]) -> Optional[Any]:
    """The BEST curated hero render (highest vision score), not a random one — rate each
    render in the game/universe folder for is-this-character / front-facing / quality /
    clean-cutout and return the top. Scores are cached by file mtime (one Haiku call per
    NEW render, then free). Fails open to the first render / random on any error."""
    renders = _curated_renders(game)
    if not renders:
        return None
    if len(renders) == 1:
        return renders[0]
    try:
        import json as _json

        from PIL import Image

        from core import vision
        cache_f = ROOT / "thumbnails" / ".render_scores.json"
        cache = {}
        if cache_f.exists():
            try:
                cache = _json.loads(cache_f.read_text())
            except Exception:
                cache = {}
        disp = str((CONFIG.reels.get("game_names", {}) or {}).get(str(game), game))
        subject = f"{disp} — the main playable character"
        tmp = ROOT / "output" / ".render_judge"
        tmp.mkdir(parents=True, exist_ok=True)
        best, best_sc = None, -1.0
        for p in renders:
            ckey = f"{game}/{p.name}:{int(p.stat().st_mtime)}"
            sc = cache.get(ckey)
            if sc is None:                         # flatten onto grey so the jpeg judge sees it
                im = Image.open(p).convert("RGBA")
                card = Image.new("RGBA", im.size, (128, 128, 128, 255))
                card.alpha_composite(im)
                jp = tmp / (p.stem + ".jpg")
                card.convert("RGB").save(jp, "JPEG", quality=90)
                r = vision.rate_character_render(jp, subject=subject)
                sc = r["score"] if r else 0.5      # no vision -> neutral, keep deterministic order
                cache[ckey] = sc
            if sc > best_sc:
                best, best_sc = p, sc
        try:
            cache_f.write_text(_json.dumps(cache))
        except Exception:
            pass
        if best:
            print(f"[youtube] best curated render: {best.name} (score {best_sc})", flush=True)
        return best or renders[0]
    except Exception as e:
        print(f"[youtube] render ranking failed ({e!r}) — random pick.", flush=True)
        return random.choice(renders)


def _pool_key(game: Optional[str]) -> Optional[str]:
    """Map a footage/game key to its cloud image-pool FOLDER key when they differ
    (the pool is keyed by the assets/images/<folder> name, which isn't always the
    game key — e.g. game 'thelastofus2' but images live under 'thelastofuspart2').
    Config: reels.image_pool_map. Falls back to the game key unchanged."""
    if not game:
        return None
    m = (CONFIG.reels.get("image_pool_map", {}) or {})
    return str(m.get(str(game), game))


def _game_screenshot(game: Optional[str]) -> Optional[Any]:
    """A real game screenshot for the triptych TOP panel, pulled from the cloud
    image library (the assets/images uploaded to the qimg pool), matched to THIS
    game (or its universe). Does NOT touch the quote-card image ledger. Returns None
    so the renderer falls back to a still frame from the clip — which is ALWAYS the
    right game — rather than ever showing a screenshot from a different game."""
    from core import gh_release, game_quotes
    if not game:
        return None
    key = _pool_key(game)
    # ALWAYS pull the triptych top-panel screenshot from the CLOUD image pool (per user):
    # local assets/images/<game> are synced to the qimg pool then DELETED to free disk
    # (tools/quote_assets.py), so the cloud is the source of truth. A local curated image
    # is only an offline/dev fallback for when the pool is unreachable.
    try:
        pool = gh_release.quote_image_pool()
    except Exception as e:
        print(f"[reel] game screenshot pool fetch failed ({e!r})", flush=True)
        pool = None
    if pool:
        try:
            universe = game_quotes.universe_for_game(game)
            if key in pool:                   # exact game folder first (SM1 -> SM1 shots)
                games = [key]
            elif universe and [g for g in pool if game_quotes.universe_for_game(g) == universe]:
                games = [g for g in pool if game_quotes.universe_for_game(g) == universe]
            else:
                games = []                    # no match -> clip frame, NEVER a random other game
            names = [n for g in games for n in (pool.get(g, []) or [])]
            if names:
                got = gh_release.download(
                    {"name": (name := random.choice(names)),
                     "url": gh_release.asset_download_url(name)},
                    ROOT / "output" / ".art_cache")
                if got:
                    return got
        except Exception as e:
            print(f"[reel] game screenshot fetch failed ({e!r})", flush=True)
    # Offline/dev fallback ONLY: a local curated image if one happens to still be present.
    ldir = ROOT / "assets" / "images" / key
    if ldir.is_dir():
        imgs = [p for p in sorted(ldir.iterdir())
                if p.is_file() and p.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp"}]
        if imgs:
            return random.choice(imgs)
    return None


def _pool_samples(game: Optional[str], n: int = 3) -> list[str]:
    """Download up to n curated stills from the cloud image pool for a game (exact
    game, else its universe) — the preferred, sharp thumbnail source."""
    if not game:
        return []
    try:
        from core import game_quotes, gh_release
        pool = gh_release.quote_image_pool() or {}
        names = list(pool.get(_pool_key(game), []) or [])
        if not names:
            uni = game_quotes.universe_for_game(game)
            if uni:
                names = [x for g in pool if game_quotes.universe_for_game(g) == uni
                         for x in (pool.get(g) or [])]
        if not names:
            return []
        out: list[str] = []
        for nm in random.sample(names, min(int(n), len(names))):
            p = gh_release.download({"name": nm, "url": gh_release.asset_download_url(nm)},
                                    ROOT / "output" / ".thumb_pool")
            if p:
                out.append(str(p))
        return out
    except Exception as e:
        print(f"[youtube] pool sample failed ({e!r})", flush=True)
        return []


def _reel_music() -> Optional[Any]:
    """Pick a random royalty-free music track path (or None)."""
    import random
    from pathlib import Path
    mdir = ROOT / CONFIG.reels.get("music_dir", "reels/assets/music")
    if not mdir.exists():
        return None
    tracks = [p for p in mdir.iterdir()
              if p.suffix.lower() in {".mp3", ".m4a", ".aac", ".wav", ".ogg"}]
    return random.choice(tracks) if tracks else None


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _save(run_dir, result: dict[str, Any]) -> None:
    (run_dir / "result.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )


def _factcheck_ok(text: str, brief: dict[str, Any], provider: str, log) -> bool:
    """True if the post passes fact-check (or the checker couldn't run)."""
    v = factcheck.review(text, brief, provider=provider)
    verdict = v.get("verdict")
    issues = "; ".join(v.get("issues", []) or [])
    if verdict == "pass":
        log("Fact-check: PASS")
        return True
    if verdict == "error":
        if os.environ.get("KG_SUBSCRIPTION_ONLY") == "1":
            log("Fact-check unavailable. Holding this item.")
            return False
        log(f"Fact-check could not run ({issues}); publishing anyway")
        return True  # fail-open on checker error so infra issues don't halt posting
    log(f"Fact-check: FAIL -> {issues or 'unspecified'}")
    return False


def run_slot(
    slot_id: int,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Image/sports feed slot: research -> caption -> FACT-CHECK -> image -> publish.

    Sports = text-only on Facebook; Gacha = anime image on Facebook + Instagram.
    """
    slot = CONFIG.slot(slot_id)
    category = slot["category"]
    is_sports = category == "sports"
    run_dir = OUTPUT_DIR / f"{_stamp()}_slot{slot_id}_{category}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[slot {slot_id} | {category}] {m}", flush=True)

    brief: dict[str, Any] = {}
    caption = ""
    passed = False
    for attempt in range(2):
        if attempt:
            log("Regenerating after fact-check fail...")
        log("Researching trending topic...")
        brief = research.run(category, focus=slot.get("focus"))
        (run_dir / "brief.json").write_text(
            json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log(f"Topic: {brief.get('title')}")
        log("Writing caption...")
        caption = content.run(brief)
        (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
        if _factcheck_ok(caption, brief, "claude", log):
            passed = True
            break

    targets = (
        CONFIG.platforms.get("sports_post_to", ["facebook"]) if is_sports
        else CONFIG.platforms.get("image_post_to", ["facebook", "instagram"])
    )
    result: dict[str, Any] = {
        "slot_id": slot_id, "category": category, "brief": brief,
        "caption": caption, "targets": targets, "dry_run": dry_run,
    }

    if not passed:
        log("Fact-check failed twice — skipping publish (nothing posted).")
        result["published"] = False
        result["skipped"] = "factcheck_failed"
        _save(run_dir, result)
        return result

    # Image only after the post passes, to avoid spending on a skipped post.
    # Prefer YOUR media (curated photo / footage frame, designed with the KG
    # headline); fall back to a generated AI image only if you have none.
    image_bytes = None
    image_path = None
    if not is_sports:
        image_path = run_dir / "image.png"
        log("Designing image from your photos/footage...")
        image_bytes = media.design(brief, image_path, work_dir=run_dir)
        if image_bytes:
            log(f"Designed from your media -> {image_path}")
        elif CONFIG.image.get("ai_fallback", True):
            log("No curated photo/footage for this topic; generating AI image...")
            image_bytes = image.run(brief, caption, save_path=image_path)
        else:
            log("No curated photo/footage and AI fallback is off — skipping post.")
            result["published"] = False
            result["skipped"] = "no_media"
            _save(run_dir, result)
            return result
        log(f"Image saved -> {image_path}")
    result["image_path"] = str(image_path) if image_path else None

    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        log(f"Publishing ({'text-only' if image_bytes is None else 'image'}) to "
            f"{', '.join(targets)}...")
        api_result = publisher.run(
            caption=caption, image_bytes=image_bytes,
            platform_keys=targets, scheduled_at=scheduled_at,
        )
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")

    _save(run_dir, result)
    return result


def run_reel_slot(
    slot_id: int,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
    layout_override: Optional[str] = None,
    clip_override: Optional[str] = None,
    hook_override: Optional[str] = None,
    caption_override: Optional[str] = None,
) -> dict[str, Any]:
    """Dispatch a reel slot by its `kind`.

    hype (default) -> animated Remotion hype reel (news-driven, MLBB).
    gameplay       -> standalone gameplay clip + a static hook caption (ffmpeg).
    commentary     -> Taglish voiceover over gameplay b-roll w/ subtitles (ffmpeg).
    """
    slot = CONFIG.reel_slot(slot_id)
    kind = str(slot.get("kind", "hype")).lower()
    if kind == "gameplay":
        return run_gameplay_reel(slot_id, dry_run=dry_run, scheduled_at=scheduled_at,
                                 layout_override=layout_override, clip_override=clip_override,
                                 hook_override=hook_override, caption_override=caption_override)
    if kind == "commentary":
        return run_commentary_reel(slot_id, dry_run=dry_run, scheduled_at=scheduled_at)
    return _run_hype_reel(slot_id, dry_run=dry_run, scheduled_at=scheduled_at)


def _run_hype_reel(
    slot_id: int,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Hype reel: research -> caption + beats -> FACT-CHECK -> shots -> render -> publish."""
    slot = CONFIG.reel_slot(slot_id)
    category = slot["category"]
    focus = slot.get("focus")  # e.g. pin esports reels to MLBB
    n_shots = int(CONFIG.reels.get("shots", 3))
    taglish = bool(CONFIG.reels.get("taglish", False))
    # Rotate the recurring series formats by slot id so the feed feels familiar.
    formats = CONFIG.reels.get("formats", []) or []
    reel_format = formats[(slot_id - 1) % len(formats)] if formats else None
    run_dir = OUTPUT_DIR / f"{_stamp()}_reel{slot_id}_{category}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[reel {slot_id} | {category}] {m}", flush=True)

    brief: dict[str, Any] = {}
    caption = ""
    beats: list = []
    passed = False
    for attempt in range(2):
        if attempt:
            log("Regenerating after fact-check fail...")
        log(f"Researching trending topic{' (focus: ' + focus + ')' if focus else ''}...")
        brief = research.run(category, focus=focus)
        (run_dir / "brief.json").write_text(
            json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log(f"Topic: {brief.get('title')}")
        log("Writing reel caption + on-screen beats...")
        caption = content.run(brief, taglish=taglish)
        (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
        beats = reel_script.run(brief, taglish=taglish, reel_format=reel_format)
        (run_dir / "beats.json").write_text(
            json.dumps(beats, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        if _factcheck_ok(caption, brief, "claude", log):
            passed = True
            break

    result: dict[str, Any] = {
        "slot_id": slot_id, "category": category, "brief": brief,
        "caption": caption, "beats": beats, "dry_run": dry_run,
    }
    if not passed:
        log("Fact-check failed twice — skipping reel (nothing rendered/posted).")
        result["published"] = False
        result["skipped"] = "factcheck_failed"
        _save(run_dir, result)
        return result

    # Prefer the user's own gameplay footage; fall back to AI stills if none.
    clips = reel_composer.resolve_clips(brief)
    image_paths: list = []
    if clips:
        log(f"Using {len(clips)} of your gameplay clip(s): "
            f"{', '.join(p.name for p in clips)}")
    elif CONFIG.image.get("ai_fallback", True):
        log(f"No matching footage — generating {n_shots} AI background shot(s)...")
        for i in range(n_shots):
            p = run_dir / f"shot{i}.png"
            image.run_background(brief, i, n_shots, save_path=p)
            image_paths.append(p)
    else:
        log("No matching footage and AI fallback is off — skipping reel.")
        result["published"] = False
        result["skipped"] = "no_media"
        _save(run_dir, result)
        return result

    # Optional AI Taglish voiceover (fail-open: music-only if unavailable).
    narration_path = None
    if (CONFIG.reels.get("narration", {}) or {}).get("enabled", False):
        log("Writing + synthesizing Taglish voiceover...")
        vo_script = narration.write_script(brief, caption)
        (run_dir / "narration.txt").write_text(vo_script, encoding="utf-8")
        audio = elevenlabs.tts(vo_script)
        if audio:
            narration_path = run_dir / "narration.mp3"
            narration_path.write_bytes(audio)
            log(f"Voiceover ready ({len(audio)//1024} KB).")
        else:
            log("Voiceover unavailable (no key / disabled) — rendering music-only.")
        result["narration"] = vo_script

    log("Rendering reel with Remotion...")
    reel_path = run_dir / "reel.mp4"
    video_bytes = reel_composer.run(
        brief, beats, image_paths, reel_path,
        narration_path=narration_path, clips=clips,
    )
    log(f"Reel rendered -> {reel_path} ({len(video_bytes)//1024} KB)")
    result["reel_path"] = str(reel_path)

    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        log("Publishing reel to Instagram + Facebook Reels...")
        api_result = publisher.run_reel(
            caption=caption, video_bytes=video_bytes, scheduled_at=scheduled_at
        )
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")

    _save(run_dir, result)
    return result


def run_gameplay_reel(
    slot_id: int,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
    game: Optional[str] = None,        # force this game (dedicated track, e.g. TikTok TLOU2)
    tiktok_only: bool = False,         # publish ONLY to TikTok via Zernio (not the PfM platforms)
    youtube_only: bool = False,        # publish ONLY to YouTube (its own decoupled track)
    layout_override: Optional[str] = None,  # force a specific layout (classic/triptych/fill/rotated)
    clip_override: Optional[str] = None,     # force a SPECIFIC footage clip by filename (re-post/refire)
    hook_override: Optional[str] = None,     # force the ON-SCREEN hook text (skips the AI writer)
    caption_override: Optional[str] = None,  # force the caption BODY (title line + hashtags still added)
) -> dict[str, Any]:
    """Gameplay-only reel: one standalone clip + a static hook caption (no VO).

    Dedicated-track mode (game=<key>, tiktok_only=True): force the game, alternate
    classic<->triptych on THAT game's used-clip count, and post only to TikTok."""
    taglish = bool(CONFIG.reels.get("taglish", True))
    gcfg = CONFIG.reels.get("gameplay", {}) or {}
    run_dir = OUTPUT_DIR / f"{_stamp()}_reel{slot_id}_gameplay"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[reel {slot_id} | gameplay] {m}", flush=True)

    if game:                                   # dedicated track — this game only
        disp = str((CONFIG.reels.get("game_names", {}) or {}).get(game, game))
        brief = {"game": game, "subject": disp, "category": "gameplay"}
        log(f"Forced game (dedicated track): {disp}")
    else:
        games = reel_composer.list_games()
        if (gcfg.get("full_recording_fallback", {}) or {}).get("enabled", False):
            # A game whose footage/ folders are empty (or deleted) but which has full
            # recordings in cutscenes/<game> still gets picked: the full-recording fallback
            # below cuts its clip (2026-11-20, after the GTA 6 duplicates were removed).
            try:
                for _g in b2_store.cutscene_games():
                    if _g not in games:
                        games[_g] = len(b2_store.list_cutscenes(_g))
            except Exception as e:
                log(f"cutscene game list failed: {e}")
        if not games:
            log("No gameplay footage available — skipping.")
            return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay"}, "no_media")
        log(f"Footage available: {games}")
        # reel_topics only PICKS the game here (preferring e.g. Spider-Man); the hook
        # itself is written from the actual clip + lore below, so it fits the footage.
        try:
            brief = reel_topics.run("gameplay", games, taglish=False)
        except Exception as e:
            # WRITER DOWN (2026-11-25/26: the Claude subscription hit its weekly limit and the API
            # fallback has no credit, so two YouTube slots crashed here before the gap fill could
            # run). A YouTube slot still posts one ready voiceover Short (no AI needed); every
            # other track fails loudly as before.
            _ycfg = (CONFIG.reels.get("youtube_analysis_shorts", {}) or {})
            if youtube_only and _ycfg.get("gap_fill", True):
                log(f"Writer unavailable ({str(e)[:160]}) - trying the gap fill.")
                _gap = _youtube_gap_fill(run_dir, slot_id, dry_run, log)
                if _gap:
                    return _gap
            raise
    # --- Decide the LAYOUT first: it selects the footage pool + caption style.
    # Format variety per reel (helps avoid platform spam-detection). Alternate the
    # NON-rotated layouts (classic <-> triptych <-> fill) on the persistent used-clip
    # counter; the sideways "rotated" look is INSTAGRAM-EXCLUSIVE (~every 3rd reel).
    layouts = [str(x) for x in (gcfg.get("layouts") or ["classic"])]
    # LAYOUT ROTATION is per-TRACK (per user 2026-07-31): rotate classic<->triptych<->fill on
    # THIS TRACK's OWN post count for the game — NOT the global cross-platform union, which is
    # dominated by FB/IG/TikTok and locked YouTube to triptych 4x in a row (its 8h slots each
    # added ~3 to the shared counter, so n%3 never moved). Count both the landscape (game__)
    # and vertical (game-vertical__) ids so every post advances the cycle by one.
    if tiktok_only:
        _lp = "tiktok"
    elif youtube_only:
        _lp = "youtube"
    else:
        _lp = "instagram"                        # feed representative (FB/IG share the reel)
    try:
        from core import gh_release as _ghr
        gk = str(brief.get("game") or "")
        pset = _ghr.used_clips(_lp)              # THIS track's own used-clip set
        n = (len([u for u in pset if str(u).startswith((gk + "__", gk + "-vertical__"))])
             if gk else len(pset))
    except Exception:
        n = 0
    # PER-PLATFORM rotation (per user 2026-10-06): each track cycles its OWN list, so
    # YouTube/Facebook can be lore-only while IG/TikTok keep the old mix. Missing = `layouts`.
    _plat_layouts = (gcfg.get("platform_layouts") or {}).get(_lp)
    if _plat_layouts:
        layouts = [str(x) for x in _plat_layouts]
    main_layouts = [l for l in layouts if l != "rotated"] or ["classic"]
    # INSTAGRAM ONLY: drop the triptych format for the configured games (weakest IG
    # performance, per user 2026-08-08). Only the FEED track (_lp=="instagram") is
    # touched, and that shared layout is what IG posts; FACEBOOK still forces its OWN
    # triptych (triptych-only), and the TikTok/YouTube tracks are unaffected.
    if _lp == "instagram":
        _ig_no_trip = set((CONFIG.reels.get("footage", {}) or {}).get(
            "ig_exclude_triptych_games", []) or [])
        if str(brief.get("game") or "") in _ig_no_trip and "triptych" in main_layouts:
            main_layouts = [l for l in main_layouts if l != "triptych"] or ["classic"]
    layout = main_layouts[n % len(main_layouts)]
    # JOINT GAME x FORMAT ROTATION (per user 2026-10-12). Rotating the format on its own
    # let one game sit on one or two formats forever, and rotating per game let the same
    # format run two slots back to back. This walks the full GAME x FORMAT grid for the
    # platform: the format advances EVERY slot (so it never repeats back to back) and the
    # game steps one place each round, so every game reaches every format. With 2 games and
    # 2 formats that means a game sometimes repeats on the next slot — the user's own
    # suggestion, and the only way to cover the grid while the format keeps moving.
    #   slot 0..: (SM2 fill) (Wolv classic) (Wolv fill) (SM2 classic) -> repeat
    # The rotation also OVERRIDES a track's configured game (reels.tiktok.game). Skipping it
    # whenever a game was passed meant the TikTok track — which always passes its config game
    # — never entered the rotation at all, so it kept picking `lore` off platform_layouts and
    # crossing over to The Last of Us Part II (user, 2026-10-13). A hand-forced run still
    # wins: pass clip_override/layout_override, or take the platform out of the config.
    _rot = ((gcfg.get("platform_rotation") or {}).get(_lp) or {})
    _rg = [str(x) for x in (_rot.get("games") or []) if str(x).strip() and CONFIG.game_allowed(x)]
    _rf = [str(x) for x in (_rot.get("formats") or []) if str(x).strip()]
    if _rg and _rf and not layout_override and not clip_override:
        try:
            from core import gh_release as _ghr0
            _slot = len(_ghr0.used_clips(_lp))   # posts made on THIS platform so far
        except Exception:
            _slot = 0
        _i = _slot % (len(_rg) * len(_rf))
        _round, _fi = divmod(_i, len(_rf))
        _gi = (_round + _fi) % len(_rg)
        _game, layout = _rg[_gi], _rf[_fi]
        _gname = str((CONFIG.reels.get("game_names", {}) or {}).get(_game, _game))
        brief["game"], brief["subject"] = _game, _gname
        log(f"Rotation [{_lp} slot {_slot}]: {_gname} + {layout} "
            f"(grid {len(_rg)}x{len(_rf)}, position {_i + 1})")
    if layout_override:                         # manual override (e.g. --layout triptych)
        layout = str(layout_override).strip().lower()
        log(f"Layout forced by override: {layout}")
    # PER-PLATFORM no-repeat (per user 2026-07-30): pick a clip fresh on the platforms
    # THIS render actually targets, so e.g. a TikTok clip stays available for the feed and
    # a paused YouTube keeps a clean slate. TikTok track -> ['tiktok']; feed -> its real
    # reel targets (video_post_to minus x, + youtube when enabled). FB+IG+YT share one feed
    # render, so the feed clip is marked on all of them together.
    from core import gh_release as _ghr
    if tiktok_only:
        pick_platforms = ["tiktok"]
    elif youtube_only:                          # YT is its OWN decoupled track now
        pick_platforms = ["youtube"]
    else:                                        # feed = FB/IG only (YouTube left the bundle)
        pick_platforms = [t for t in CONFIG.platforms.get("video_post_to", ["facebook", "instagram"])
                          if t in _ghr.LEDGER_PLATFORMS]
        if gcfg.get("facebook_paused"):   # see the feed targets below
            pick_platforms = [t for t in pick_platforms if t != "facebook"]
    # ANALYSIS format (Bryce, 2026-11-14: "Add the analysis format to the rotation for TikTok and
    # Instagram"). The slot posts the next ready analysis Short (cut from a KG analysis long-form,
    # already rendered on B2 and live on YouTube) that this platform has not had yet. None ready
    # -> the slot falls through to the next format in the rotation, so it is never empty.
    if layout == "analysis" and not clip_override:
        from agents import analysis_feed
        _ap = "tiktok" if tiktok_only else ("youtube" if youtube_only else "instagram")
        _item = None
        # Dedicated reels (Bryce, 2026-11-15) go to Facebook too: Facebook's only live format on
        # the feed is analysis (facebook_paused), so the feed slot posts the reel to Instagram AND
        # Facebook. reels.analysis_reels.facebook: false keeps Facebook out.
        _arc = CONFIG.reels.get("analysis_reels", {}) or {}
        _with_fb = (not tiktok_only and not youtube_only and gcfg.get("facebook_paused")
                    and bool(_arc.get("games")) and _arc.get("facebook", True)
                    and "facebook" in CONFIG.platforms.get("video_post_to", ["facebook", "instagram"]))
        try:
            _item = analysis_feed.next_short(_ap, platforms=(["facebook"] if _with_fb else None))
        except Exception as e:
            log(f"ANALYSIS: could not read the Shorts queue ({e!r})")
        _fbl = [str(x) for x in ((gcfg.get("platform_layouts") or {}).get("facebook") or [])]
        if _item and "facebook" in pick_platforms and "analysis" not in _fbl:
            # Facebook takes only its own formats (Bryce, 2026-12-23): no analysis reel there.
            # Only when an analysis reel will post; with none ready the slot falls through to
            # the next format below and Facebook takes that one as usual.
            pick_platforms = [t for t in pick_platforms if t != "facebook"]
        if _item and _item.get("dedicated") and _with_fb and "facebook" not in pick_platforms:
            pick_platforms = list(pick_platforms) + ["facebook"]
        if _item:
            log(f"ANALYSIS Short: {_item['clip_id']} ({_item['title']}) -> {', '.join(pick_platforms)}")
            result = {"slot_id": slot_id, "kind": "gameplay", "layout": "analysis",
                      "brief": {"game": _item["game"]}, "clip_id": _item["clip_id"]}
            if dry_run:
                log("DRY RUN — skipping publish.")
                result["published"] = False
                _save(run_dir, result)
                return result
            _vb = analysis_feed.fetch(_item)
            _cap = _item["caption"]
            if tiktok_only:
                _via = str((CONFIG.raw().get("tiktok", {}) or {}).get("via", "zernio")).lower()
                if _via == "postforme":
                    _res = publisher.run_tiktok_draft(_cap, _vb)
                else:
                    from core import zernio
                    _res = zernio.publish_reel(_vb, _cap)
                result["tiktok_via"] = _via
            else:
                _res = publisher.run_reel(caption=_cap, video_bytes=_vb, scheduled_at=scheduled_at,
                                          targets=list(pick_platforms))
            result["published"] = bool(_res)
            result["api_result"] = _res
            if _res:
                try:
                    import time as _t
                    from core import gh_release as _g
                    _rid = (_res.get("id") or _res.get("post_id") or "") if isinstance(_res, dict) else ""
                    _g.log_post({"ts": _t.time(), "kind": "gameplay", "game": _item["game"],
                                 "clip_id": _item["clip_id"], "layout": "analysis", "hook": _item["title"],
                                 "caption": _cap, "platforms": list(pick_platforms), "result_id": _rid})
                except Exception:
                    pass
                if reel_composer.mark_clip_used(_item["clip_id"], pick_platforms):
                    log(f"Marked analysis Short used: {_item['clip_id']}")
                else:
                    log(f"WARNING: analysis Short posted but the ledger write FAILED ({_item['clip_id']})")
            _save(run_dir, result)
            return result
        _alt = [f for f in (_rf or main_layouts) if f != "analysis"] or ["classic"]
        _nxt = _alt[(_rf.index("analysis") if "analysis" in _rf else 0) % len(_alt)]
        log(f"ANALYSIS: no analysis Short ready for {_ap} — using {_nxt} for this slot.")
        layout = _nxt
    # LORE-STRICT tracks (user, 2026-11-12: "only post the lore format for YouTube Shorts").
    # On these platforms a lore slot NEVER falls back to classic/triptych/fill: it tries more
    # moments, and if nothing survives the fact-check the slot is skipped (the make-up step
    # posts later). The fallback below used to send a 157s triptych to YouTube on 2026-11-11.
    lore_strict = (layout == "lore" and not layout_override
                   and _lp in set(gcfg.get("lore_strict_platforms", ["youtube"]) or []))
    # When a lore-strict track's cutscene moments run out or keep failing the fact-check, it
    # moves on to OTHER footage (user, 2026-11-12: "it should choose other footages for the
    # lore - we have lots of footages"): this game's cutscenes, then this game's gameplay
    # footage, then other games' cutscenes, then other games' gameplay footage. A stage that
    # comes back empty is dropped for the rest of the run.
    _lore_stages: list = []
    _lore_said: list = [f"{brief.get('game')}-cutscene"]   # pools already announced in the log

    def _next_lore(seconds: float, exclude: set):
        if not _lore_stages:
            g0 = str(brief.get("game") or "")
            try:
                _cg = [g for g in b2_store.cutscene_games() if g != g0]
            except Exception:
                _cg = []
            try:
                _fg = [g for g in (reel_composer.list_games() or {})
                       if not str(g).endswith(("-vertical", "-cutscene")) and g != g0]
            except Exception:
                _fg = []
            random.shuffle(_cg)
            random.shuffle(_fg)
            _lore_stages.extend([(g0, f"{g0}-cutscene"), (g0, g0)]
                                + [(g, f"{g}-cutscene") for g in _cg] + [(g, g) for g in _fg])
        while _lore_stages:
            _g, _pool = _lore_stages[0]
            _p, _cid, _st = reel_composer.pick_unused_cutscene(
                _g, pick_platforms, seconds, exclude=exclude, pool=_pool)
            if _p:
                if _lore_said and _lore_said[-1] != _pool:
                    log(f"LORE moves on to {_pool} for this slot.")
                _lore_said.append(_pool)
                if _g != brief.get("game"):
                    brief["game"] = _g
                    brief["subject"] = str((CONFIG.reels.get("game_names", {}) or {}).get(_g, _g))
                return _p, _cid, float(_st)
            _lore_stages.pop(0)
        return None, None, 0.0
    reel_path = run_dir / "reel.mp4"
    fps = int(gcfg.get("fps", CONFIG.reels.get("fps", 60)))
    rw, rh = int(gcfg.get("width", 1080)), int(gcfg.get("height", 1920))
    vcfg = gcfg.get("vertical", {}) or {}

    # Resolve the footage clip for the chosen layout, with a BIDIRECTIONAL fallback so a
    # depleted OR unreachable pool switches format instead of skipping the post:
    #   FILL needs the vertical pool ('<game>-vertical'); if none/unreachable -> classic.
    #   classic/triptych/rotated need the landscape pool; if none/unreachable -> FILL.
    vkey = f"{brief['game']}{vcfg.get('key_suffix', '-vertical')}"
    if clip_override:                            # refire a SPECIFIC clip (e.g. re-caption a bad hook)
        cache = ROOT / (CONFIG.reels.get("footage", {}) or {}).get(
            "cache_dir", "reels/assets/footage/.cache")
        clip_path, clip_id = None, None
        # A full-recording MOMENT id ('<game>-cutscene__<file>@<s>~<e>', as the ledger and run
        # logs show it) is re-cut from that recording (2026-11-21 refire of a GTA 6 TikTok draft).
        if "-cutscene__" in str(clip_override) and "~" in str(clip_override):
            clip_path, clip_id = reel_composer.cut_stretch_by_id(clip_override, run_dir / "refire")
        for kind, item in ([] if clip_path else reel_composer._candidates(brief["game"])):
            iname = item["name"] if isinstance(item, dict) else Path(str(item)).name
            if iname == clip_override:
                clip_path = (Path(item) if kind == "local"
                             else reel_composer._download_item(kind, item, cache))
                clip_id = reel_composer._clip_id(kind, item, brief["game"])
                break
        if not clip_path:
            log(f"Clip override '{clip_override}' not found in '{brief['game']}' — skipping.")
            return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay", "brief": brief}, "no_media")
        log(f"Clip forced (override): {clip_id}")
    elif layout == "lore":
        # LORE cards come from the CUTSCENE pool only (per user 2026-10-06). When a game has
        # no unused cutscene clip, fall back to this track's previous layout for the slot
        # rather than skipping the post (user's call) — logged so the empty pool is visible.
        ckey = f"{brief['game']}-cutscene"
        from tools.lore_short import lore_seconds as _lore_seconds
        _lsec = _lore_seconds(gcfg.get("lore", {}) or {})
        clip_path, clip_id, lore_start = reel_composer.pick_unused_cutscene(
            brief["game"], pick_platforms, _lsec)
        if not clip_path and not lore_strict:    # strict tracks walk _next_lore instead
            # The track's game may be locked by prefer_override to a game with no cutscenes
            # (wolverine, while the cutscenes are spider-man2/thelastofus2), which made a
            # lore-only platform fall back every single slot. Cross over to a game that HAS
            # cutscene footage rather than abandoning the format (per user 2026-10-08).
            # RANDOM game order, not alphabetical: walking the list in order sent every
            # crossover to spider-man2, so the lore track never showed another game even
            # though two had cutscenes (user, 2026-10-09).
            _alts = [g for g in b2_store.cutscene_games() if g != brief["game"]]
            random.shuffle(_alts)
            for _alt in _alts:
                _cp, _cid, _st = reel_composer.pick_unused_cutscene(
                    _alt, pick_platforms, _lsec)
                if _cp:
                    _an = (CONFIG.reels.get("game_names", {}) or {}).get(_alt, _alt)
                    log(f"No {brief['game']} cutscenes — LORE switches to {_an} this slot.")
                    brief["game"], brief["subject"] = _alt, _an
                    clip_path, clip_id, lore_start = _cp, _cid, _st
                    break
        if not clip_path and lore_strict:
            log(f"No unused CUTSCENE footage ({ckey}) — this track is lore-only, so the card "
                "is built from other footage instead of switching format.")
            clip_path, clip_id, lore_start = _next_lore(_lsec, set())
            if not clip_path:
                log("No unused footage anywhere for a lore card — skipping the slot.")
                return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay",
                                       "brief": brief}, "no_media")
        if not clip_path:
            _prev = [l for l in main_layouts if l != "lore"] or [
                l for l in (gcfg.get("layouts") or ["classic"]) if l != "rotated"] or ["classic"]
            layout = _prev[n % len(_prev)]
            log(f"No unused CUTSCENE footage ({ckey}) — falling back to the {layout} layout "
                "for this slot. Add clips to reels/assets/cutscenes/<game> for lore shorts.")
            if layout == "fill":
                clip_path, clip_id = reel_composer.pick_unused_clip(vkey, pick_platforms)
            if not clip_path:
                clip_path, clip_id = reel_composer.pick_unused_clip(brief["game"],
                                                                    pick_platforms)
                if not clip_path and layout != "fill":
                    clip_path, clip_id = reel_composer.pick_unused_clip(vkey, pick_platforms)
                    if clip_path:
                        layout = "fill"
    elif layout == "fill":
        clip_path, clip_id = reel_composer.pick_unused_clip(vkey, pick_platforms)
        if not clip_path:
            clip_path, clip_id = reel_composer.pick_unused_clip(brief["game"], pick_platforms)
            if clip_path:
                # No vertical footage -> ALTERNATE triptych <-> classic (per user 2026-07-25),
                # so an empty vertical pool still gives variety. Triptych only when the game
                # has key art (else classic); n (the used-clip counter) drives the alternation.
                layout = "triptych" if (_game_art(brief["game"]) and n % 2 == 0) else "classic"
                log(f"No vertical footage ({vkey}) — falling back to the {layout} layout.")
    else:  # classic / triptych / rotated -> landscape pool
        clip_path, clip_id = reel_composer.pick_unused_clip(brief["game"], pick_platforms)
        if not clip_path:
            clip_path, clip_id = reel_composer.pick_unused_clip(vkey, pick_platforms)
            if clip_path:
                log(f"No landscape footage ({brief['game']}) — falling back to the FILL vertical layout.")
                layout = "fill"
    if not clip_path and layout != "lore":
        # FULL-RECORDING FALLBACK (Bryce, 2026-11-20): footage/<game> and -vertical are used up
        # on this platform -> cut a checked stretch out of a whole-session recording in
        # cutscenes/<game>.
        clip_path, clip_id = reel_composer.pick_fallback_stretch(
            brief["game"], pick_platforms, run_dir / "fallback", footage_keys=[brief["game"], vkey])
        if clip_path:
            # fill centre-crops landscape to 9:16 by design, so the slot keeps its layout
            log(f"Footage used up - posting a checked stretch of a full recording ({layout}): {clip_id}")
    if not clip_path:
        log("Could not resolve a clip from either pool — skipping.")
        return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay", "brief": brief}, "no_media")

    lore_title = ""      # lore posts have no on-screen hook; the card writes its own title
    if layout == "lore":
        # LORE card: the TEXT is the content and it is burned into the frame, so there is no
        # separate on-screen hook. The post caption reuses the card body (it reads as a
        # standalone observation) plus the usual game title + hashtags.
        from tools.lore_short import build as _build_lore
        lcfg = gcfg.get("lore", {}) or {}
        # Same length the window was picked for; a forced clip (override) picks its own.
        try:
            _dur = float(_lsec)
        except NameError:
            from tools.lore_short import lore_seconds as _lore_seconds
            _dur = _lore_seconds(lcfg)
        _total = float(ffmpeg.duration(Path(clip_path)) or _dur)
        _start = float(lore_start)          # the chosen WINDOW (speech-aligned, never reused)
        log(f"Clip (cutscene pool): {clip_id}")
        log(f"Building a LORE card ({_dur:.0f}s from {_start:.0f}s of a {_total:.0f}s clip)...")
        # The fact-checker REFUSES a card it cannot support (SystemExit) — which used to
        # abort the whole run, so one unsupported sentence meant no post on any platform
        # that slot. Try other moments first; only then drop the format (bench 2026-10-08).
        lore_out, _ldir, _tried = None, run_dir / "lore", set()
        from tools.lore_short import NoFactFit as _NoFactFit
        # KEEP TRYING (Bryce, 2026-11-23: "a slot should always be filled out. If it fails, then
        # do another try, we have lots of footage"). Every fact-card slot, YouTube and Facebook,
        # walks on to other moments and footage until a card passes, bounded by TIME rather
        # than a small count: a refused attempt costs a few minutes of Claude work and the job
        # has 120 minutes, so try_minutes leaves room to render and post.
        import time as _time
        _max_tries = int(lcfg.get("strict_tries", 60))
        _deadline = _time.monotonic() + 60 * float(lcfg.get("try_minutes", 85))
        # A moment no sourced fact fits is skipped in seconds (tools/lore_short.NoFactFit, 2026-11-26)
        # and does not count as a try; only moments that reach the writer do.
        _try, _skips, _max_skips = 0, 0, int(lcfg.get("fit_skips", 400))
        while _try < _max_tries:
            if _try and _time.monotonic() > _deadline:
                log(f"LORE: {_try} moments tried ({_skips} skipped with no fitting fact) in "
                    f"{lcfg.get('try_minutes', 85)} minutes; stopping the search for this run.")
                break
            _ldir = run_dir / ("lore" if _try == 0 else f"lore_retry{_try}")
            try:
                lore_out = _build_lore(Path(clip_path), brief.get("game", ""), _start, _dur,
                                       None, _ldir)
                break
            except Exception as e:
                if isinstance(e, _NoFactFit):
                    _skips += 1
                    if _skips >= _max_skips or _time.monotonic() > _deadline:
                        log(f"LORE: {_skips} moments skipped with no fitting fact; stopping.")
                        break
                else:
                    _try += 1
                    log(f"LORE card refused for {clip_id} ({e}) — trying another moment.")
                # EXCLUDE what just failed: without it the picker handed back the SAME
                # window three times and the slot fell through to triptych while claiming
                # it was trying other moments (user, 2026-10-09).
                _tried.add(str(clip_id))
                # Every platform walks on through the footage pools (this game's recordings,
                # its gameplay footage, then other games) before giving up on the fact card.
                _np, _nid, _ns = _next_lore(_dur, _tried)
                if not _np:
                    break
                clip_path, clip_id, _start = _np, _nid, float(_ns)
        if lore_out is None and lore_strict:
            log(f"No lore card survived the fact-check after {_try} moments tried and {_skips} "
                "skipped (no fitting fact) across the footage pools.")
            # GAP FILL (Bryce, 2026-11-25: "Yes, fill gaps" ... "it posts a random voiceover short/reel -
            # so that it's not all from the same 1 long form video"): a YouTube slot whose fact card is
            # refused posts one random voiceover Short instead (agents/analysis_feed.gap_fill_pick).
            _ycfg = (CONFIG.reels.get("youtube_analysis_shorts", {}) or {})
            if youtube_only and _ycfg.get("gap_fill", True):
                _gap = _youtube_gap_fill(run_dir, slot_id, dry_run, log)
                if _gap:
                    return _gap
            log("Skipping the slot (lore-only track: no triptych/classic fallback; the backup "
                "trigger makes it up).")
            return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay", "brief": brief},
                         "lore_refused")
        if lore_out is None:
            # Every candidate moment was refused. Post the slot as a normal composited reel
            # rather than losing it: same hook/caption path as the classic layout below.
            _prev = [l for l in main_layouts if l not in ("lore", "fill", "rotated")] or [
                l for l in (gcfg.get("layouts") or ["classic"])
                if l not in ("lore", "fill", "rotated")] or ["classic"]
            layout = _prev[n % len(_prev)]
            log(f"No lore card survived the fact-check — falling back to the {layout} "
                "layout for this slot.")
            clip_path, clip_id = reel_composer.pick_unused_clip(brief["game"], pick_platforms)
            if not clip_path:
                # footage/ used up too: a checked stretch of a full recording (2026-11-20)
                clip_path, clip_id = reel_composer.pick_fallback_stretch(
                    brief["game"], pick_platforms, run_dir / "fallback",
                    footage_keys=[brief["game"], vkey])
                if clip_path:
                    log(f"Footage used up - posting a checked stretch of a full recording "
                        f"({layout}): {clip_id}")
            if not clip_path:
                return _skip(run_dir, {"slot_id": slot_id, "kind": "gameplay",
                                       "brief": brief}, "no_media")
            hook, caption = content.hook_and_caption_from_video(
                clip_path, brief.get("game", ""), taglish=False, with_game_title=True)
            brief["hook"] = hook
            log(f"Game: {brief.get('subject')} | Hook: {hook} | clip {clip_id}")
        else:
            _card = json.loads((_ldir / "card.json").read_text(encoding="utf-8"))
            hook = ""
            brief["hook"] = ""
            # The caption is the card's SHORT elaboration, never the card text itself.
            lore_title = str(_card.get("title") or "").strip()
            caption = content.compose_reel_caption(
                _card.get("caption") or _card.get("comment") or _card.get("body", ""),
                brief.get("game", ""), with_game_title=True)
            reel_path = Path(lore_out)
            log(f"Game: {brief.get('subject')} | LORE card | clip {clip_id}")
    elif layout == "fill":
        # FILL caption ALTERNATES two styles (per user 2026-07-28) on the used-clip
        # counter n: EVEN -> RELATABLE (clip-grounded human first-person moment, no game
        # name/marketing); ODD -> DESCRIPTIVE/HYPE (the previous game-level style that
        # earned the 2 highest-view fill reels: punchy title + vibe lines + game name).
        # FILL lands ~every 3rd slot, so n parity flips between consecutive fill reels.
        # Both use the same <=5 brand-tagged FILL hashtags. No on-screen hook either way.
        if n % 2 == 0:
            caption = content.relatable_fill_caption(clip_path, brief["game"])
            _cap_style = "relatable"
        else:
            caption = content.descriptive_fill_caption(clip_path, brief["game"])
            _cap_style = "descriptive"
        hook = ""
        brief["hook"] = ""
        log(f"Game: {brief.get('subject')} | FILL vertical ({_cap_style}) | clip {clip_id}")
    else:
        # Landscape-composited layouts: review the clip for a lore-grounded on-screen
        # hook + caption (ENGLISH per user).
        log(f"Clip (fresh-first): {clip_id}")
        log("Reviewing the clip to write the on-screen hook + caption...")
        # with_game_title: classic/triptych captions carry the game title + emoji between
        # the body and the hashtags (FB/IG/TikTok, per user 2026-07-14). FILL keeps its
        # generic caption; Threads gets its own hook + single game tag (below).
        hook, caption = content.hook_and_caption_from_video(
            clip_path, brief.get("game", ""), taglish=False, with_game_title=True)
        brief["hook"] = hook  # record the clip-grounded hook (replaces the generic one)
        log(f"Game: {brief.get('subject')} | Hook: {hook}")
    # MANUAL OVERRIDES (--hook / --caption): a hand-written hook/caption for a one-off post.
    # The caption override is the BODY only — compose_reel_caption still appends the usual
    # "<Game Title> <emoji>" line + hashtags, so it matches every other reel.
    if hook_override is not None:
        hook = str(hook_override).strip()
        brief["hook"] = hook
        log(f"Hook forced by override: {hook!r}")
    if caption_override is not None:
        caption = content.compose_reel_caption(str(caption_override).strip(),
                                               brief.get("game", ""), with_game_title=True)
        log(f"Caption forced by override (body: {str(caption_override).strip()!r})")
    (run_dir / "brief.json").write_text(
        json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8")
    # HOOK TRACE (2026-11-21): what the observer saw, the dialogue, every rejected hook and the
    # path that won, kept with the run (uploaded as the run artifact) so a bad hook can be traced.
    _hook_fallback, _hook_path = False, ""
    if hook and content.LAST_HOOK_TRACE.get("hook") == hook and hook_override is None:
        _hook_path = str(content.LAST_HOOK_TRACE.get("path", ""))
        try:
            (run_dir / "hook_trace.json").write_text(
                json.dumps(content.LAST_HOOK_TRACE, indent=2, ensure_ascii=False),
                encoding="utf-8")
        except Exception:
            pass
        _hook_fallback = content.hook_is_fallback()
    # SWEAR RULE (Bryce, 2026-11-20, config reels.swear_rule, GTA 6 only for now): swear words are
    # starred out in the caption ("f**k") and beeped in the audio, word by word. Other games as before.
    if content.swear_rule_game(brief.get("game", "")):
        if layout == "fill":                    # fill captions had no swear gate at all
            caption = content.mask_swears(caption)
            if content.slur_terms(caption):
                caption = content.generic_game_caption(brief.get("game", ""))
        if layout == "lore":
            reel_path = Path(_swear_beep(reel_path, brief.get("game", ""),
                                         run_dir / "reel_bleeped.mp4", log))
        else:
            clip_path = _swear_beep(clip_path, brief.get("game", ""),
                                    run_dir / "clip_bleeped.mp4", log)
    (run_dir / "caption.txt").write_text(caption, encoding="utf-8")

    # DURATION (per user 2026-07-11): post the WHOLE clip, capped at this track's platform
    # max. TikTok = up to its cap; feed = render FULL (for FB, no cap) up to an absolute
    # ceiling, then trim shorter per-platform cuts (IG 15 min / Threads 5 min) at publish.
    pmax = (CONFIG.reels.get("platform_max_seconds", {}) or {})
    clip_dur = float(ffmpeg.duration(clip_path) or 0.0)
    if tiktok_only:
        track_cap = float(pmax.get("tiktok", 3600)) or clip_dur or 3600.0
    else:
        track_cap = float(pmax.get("absolute_max", 3600))
    target = min(clip_dur, track_cap) if clip_dur else track_cap
    log(f"Clip {clip_dur:.0f}s -> render target {target:.0f}s "
        f"({'tiktok' if tiktok_only else 'feed full'})")

    # IG-only rotated turn — never on the TikTok track or a fill turn (IG gets the fill).
    ig_rotated = ((not tiktok_only) and ("rotated" in layouts)
                  and (n % 3 == 2) and layout != "fill")
    art = _game_art(brief.get("game")) if layout == "triptych" else None
    _art_track = "tiktok" if tiktok_only else ("youtube" if youtube_only else "instagram")
    art_video = (_game_art_footage(brief.get("game"), track=_art_track)
                 if layout == "triptych" else None)
    # TikTok export: MATCH the FB/IG/Threads feed encode by default (per user 2026-07-07).
    # The 30 Mbps "hi" spec backfired on TikTok's PUBLIC API transcode (proven: high bitrate
    # degrades worse). Set reels.tiktok.hi_bitrate: true to restore the 30M browser-upload spec.
    tt_hi = tiktok_only and bool((CONFIG.reels.get("tiktok", {}) or {}).get("hi_bitrate", False))
    if layout == "lore":
        # Already rendered by tools.lore_short (card + clip + comment + reaction, 60fps).
        video_bytes = reel_path.read_bytes()
        log(f"LORE card rendered -> {reel_path} ({len(video_bytes) // 1024} KB)")
    elif layout == "fill":
        # Full-bleed: raw landscape scaled to COVER 9:16, pure footage (no overlay),
        # original game audio + the 1080p reels' +vol_db boost, FULL clip.
        log(f"Rendering FULL-BLEED vertical reel (full clip, <={int(target)}s)...")
        video_bytes = reel_ffmpeg.build_gameplay_fill(
            clip_path, reel_path, fps=fps, w=rw, h=rh, target_seconds=target,
            vol_db=float(vcfg.get("volume_db", 8.26)), hi_bitrate=tt_hi)
    elif layout == "triptych" and art:
        top = _game_screenshot(brief.get("game"))  # curated screenshot or None->clip frame
        log(f"Rendering 3-panel gameplay reel (art: {art.name}, "
            f"top: {'library' if top else 'clip-frame'}, <={int(target)}s)...")
        video_bytes = reel_ffmpeg.build_gameplay_triptych(
            clip_path, reel_path, hook=hook, game_art=art, game_art_video=art_video, top_image=top,
            logo=_reel_logo(), fps=fps, w=rw, h=rh, target_seconds=target,
            music=_reel_music(), anim_logo=_anim_logo(), hi_bitrate=tt_hi)
    else:
        if layout == "triptych":
            log("No game art for this game — using the classic layout this slot.")
        log(f"Rendering gameplay reel with ffmpeg (target <={int(target)}s)...")
        video_bytes = reel_ffmpeg.build_gameplay(
            clip_path, reel_path, hook=hook, logo=_reel_logo(),
            fps=fps, w=rw, h=rh,
            foot_h=int(gcfg.get("footage_height", 1320)),
            top_band=int(gcfg.get("top_band", 360)),
            target_seconds=target,
            music=_reel_music(), anim_logo=_anim_logo(),
            game_logo=_game_logo(brief.get("game")),
            hi_bitrate=tt_hi,
        )
    # Actual length = min(target, clip length). FB Reels caps ~90s, so anything
    # longer publishes as a Reel on IG + Short on YouTube but a feed video on FB.
    actual = ffmpeg.duration(reel_path) or target
    is_short = actual <= 90.0
    log(f"Reel rendered ({layout}) -> {reel_path} ({len(video_bytes)//1024} KB, "
        f"{actual:.0f}s, {'Reel/Short' if is_short else 'long video on FB'})")

    # Instagram-EXCLUSIVE rotated version — rendered only on IG's rotated turn. The
    # landscape gameplay ROTATED 90° CW into 9:16 (KG logo upright top-right, no hook
    # bar — the hook rides the caption). FB/Threads/YouTube never get this look.
    ig_rotated_bytes = None
    if ig_rotated:
        log(f"Rendering Instagram-only ROTATED (90° CW) reel (<={int(target)}s)...")
        try:
            ig_rotated_bytes = reel_ffmpeg.build_footage_rotated(
                clip_path, run_dir / "reel_ig_rotated.mp4", logo=_reel_logo(),
                fps=fps, target_seconds=target, music=_reel_music())
            # IG downsampled the open-GOP CRF21 rotated reel to 30fps; a CLOSED-GOP 15/20
            # re-encode makes IG HOLD 60fps (confirmed 2026-07-14 — same fix as the FB feed
            # reel). This is IG-rotated-ONLY: Threads/FB cap 30fps server-side regardless of
            # a perfect closed-GOP upload (tested), so their formats stay on CRF21. Fail-open
            # to the CRF21 rotated bytes if the re-encode errors.
            try:
                ig_rotated_bytes = reel_ffmpeg.reencode_facebook(
                    run_dir / "reel_ig_rotated.mp4", run_dir / "reel_ig_rotated_cg.mp4",
                    fps=fps)
                log("Rotated reel re-encoded to closed-GOP 15/20 (IG 60fps fix).")
            except Exception as e2:
                log(f"Rotated closed-GOP re-encode failed ({e2!r}) — using the CRF21 render.")
        except Exception as e:
            log(f"Rotated render failed ({e!r}) — IG will get the {layout} reel instead.")
            ig_rotated = False

    result: dict[str, Any] = {
        "slot_id": slot_id, "kind": "gameplay", "brief": brief, "clip_id": clip_id,
        "target_seconds": target, "actual_seconds": round(actual, 1),
        "caption": caption, "reel_path": str(reel_path), "dry_run": dry_run,
    }

    def _record_post(platforms, api=None, clip=None, hook_=None, cap_=None):
        """Durable POST LOG (per user 2026-07-30): one record per published post so any reel
        traces back to its exact clip forever. Best-effort; never blocks a post."""
        try:
            import time as _t
            from core import gh_release as _g
            rid = ""
            if isinstance(api, dict):
                rid = api.get("id") or api.get("post_id") or ""
            plats = [str(p) for p in (platforms or []) if p]
            if not plats:
                return
            _g.log_post({
                "ts": _t.time(), "kind": "gameplay", "game": brief.get("game"),
                "clip_id": clip or clip_id, "layout": layout,
                "hook": (hook if hook_ is None else hook_),
                "caption": (caption if cap_ is None else cap_),
                "platforms": plats, "result_id": rid,
            })
        except Exception:
            pass

    fb_own_clip = None   # set when FB posts its OWN (fill-slot) triptych clip, not the main one
    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    elif tiktok_only:
        # Dedicated TikTok track. Route by top-level config `tiktok.via`:
        #   postforme -> PfM DRAFT (full-quality HD/60fps HDR, but you PUBLISH MANUALLY
        #                in-app + paste the caption — PfM's TikTok app is unaudited so
        #                public direct-post 403s; per user 2026-07-09), else
        #   zernio     -> auto-public (lower quality; Zernio re-compresses server-side).
        # TikTok-only extra hashtags (e.g. #gaming) are appended to the TikTok caption only.
        tt_caption = caption
        extra = [str(h).strip() for h in (CONFIG.reels.get("tiktok", {}) or {}).get("extra_hashtags", []) or []]
        add = [(h if h.startswith("#") else "#" + h) for h in extra
               if h and h.lower().lstrip("#") not in caption.lower()]
        if add:
            tt_caption = f"{caption.rstrip()} {' '.join(add)}".strip()
        _cta = _social_gear_cta(n, (brief or {}).get("game") or game)   # every-Nth-reel "link in bio" nudge
        if _cta:
            tt_caption = f"{tt_caption.rstrip()}\n\n{_cta}"
        via = str((CONFIG.raw().get("tiktok", {}) or {}).get("via", "zernio")).lower()
        if via == "postforme":
            log("Publishing to TikTok via Post for Me (DRAFT — publish manually in-app; "
                "paste the caption from PfM)...")
            res = publisher.run_tiktok_draft(tt_caption, video_bytes)
        else:
            from core import zernio
            log("Publishing to TikTok via Zernio...")
            res = zernio.publish_reel(video_bytes, tt_caption)
        result["published"] = bool(res)
        result["tiktok_result"] = res
        result["tiktok_via"] = via
        if res and _hook_fallback and via == "postforme":
            # The draft's hook came from a LAST-RESORT path (2026-11-21), so Bryce can check or
            # retype it in the TikTok app before he publishes. Informational: never blocks.
            try:
                from core import notify as _nt
                _nt.telegram(
                    "TikTok draft: the on-screen hook came from a fallback "
                    f"({_hook_path}), not the main writer. Check it "
                    f"before publishing.\nHook: {hook}\nClip: {clip_id}")
            except Exception:
                pass
        if res:
            _record_post(pick_platforms, res)                           # ['tiktok']
            if reel_composer.mark_clip_used(clip_id, pick_platforms):   # ['tiktok']
                log(f"Marked clip used: {clip_id}")
            else:   # TikTok draft created but ledger write failed -> repeat risk; alert
                log(f"WARNING: TikTok posted but FAILED to record clip used ({clip_id}) — may repeat.")
                try:
                    from core import notify as _nt
                    _nt.telegram(f"⚠️ A TikTok reel posted but the used-clip ledger write FAILED "
                                 f"({clip_id}). It could repeat next run — worth a quick check.")
                except Exception:
                    pass
    elif youtube_only:
        # DEDICATED YouTube Shorts track (decoupled from the FB/IG feed, per user 2026-07-30)
        # so YT works through clips NOT-YET-on-YT independently (incl. the FB/IG/TikTok
        # backlog). Uploads via the YouTube DATA API (not Post for Me) so we get the video id
        # back and can file it into its game's playlist immediately — the bosskg.com Games
        # section files videos by playlist membership. See [[site-video-game-filing]].
        from core import youtube as yt_api
        g = brief.get("game") or game or ""
        yc = CONFIG.reels.get("youtube", {}) or {}
        pmax = (CONFIG.reels.get("platform_max_seconds", {}) or {})
        yt_cap = float(pmax.get("youtube", 179) or 0)      # <=179s -> stays a SHORT (>180 = long-form)
        yt_path = reel_path
        if yt_cap and actual and actual > yt_cap + 0.3:    # trim ANYTHING over the Shorts cap
            yt_path = run_dir / "reel_yt.mp4"
            reel_ffmpeg.trim_seconds(reel_path, yt_path, yt_cap)   # stream-copy, lands <= yt_cap
        gname = (CONFIG.reels.get("game_names", {}) or {}).get(g, "") or g
        # FILL reels have no on-screen hook, so fall back to the caption's first line for the
        # title (e.g. "Free Fall Over the Skyline") instead of just the bare game name.
        # LORE has no hook, and the caption is a full sentence — using its first line cut
        # the title mid-clause ("...not knowing that | Marvel's Spider-Man 2"). The card
        # writes a short title of its own for exactly this (user, 2026-10-08).
        title_hook = ((hook or "").strip() or lore_title
                      or (caption.splitlines()[0].strip() if caption else ""))
        title = (_yt_title(title_hook, f" | {gname} #Shorts") if gname and title_hook
                 else _yt_title(title_hook or gname, " #Shorts"))
        desc = _short_description(caption, gname, g)
        ghash = [str(h).lstrip("#") for h in
                 (CONFIG.reels.get("game_hashtags", {}) or {}).get(g, []) if str(h).strip()]
        seen, yt_tags = set(), []      # 1080p60 SDR track -> no 4K/HDR tags (those are the pillar's)
        for t in ghash + ["gaming", "gameplay", "60fps", "PS5", "shorts"]:
            if t.lower() not in seen:
                seen.add(t.lower()); yt_tags.append(t)
        priv = str(yc.get("privacy", "public")).lower()
        # Prefer the Data API (gives us the video id -> playlist filing). If the channel OAuth
        # secrets aren't set (or the upload errors), fall back to Post for Me so posting never
        # breaks — the fallback just can't file into a playlist (no id comes back).
        use_api = bool(getattr(CONFIG, "youtube_client_id", "") and getattr(CONFIG, "youtube_refresh_token", ""))
        # QUOTA (per user 2026-09-21): reels.youtube.via: postforme sends the Shorts through
        # Post for Me so they DON'T spend the YouTube Data API quota (default 10,000/day); the
        # 3/day 4K60 long-forms need ~5,000 of it and Shorts took ~4,950. Trade-off: no
        # playlist filing for Shorts. Flip back to data_api once the quota increase lands.
        if str(yc.get("via", "data_api")).lower() == "postforme":
            use_api = False
        posted = False
        if use_api:
            log(f"Publishing to YouTube via the Data API (dedicated Shorts track, "
                f"<={min(actual or yt_cap, yt_cap):.0f}s, privacy={priv}"
                f"{', scheduled ' + scheduled_at if scheduled_at else ''})...")
            try:
                api = yt_api.upload_video(
                    str(yt_path), title=title, description=desc, tags=yt_tags,
                    privacy=priv, publish_at=scheduled_at,
                    category_id=str(yc.get("category_id", "20")),
                    made_for_kids=bool(yc.get("made_for_kids", False)))
                vid = api.get("id", "")
                result["youtube_result"] = api
                result["video_id"] = vid
                result["url"] = f"https://youtu.be/{vid}" if vid else ""
                posted = bool(vid)
                if vid:
                    log(f"Done: {result['url']}")
                    pl = (yc.get("playlists", {}) or {}).get(g)      # file into its game playlist
                    if pl:
                        log(f"Filing into the {g} playlist...")
                        result["playlisted"] = yt_api.add_to_playlist(vid, pl)
            except Exception as e:
                log(f"Data-API upload failed ({e!r}) — falling back to Post for Me this run.")
                use_api = False
        if not use_api:
            yt_bytes = Path(yt_path).read_bytes()
            log("Publishing to YouTube via Post for Me (no playlist filing — add the YOUTUBE_* "
                "secrets to enable Data-API upload + auto-playlisting)...")
            res = publisher.run_reel(caption=caption, video_bytes=yt_bytes,
                                     scheduled_at=scheduled_at, targets=["youtube"])
            result["youtube_result"] = res
            posted = bool(res)
        result["published"] = posted
        if posted:
            _record_post(pick_platforms, result.get("youtube_result"))     # ['youtube']
            if reel_composer.mark_clip_used(clip_id, pick_platforms):       # ['youtube']
                log(f"Marked clip used (youtube): {clip_id}")
            else:
                log(f"WARNING: YouTube posted but FAILED to record clip used ({clip_id}) — may repeat.")
                try:
                    from core import notify as _nt
                    _nt.telegram(f"⚠️ A YouTube reel posted but the used-clip ledger write FAILED "
                                 f"({clip_id}). It could repeat next run — worth a quick check.")
                except Exception:
                    pass
    else:
        # FEED = Facebook + Instagram (YouTube is its OWN track now, see youtube_only).
        targets = [t for t in CONFIG.platforms.get(
            "video_post_to", ["facebook", "instagram", "threads"]) if t != "x"]
        # FACEBOOK PAUSED on this track (Bryce, 2026-11-14: "pause the full bleed vertical posts and
        # lore format posts" on Facebook; it posts the analysis Shorts instead). Instagram keeps
        # its reels. reels.gameplay.facebook_paused: false resumes Facebook here.
        if gcfg.get("facebook_paused"):
            targets = [t for t in targets if t != "facebook"]
        # On THREADS only, use a single game hashtag (per user). FB/IG/YT keep the
        # full caption + their fuller hashtags. The FILL format follows the Threads
        # LANDSCAPE rule instead: caption body + #GamingThreads only (no game tags).
        # gtags is set for every layout: the IG Story repost below needs it on fill too
        # (it crashed with UnboundLocalError on fill reels until 2026-11-06).
        gtags = content._reel_hashtags({"game": brief.get("game")}, 1)
        if layout == "fill":
            body = caption.split("\n\n#")[0].rstrip()   # drop the trailing game-tag block
            threads_cap = publisher._with_threads_tag(body)
        else:
            threads_cap = f"{hook}\n\n{gtags[0]}".strip() if gtags else hook
        # On IG's rotated turn, IG gets its OWN rotated reel (below) — so drop IG from
        # the main classic/triptych post; otherwise IG shares the main reel.
        main_targets = [t for t in targets if t != "instagram"] if ig_rotated else targets
        # PER-PLATFORM DURATION (per user 2026-07-11): the whole clip capped at each
        # platform's max — FB full (no cap), IG 15 min, Threads 5 min. ONE full render
        # (reel_path); shorter platforms get a fast stream-COPY trim; platforms sharing a
        # duration post together. FACEBOOK also gets the FB-spec re-encode (closed GOP +
        # 15/20 + High@4.2, 2026-07-09) so it holds 60fps. Fail-open: FB -> shared render.
        from collections import defaultdict as _dd
        _trims: dict = {}

        def _eff(plat):    # effective seconds for a platform: whole clip up to its cap (0 = full)
            c = float(pmax.get(plat, 0) or 0)
            return round(min(clip_dur, c) if (c and clip_dur) else (clip_dur or 0.0), 1)

        def _cut(dur):     # bytes at a target duration: full render, or a cached fast trim
            if not clip_dur or dur >= clip_dur - 1.0:
                return video_bytes
            if dur not in _trims:
                _trims[dur] = reel_ffmpeg.trim_seconds(
                    reel_path, run_dir / f"reel_{int(dur)}s.mp4", dur)
            return _trims[dur]

        rest_targets = [t for t in main_targets if t != "facebook"]
        # FACEBOOK is TRIPTYCH-ONLY (per user 2026-07-27). IG/YouTube keep the shared
        # classic/triptych/fill rotation; FB always gets a triptych. When the slot is
        # already a triptych, FB reuses the shared render. On a CLASSIC slot, FB gets a
        # triptych of the SAME landscape clip + hook. On a FILL slot (vertical clip, no
        # hook) FB picks its OWN fresh landscape clip + writes its own hook/caption. With
        # no game art the game can't be a triptych -> FB falls back to the shared render.
        fb_story_bytes = video_bytes                       # what the FB Story reposts
        fb_story_hook = hook
        if "facebook" in main_targets:
            try:
                fb_art = _game_art(brief.get("game"))
                fb_src = reel_path
                fb_caption = caption
                # Since 2026-12-23 Facebook takes classic, triptych and fill only (Bryce), and the
                # first branch below reuses the shared render. The older note follows:
                # FACEBOOK IS LORE-ONLY (per user 2026-10-06; the triptych is retired here).
                # When the shared render is already FB's format, reuse it; otherwise FB builds
                # its OWN lore short from a fresh CUTSCENE clip. No cutscene left -> shared.
                fb_layouts = [str(x) for x in ((gcfg.get("platform_layouts") or {}).get(
                    "facebook") or ["lore"])]
                if layout in fb_layouts and layout != "lore":
                    # The feed's own format is one Facebook takes (Bryce, 2026-12-23: classic,
                    # triptych and full vertical only): post the SAME render, no fact card.
                    log(f"FB: {layout} is a Facebook format, reusing the shared render.")
                elif layout not in fb_layouts and "lore" in fb_layouts:
                    _lc = gcfg.get("lore", {}) or {}
                    from tools.lore_short import lore_seconds as _lore_seconds_fb
                    _d = _lore_seconds_fb(_lc)
                    fb_clip, fb_cid, _s = reel_composer.pick_unused_cutscene(
                        brief["game"], ["facebook"], _d)
                    fb_lore_game = brief["game"]
                    if not fb_clip:            # cross over to a game that HAS cutscenes
                        for _alt in b2_store.cutscene_games():
                            if _alt == brief["game"]:
                                continue
                            fb_clip, fb_cid, _s = reel_composer.pick_unused_cutscene(
                                _alt, ["facebook"], _d)
                            if fb_clip:
                                fb_lore_game = _alt
                                log(f"FB lore: no {brief['game']} cutscenes — using {_alt}.")
                                break
                    if fb_clip:
                        from tools.lore_short import build as _build_lore_fb, NoFactFit as _NoFitFb
                        # Walk past moments no sourced fact fits (seconds each, no AI) to one that
                        # does, then build that card once (2026-11-26).
                        _fb_ex: set = set()
                        import time as _tfb
                        _fb_end = _tfb.monotonic() + 600       # 10 minutes of cheap skips at most
                        for _k in range(60):
                            if _k and _tfb.monotonic() > _fb_end:
                                raise RuntimeError("FB lore: no moment with a fitting fact in 10 minutes")
                            try:
                                log(f"FB lore: building its own card from {fb_cid}")
                                fb_src = Path(_build_lore_fb(Path(fb_clip), fb_lore_game,
                                                             _s, _d, None, run_dir / "lore_fb"))
                                break
                            except _NoFitFb:
                                _fb_ex.add(str(fb_cid))
                                _nc = reel_composer.pick_unused_cutscene(
                                    fb_lore_game, ["facebook"], _d, exclude=_fb_ex)
                                if not _nc[0]:
                                    raise
                                fb_clip, fb_cid, _s = _nc
                        else:
                            raise RuntimeError("FB lore: no moment with a fitting fact")
                        fb_src = Path(_swear_beep(fb_src, fb_lore_game,
                                                  run_dir / "lore_fb_bleeped.mp4", log))
                        _fc = json.loads(
                            (run_dir / "lore_fb" / "card.json").read_text(encoding="utf-8"))
                        fb_caption = content.compose_reel_caption(
                            _fc.get("caption") or _fc.get("comment") or _fc.get("body", ""),
                            fb_lore_game, with_game_title=True)
                        fb_story_hook = ""
                        fb_own_clip = fb_cid
                        if reel_composer.mark_clip_used(fb_cid, ["facebook"]):
                            log(f"FB lore: dedicated cutscene clip {fb_cid} (marked used).")
                    else:
                        log("FB lore: no unused CUTSCENE clip for this game — using the "
                            "shared render this slot.")
                elif layout == "triptych" or not fb_art:
                    if not fb_art and layout != "triptych":
                        log("FB: no game art for this game — using the shared render.")
                    if layout == "triptych" and art_video:
                        # FB shows the SHARED triptych's loop -> count it on FB's own rotation
                        # so FB's next own pick moves past it (no back-to-back repeat on FB).
                        try:
                            from core import gh_release as _g
                            # (art_video is already a pathlib.Path; orchestrator has no
                            # module-level Path import, so don't call Path() here.)
                            _g.mark_art_footage(str(brief.get("game") or ""),
                                                getattr(art_video, "name", str(art_video)),
                                                "facebook")
                        except Exception:
                            pass
                elif layout == "fill":
                    fb_clip, fb_cid = reel_composer.pick_unused_clip(brief["game"], ["facebook"])
                    if fb_clip:
                        fb_story_hook, fb_caption = content.hook_and_caption_from_video(
                            fb_clip, brief.get("game", ""), taglish=False, with_game_title=True)
                        fb_clip = _swear_beep(fb_clip, brief.get("game", ""),
                                              run_dir / "fb_clip_bleeped.mp4", log)
                        fb_tgt = min(float(ffmpeg.duration(fb_clip) or target), track_cap)
                        fb_src = run_dir / "reel_fb_triptych.mp4"
                        reel_ffmpeg.build_gameplay_triptych(
                            fb_clip, fb_src, hook=fb_story_hook, game_art=fb_art,
                            game_art_video=_game_art_footage(brief.get("game"), track="facebook"),
                            top_image=_game_screenshot(brief.get("game")), logo=_reel_logo(),
                            fps=fps, w=rw, h=rh, target_seconds=fb_tgt, music=_reel_music(),
                            anim_logo=_anim_logo())
                        fb_own_clip = fb_cid   # FB posted its OWN clip, not the main one
                        if reel_composer.mark_clip_used(fb_cid, ["facebook"]):
                            log(f"FB triptych: dedicated landscape clip {fb_cid} (marked used).")
                    else:
                        log("FB triptych: no landscape clip on this fill slot — using the shared render.")
                else:                                          # classic slot -> triptych of the same clip
                    fb_src = run_dir / "reel_fb_triptych.mp4"
                    reel_ffmpeg.build_gameplay_triptych(
                        clip_path, fb_src, hook=hook, game_art=fb_art,
                        game_art_video=_game_art_footage(brief.get("game"), track="facebook"),
                        top_image=_game_screenshot(brief.get("game")), logo=_reel_logo(),
                        fps=fps, w=rw, h=rh, target_seconds=target, music=_reel_music(),
                        anim_logo=_anim_logo())
                    log("FB triptych: built from the classic-slot landscape clip.")

                fb_dur = _eff("facebook")                       # 0-cap -> full clip
                src = fb_src
                if clip_dur and fb_dur < clip_dur - 1.0 and fb_src == reel_path:
                    src = run_dir / "reel_fb_src.mp4"          # trim only the SHARED render
                    reel_ffmpeg.trim_seconds(reel_path, src, fb_dur)
                fb_bytes = reel_ffmpeg.reencode_facebook(src, run_dir / "reel_fb.mp4", fps=fps)
                fb_story_bytes = fb_bytes
                log(f"Publishing Facebook ({layout if fb_src == reel_path else 'own render'}, FB-spec 60fps)...")
                # REELS placement regardless of length — FB Reels have no cap since June 2025
                # (publish_video fail-opens to a feed video if the placement is ever rejected).
                result["facebook_result"] = publisher.run_reel(
                    caption=fb_caption, video_bytes=fb_bytes, scheduled_at=scheduled_at, targets=["facebook"])
                if result.get("facebook_result"):   # log FB's OWN clip/hook/caption
                    _record_post(["facebook"], result["facebook_result"],
                                 clip=(fb_own_clip or clip_id), hook_=fb_story_hook, cap_=fb_caption)
            except Exception as e:
                log(f"FB build/re-encode failed ({e!r}) — posting FB with the shared render.")
                rest_targets = main_targets

        api_result = None
        groups = _dd(list)
        for plat in rest_targets:
            groups[_eff(plat)].append(plat)
        # INSTAGRAM-only extra tag on the classic/triptych reels (per user 2026-07-14):
        # the game's #gamingreels sits past _reel_hashtags' 3-tag cut, so append it to
        # IG's caption only (FB/TikTok keep the plain 3 tags; FILL is unaffected).
        ig_cap = None
        if layout in ("classic", "triptych") and "#gamingreels" not in caption.lower():
            ig_cap = f"{caption} #gamingreels"
        _cta = _social_gear_cta(n, (brief or {}).get("game") or game)   # every-Nth-reel "link in bio" nudge (IG only)
        if _cta:
            ig_cap = f"{(ig_cap or caption).rstrip()}\n\n{_cta}"
        for dur, plats in sorted(groups.items(), reverse=True):
            tcap = threads_cap if "threads" in plats else None
            icap = ig_cap if "instagram" in plats else None
            log(f"Publishing {layout} to {', '.join(plats)} ({dur:.0f}s)...")
            # REELS placement (IG up to 15 min, Threads up to 5) — fail-opens to a plain
            # video if a platform rejects the reels placement for the length.
            r = publisher.run_reel(
                caption=caption, video_bytes=_cut(dur), scheduled_at=scheduled_at,
                targets=plats, threads_caption=tcap, instagram_caption=icap)
            api_result = api_result or r
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {(api_result or {}).get('id', '(see result.json)')}")
        # POST LOG: the MAIN reel (clip_id) went to rest_targets (IG + Threads if on, and FB
        # too when FB used the shared render). FB's own fill-slot clip is logged separately above.
        _record_post(rest_targets, api_result)
        # NOTE: TikTok is NOT posted here — it's a SEPARATE dedicated track
        # (run_tiktok_reel: TLOU2-only, 4x/day) so the general multi-game reels don't
        # land on TikTok. See core/zernio.py.

        # Instagram-exclusive rotated reel: its own IG-only post with full hashtags.
        ig_video = video_bytes                      # the video IG received (for the Story)
        if ig_rotated and ig_rotated_bytes is not None:
            try:
                ig_tags = content._reel_hashtags({"game": brief.get("game")})
                ig_caption = f"{hook}\n\n{' '.join(ig_tags)}".strip() if ig_tags else hook
                log(f"Publishing Instagram-only rotated reel ({' '.join(ig_tags)})...")
                result["ig_rotated_result"] = publisher.run_reel(
                    caption=ig_caption, video_bytes=ig_rotated_bytes,
                    scheduled_at=scheduled_at, targets=["instagram"])
                ig_video = ig_rotated_bytes
                log("Instagram rotated reel published.")
            except Exception as e:  # IG rotated is a bonus — never sink the main post
                log(f"Instagram rotated reel skipped ({e!r})")
                result["ig_rotated_error"] = repr(e)

        # Remember this clip so the next gameplay reel uses fresh footage — marked on
        # the feed platforms it actually went to (FB/IG + YT if enabled), per-platform.
        if reel_composer.mark_clip_used(clip_id, pick_platforms):
            log(f"Marked clip used ({'+'.join(pick_platforms)}): {clip_id}")
        else:   # posted but the ledger write failed after retries -> repeat risk; alert
            log(f"WARNING: posted but FAILED to record clip used ({clip_id}) — may repeat.")
            try:
                from core import notify as _nt
                _nt.telegram(f"⚠️ A reel posted but the used-clip ledger write FAILED "
                             f"({clip_id}). It could repeat next run — worth a quick check.")
            except Exception:
                pass

        # Reach-booster: also repost the reel to the Instagram STORY (placement=
        # stories), using whichever video IG received. IG-only, best-effort.
        if gcfg.get("ig_stories", False) and "instagram" in targets:
            try:
                log("Reposting reel to Instagram Story...")
                story_cap = f"{hook}\n\n{gtags[0]}".strip() if gtags else hook
                result["ig_story_result"] = publisher.run_ig_story(
                    caption=story_cap, video_bytes=ig_video, scheduled_at=scheduled_at)
                log("IG Story reposted.")
            except Exception as e:  # Stories are ephemeral bonus reach — never fatal
                log(f"IG Story repost skipped ({e!r})")
                result["ig_story_error"] = repr(e)

        # Same reach-booster on the FACEBOOK Page Story — reposts whatever FB received
        # (the FB triptych bytes + its hook; falls back to the shared render/hook).
        if gcfg.get("fb_stories", False) and "facebook" in targets:
            try:
                log("Reposting reel to Facebook Story...")
                _fbtags = content._reel_hashtags({"game": brief.get("game")}, 1)
                _sh = fb_story_hook or hook      # lore card failed -> fall back to the reel hook
                # FILL reels have no hook, so a failed FB lore card left the Story with an
                # empty caption and Post for Me refused it ("caption is required", 2026-11-12).
                # Fall back to the post caption's first line, then the game hashtag.
                if not str(_sh or "").strip():
                    _sh = next((l.strip() for l in str(caption or "").splitlines()
                                if l.strip() and not l.strip().startswith("#")), "")
                story_cap = (f"{_sh}\n\n{_fbtags[0]}".strip() if (_sh and _fbtags) else _sh)
                if not str(story_cap or "").strip():
                    story_cap = (_fbtags[0] if _fbtags else str(brief.get("subject") or "KG"))
                result["fb_story_result"] = publisher.run_fb_story(
                    caption=story_cap, media_bytes=fb_story_bytes, is_video=True,
                    scheduled_at=scheduled_at)
                log("Facebook Story reposted.")
            except Exception as e:  # ephemeral bonus reach — never fatal
                log(f"Facebook Story repost skipped ({e!r})")
                result["fb_story_error"] = repr(e)
    _save(run_dir, result)
    return result


def run_commentary_reel(
    slot_id: int = 0,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
    length: Optional[str] = None,
) -> dict[str, Any]:
    """Commentary reel: Taglish voiceover over gameplay b-roll, synced subtitles.
    Same visual treatment as the gameplay reels (3:4 band, circular + animated
    logos, Taglish on-screen hook). Posts to Facebook only (reels.commentary.post_to).

    length 'short'/'medium'/'long'. If not passed, taken from the reel slot, else
    a random choice from reels.commentary.length_choices ("vary it").
    """
    from core import ffmpeg as ff

    ccfg = CONFIG.reels.get("commentary", {}) or {}
    if not ccfg.get("enabled", True):
        print("[commentary] paused (reels.commentary.enabled=false) — skipping.", flush=True)
        return {"kind": "commentary", "published": False, "skipped": "disabled"}
    if length is None:
        try:
            length = str(CONFIG.reel_slot(slot_id).get("length", "")).lower() or None
        except Exception:
            length = None
    if length is None:
        length = random.choice([str(x) for x in (ccfg.get("length_choices") or ["short"])])
    length = str(length).lower()
    taglish = bool(CONFIG.reels.get("taglish", True))
    target = float({"long": ccfg.get("long_seconds", 360),
                    "medium": ccfg.get("medium_seconds", 150)}.get(
                       length, ccfg.get("short_seconds", 70)))
    run_dir = OUTPUT_DIR / f"{_stamp()}_reel{slot_id}_commentary_{length}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[reel {slot_id} | commentary/{length}] {m}", flush=True)

    games = reel_composer.list_games()
    if not games:
        log("No gameplay footage available — skipping.")
        return _skip(run_dir, {"slot_id": slot_id, "kind": "commentary"}, "no_media")
    log(f"Footage available: {games}")
    brief = reel_topics.run("commentary", games, length=length, taglish=taglish)
    (run_dir / "brief.json").write_text(
        json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8")
    log(f"Topic: {brief.get('title')} ({brief.get('subject')})")

    # Voiceover script -> fact-check -> timestamped TTS (subtitles).
    vo_text = reel_script.run_commentary(brief, target_seconds=target, taglish=taglish)
    (run_dir / "narration.txt").write_text(vo_text, encoding="utf-8")
    if not _factcheck_ok(vo_text, brief, "claude", log):
        log("Fact-check failed — skipping commentary reel.")
        return _skip(run_dir, {"slot_id": slot_id, "kind": "commentary", "brief": brief}, "factcheck_failed")

    log("Synthesizing Taglish voiceover + subtitles...")
    vo_path, subtitles = elevenlabs.tts_timed(vo_text, run_dir / "vo.mp3")
    if not vo_path:
        log("Voiceover unavailable (no key / TTS error) — skipping (commentary needs VO).")
        return _skip(run_dir, {"slot_id": slot_id, "kind": "commentary", "brief": brief}, "no_voiceover")
    vo_seconds = ff.duration(vo_path) or target
    log(f"Voiceover ready ({vo_seconds:.0f}s, {len(subtitles)} subtitle lines).")

    # Only resolve as many clips as the runtime needs (so we don't download a
    # whole big-clip library for a short reel), capped by max_clips.
    broll = float(ccfg.get("broll_seconds", 8)) or 8.0
    needed = min(int(ccfg.get("max_clips", 30)), int(vo_seconds // broll) + 4)
    clips = reel_composer.clips_for_game(brief["game"], n=max(3, needed))
    if not clips:
        log("Could not resolve clips — skipping.")
        return _skip(run_dir, {"slot_id": slot_id, "kind": "commentary", "brief": brief}, "no_media")

    caption = content.run_short(brief, taglish=taglish)
    (run_dir / "caption.txt").write_text(caption, encoding="utf-8")

    log(f"Rendering commentary reel with ffmpeg ({len(clips)} clips, ~{vo_seconds:.0f}s)...")
    reel_path = run_dir / "reel.mp4"
    gcfg = CONFIG.reels.get("gameplay", {}) or {}  # reuse the gameplay frame layout
    video_bytes = reel_ffmpeg.build_commentary(
        clips, reel_path, vo_path=vo_path, total_seconds=vo_seconds,
        subtitles=subtitles, title=brief.get("title"), logo=_reel_logo(),
        fps=int(ccfg.get("fps", 30)), music=_reel_music(),
        w=int(gcfg.get("width", 1080)), h=int(gcfg.get("height", 1920)),
        foot_h=int(gcfg.get("footage_height", 1440)),
        top_band=int(gcfg.get("top_band", 320)), anim_logo=_anim_logo(),
        game_logo=_game_logo(brief.get("game")),
        per_clip_seconds=float(ccfg.get("broll_seconds", 8)),
        start_skip=float(ccfg.get("broll_start_min", 3)),
    )
    log(f"Reel rendered -> {reel_path} ({len(video_bytes)//1024} KB)")

    result: dict[str, Any] = {
        "slot_id": slot_id, "kind": "commentary", "length": length, "brief": brief,
        "caption": caption, "narration": vo_text, "reel_path": str(reel_path),
        "vo_seconds": vo_seconds, "dry_run": dry_run,
    }
    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        targets = list(ccfg.get("post_to", ["facebook"]))  # FB only (for now)
        is_short = length == "short"  # FB Reels for short, FB feed video for longer
        log(f"Publishing commentary ({length}) to {targets} "
            f"as {'Reel' if is_short else 'feed video'}...")
        api_result = publisher.publish_video(
            caption=caption, video_bytes=video_bytes, title=brief.get("title"),
            short=is_short, scheduled_at=scheduled_at, targets=targets)
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")
    _save(run_dir, result)
    return result


def _swear_beep(path, game: str, out: Path, log=print, reel: bool = True):
    """GTA 6 swear rule (config reels.swear_rule, 2026-11-20): the clip with each spoken swear
    word beeped, or the clip unchanged for other games / when nothing was said.
    Shorts and Reels (reel=True) keep their swear words since 2026-11-21 (Bryce: "don't anymore
    beep the profane words for shorts and reels"); slurs are still beeped there. Feed videos
    such as the Threads footage post (reel=False) keep the full beep."""
    if not path or not content.swear_rule_game(game or ""):
        return path
    rule = CONFIG.reels.get("swear_rule", {}) or {}
    slurs_only = reel and not bool(rule.get("beep_swears_in_reels", False))
    from core import bleep as _bleep
    newp, nb = _bleep.bleep_swears(Path(path), Path(out), slurs_only=slurs_only)
    if nb:
        log(f"Swear rule: beeped {nb} spoken {'slur' if slurs_only else 'swear word'}(s) "
            f"in {Path(path).name}.")
    elif slurs_only:
        log("Swear rule: Short/Reel, swear words left in (only slurs are beeped).")
    return newp


def _skip(run_dir, result: dict[str, Any], reason: str) -> dict[str, Any]:
    result["published"] = False
    result["skipped"] = reason
    _save(run_dir, result)
    return result


def _youtube_gap_fill(run_dir, slot_id, dry_run: bool, log) -> Optional[dict[str, Any]]:
    """Post one random voiceover Short to YouTube when the slot's fact card was refused (Bryce, 2026-11-25).
    Returns the result, or None when nothing is ready (the caller then skips the slot as before)."""
    from agents import analysis_feed
    run_dir = Path(run_dir)
    try:
        item = analysis_feed.gap_fill_pick()
    except Exception as e:
        log(f"GAP FILL: could not pick a voiceover Short ({e!r})")
        return None
    if not item:
        log("GAP FILL: no unused voiceover Short is ready for YouTube.")
        return None
    log(f"GAP FILL: posting voiceover Short {item['pack']}/{item['pick']} ({item['title']}) to YouTube.")
    result = {"slot_id": slot_id, "kind": "gameplay", "layout": "gap_fill", "brief": {"game": item["game"]},
              "clip_id": item["clip_id"]}
    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
        _save(run_dir, result)
        return result
    import requests
    from core import b2_store
    from core import youtube as _yt
    url = b2_store.presigned_url(item["b2_key"], valid_seconds=3600)
    path = Path(run_dir) / f"gap_{item['pick']}.mp4"
    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(path, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    title = item["title"] if "#shorts" in item["title"].lower() else f"{item['title']} #Shorts"[:100]
    res = _yt.upload_video(path, title, item["description"], item["tags"], privacy="public")
    vid = res.get("id")
    result.update(published=bool(vid), youtube_id=vid)
    if vid:
        log(f"GAP FILL: uploaded https://youtu.be/{vid}")
        pl = ((CONFIG.reels.get("youtube", {}) or {}).get("playlists", {}) or {}).get(item["game"])
        if pl:
            try:
                _yt.add_to_playlist(vid, pl)
            except Exception as e:
                log(f"GAP FILL: playlist add failed ({e!r})")
        if reel_composer.mark_clip_used(item["clip_id"], ["youtube"]):
            log(f"GAP FILL: marked {item['clip_id']} used on YouTube.")
        else:
            log(f"WARNING: gap-fill Short posted but the ledger write FAILED ({item['clip_id']})")
        try:
            import time as _t
            from core import gh_release as _g
            _g.log_post({"ts": _t.time(), "kind": "gameplay", "game": item["game"], "clip_id": item["clip_id"],
                         "layout": "gap_fill", "hook": item["title"], "caption": item["description"][:300],
                         "platforms": ["youtube"], "result_id": vid})
        except Exception:
            pass
    _save(run_dir, result)
    return result


def run_ready_reel(
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Post the oldest of YOUR OWN finished reels from the 'ready-reels' Release
    queue to FB/IG/Threads/YouTube, then remove it from the queue. Caption +
    hashtags come from the filename you queued it with (not regenerated)."""
    from core import ffmpeg as ff
    from core import gh_release
    from agents import content

    rcfg = CONFIG.reels.get("ready_reels", {}) or {}
    tag = rcfg.get("release_tag", "ready-reels")
    run_dir = OUTPUT_DIR / f"{_stamp()}_readyreel"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[ready-reel] {m}", flush=True)

    if not rcfg.get("enabled", True):
        return _skip(run_dir, {"kind": "ready_reel"}, "disabled")
    assets = gh_release.list_release_assets(tag)
    if not assets:
        log("Queue empty — drop reels in reels/assets/ready/ + run tools/ready_reels.py.")
        return _skip(run_dir, {"kind": "ready_reel"}, "queue_empty")
    assets.sort(key=lambda a: a.get("created_at", ""))  # oldest first (FIFO)
    # reels.games_only lock (Bryce, 2026-11-19: GTA 6 only): a queued reel of a paused game stays in the queue.
    allowed = [a for a in assets if CONFIG.game_allowed(Path(a["name"]).stem.partition("__")[0])]
    if not allowed:
        log("Queue holds only paused games (reels.games_only) — nothing to post.")
        return _skip(run_dir, {"kind": "ready_reel"}, "queue_paused_games")
    assets = allowed
    asset = assets[0]
    log(f"Next of {len(assets)} queued: {asset['name']}")

    path = gh_release.download(asset, run_dir)
    if not path:
        return _skip(run_dir, {"kind": "ready_reel", "asset": asset["name"]}, "download_failed")

    # Decode "<game>__<caption>.mp4". Use a descriptive filename as the caption;
    # otherwise REVIEW the video and write one (the agent captions it).
    game, _, cap = Path(asset["name"]).stem.partition("__")
    line = cap.replace("_", " ").strip()
    generic = {"", "reel", "clip", "video", game.replace("-", " ").strip().lower()}
    if len(line.split()) < 2 or line.lower() in generic:
        log("Reviewing the reel to write a caption...")
        caption = content.caption_from_video(path, game, taglish=False)
    else:
        tags = content._reel_hashtags({"game": game, "subject": line})
        caption = f"{line}\n\n{' '.join(tags)}".strip()
    (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
    secs = ff.duration(path)

    result: dict[str, Any] = {
        "kind": "ready_reel", "asset": asset["name"], "caption": caption,
        "seconds": secs, "dry_run": dry_run,
    }
    if dry_run:
        log(f"DRY RUN — would post '{line}' ({secs:.0f}s) to "
            f"{CONFIG.platforms.get('video_post_to')}.")
        result["published"] = False
        _save(run_dir, result)
        return result

    # Long videos (> ~3 min) go out as feed video; short ones as Reels/Shorts.
    short = not (secs and secs > 185)
    log(f"Publishing to {', '.join(CONFIG.platforms.get('video_post_to', []))}...")
    api_result = publisher.publish_video(
        caption, path.read_bytes(), title=line, short=short, scheduled_at=scheduled_at)
    result["published"] = True
    result["postforme_result"] = api_result
    log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")
    if gh_release.delete_asset(asset.get("id")):
        log("Removed from the queue.")
    _save(run_dir, result)
    return result


def run_carousel_slot(
    slot_id: int,
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Carousel slot: research -> caption -> FACT-CHECK -> 3-5 slides -> publish."""
    slot = CONFIG.carousel_slot(slot_id)
    category = slot["category"]
    run_dir = OUTPUT_DIR / f"{_stamp()}_carousel{slot_id}_{category}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[carousel {slot_id} | {category}] {m}", flush=True)

    brief: dict[str, Any] = {}
    caption = ""
    passed = False
    for attempt in range(2):
        if attempt:
            log("Regenerating after fact-check fail...")
        log("Researching trending topic...")
        brief = research.run(category, focus=slot.get("focus"))
        (run_dir / "brief.json").write_text(
            json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log(f"Topic: {brief.get('title')}")
        log("Writing caption...")
        caption = content.run(brief)
        (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
        if _factcheck_ok(caption, brief, "claude", log):
            passed = True
            break

    result: dict[str, Any] = {
        "slot_id": slot_id, "category": category, "brief": brief,
        "caption": caption, "dry_run": dry_run, "kind": "carousel",
    }
    if not passed:
        log("Fact-check failed twice — skipping carousel (nothing posted).")
        result["published"] = False
        result["skipped"] = "factcheck_failed"
        _save(run_dir, result)
        return result

    # Slides only after the caption passes, to avoid spending on a skipped post.
    log("Planning + generating slides...")
    slides, images = carousel.run(brief, caption, save_dir=run_dir)
    if not images:
        log("No curated photo/footage and AI fallback is off — skipping carousel.")
        result["published"] = False
        result["skipped"] = "no_media"
        _save(run_dir, result)
        return result
    (run_dir / "slides.json").write_text(
        json.dumps(slides, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    log(f"{len(images)} slides generated -> {run_dir}")
    result["slides"] = slides
    result["n_slides"] = len(images)

    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        log("Publishing carousel to Facebook + Instagram...")
        api_result = publisher.run_carousel(
            caption=caption, images=images, scheduled_at=scheduled_at
        )
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")

    _save(run_dir, result)
    return result


def _threads_type_for_now() -> str:
    """Pick the Threads post type. ENGAGEMENT-FIRST (per user): mostly conversation-
    starters (this-or-that / hot-take / question / poll...) that drive REPLIES, plus
    ~update_ratio that ride a trending gaming moment ('update')."""
    tp = CONFIG.threads_posts
    if random.random() < float(tp.get("update_ratio", 0.2)):
        return "update"
    formats = list(tp.get("engagement_formats") or
                   ["this_or_that", "hot_take", "question", "rank",
                    "would_you_rather", "nostalgia", "poll"])
    return random.choice(formats)


def run_threads(
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
    post_type: Optional[str] = None,
) -> dict[str, Any]:
    """Threads track: research -> write -> FACT-CHECK -> publish (text only).

    post_type: "update", "prediction", or "poll" (polls skip fact-check).
    """
    if not (CONFIG.raw().get("threads_posts", {}) or {}).get("enabled", True):
        print("[threads] disabled (threads_posts.enabled=false) — skipping.", flush=True)
        return {"kind": "threads", "published": False, "skipped": "disabled"}
    post_type = post_type or _threads_type_for_now()
    run_dir = OUTPUT_DIR / f"{_stamp()}_threads_{post_type}"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[threads | {post_type}] {m}", flush=True)

    brief: dict[str, Any] = {}
    text = ""
    passed = False

    tcfg = CONFIG.raw().get("threads_posts", {}) or {}
    if post_type == "poll":
        # Pure opinion — nothing to fact-check.
        log("Writing a gamer hot take + poll...")
        text = threads_writer.run_poll()
        passed = True
    elif post_type in threads_writer.ENGAGEMENT_FORMATS:
        # Conversation-starter about one of our franchises (evergreen). Still
        # fact-checked for lore accuracy (never reference a game that doesn't exist).
        subject = random.choice(tcfg.get("subjects") or ["Marvel's Spider-Man"])
        brief = {"subject": subject, "focus_game": subject, "key_facts": [],
                 "title": f"{post_type.replace('_', ' ')} - {subject}"}
        for attempt in range(2):
            if attempt:
                log("Regenerating after fact-check fail...")
            log(f"Writing a {post_type} conversation-starter about {subject}...")
            text = threads_writer.run_engagement(post_type, subject)
            if _factcheck_ok(text, brief, "claude", log):
                passed = True
                break
    else:
        # "update" — ride a trending gaming moment.
        for attempt in range(2):
            if attempt:
                log("Regenerating after fact-check fail...")
            log("Researching a trending topic (games)...")
            brief = threads_research.run(["games"])
            (run_dir / "brief.json").write_text(
                json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            log(f"Topic: {brief.get('title')}")
            log("Writing the Threads post...")
            text = threads_writer.run(brief)
            if _factcheck_ok(text, brief, "claude", log):
                passed = True
                break

    (run_dir / "threads.txt").write_text(text, encoding="utf-8")
    log(f"Post ({len(text)} chars): {text[:90]}")

    result: dict[str, Any] = {
        "post_type": post_type, "brief": brief, "text": text,
        "chars": len(text), "dry_run": dry_run,
    }

    if not passed:
        log("Fact-check failed twice — skipping publish (nothing posted).")
        result["published"] = False
        result["skipped"] = "factcheck_failed"
        _save(run_dir, result)
        return result

    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        log("Publishing to Threads...")
        api_result = publisher.run_threads(text=text, scheduled_at=scheduled_at)
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")

    _save(run_dir, result)
    return result


def _quote_footage_frame(run_dir, log) -> Optional[Any]:
    """Fallback backdrop: a striking frame from gameplay footage, used when the
    image asset folders are empty/sparse."""
    try:
        from core import frames
        games = reel_composer.list_games()
        prefer = [g for g in (CONFIG.reels.get("footage", {}) or {}).get("prefer", [])
                  if g in games] or list(games)
        if not prefer:
            return None
        clips = reel_composer.clips_for_game(random.choice(prefer), n=1)
        if not clips:
            return None
        cands = frames.extract_candidates(clips[0], run_dir, n=3)
        return random.choice(cands) if cands else None
    except Exception as e:
        log(f"footage-frame fallback failed ({e!r})")
        return None


def _quote_short_clips(n: int) -> list:
    """A few gameplay clips for the YouTube quote Short's b-roll (one game for
    now; the user will add more games/clips for cross-game splices)."""
    games = reel_composer.list_games()
    if not games:
        return []
    prefer = [g for g in (CONFIG.reels.get("footage", {}) or {}).get("prefer", [])
              if g in games] or list(games)
    return reel_composer.clips_for_game(random.choice(prefer), n=max(2, n))


def run_quote_card(
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
    theme: Optional[str] = None,
) -> dict[str, Any]:
    """Motivational quote CARD (quote overlaid on a gameplay photo) -> FB.

    Generates an original English quote, picks the best photo from the image
    asset folders (falls back to a footage frame), renders a designed card, and
    publishes to Facebook (quotes.post_to). theme is 'gameplay' or 'life'; when
    None/'auto' a daily ledger picks whichever is below its per-day target so the
    generic external triggers land the configured mix (default 2 gameplay + 2 life)."""
    from pathlib import Path
    from agents import quote
    from core import gh_release

    qcfg = CONFIG.raw().get("quotes", {}) or {}
    if not qcfg.get("enabled", True):        # PAUSED (per user 2026-07-27) — see config quotes.enabled
        print("[quote-card] quotes disabled (quotes.enabled: false) — skipping.", flush=True)
        return {"kind": "quote_card", "published": False, "skipped": "disabled"}
    run_dir = OUTPUT_DIR / f"{_stamp()}_quote_card"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[quote-card] {m}", flush=True)

    if theme in (None, "auto"):
        theme = gh_release.pick_quote_theme(qcfg.get("daily_themes") or None)
    if theme == "gameplay":            # legacy alias for the game-story theme
        theme = "story"
    if not dry_run:
        gh_release.record_quote_theme(theme)  # claim the slot so runs self-balance

    universe = str(qcfg.get("story_universe", "spider-man"))
    attribution = None
    story = None
    if theme == "story":
        # A REAL, attributed quote from the footage's universe (e.g. Spider-Man).
        story = quote.story_quote(universe)
        if story:
            q = story["line"]
            attribution = story["author"]  # just WHO said it (no game/movie source)
        else:
            theme = "gameplay"         # no curated set yet -> game-themed fallback (no life)
    if theme != "story":
        q = quote.generate(theme="gameplay")
    log(f"Theme: {theme}" + (f" ({universe}: {attribution})" if attribution else ""))
    log(f"Quote: {q}")
    photo = quote.pick_photo(q, universe=(universe if story else None)) \
        or _quote_footage_frame(run_dir, log)
    if not photo:
        log("No photo (image assets empty + no footage frame) — skipping.")
        return _skip(run_dir, {"kind": "quote_card", "quote": q, "theme": theme}, "no_media")
    log(f"Photo: {Path(photo).name}")

    card_path = run_dir / "card.png"
    quote.render_card(q, Path(photo), card_path, logo=_reel_logo(), attribution=attribution)
    (run_dir / "quote.txt").write_text(q, encoding="utf-8")

    # Caption ELABORATES on the quote (relatable), it does NOT repeat it.
    caption = (quote.elaborate_story(story["line"], story["author"], story["source"])
               if story else quote.elaborate(q, theme="life"))
    (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
    log(f"Quote: {q}\n           Caption: {caption}")

    tags = " ".join(qcfg.get("hashtags", []))
    targets = list(qcfg.get("post_to", ["facebook"]))
    tag_plats = set(qcfg.get("hashtag_platforms", ["facebook", "instagram"]))
    # Instagram now gets the quote REEL (the same video as YouTube), NOT the static
    # card (per user) — handled in the reel section below. The card image still goes
    # to Facebook (with hashtags) + Threads/X (no hashtags).
    img_targets = [p for p in targets if p != "instagram"]
    with_tags = [p for p in img_targets if p in tag_plats]
    no_tags = [p for p in img_targets if p not in tag_plats]  # Threads/X: no hashtags

    result: dict[str, Any] = {
        "kind": "quote_card", "quote": q, "theme": theme, "attribution": attribution,
        "photo": str(photo), "caption": caption, "card_path": str(card_path),
        "dry_run": dry_run,
    }
    if dry_run:
        log(f"DRY RUN — card to {img_targets} (hashtags on {with_tags}); "
            f"reel to IG+YouTube.")
        result["published"] = False
    else:
        from core import postforme
        media_url = postforme.upload_image(card_path.read_bytes(), content_type="image/png")
        posts = []
        if with_tags:
            cap = f"{caption}\n\n{tags}".strip() if tags else caption
            log(f"Publishing to {with_tags} (with hashtags)...")
            posts.append(postforme.create_post(
                caption=cap, social_accounts=CONFIG.account_ids(with_tags),
                media_urls=[media_url], scheduled_at=scheduled_at))
        if no_tags:
            log(f"Publishing to {no_tags} (no hashtags)...")
            posts.append(postforme.create_post(
                caption=caption, social_accounts=CONFIG.account_ids(no_tags),
                media_urls=[media_url], scheduled_at=scheduled_at))
        result["published"] = True
        result["postforme_result"] = posts
        for p in posts:
            log(f"Published. Post id: {p.get('id', '(see result.json)')}")

        # Reach-booster: also share the card to the FACEBOOK Page Story (reuse the
        # already-uploaded image). Best-effort — never sinks the main post.
        if qcfg.get("fb_stories", False) and "facebook" in img_targets:
            try:
                log("Sharing quote card to Facebook Story...")
                cap = f"{caption}\n\n{tags}".strip() if tags else caption
                result["fb_story_result"] = postforme.create_post(
                    caption=cap, social_accounts=CONFIG.account_ids(["facebook"]),
                    media_urls=[media_url], scheduled_at=scheduled_at,
                    platform_configurations={"facebook": {"placement": "stories"}})
                log("Quote card shared to Facebook Story.")
            except Exception as e:
                log(f"Facebook Story (quote) skipped ({e!r})")
                result["fb_story_error"] = repr(e)

    # The quote also goes out as a short, loop-friendly REEL (quote over spliced
    # gameplay b-roll) to YouTube AND Instagram (IG gets the reel instead of the
    # static card, per user). IG Reels like hashtags, so the reel caption carries
    # them when IG is a target.
    if qcfg.get("youtube_short", True) or "instagram" in targets:
        try:
            from agents import reel_ffmpeg
            yt_clips = _quote_short_clips(int(qcfg.get("short_clips", 4)))
            if yt_clips:
                text_png = quote.render_text_layer(q, run_dir / "text_layer.png",
                                                   logo=_reel_logo(), attribution=attribution)
                music_path, music_start = quote.pick_music(universe if story else None)
                vid = reel_ffmpeg.build_quote_short(
                    yt_clips, run_dir / "short.mp4", text_png,
                    music=music_path or _reel_music(), music_start=music_start,
                    fps=int(qcfg.get("short_fps", 60)),
                    total_seconds=float(qcfg.get("short_seconds", 10)),
                    per_clip_seconds=float(qcfg.get("short_per_clip", 3)))
                result["short_path"] = str(run_dir / "short.mp4")
                reel_targets = ((["youtube"] if qcfg.get("youtube_short", True) else [])
                                + (["instagram"] if "instagram" in targets else []))
                reel_caption = (f"{caption}\n\n{tags}".strip()
                                if tags and "instagram" in reel_targets else caption)
                if dry_run:
                    log(f"DRY RUN — built quote reel ({len(vid)//1024} KB) for "
                        f"{reel_targets}, not posting.")
                else:
                    rv = publisher.publish_video(
                        caption=reel_caption, video_bytes=vid, title=q[:90], short=True,
                        scheduled_at=scheduled_at, targets=reel_targets)
                    result["reel_result"] = rv
                    log(f"Quote reel ({'+'.join(reel_targets)}) post id: "
                        f"{rv.get('id', '(see result.json)')}")
            else:
                log("No footage clips for the quote reel — skipping IG/YouTube video.")
        except Exception as e:
            log(f"Quote reel skipped ({e!r})")

    _save(run_dir, result)
    return result


def run_threads_footage(
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Threads FOOTAGE post: a graded landscape (1920x1080) gameplay clip 'as is' +
    the circular KG corner logo, with the clip's HOOK as the caption. CFR 60fps.
    Posts to Threads only. Separate cadence from the caption-only Threads track."""
    tf = CONFIG.raw().get("threads_footage", {}) or {}
    if not tf.get("enabled", True):
        print("[threads-footage] disabled — skipping.", flush=True)
        return {"kind": "threads_footage", "published": False, "skipped": "disabled"}
    run_dir = OUTPUT_DIR / f"{_stamp()}_threads_footage"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[threads-footage] {m}", flush=True)

    games = reel_composer.list_games()
    if not games:
        return _skip(run_dir, {"kind": "threads_footage"}, "no_media")
    prefer = CONFIG.preferred_footage_games()   # honors a time-boxed prefer_override
    preferred = {k: v for k, v in games.items() if k in prefer} or games
    game = random.choice(list(preferred))
    # a RANDOM clip — deliberately does NOT touch the gameplay-reel used-clip ledger.
    from core import gh_release
    cands = reel_composer._candidates(game)
    clip = None
    if cands:
        _name, item = random.choice(cands)
        clip = gh_release.download(item, ROOT / (CONFIG.reels.get("footage", {}) or {}).get(
            "cache_dir", "reels/assets/footage/.cache"))
    if not clip:
        return _skip(run_dir, {"kind": "threads_footage", "game": game}, "no_media")
    from pathlib import Path
    clip = Path(clip)
    log(f"Game: {game} | clip: {clip.name}")

    log("Reviewing the clip to write the hook caption...")
    hook, _cap = content.hook_and_caption_from_video(clip, game, taglish=False)
    clip = _swear_beep(clip, game, run_dir / "clip_bleeped.mp4", log, reel=False)
    caption = hook  # horizontal (as-is) footage -> hook + #GamingThreads (added by publisher)
    (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
    log(f"Hook: {hook}")

    log("Rendering landscape (1920x1080, graded, +logo, CFR 60)...")
    out = run_dir / "threads_footage.mp4"
    video_bytes = reel_ffmpeg.build_threads_landscape(
        clip, out, logo=_reel_logo(),
        fps=int(tf.get("fps", 60)),
        target_seconds=float(tf.get("seconds", 60)),
        music=_reel_music())

    result: dict[str, Any] = {
        "kind": "threads_footage", "game": game, "hook": hook,
        "caption": caption, "path": str(out), "dry_run": dry_run}
    if dry_run:
        log("DRY RUN — not posting.")
        result["published"] = False
    else:
        log("Publishing to Threads...")
        result["postforme_result"] = publisher.run_threads_video(
            caption=caption, video_bytes=video_bytes, scheduled_at=scheduled_at)
        result["published"] = True

        # Also post the SAME footage to INSTAGRAM, rotated 90° CW (bottom -> left),
        # with the FULL gameplay-reel hashtags (per user).
        if tf.get("instagram", True):
            try:
                log("Rendering rotated (90° CW) version for Instagram...")
                ig_out = run_dir / "ig_rotated.mp4"
                ig_bytes = reel_ffmpeg.build_footage_rotated(
                    clip, ig_out, logo=_reel_logo(),
                    fps=int(tf.get("fps", 60)),
                    target_seconds=float(tf.get("seconds", 60)),
                    music=_reel_music())
                ig_tags = content._reel_hashtags({"game": game})  # full reel hashtags
                ig_caption = f"{hook}\n\n{' '.join(ig_tags)}".strip() if ig_tags else hook
                (run_dir / "ig_caption.txt").write_text(ig_caption, encoding="utf-8")
                log(f"Publishing rotated footage to Instagram ({' '.join(ig_tags)})...")
                result["ig_result"] = publisher.publish_video(
                    ig_caption, ig_bytes, short=True, targets=["instagram"],
                    scheduled_at=scheduled_at)
            except Exception as e:  # IG is a bonus — never sink the Threads post
                log(f"Instagram rotated post skipped ({e!r})")
                result["ig_error"] = repr(e)

        # Reach-booster: also share the footage to the FACEBOOK Page Story (as-is
        # landscape -> letterboxed in the vertical Story). Best-effort.
        if tf.get("fb_stories", False) and "facebook" in (tf.get("post_to", []) or []):
            try:
                log("Reposting footage to Facebook Story...")
                result["fb_story_result"] = publisher.run_fb_story(
                    caption=caption, media_bytes=video_bytes, is_video=True,
                    scheduled_at=scheduled_at)
                log("Footage reposted to Facebook Story.")
            except Exception as e:  # ephemeral bonus reach — never fatal
                log(f"Facebook Story (footage) skipped ({e!r})")
                result["fb_story_error"] = repr(e)
    _save(run_dir, result)
    return result


def _video_bg_frames(video, n: int = 6) -> list:
    """Candidate BACKGROUND frames pulled from the actual video (so the thumbnail is
    relevant to the clip by construction). HDR->SDR tonemapped; returned best-first
    (well-exposed + high-detail; dark/flat/menu frames sink to the bottom)."""
    from core import ffmpeg as _ff
    dur = _ff.duration(video) or 60.0
    tmp = OUTPUT_DIR / f"{_stamp()}_bgframes"
    tmp.mkdir(parents=True, exist_ok=True)
    tm = ("zscale=t=linear:npl=100,tonemap=hable,"
          "zscale=t=bt709:m=bt709:p=bt709:r=tv,format=yuv420p")
    frames = []
    for i in range(max(1, n)):
        t = dur * (0.1 + 0.8 * (i / max(1, n - 1)))    # spread across the middle 80%
        p = tmp / f"f{i:02d}.jpg"
        rc, _ = _ff.run(["-ss", f"{t:.1f}", "-i", str(video), "-map", "0:v:0",
                         "-vf", tm, "-frames:v", "1", str(p)], timeout=120)
        if rc == 0 and p.exists():
            frames.append(p)
    try:
        import numpy as np
        from PIL import Image
        scored = []
        for p in frames:
            a = np.asarray(Image.open(p).convert("RGB").resize((160, 90)), dtype=np.float32)
            mean, std = float(a.mean()), float(a.std())
            sat = float((a.max(axis=2) - a.min(axis=2)).mean())
            expo = 1.0 - abs(mean - 120.0) / 120.0     # penalise too dark / blown out
            s = 0.5 * max(0.0, expo) + 0.3 * min(std, 70.0) / 70.0 + 0.2 * min(sat, 90.0) / 90.0
            scored.append((s, p))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [p for _, p in scored]
    except Exception:
        return frames


def _part_number(files) -> Optional[int]:
    """The Part number when this is a SINGLE-part upload (e.g. 'Halo - Part 1.mp4');
    None for a multi-part concat (= the full game)."""
    if len(files) != 1:
        return None
    import os
    import re as _r
    m = _r.search(r"part[\s_\-]*([0-9]+)", os.path.basename(str(files[0])), _r.IGNORECASE)
    return int(m.group(1)) if m else None


def _part_meta(gname: str, n: int, yl: dict) -> dict[str, Any]:
    """Deterministic YouTube metadata for a single-PART walkthrough upload — the
    proven 'Part N ... (FULL GAME)' format the big full-game channels use."""
    return {
        "title": (f"{gname} Gameplay Walkthrough Part {n} "
                  f"[4K 60FPS HDR] - No Commentary (FULL GAME)")[:100],
        "thumbnail": f"PART {n}",
        "description": (f"{gname} Gameplay Walkthrough Part {n} in 4K 60fps HDR, no "
                        f"commentary. This series will cover the full {gname} playthrough "
                        f"from start to finish — subscribe for the next parts!"),
        "tags": (list(yl.get("default_tags", [])) +
                 [gname.lower(), f"{gname.lower()} part {n}", "walkthrough",
                  "gameplay walkthrough", "no commentary", "playthrough", "4k", "hdr",
                  "60fps"])[:15],
    }


def _resolve_characters(game: Optional[str], names) -> list[str]:
    """Map requested character NAMES (e.g. ['aerith','tifa']) to their best transparent
    render file in reels/assets/game-character/<game>/. Prefers cutout renders
    (render > bust > promo), Remake over Rebirth, and PNG/WEBP (transparent) over AVIF."""
    if not game or not names:
        return []
    base = (ROOT / (CONFIG.reels.get("thumbnail", {}) or {}).get(
        "character_dir", "reels/assets/game-character") / game)
    if not base.is_dir():
        return []
    exts = {".png", ".webp", ".avif"}
    files = [f for f in base.iterdir() if f.is_file() and f.suffix.lower() in exts]

    def score(f):
        n = f.name.lower()
        return ((4 if "render" in n else 0) + (3 if "bust" in n else 0)
                + (2 if "promo" in n else 0) + (2 if "remake" in n else 0)
                + (1 if f.suffix.lower() in (".png", ".webp") else -1))
    out: list[str] = []
    for name in names:
        toks = [t for t in str(name).lower().replace("_", " ").split() if t]
        key = str(name).lower().replace(" ", "").replace("_", "")
        cands = [f for f in files
                 if all(t in f.name.lower() for t in toks)
                 or key in f.name.lower().replace(" ", "").replace("_", "")]
        cands.sort(key=score, reverse=True)
        if cands:
            out.append(str(cands[0]))
    return out


def _director_thumbnail(game, title_text, game_logo, box_fill, out_dir, *,
                        subject=None, dcfg=None):
    """PRO autonomous thumbnail via agents/thumbnail_director (opt-in). The agents
    scrape the exact game-accurate character (Fandom wiki + local renders in
    reels/assets/game-character/<game>/), generate an AI background, auto-frame,
    compose on the proven layout, and QC. Per-game wiki/subject/palette/bg come from
    `dcfg['games'][game]`. Returns (Path|None, report). Never raises to the caller's
    critical path — the caller wraps it and falls back to the legacy thumbnail."""
    from pathlib import Path as _P
    from core.config import ROOT as _ROOT
    from agents import thumbnail_director as _td
    dcfg = dcfg or {}
    gcfg = (dcfg.get("games", {}) or {}).get(game, {}) or {}
    subject = subject or gcfg.get("subject")
    if not subject:
        return None, {}
    wiki = gcfg.get("wiki_host") or dcfg.get("wiki_host")
    cand_dir = _ROOT / "reels/assets/game-character" / str(game)
    exts = {".png", ".webp", ".jpg", ".jpeg"}
    key = subject.split()[0].lower()
    cands = ([str(p) for p in sorted(cand_dir.iterdir())
              if p.suffix.lower() in exts and key in p.name.lower()]
             if cand_dir.is_dir() else [])
    scrape = ({"wiki_host": wiki,
               "query": f"{subject} {gcfg.get('query_suffix', '')} render".strip(),
               "prefer": ("render", "bust", "promo"), "n": int(dcfg.get("pool", 8))}
              if wiki else None)
    if not cands and not scrape:
        return None, {}
    out = _P(out_dir) / "thumbnail.jpg"
    pal = tuple(gcfg.get("palette") or dcfg.get("palette") or _td._PALETTE)
    p, rep = _td.build(out, candidates=cands, scrape=scrape, title_text=title_text,
                       game_logo=game_logo, title_box_fill=tuple(box_fill), palette=pal,
                       bg_style_hint=gcfg.get("bg_style", ""),
                       brief=f"{subject} from {gcfg.get('game_name', game)}, game-accurate, high-CTR",
                       work_dir=_P(out_dir) / "_work")
    return (_P(p) if _P(p).exists() else None), rep


def run_youtube_longform(
    parts,
    game: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    thumb_text: Optional[str] = None,
    tags: Optional[list[str]] = None,
    thumb_image: Optional[str] = None,
    publish_at: Optional[str] = None,
    privacy: Optional[str] = None,
    reuse_concat: Optional[str] = None,
    thumb_characters: Optional[Sequence[str]] = None,  # names -> a cast-lineup thumbnail
    thumb_subject: Optional[str] = None,  # director pipeline: single hero name (e.g. "Cloud Strife")
    dry_run: bool = False,
) -> dict[str, Any]:
    """LOCAL long-form YouTube: concat the labelled 4K/60 HDR10 PART files into one
    full-game video (+ circular KG logo, HDR10 preserved to the Premiere preset),
    generate a clickbait thumbnail, and upload (scheduled if publish_at). `parts`
    is a folder OR a list of files. HEAVY — run on your own machine, not CI."""
    from pathlib import Path

    from agents import thumbnail

    yl = CONFIG.youtube_longform or {}
    if not yl.get("enabled", True):
        print("[youtube] disabled — skipping.", flush=True)
        return {"kind": "youtube_longform", "published": False, "skipped": "disabled"}
    if not CONFIG.game_allowed(game or ""):  # reels.games_only lock (Bryce, 2026-11-19: GTA 6 only)
        print(f"[youtube] {game or 'no game given'} is paused by reels.games_only — skipping.", flush=True)
        return {"kind": "youtube_longform", "published": False, "skipped": "game_paused"}

    src = Path(str(parts))
    if src.is_dir():
        files = sorted([f for f in src.iterdir()
                        if f.suffix.lower() in (".mp4", ".mov", ".mkv", ".m4v")])
    else:
        files = [Path(x) for x in (parts if isinstance(parts, (list, tuple)) else [parts])]
    files = [f for f in files if f.exists()]
    if not files:
        raise ValueError(f"no part files found at: {parts}")

    run_dir = OUTPUT_DIR / f"{_stamp()}_youtube_longform"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[youtube] {m}", flush=True)
    log(f"{len(files)} parts | game: {game or '(pass --game for the thumbnail image)'}")

    gname = (CONFIG.reels.get("game_names", {}) or {}).get(game, "") or (game or "this game")
    # Metadata: explicit overrides win. For specific CLIPS the agent supplies all
    # of title/description/thumb_text (from reviewing the clip), so the generic
    # full-game AI writer is skipped entirely; otherwise it fills the gaps.
    part_n = _part_number(files)
    if title and description and thumb_text:
        meta = {"title": title, "description": description, "thumbnail": thumb_text,
                "tags": tags or list(yl.get("default_tags", []))}
    else:
        # Single PART upload -> 'Part N' title + 'PART N' thumbnail; else full-game.
        meta = (_part_meta(gname, part_n, yl) if part_n is not None
                else content.youtube_longform_meta(game or "", gname))
        if title:
            meta["title"] = title
        if description:
            meta["description"] = description
        if thumb_text:
            meta["thumbnail"] = thumb_text
        if tags:
            meta["tags"] = tags
    title = meta["title"]
    if part_n is not None:
        log(f"Single-part upload -> Part {part_n}")
    log(f"Title: {title}")

    # REUSE an already-built concat (e.g. a prior run whose upload failed) — skip the
    # multi-hour re-encode/stream-copy entirely and upload the existing file as-is.
    reuse = Path(reuse_concat) if reuse_concat else None
    out = reuse if (reuse and reuse.exists()) else run_dir / "fullgame.mp4"
    use_logo = bool(yl.get("logo", False))   # YouTube's own watermark covers it -> default off
    lt = yl.get("lower_third")
    lt_path = None
    if lt:
        lt_path = Path(lt) if Path(lt).is_absolute() else (ROOT / lt)
        lt_path = lt_path if lt_path.exists() else None
    if reuse and reuse.exists():
        log(f"Reusing existing concat: {out} ({out.stat().st_size / 1e9:.2f} GB) — skipping build.")
    else:
        log(f"Rendering full-game (concat + HDR10 encode"
            f"{' + logo' if use_logo else ''}"
            f"{' + lower-third' if lt_path else ''}) — this takes a while...")
        reel_ffmpeg.build_longform_hdr(
            files, out,
            logo=_reel_logo() if use_logo else None,
            lower_third=lt_path,
            lower_third_start=float(yl.get("lower_third_start", 7.0)),
            lower_third_fade=float(yl.get("lower_third_fade", 1.0)),
            lower_third_scale=float(yl.get("lower_third_scale", 1.0)),
            lower_third_pos=str(yl.get("lower_third_pos", "full")),
            graphics_pct=float(yl.get("graphics_pct", 0.58)),
            bitrate=str(yl.get("bitrate", "63M")),
            logo_size=int(yl.get("logo_size", 480)),
            audio_lufs=yl.get("audio_lufs", -14.0),
            copy=bool(yl.get("stream_copy", False)),
            encoder=str(yl.get("encoder", "nvenc")))

    # HDR SAFETY GATE (per user 2026-09-17 — the FF7 Remake 'uploads as SDR' incident):
    # the final file MUST be canonical tv-range HDR10 if it carries an HDR transfer, or
    # YouTube silently shows it as SDR. This catches a stream-copied or REUSED full-range
    # concat that skipped the full->tv conversion. If it's HDR but not tv-range-ready,
    # re-encode it (auto full->tv) before upload; if that still fails, ABORT + Telegram
    # rather than post an SDR-looking video.
    if reel_ffmpeg.is_hdr_source(out) and not reel_ffmpeg.is_youtube_hdr_ready(out):
        log(f"HDR GATE: {out.name} is HDR but NOT tv-range canonical (YouTube would show "
            f"SDR) — re-encoding with the full->tv fix before upload...")
        try:
            fixed = run_dir / "fullgame_hdrfix.mp4"
            reel_ffmpeg.build_longform_hdr(
                [out], fixed, encoder=str(yl.get("encoder", "nvenc")),
                bitrate=str(yl.get("bitrate", "63M")), audio_lufs=None)
            if not reel_ffmpeg.is_youtube_hdr_ready(fixed):
                raise RuntimeError("re-encode did not yield tv-range HDR10")
            out = fixed
            log("HDR GATE: fixed -> tv-range HDR10 OK.")
        except Exception as e:
            log(f"HDR GATE FAILED: {e!r} — ABORTING upload (would post as SDR).")
            try:
                from core import notify as _nt
                _nt.telegram("⚠️ Long-form YouTube upload ABORTED — the render would show as "
                             f"SDR on YouTube (HDR range not tv) and auto-fix failed. Title: {title}")
            except Exception:
                pass
            return {"kind": "youtube_longform", "published": False,
                    "skipped": "hdr_gate_failed", "error": str(e)}
    elif reel_ffmpeg.is_hdr_source(out):
        log("HDR GATE: canonical tv-range HDR10 confirmed.")

    log("Generating thumbnail variants...")
    import re as _re

    from core import ffmpeg as _ff
    slug = (_re.sub(r"[^a-z0-9]+", "-", (title or game or "video").lower()).strip("-") or "video")[:60]
    tdir = ROOT / "thumbnails" / (game or "misc") / slug
    tcfg = CONFIG.reels.get("thumbnail", {}) or {}
    pcrop = float(tcfg.get("pool_crop_bottom", 0.045))
    nvar = max(1, int(tcfg.get("variants", 3)))
    # All-RED box (MKIceAndFire) for walkthrough content — the Part N clips AND the
    # full-game concat. GOLD only for a single titled STORY-MOMENT clip (e.g. "The
    # Opening"): part-less single file.
    story = part_n is None and len(files) == 1
    box = (255, 196, 0) if story else (214, 18, 18)   # gold = story clip; red = part / full game
    txt = meta["thumbnail"]
    glogo = _game_logo(game) if game else None       # official game logo (top-left) if we have one
    gl = str(glogo) if glogo else None
    if glogo:
        log(f"Thumbnail game logo: {Path(glogo).name}")
    # Background candidates, priority: explicit --thumb-image > FRAMES FROM THE ACTUAL
    # VIDEO (relevant by construction — for Part clips + story-moment clips) > curated
    # cloud stills (full-game concat) > one tonemapped footage frame. (img, crop, sharpen)
    use_clip_bg = (part_n is not None or story) and bool(tcfg.get("clip_bg_from_video", True))
    bgs: list = []
    if thumb_image:
        bgs.append((str(thumb_image), 0.0, 0.0))
    if use_clip_bg:
        vf = _video_bg_frames(out, nvar + 2)
        if vf:
            log(f"Backgrounds from the clip's own frames ({len(vf)} candidates, relevant by construction).")
            bgs += [(str(f), 0.0, 0.5) for f in vf]
    if len(bgs) < nvar and game:
        bgs += [(pi, pcrop, 0.0) for pi in _pool_samples(game, nvar)]   # curated cloud stills
    if not bgs:                                       # fallback: one tonemapped footage frame
        ffimg = run_dir / "thumb_frame.jpg"
        _tm = ("zscale=t=linear:npl=100,tonemap=hable,"
               "zscale=t=bt709:m=bt709:p=bt709:r=tv,format=yuv420p")
        _ff.run(["-ss", f"{max(1.0, (_ff.duration(out) or 60) * 0.4):.1f}", "-i", str(out),
                 "-map", "0:v:0", "-vf", _tm, "-frames:v", "1", str(ffimg)], timeout=120)
        if ffimg.exists():
            bgs.append((str(ffimg), 0.0, 0.6))

    # PRO AUTONOMOUS THUMBNAIL (opt-in: reels.thumbnail.director.enabled) — the agents
    # scrape the exact game-accurate character, generate an AI background, auto-frame,
    # compose on the PROVEN layout + QC/fidelity. Falls back to the legacy path below on
    # any error / when disabled. See agents/thumbnail_director.py + [[thumbnail-director-pipeline]].
    _dir_thumb, _drep = None, {}
    if game and (tcfg.get("director") or {}).get("enabled"):
        try:
            _dir_thumb, _drep = _director_thumbnail(
                game, txt, gl, box, tdir / "director",
                subject=thumb_subject, dcfg=(tcfg.get("director") or {}))
            if _dir_thumb:
                _dq = _drep.get("qc", {})
                log(f"director thumbnail -> {_dir_thumb.name} (render "
                    f"{Path(_drep.get('render', '?')).name}, framing {_drep.get('framing')}, "
                    f"score {_dq.get('score')}, face {_dq.get('face_prominent')}, weapon {_dq.get('weapon_ok')})")
        except Exception as e:
            log(f"director thumbnail failed ({e!r}) — legacy fallback"); _dir_thumb = None

    # PROMINENT FOREGROUND CHARACTER (#1 CTR lever). Priority: a hand-curated hero
    # render (cleanest) > else AUTO-CUT the best subject out of the candidate stills
    # with rembg (core/cutout.py) so every game gets a hero with no manual curation.
    # Explicit CAST LINEUP (thumb_characters=['aerith','tifa']) wins — resolves each name
    # to its best render + composites them side by side; else the single-hero logic below.
    multi_chars = _resolve_characters(game, thumb_characters) if thumb_characters else []
    if multi_chars:
        log(f"Cast lineup thumbnail: {[Path(c).name for c in multi_chars]}")
    curated = _best_curated_character(game) if (game and not multi_chars) else None
    char_png = str(curated) if curated else None
    cut_idx = None    # which bg frame the auto-cut came from (so we don't reuse it as its own backdrop)
    if multi_chars:
        pass                                          # explicit lineup; skip single-hero cutout
    elif char_png:
        log(f"Curated character render: {Path(char_png).name} — compositing in the foreground.")
    elif _dir_thumb is None and bool(tcfg.get("cutout_auto", True)) and bgs:
        from core import cutout as _cut
        if _cut.available():
            cp = _cut.best_cutout([b[0] for b in bgs], run_dir / "cutout",
                                  model=str(tcfg.get("cutout_model", "u2net_human_seg")),
                                  fallback_model=str(tcfg.get("cutout_fallback_model",
                                                              "isnet-general-use")),
                                  limit=nvar + 2)
            if cp:
                char_png = str(cp)
                try: cut_idx = int(Path(cp).stem.split("_")[1])
                except Exception: cut_idx = None
                log(f"Auto-cut hero from the pool ({Path(cp).name}) — no curated render needed.")
        if not char_png:
            log("No curated render + rembg not installed (pip install -r requirements-cutout.txt) "
                "— using the subject-in-the-background look.")
    else:
        log("No character render for this game — subject-in-the-background look.")

    # Don't sit the sharp cutout on top of its own (darkened) source frame — push that
    # frame to the back of the backdrop list so it's only used if needed to fill nvar.
    bg_order = list(bgs)
    if char_png and cut_idx is not None and 0 <= cut_idx < len(bgs) and len(bgs) > 1:
        bg_order = [b for k, b in enumerate(bgs) if k != cut_idx] + [bgs[cut_idx]]
    specs: list[dict] = [
        dict(text=txt, image=img, box_fill=box, crop_bottom=cb, sharpen=sh,
             game_logo=gl, character=char_png, characters=(multi_chars or None))
        for img, cb, sh in bg_order[:nvar]] or [
        dict(text=txt, image=None, box_fill=box, game_logo=gl, character=char_png,
             characters=(multi_chars or None))]

    thumb = None
    try:
        variants = thumbnail.build_variants(tdir, specs[:nvar])
        # INSPECTOR: prefer the Claude-Haiku VISION judge (relevance + scroll-stopping)
        # when enabled + the key is funded; else the free heuristic. Publish the best.
        vcfg = bool(tcfg.get("vision_judge", False))
        vmodel = str(tcfg.get("vision_model", "claude-haiku-4-5"))
        vopenai = str(tcfg.get("vision_openai_model", "gpt-4o-mini"))
        best, how = -1.0, "heuristic"
        for i, v in enumerate(variants):
            vj = None
            if vcfg:
                from core import vision
                vj = vision.judge_thumbnail(v, topic=title, model=vmodel, openai_model=vopenai)
            if vj is not None:
                how = "vision"
                log(f"  {v.name}: vision rel={vj['relevant']:.0f}/10 ss={vj['scroll_stopping']:.0f}/10 "
                    f"-> {vj['score']} | {vj['verdict']}"
                    + (" | " + "; ".join(vj["issues"]) if vj["issues"] else ""))
                score = vj["score"]
            else:
                q = thumbnail.inspect_thumbnail(
                    v, has_character=bool(specs[i].get("character")), game_logo=gl)
                log(f"  {v.name}: heuristic {q['score']} "
                    + ("OK" if q["ok"] else "— " + "; ".join(q["issues"])))
                score = q["score"]
            if score > best:
                best, thumb = score, v
        if thumb:
            log(f"{len(variants)} variant(s) -> {tdir} (live: {thumb.name}, {how} score {best})")
    except Exception as e:
        log(f"thumbnail variants failed ({e!r}) — no custom thumbnail")
    if _dir_thumb is not None:                          # director wins when it produced one
        thumb = _dir_thumb

    result: dict[str, Any] = {
        "kind": "youtube_longform", "game": game, "title": title,
        "video": str(out), "parts": [f.name for f in files], "dry_run": dry_run}
    if dry_run:
        log(f"DRY RUN — rendered {out.name} ({out.stat().st_size / 1e9:.2f} GB); not uploading.")
        result["published"] = False
        _save(run_dir, result)
        return result

    from core import youtube
    # privacy: CLI override (--public / --privacy) wins, else the config default.
    # NOTE: publish_at forces a scheduled (private-until-then) upload that then goes
    # PUBLIC at that time, so it takes precedence over an immediate privacy choice.
    priv = str(privacy or yl.get("privacy", "private")).lower()
    log(f"Uploading to YouTube (privacy={priv}"
        f"{', scheduled ' + publish_at if publish_at else ''})...")
    api = youtube.upload_video(
        out, title=title, description=meta["description"], tags=meta["tags"],
        privacy=priv, publish_at=publish_at,
        category_id=str(yl.get("category_id", "20")),
        made_for_kids=bool(yl.get("made_for_kids", False)),
        thumbnail=str(thumb) if thumb else None,
        chunk_mb=int(yl.get("upload_chunk_mb", 512)))   # big chunks -> fast upload on fast lines
    result["published"] = True
    result["video_id"] = api.get("id")
    result["url"] = f"https://youtu.be/{api.get('id', '')}"
    log(f"Done: {result['url']}")
    _save(run_dir, result)
    return result


# ---- 4K/60 HDR YouTube Shorts track -------------------------------------------------
# LOCAL, like the long-form pillar: nvenc (RTX GPU) + multi-GB HDR footage can't run in
# CI. A tiny per-game ledger tracks which 4K clips have been used for a Short (so we
# post fresh footage first) AND a monotonic post counter (so classic<->triptych keeps
# alternating even after the pool is exhausted and clips start getting reused).

def _social_gear_cta(n: int, game: Optional[str] = None) -> str:
    """The IG/TikTok 'link in bio' CTA, but only on every Nth reel (rotates, so it's a
    light nudge rather than a CTA on every post). Returns '' when it's not this reel's turn,
    or when disabled. `n` is the track's own used-clip counter (already computed per reel).
    A game with its own product (reels.product_ctas, e.g. gta6) promotes that product instead
    of the gear page (Bryce, 2026-11-24)."""
    from core.product_cta import promo_cta
    cta = promo_cta(game, "social")
    every = int(CONFIG.reels.get("gear_cta_every", 0) or 0)
    if not cta or every <= 0:
        return ""
    return cta if (n % every == 0) else ""


def _yt_title(lead: str, tail: str, limit: int = 100) -> str:
    """'<lead><tail>' within YouTube's 100-char title limit, trimming the LEAD on a word
    boundary so the tail (game name, #Shorts, 4K tag) always survives. A plain [:100] cut
    Shorts titles mid-word — '... | Marvel's Spider-M' (user, 2026-09-30)."""
    lead = (lead or "").strip()
    tail = tail or ""
    room = limit - len(tail)
    if len(lead) > room:
        cut = lead[:max(0, room)]
        if " " in cut:
            cut = cut[:cut.rfind(" ")]
        lead = cut.rstrip(" ,.;:-—") or lead[:max(0, room)]
    return f"{lead}{tail}"[:limit]


def _short_description(caption: str, game_name: str, game_key: str) -> str:
    """YouTube Short description, laid out as three blocks:

        <caption text>

        <game full name>

        <hashtags> #Shorts

    The caption already carries its own hashtags, so we lift them onto their own bottom line
    (falling back to the game's hashtag set if the caption somehow has none) and always end
    with #Shorts."""
    import re
    tags = re.findall(r"#\w+", caption or "")
    body = re.sub(r"\s*#\w+", "", caption or "").strip()
    if not tags:
        tags = [h if h.startswith("#") else f"#{h}" for h in content._reel_hashtags({"game": game_key})]
    seen, htags = set(), []
    for h in tags + ["#Shorts"]:
        if h and h.lower() not in seen:
            seen.add(h.lower()); htags.append(h)
    parts = [body] if body else []
    # Game name on its own line — but the FILL descriptive caption already CLOSES with
    # "<Game> 💗", so only add it when the body doesn't already end with the game name
    # (otherwise it shows up twice).
    gname = (game_name or "").strip()
    last_line = body.splitlines()[-1] if body.splitlines() else ""
    if gname and gname.lower() not in last_line.lower():
        parts.append(gname)
    from core.product_cta import promo_cta
    cta = promo_cta(game_key, "link")   # our product for this game (gta6 -> gta6.bosskg.com), else the gear CTA
    if cta:
        parts.append(cta)
    parts.append(" ".join(htags))
    return "\n\n".join(p for p in parts if p).strip()


_SHORT_VID_EXTS = {".mp4", ".mov", ".mkv", ".m4v"}


def _short_ledger_path(game: str):
    from pathlib import Path
    d = ROOT / "reels" / "assets" / ".shorts_ledgers"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{game}.json"


def _short_ledger(game: str) -> dict[str, Any]:
    """Read the per-GAME Shorts ledger: {"used": [names...], "posts": N}. One ledger per
    game, at a stable location (not inside the auto-archived footage folders), shared by
    every layout (classic/triptych/fill) so freshness + rotation hold across pools."""
    try:
        d = json.loads(_short_ledger_path(game).read_text(encoding="utf-8"))
        return {"used": list(d.get("used", [])), "posts": int(d.get("posts", 0))}
    except Exception:
        return {"used": [], "posts": 0}


def _short_post_count(game: str) -> int:
    """Monotonic count of Shorts posted for this game (drives layout alternation)."""
    return _short_ledger(game)["posts"]


def _short_write_ledger(game: str, d: dict) -> None:
    try:
        _short_ledger_path(game).write_text(
            json.dumps({"used": d["used"], "posts": d["posts"]}, indent=2), encoding="utf-8")
    except Exception:
        pass


def _mark_short_used(game: str, clip_id: str) -> None:
    """Mark a clip used (freshness) AND bump the game's Short post counter."""
    d = _short_ledger(game)
    if clip_id and clip_id not in d["used"]:
        d["used"].append(clip_id)
    d["posts"] = int(d["posts"]) + 1
    _short_write_ledger(game, d)


def _pick_short_clip(dirs, game: str):
    """Fresh-first pick across an ORDERED list of pool dirs for `game`: return a clip not
    yet used for a Short, preferring earlier dirs (so long-clips win over the full-game
    fallback). When every clip has been used, reset + reuse the least-recently-used.
    Returns (path, name)."""
    from pathlib import Path
    dirs = [Path(d) for d in ([dirs] if isinstance(dirs, (str, Path)) else dirs)]
    all_clips: list = []
    for d in dirs:
        if d.exists():
            all_clips += sorted(p for p in d.iterdir()
                                if p.is_file() and p.suffix.lower() in _SHORT_VID_EXTS)
    if not all_clips:
        return None, None
    used = _short_ledger(game)["used"]
    for d in dirs:                                   # priority: earliest dir with a fresh clip
        fresh = [c for c in all_clips if c.parent == d and c.name not in used]
        if fresh:
            choice = random.choice(fresh)
            return choice, choice.name
    order = {name: i for i, name in enumerate(used)}  # all used -> least-recently-used
    choice = sorted(all_clips, key=lambda c: order.get(c.name, -1))[0]
    return choice, choice.name


def run_youtube_short(
    game: Optional[str] = None,
    clip: Optional[str] = None,
    layout: Optional[str] = None,
    privacy: Optional[str] = None,
    publish_at: Optional[str] = None,
    dry_run: bool = False,
    youtube: bool = True,     # upload the rendered 4K HDR reel to YouTube as a Short
    tiktok: bool = False,     # ALSO cross-post the SAME 4K HDR render to TikTok (PfM DRAFT)
) -> dict[str, Any]:
    """LOCAL 4K/60 HDR reel: pick a fresh 4K HDR clip from the pool, render the CLASSIC /
    TRIPTYCH / FILL HDR reel (matching the long-form's HDR10 Rec.2020 PQ + loudnorm), then
    publish. youtube=True -> upload as a YouTube Short (Data API). tiktok=True -> ALSO push
    the same HD render to TikTok as a Post-for-Me DRAFT (preserves 60fps HDR; publish
    manually in-app). Set youtube=False, tiktok=True to render a TikTok-only HD reel from
    the 4K pool. HEAVY (nvenc + multi-GB HDR) — run on your own machine, not CI."""
    from pathlib import Path

    from core import youtube as yt_api  # aliased: 'youtube' is a bool PARAM of this fn —
    # importing the module as `youtube` would shadow the param so youtube=False never

    ys = CONFIG.youtube_shorts or {}
    if not ys.get("enabled", True):
        print("[yt-short] disabled (youtube_shorts.enabled=false) — skipping.", flush=True)
        return {"kind": "youtube_short", "published": False, "skipped": "disabled"}

    game = game or str(ys.get("game", "ff7remake"))
    if not CONFIG.game_allowed(game):  # reels.games_only lock (Bryce, 2026-11-19: GTA 6 only)
        print(f"[yt-short] {game} is paused by reels.games_only — skipping.", flush=True)
        return {"kind": "youtube_short", "published": False, "skipped": "game_paused"}
    fps = int(ys.get("fps", 60))
    rw, rh = int(ys.get("width", 2160)), int(ys.get("height", 3840))
    run_dir = OUTPUT_DIR / f"{_stamp()}_youtube_short"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[yt-short] {m}", flush=True)

    # 1) layout first: classic <-> triptych <-> fill on the game's Short post counter.
    base = ROOT / str(ys.get("footage_dir", "reels/assets/footage-4k"))
    layouts = [str(x) for x in (ys.get("layouts") or ["classic", "triptych"])]
    n = _short_post_count(game)
    layout = (layout or layouts[n % len(layouts)]).lower()
    vcfg = (CONFIG.reels.get("gameplay", {}) or {}).get("vertical", {}) or {}
    # classic/triptych footage = discrete long-form shorter clips (each -> one Short),
    # with the full-game recordings as a local-only fallback (priority order in config).
    # PRIMARY 4K gameplay source = footage-4k/<game> (user pastes fresh 4K recordings here
    # for TikTok/YouTube); the 4k-hdr long-clip pool + full-games are the FALLBACK when it's
    # empty (per user 2026-07-11). _pick_short_clip prefers earlier dirs.
    fresh4k = ROOT / "reels/assets/footage-4k" / game
    clip_dirs = [fresh4k] + [ROOT / str(d) / game for d in (ys.get("clip_source_dirs")
                 or ["reels/assets/4k-hdr-long-clips", "reels/assets/longform-fullgame"])]

    # 2) fresh-first clip from the layout's pool. FILL pulls raw 4K LANDSCAPE from the
    # dedicated '<game>-vertical' folder; classic/triptych use the long-clip pool(s).
    if layout == "fill":
        vkey = f"{game}{vcfg.get('key_suffix', '-vertical')}"
        pool_dirs = [fresh4k, base / vkey]    # prefer fresh footage-4k/<game>, else the vertical pool
        if not clip:
            try:                                        # pull the fill pool back if freed
                from tools import archive_4k
                archive_4k.ensure_vertical_local(vkey)
            except Exception:
                pass
    else:
        pool_dirs = clip_dirs
        if not clip:
            try:                                        # pull the long-clip pool if freed
                from tools import archive_4k
                archive_4k.ensure_source_local(game)
            except Exception:
                pass
    if clip:
        clip_path, clip_id = Path(clip), Path(clip).name
    else:
        clip_path, clip_id = _pick_short_clip(pool_dirs, game)
    if layout == "fill" and (not clip_path or not Path(clip_path).exists()):
        log("No 4K vertical clip — falling back to the classic/long-clip pool.")
        layout, pool_dirs = "classic", clip_dirs
        clip_path, clip_id = _pick_short_clip(pool_dirs, game)
    if not clip_path or not Path(clip_path).exists():
        log(f"No 4K HDR clip available for {game} — skipping.")
        return _skip(run_dir, {"kind": "youtube_short", "game": game}, "no_media")
    log(f"Clip (fresh-first): {clip_id}")

    # Triptych: ALTERNATE the game-art files deterministically (main <-> art 1 <-> ...)
    # across successive triptychs, keyed off the post counter, per user.
    art = _game_art(game, alt=n // len(layouts)) if layout == "triptych" else None
    art_video = _game_art_footage(game, alt=n // len(layouts)) if layout == "triptych" else None
    if layout == "triptych" and not art:
        log("No game art for this game — using the classic layout this post.")
        layout = "classic"

    # DURATION (per user 2026-07-11): whole clip up to YouTube Shorts' 3-min cap (longer than
    # 3 min = a normal long-form video, not a Short).
    yt_cap = float((CONFIG.reels.get("platform_max_seconds", {}) or {}).get("youtube", 179)) or 179.0
    yt_target = (lambda d: min(d, yt_cap) if d else yt_cap)(float(ffmpeg.duration(clip_path) or 0.0))

    # 3) caption. FILL = generic GAME caption (pure footage, no on-screen hook); the
    # composited layouts review the clip for a lore-grounded hook.
    reel_path = run_dir / "short.mp4"
    gcfg = CONFIG.reels.get("gameplay", {}) or {}
    if layout == "fill":
        caption = content.relatable_fill_caption(clip_path, game)
        hook = (caption.splitlines()[0].strip() if caption else game)
        target = yt_target     # whole clip up to 3 min
        (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
        log(f"Game: {game} | FILL vertical | clip {clip_id}")
        log(f"Rendering 4K HDR FULL-BLEED vertical (full clip, <={int(target)}s)...")
        reel_ffmpeg.build_gameplay_fill(clip_path, reel_path, fps=fps, w=rw, h=rh,
                                        target_seconds=target, hdr=True)
    else:
        log("Reviewing the clip to write the on-screen hook + caption...")
        hook, caption = content.hook_and_caption_from_video(clip_path, game, taglish=False)
        clip_path = _swear_beep(clip_path, game, run_dir / "clip_bleeped.mp4", log)
        (run_dir / "caption.txt").write_text(caption, encoding="utf-8")
        target = yt_target     # whole clip up to 3 min
        log(f"Game: {game} | Layout: {layout} | Hook: {hook}")
        if layout == "triptych":
            top = _game_screenshot(game)
            log(f"Rendering 4K HDR triptych (art: {art.name}, "
                f"top: {'library' if top else 'clip-frame'}, <={int(target)}s)...")
            reel_ffmpeg.build_gameplay_triptych(
                clip_path, reel_path, hook=hook, game_art=art, game_art_video=art_video, top_image=top,
                logo=_reel_logo(), fps=fps, w=rw, h=rh, target_seconds=target,
                music=_reel_music(), anim_logo=_anim_logo(), hdr=True)
        else:
            log(f"Rendering 4K HDR classic (<={int(target)}s)...")
            reel_ffmpeg.build_gameplay(
                clip_path, reel_path, hook=hook, logo=_reel_logo(), fps=fps, w=rw, h=rh,
                foot_h=int(gcfg.get("footage_height", 1320)) * 2,
                top_band=int(gcfg.get("top_band", 360)) * 2,
                target_seconds=target, music=_reel_music(), anim_logo=_anim_logo(),
                game_logo=_game_logo(game), hdr=True)
    actual = ffmpeg.duration(reel_path) or target
    log(f"Rendered ({layout}) -> {reel_path} ({actual:.0f}s)")

    # 5) upload as a Short via the YouTube Data API (#Shorts in title + description).
    gname = (CONFIG.reels.get("game_names", {}) or {}).get(game, "") or game
    title = _yt_title(hook, f" - {gname.upper()} [4K HDR] #Shorts")
    desc = _short_description(caption, gname, game)
    result: dict[str, Any] = {
        "kind": "youtube_short", "game": game, "clip_id": clip_id, "layout": layout,
        "hook": hook, "caption": caption, "target_seconds": target,
        "actual_seconds": round(actual, 1), "reel_path": str(reel_path), "dry_run": dry_run}
    if dry_run:
        log("DRY RUN — skipping upload.")
        result["published"] = False
        _save(run_dir, result)
        return result

    # GAME-AWARE tags (don't tag e.g. SM2 with the static FF7 tag list). Derive from the
    # game's own hashtags (minus '#') + a generic gaming base; fall back to config tags.
    ghash = [str(h).lstrip("#") for h in
             (CONFIG.reels.get("game_hashtags", {}) or {}).get(game, []) if str(h).strip()]
    generic = ["gaming", "4K", "HDR", "60fps", "PS5"]
    if ghash:
        seen, yt_tags = set(), []
        for t in ghash + generic:
            if t.lower() not in seen:
                seen.add(t.lower()); yt_tags.append(t)
    else:
        yt_tags = [str(t) for t in (ys.get("tags") or [])]

    published_any = False
    if youtube:
        priv = str(privacy or ys.get("privacy", "public")).lower()
        log(f"Uploading Short via the YouTube Data API (privacy={priv}"
            f"{', scheduled ' + publish_at if publish_at else ''})...")
        api = yt_api.upload_video(
            str(reel_path), title=title, description=desc, tags=yt_tags,
            privacy=priv, publish_at=publish_at,
            category_id=str(ys.get("category_id", "20")),
            made_for_kids=bool(ys.get("made_for_kids", False)))
        vid = api.get("id", "")
        result["published"] = bool(vid)
        result["video_id"] = vid
        result["url"] = f"https://youtu.be/{vid}" if vid else ""
        log(f"Done ({layout}): {result['url']}")
        published_any = published_any or bool(vid)

        # File the Short into its game's YouTube playlist — the bosskg.com Games section
        # files videos by playlist membership, so this makes the Short appear on its game
        # page automatically (best-effort: never blocks the post). See [[site-video-game-filing]].
        pl = ((CONFIG.reels.get("youtube", {}) or {}).get("playlists", {}) or {}).get(game)
        if vid and pl:
            log(f"Adding to {game} playlist...")
            result["playlisted"] = yt_api.add_to_playlist(vid, pl)

    if tiktok:
        # Cross-post the SAME 4K HDR render to TikTok via Post for Me (DRAFT — you publish
        # manually in-app; PfM preserves the 60fps HDR). TikTok caption = the reel caption
        # + the TikTok extra hashtags (e.g. #gaming). See [[tiktok-direct-integration]].
        tt_caption = caption
        extra = [str(h).strip() for h in (CONFIG.reels.get("tiktok", {}) or {}).get("extra_hashtags", []) or []]
        add = [(h if h.startswith("#") else "#" + h) for h in extra
               if h and h.lower().lstrip("#") not in caption.lower()]
        if add:
            tt_caption = f"{caption.rstrip()} {' '.join(add)}".strip()
        log("Cross-posting to TikTok via Post for Me (DRAFT — publish manually in-app)...")
        tt = publisher.run_tiktok_draft(tt_caption, reel_path.read_bytes())
        result["tiktok_result"] = tt
        result["published"] = bool(result.get("published")) or bool(tt)
        published_any = published_any or bool(tt)

    if published_any and not clip:           # advance the ledger for a real pool pick
        _mark_short_used(game, clip_id)       # one game ledger: freshness + rotation counter
    _save(run_dir, result)
    return result


def run_threads_image(
    dry_run: bool = False,
    scheduled_at: Optional[str] = None,
) -> dict[str, Any]:
    """Threads IMAGE post: research the hottest sport -> design a KG graphic on
    YOUR sports photo/footage -> publish to Threads (image + caption). Skips if
    you have no sports media for the topic (the text track still covers it)."""
    if not (CONFIG.threads_posts or {}).get("enabled", True):
        print("[threads-image] Threads posting paused (threads_posts.enabled=false) — skipping.",
              flush=True)
        return {"kind": "threads_image", "published": False, "skipped": "disabled"}
    run_dir = OUTPUT_DIR / f"{_stamp()}_threadsimg"
    run_dir.mkdir(parents=True, exist_ok=True)
    log = lambda m: print(f"[threads-image] {m}", flush=True)

    brief: dict[str, Any] = {}
    text = ""
    passed = False
    for attempt in range(2):
        if attempt:
            log("Regenerating after fact-check fail...")
        log("Researching the hottest sport...")
        brief = threads_research.run(["sports"])
        (run_dir / "brief.json").write_text(
            json.dumps(brief, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        log(f"Topic: {brief.get('title')}")
        text = threads_writer.run(brief)
        (run_dir / "threads.txt").write_text(text, encoding="utf-8")
        if _factcheck_ok(text, brief, "claude", log):
            passed = True
            break

    result: dict[str, Any] = {
        "post_type": "threads_image", "brief": brief, "text": text, "dry_run": dry_run,
    }
    if not passed:
        log("Fact-check failed twice — skipping.")
        result["published"] = False
        result["skipped"] = "factcheck_failed"
        _save(run_dir, result)
        return result

    log("Designing image from your sports media...")
    img = media.design(brief, run_dir / "image.png", work_dir=run_dir)
    if not img:
        log("No sports photo/footage for this topic — skipping (text track covers it).")
        result["published"] = False
        result["skipped"] = "no_media"
        _save(run_dir, result)
        return result

    if dry_run:
        log("DRY RUN — skipping publish.")
        result["published"] = False
    else:
        log("Publishing image post to Threads...")
        api_result = publisher.run(
            caption=text, image_bytes=img,
            platform_keys=["threads"], scheduled_at=scheduled_at,
        )
        result["published"] = True
        result["postforme_result"] = api_result
        log(f"Published. Post id: {api_result.get('id', '(see result.json)')}")

    _save(run_dir, result)
    return result
