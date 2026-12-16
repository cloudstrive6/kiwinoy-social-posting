"""Trend Scout + Analyst — the front of the KG Facebook trend-jacking pipeline.

scout() gathers candidate GAMING topics from API-legal, reachable sources:
  - gaming news RSS (leading indicators: news breaks BEFORE a trend peaks)
  - YouTube trending gaming (chart=mostPopular, our Data API)
  - Google Trends daily RSS (mainstream breakouts)
Facebook/CrowdTangle has had NO public read API since Aug 2024, and Reddit needs
OAuth — both skipped. These leading indicators surface gaming trends EARLIER than
Facebook itself would show them, which is the point (catch the rise, not the peak).

analyze() asks an LLM to RANK the candidates: is each one RISING / pre-peak (not
already past its peak), how relevant is it to a gaming audience (lean to the KG
franchises), and how postable is it — returning the top topics each with a concrete
post ANGLE. A caller can dedupe against already-posted trends via `exclude`.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional


def _age_days(pub: str):
    """Age of an article in days from its RSS pubDate / Atom published, or None if we
    can't parse it. Used to drop STALE 'news' (a week-old story isn't news)."""
    if not pub:
        return None
    dt = None
    try:
        dt = parsedate_to_datetime(pub)                       # RFC-822 (RSS pubDate)
    except Exception:
        try:
            dt = datetime.fromisoformat(pub.replace("Z", "+00:00"))   # ISO-8601 (Atom)
        except Exception:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0

_UA = {"User-Agent": "Mozilla/5.0 (compatible; KiwinoyGamerTrends/1.0)"}

# Gaming news RSS — leading indicators (announcements/patches/drama fire pre-peak).
_NEWS_FEEDS = {
    "IGN": "https://feeds.feedburner.com/ign/games-all",
    "GameSpot": "https://www.gamespot.com/feeds/mashup/",
    "Eurogamer": "https://www.eurogamer.net/feed",
    "PCGamer": "https://www.pcgamer.com/rss/",
    "Polygon": "https://www.polygon.com/rss/index.xml",
    "PushSquare": "https://www.pushsquare.com/feeds/latest",
    "VG247": "https://www.vg247.com/feed",
}
_GTRENDS_RSS = "https://trends.google.com/trending/rss?geo={geo}"

# Entertainment RSS with DIRECT publisher links (real og:image stills, unlike Google-News
# redirect links) + heavy MCU coverage. Filtered to Marvel by keyword so non-Marvel
# movie/TV items don't crowd the beat.
_MARVEL_FEEDS = {
    "ScreenRant": "https://screenrant.com/feed/",
    "Collider": "https://collider.com/feed/",
    "CBR": "https://www.cbr.com/feed/",
    "ComicBook": "https://comicbook.com/feed/",
    # Added 2026-11-20: ScreenRant, Collider and CBR's main feeds now carry only their latest
    # 10 stories of any kind, so Marvel ones rarely appear and almost every MCU pick came in as
    # a Google-News link, whose og:image is the Google-News logo. These two are Marvel-dense
    # with direct links and real stills.
    "TheDirect": "https://thedirect.com/rss",
    "CBR-Marvel": "https://www.cbr.com/feed/tag/marvel/",
}
_MARVEL_KW = (
    "marvel", "mcu", "avengers", "spider-man", "spiderman", "spider man", "wolverine",
    "x-men", "x-force", "deadpool", "fantastic four", "thunderbolts", "daredevil", "loki",
    "doomsday", "kang", "mutant", "insomniac", "venom", "symbiote", "doctor doom", "doom",
    "captain america", "iron man", "thor", "hulk", "black panther", "blade", "fantastic 4",
    "miles morales", "peter parker", "secret wars", "vision", "wandavision", "visionquest", "ironheart",
)
# Whole words only (review 2026-11-20): substring matching let "author" pass as "thor" and
# "television" as "vision", so DC stories from The Direct slipped through.
_MARVEL_RE = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in _MARVEL_KW) + r")\b", re.I)


def _ssl():
    try:
        import truststore
        truststore.inject_into_ssl()
    except Exception:
        pass


def _feed_titles(xml, limit: int) -> list[dict]:
    """Parse RSS/Atom titles + links + pubDate from a feed body (stdlib only). Pass the raw
    BYTES so the XML's own encoding declaration is used (2026-11-20 mojibake fix)."""
    out: list[dict] = []
    try:
        root = ET.fromstring(xml)
    except Exception:
        return out
    items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for it in items[:limit]:
        def _t(tag):
            # NB: `it.find(a) or it.find(b)` is BROKEN in ElementTree — a childless
            # element (e.g. a text-only <title>) is falsy, so `or` wrongly falls
            # through. Use explicit `is None` checks.
            e = it.find(tag)
            if e is None:
                e = it.find("{http://www.w3.org/2005/Atom}" + tag)
            return (e.text or "").strip() if e is not None and e.text else ""
        title = _t("title")
        if not title:
            continue
        link_e = it.find("link")
        link = ""
        if link_e is not None:
            link = (link_e.text or "").strip() or link_e.get("href", "")   # RSS text vs Atom href
        dc = it.find("{http://purl.org/dc/elements/1.1/}date")      # The Direct dates items only here
        pub = _t("pubDate") or _t("published") or ((dc.text or "").strip() if dc is not None else "")
        out.append({"title": title, "pub": pub, "link": link})
    return out


def priority() -> Optional[dict]:
    """The dated PRIORITY beat (config trends.priority), or None once its `until` NZ date has
    passed or none is set. Bryce, 2026-11-20: GTA 6 news first for 7 days."""
    try:
        from core.config import CONFIG
        from datetime import date
        from zoneinfo import ZoneInfo
        cfg = dict((CONFIG.raw().get("trends", {}) or {}).get("priority") or {})
        until = str(cfg.get("until") or "").strip()
        try:
            end = date.fromisoformat(until) if until else None
        except Exception:
            end = None
            if cfg.get("only"):                    # a LOCK fails closed (review 2026-12-17)
                print(f"[trends] topic lock has an unreadable `until` ({until!r}); the lock "
                      "STAYS ON until config trends.priority is fixed.", flush=True)
                return cfg
        if end is None or datetime.now(ZoneInfo("Pacific/Auckland")).date() > end:
            return None
        return cfg
    except Exception as e:
        print(f"[trends] priority beat unreadable ({e!r}); running without it.", flush=True)
        return None


def priority_re():
    """Whole-word regex for the priority beat's keywords, or None."""
    p = priority()
    kws = [str(k) for k in ((p or {}).get("keywords") or []) if str(k).strip()]
    if not kws:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(k) for k in kws) + r")\b", re.I)


def priority_brief() -> str:
    """Checked facts for the priority beat (its facts_file), so the gates know e.g. that GTA 6
    is already out (released after the model's training data)."""
    p = priority()
    if not p:
        return ""
    # Its own heading: inside the 'already public' block these read as a ban list and could
    # block real launch-week news (review 2026-11-20).
    lines = [f"CONFIRMED CURRENT BACKGROUND on {p.get('name', 'the priority topic')} (so you know it is "
             "out now; NOT a ban list: new developments such as sales, player counts, records, "
             "patches, updates and announcements ARE news, but restating these facts is not):"]
    f = str(p.get("facts_file") or "").strip()
    if not f:
        return ""                                  # no checked facts: say nothing (2026-12-17)
    if f:
        try:
            import json
            from core.config import ROOT
            for x in json.loads((ROOT / f).read_text(encoding="utf-8")).get("facts", []):
                if x.get("fact"):
                    lines.append(f"- {x['fact']}")
        except Exception:
            pass
    return "\n".join(lines)


_TRAILER_RE = re.compile(r"\b(?:trailers?|teasers?|tv[\s-]+spots?|sneak[\s-]+peeks?)\b", re.I)


def topic_lock() -> Optional[dict]:
    """The priority beat when it is a LOCK (config trends.priority.only: true), else None.
    Bryce, 2026-12-17: Avengers: Doomsday only for 5 days, latest news only, nothing 2 days
    old or older, no trailers. A lock REPLACES the beat instead of sitting on top of it."""
    p = priority()
    return p if p and p.get("only") else None


def lock_max_age(p: Optional[dict] = None) -> float:
    """Oldest a story may be under the lock, in days (default 2). A bad value means 2."""
    p = p if p is not None else (topic_lock() or {})
    try:
        v = float(p.get("max_age_days", 2))
        return v if 0 < v <= 30 else 2.0           # also refuses nan and inf
    except Exception:
        return 2.0


def lock_problem(title: str, age_days, topic: str = "", angle: str = "",
                 p: Optional[dict] = None) -> str:
    """Why a story may NOT be posted under the topic lock, or '' when it may (also '' when no
    lock is on). Code check, so a prompt slip can never post an old or off-topic story:
    the source headline must name the locked topic, its publish date must be known and
    under the limit, and (no_trailers) nothing in it may be about a trailer."""
    p = p if p is not None else topic_lock()
    if not p:
        return ""
    kws = [str(k) for k in (p.get("keywords") or []) if str(k).strip()]
    if kws:
        kre = re.compile(r"\b(?:" + "|".join(re.escape(k) for k in kws) + r")\b", re.I)
        if not kre.search(title or ""):
            return "source headline does not name the locked topic"
    bad = [str(k) for k in (p.get("exclude") or []) if str(k).strip()]
    if bad and re.search(r"\b(?:" + "|".join(re.escape(k) for k in bad) + r")\b", title or "", re.I):
        return "source headline is about a different Doomsday"
    lim = lock_max_age(p)
    if not isinstance(age_days, (int, float)) or age_days != age_days:
        return "publish date unknown"
    if age_days >= lim:
        return f"published {age_days:g} days ago (limit: under {lim:g})"
    if age_days < -0.25:
        return "publish date is in the future"
    if p.get("no_trailers"):
        for part in (title, topic, angle):
            if _TRAILER_RE.search(part or ""):
                return "about a trailer"
    return ""


_SPOILER_RE = re.compile(
    r"\b(?:(?<!no )spoilers?(?!-free| free)|dies|died|deaths?|killed|kills|slain|perish\w*|"
    r"sacrific\w+|resurrect\w*|unmask\w*|survives?|cameos?|"
    r"(?:post|mid|end)[\s-]*credits?|(?<!-)ending(?! credits)|twist|final\s+(?:scene|battle)|"
    r"surprise\s+(?:appearance|return|character)s?|secret\s+(?:role|character)|"
    r"returns?\s+as|revealed\s+(?:as|to\s+be)|who\s+(?:dies|survives|returns))\b", re.I)


def spoiler_line(pick: dict, caption: str = "") -> str:
    """The spoiler warning that must open this post's caption, or '' (Bryce, 2026-12-17:
    "Spoilers are fine, just include a disclaimer / warning at the start of the caption").
    Only while a topic lock sets `spoiler_warning`. Warn when the picker flagged the story
    as a spoiler OR the topic, angle or caption uses a plot-reveal word (code backstop, so a
    missed flag still gets the warning)."""
    lk = topic_lock()
    warn = str((lk or {}).get("spoiler_warning") or "").strip()
    if not warn:
        return ""
    flag = pick.get("spoiler")
    flagged = flag is True or str(flag).strip().lower() in ("true", "yes", "1")
    text = " ".join(str(x or "") for x in (pick.get("topic"), pick.get("angle"), caption))
    if (caption or "").lstrip().startswith(warn):
        return ""                                  # already there: never twice
    return warn if flagged or _SPOILER_RE.search(text) else ""


def page_beat() -> str:
    """One line on what the page covers, for the writer and gate prompts."""
    lk = topic_lock()
    if lk:
        return f"{lk.get('name', 'the locked topic')} news only (until {lk.get('until')})"
    base = "the Marvel Cinematic Universe and Insomniac's Marvel games"
    p = priority()
    return f"{base}, plus (top priority right now) {p.get('name', 'the priority topic')} news" if p else base


def _news_queries() -> list[str]:
    try:
        from core.config import CONFIG
        return list((CONFIG.raw().get("trends", {}) or {}).get("news_queries", []) or [])
    except Exception:
        return []


def scout(*, news_per_feed: int = 8, yt_max: int = 15, geo: str = "US") -> list[dict]:
    """Return candidate topics as [{title, source, kind}] from all reachable sources.
    Fail-OPEN per source: one unreachable feed never sinks the scan. When the page has a
    focused beat (config trends.news_queries), those on-topic Google-News searches lead and
    the broad mainstream sources (YouTube trending, Google Trends) are skipped as noise."""
    _ssl()
    from urllib.parse import quote_plus
    import requests
    cands: list[dict] = []
    queries = _news_queries()
    _pri = priority()
    _pri_re = priority_re()
    _lock = topic_lock()
    if _lock:                                   # lock: ONLY its searches, last N days (2026-12-17)
        _days = max(1, int(lock_max_age(_lock) + 0.999))
        queries = [f"{q} when:{_days}d" for q in (str(x) for x in (_lock.get("queries") or []))]
    elif _pri:                                  # priority searches first (2026-11-20)
        queries = [str(q) for q in (_pri.get("queries") or [])] + queries

    # 1) Marvel entertainment feeds FIRST — DIRECT publisher links = real og:image stills
    #    for the news card. Filtered to Marvel so the beat stays dense.
    for name, url in _MARVEL_FEEDS.items():
        try:
            r = requests.get(url, headers=_UA, timeout=15)
            for it in _feed_titles(r.content, 25):
                if _MARVEL_RE.search(it["title"]) or (_pri_re and _pri_re.search(it["title"])):
                    cands.append({"title": it["title"], "source": f"news:{name}",
                                  "kind": "news", "link": it.get("link", ""),
                                  "pub": it.get("pub", "")})
        except Exception:
            continue

    # 2) FOCUSED Google-News RSS searches (great topic discovery; the card falls back to a
    #    web-image search when a google-news redirect link yields no usable hero image).
    for q in queries:
        try:
            url = ("https://news.google.com/rss/search?q=" + quote_plus(q)
                   + "&hl=en-US&gl=US&ceid=US:en")
            r = requests.get(url, headers=_UA, timeout=15)
            for it in _feed_titles(r.content, 40 if _lock else 5):   # lock: the feed is not date-sorted
                cands.append({"title": it["title"], "source": "gnews",
                              "kind": "news", "link": it.get("link", ""),
                              "pub": it.get("pub", "")})
        except Exception:
            continue

    # 3) gaming news RSS (covers Insomniac/Marvel game news too; analyst filters to beat)
    for name, url in ({} if _lock else _NEWS_FEEDS).items():   # lock: gaming feeds are off-topic
        try:
            r = requests.get(url, headers=_UA, timeout=15)
            for it in _feed_titles(r.content, news_per_feed):
                cands.append({"title": it["title"], "source": f"news:{name}",
                              "kind": "news", "link": it.get("link", ""),
                              "pub": it.get("pub", "")})
        except Exception:
            continue

    # 4) broad sources — only when NO focused beat is set (else they're pure noise)
    if not queries:
        try:
            from core import youtube
            res = youtube._service().videos().list(
                part="snippet,statistics", chart="mostPopular", videoCategoryId="20",
                regionCode=geo, maxResults=yt_max).execute()
            for it in res.get("items", []):
                sn = it.get("snippet", {})
                cands.append({"title": sn.get("title", ""), "source": "youtube:trending",
                              "kind": "video", "channel": sn.get("channelTitle", "")})
        except Exception:
            pass
        try:
            r = requests.get(_GTRENDS_RSS.format(geo=geo), headers=_UA, timeout=15)
            for it in _feed_titles(r.content, 25):
                cands.append({"title": it["title"], "source": "gtrends:daily", "kind": "trend"})
        except Exception:
            pass

    # FRESHNESS GUARDRAIL: a week-old story isn't "news". Stamp each candidate's age and
    # DROP news we can date as older than trends.max_age_days (default 7). Undatable items
    # are kept (the analyst still judges recency) so we never silently lose everything.
    try:
        from core.config import CONFIG
        max_age = float((CONFIG.raw().get("trends", {}) or {}).get("max_age_days", 7) or 7)
    except Exception:
        max_age = 7.0
    fresh: list[dict] = []
    _locked_out: dict = {}
    for c in cands:
        age = _age_days(c.get("pub", ""))
        c["age_days"] = None if age is None else round(age, 2 if _lock else 1)
        if _lock:                                             # lock: strict, undated is refused too
            why = lock_problem(c.get("title", ""), age, p=_lock)
            if why:
                key = why.split(" (")[0].split(" ago")[0]
                key = "too old" if key.startswith("published") else key
                _locked_out[key] = _locked_out.get(key, 0) + 1
                continue
        elif age is not None and age > max_age:
            continue                                          # too old to post as news
        fresh.append(c)
    if _lock:
        print(f"[trends] topic lock {_lock.get('name')!r} until {_lock.get('until')}: "
              f"{len(fresh)} of {len(cands)} candidates kept; refused: {_locked_out or 'none'}.",
              flush=True)

    # de-dup near-identical titles (keep the FRESHEST when the same story repeats)
    fresh.sort(key=lambda c: (c.get("age_days") is None, c.get("age_days") or 0.0))
    seen, uniq = set(), []
    for c in fresh:
        k = re.sub(r"[^a-z0-9 ]", "", c["title"].lower()).strip()
        if k and k not in seen:
            seen.add(k)
            uniq.append(c)
    return uniq


def _history_brief() -> str:
    try:
        from core.marvel_history import history_brief
        return history_brief()
    except Exception:
        return ""


def analyze(candidates: list[dict], *, games: Optional[list[str]] = None,
            exclude: Optional[list[str]] = None, top_n: int = 5,
            focus: str = "", posted_log: str = "", history: str = "") -> list[dict]:
    """LLM Trend ANALYST: rank the candidates for the KG Facebook page, filtered to the
    page's BEAT (config trends.focus — currently MCU + Insomniac's Marvel games). Prefers
    RISING / pre-peak topics with high relevance + postability; returns the top_n each with
    {topic, why_rising, stage, relevance, angle, game, source_index}.

    Awareness inputs (all optional):
      - `exclude`     — posted topic KEYS (hard de-dup fallback).
      - `posted_log`  — readable digest of what we've ALREADY posted (newest first).
      - `history`     — established Marvel facts + when they became public; a topic that just
                        restates one of these is NOT news even if a fresh article ran today.
                        Defaults to core.marvel_history.history_brief() when not passed.

    Returns [] on parser failure (fail-safe). Returning FEWER than top_n (or none) is fine."""
    from agents.content import _text, extract_json
    if not candidates:
        return []
    games = games or []
    if not focus:
        try:
            from core.config import CONFIG
            focus = str((CONFIG.raw().get("trends", {}) or {}).get("focus", "")).strip()
        except Exception:
            focus = ""
    if not history:
        history = _history_brief()
    def _age_tag(c):
        a = c.get("age_days")
        return f"[{a:g}d ago]" if isinstance(a, (int, float)) else "[age?]"
    listing = "\n".join(
        f"{i+1}. {_age_tag(c)} [{c.get('source','?')}] {c.get('title','')}"
        for i, c in enumerate(candidates[:80]))
    # Prefer the readable posted-log; fall back to the bare key list.
    if posted_log:
        excl = ("\n\nWE ALREADY POSTED THESE (newest first) — do NOT pick any of them, a "
                "close variant, or the SAME ANGLE with slightly newer numbers (e.g. a third "
                "'sales trail Spider-Man' story) unless it adds a big new official milestone:"
                f"\n{posted_log}")
    elif exclude:
        excl = "\n\nALREADY POSTED (do NOT pick these or close variants): " + "; ".join(exclude[:40])
    else:
        excl = ""
    known = ("\n\nALREADY ESTABLISHED / PUBLIC KNOWLEDGE — do NOT post any of these as if it's "
             "news; they've been public since the dates shown. Only a GENUINELY NEW development "
             f"on the topic is postable:\n{history}") if history else ""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    pri = priority()
    lock = topic_lock()
    lock_rule = ""
    if lock:
        lim = lock_max_age(lock)
        hrs = int(round(lim * 24))
        focus = (f"UNTIL {lock.get('until')} THIS PAGE POSTS ONLY ABOUT {lock.get('name')}: "
                 f"{' '.join(str(lock.get('topic', '')).split())} Every pick must be about it. "
                 "Any other Marvel, MCU or gaming story is OFF-BEAT for now, however strong.")
        lock_rule = (
            f"- TOPIC LOCK (overrides every softer rule above): only the LATEST {lock.get('name')} "
            f"news. The article must be under {lim:g} days old AND the thing it reports must "
            f"itself have happened or been revealed in the last {hrs} hours. A fresh article "
            f"about something from {lim:g} or more days ago is OLD: skip it. Order picks "
            "newest development first."
            + (" NO TRAILERS: never pick a trailer, teaser or TV spot story, a trailer "
               "breakdown, or 'what fans spotted in the trailer'." if lock.get("no_trailers") else "")
            + " If nothing qualifies, return an empty list; never fill the list.\n")
        if str(lock.get("spoiler_warning") or "").strip():
            lock_rule += (
                "- SPOILERS are allowed, but FLAG them: add \"spoiler\": true to a pick when the "
                "story reveals anything a fan who has not seen the film would not want to know "
                "(who dies or survives, cameos and surprise characters, twists, the ending, "
                "mid- or post-credits scenes), else \"spoiler\": false. Box office, review "
                "scores and interviews with no plot detail are not spoilers.\n")
    elif pri:
        focus = (f"{focus} ALSO ON-BEAT, AND TOP PRIORITY until {pri.get('until')}: "
                 f"{' '.join(str(pri.get('topic', '')).split())} Rank every strong, genuinely new "
                 f"{pri.get('name')} story ABOVE every Marvel story; use Marvel picks only to fill "
                 f"the list after the {pri.get('name')} ones.")
        pb = priority_brief()
        if pb and pb not in history:
            history = (history + "\n" + pb).strip()
    beat = (f"THIS PAGE'S BEAT — pick ONLY topics that clearly fit it: {focus}\n\n"
            if focus else "")
    gline = (f"Our own Insomniac Marvel games are: {', '.join(games)}. " if games else "")
    prompt = (
        "You are a TREND ANALYST for a Marvel-focused fan Facebook page (KiwinoyGamer). "
        f"TODAY is {today}. Each candidate is tagged with how many days ago it was published "
        f"[Nd ago].\n\n{beat}{gline}Below are candidate topics scraped from news feeds. Pick "
        f"the BEST {top_n} ON-BEAT topics to post about RIGHT NOW to maximize reach.\n\n"
        "Judge each on:\n"
        "- FRESHNESS (HARD RULE): this is a NEWS page. Posting stale news makes us look late "
        "and hurts the page. REJECT anything that isn't genuinely current — if it broke more "
        "than ~7 days ago, or the underlying event/release already happened a while back and "
        "is no longer being actively discussed, SKIP it even if it's on-beat. Strongly prefer "
        "the last 48-72 hours. Do NOT phrase an old update as if it just happened.\n"
        "- OLD FACT IN A FRESH ARTICLE (CRITICAL): news sites constantly publish roundups, "
        "explainers and 'everything we know' pieces that RESTATE facts which have been public "
        "for months or years. Judge the underlying DEVELOPMENT, not the article's publish "
        "date. If the core fact is already in the ESTABLISHED list below, or is general "
        "knowledge you've long known (e.g. a casting or release date announced long ago), it "
        "is NOT news — SKIP it. Only a NEW twist on the topic (new trailer, new plot detail, "
        "a change/delay, a just-released product) counts.\n"
        "- FIT: does it clearly belong to the page's beat above? If NOT, DISCARD it — never "
        "pick an off-beat topic just to fill the list. Returning fewer (or zero) is correct.\n"
        "- STAGE: is it RISING / about-to-explode (BEST), already PEAKING (ok, but late), "
        "or DECLINING (skip)? Prefer fresh trailers, casting, release dates, new "
        "releases/DLC/updates, sales milestones, and building hype over old news.\n"
        "- POSTABILITY: can we make an ACCURATE, engaging, non-controversial FB post + image "
        "about it? Skip pure politics, tragedies, adult, leaks/legally risky, or rumors you "
        "can't state accurately.\n"
        f"{lock_rule}\n"
        f"CANDIDATES:\n{listing}{excl}{known}\n\n"
        'Return ONLY JSON: {"picks":[{"topic":"short clear topic","why_rising":"1 line",'
        '"stage":"rising|peaking|declining","relevance":1-10,"angle":"the specific post '
        'angle/hook for KG","game":"the MCU property, Insomniac game or other game named on the beat (or \'MCU\')",'
        '"source_index":the CANDIDATE NUMBER (integer) this pick is based on'
        + (',"spoiler":true|false' if lock_rule and "SPOILERS" in lock_rule else "") +
        '}]}. Order picks '
        "best-first; include only ON-BEAT, genuinely-new rising/peaking ones.")
    try:
        d = extract_json(_text(prompt, timeout=300))   # 300: the GTA 6 facts made the prompt longer (2026-11-20)
        picks = d.get("picks", []) if isinstance(d, dict) else []
        picks = [p for p in picks if isinstance(p, dict) and p.get("topic")]
        if lock:                                   # code check on every pick (2026-12-17)
            kept = []
            for p in picks:
                try:
                    si = int(p.get("source_index", 0))
                except Exception:
                    si = 0
                if not 1 <= si <= min(len(candidates), 80):
                    why = "no source article"
                else:
                    c = candidates[si - 1]
                    why = lock_problem(c.get("title", ""), c.get("age_days"),
                                       str(p.get("topic", "")), str(p.get("angle", "")), p=lock)
                if why:
                    print(f"[trends] topic lock refused pick {p.get('topic')!r}: {why}.", flush=True)
                else:
                    kept.append(p)
            picks = kept
        return picks[:top_n]
    except Exception as e:
        print(f"[trends] analyst failed ({e!r}).", flush=True)
        return []


def _lock_gate_line() -> str:
    """Extra rule for the novelty gate while a topic lock is on."""
    lk = topic_lock()
    if not lk:
        return ""
    hrs = int(round(lock_max_age(lk) * 24))
    return (f"STRICTER RULE until {lk.get('until')}: answer new=false unless this is about "
            f"{lk.get('name')} AND the development itself happened or was revealed in the last "
            f"{hrs} hours"
            + (", and answer new=false for any trailer, teaser or TV spot story"
               if lk.get("no_trailers") else "") + ".\n")


def novelty_check(topic: str, angle: str = "", history: str = "", posted_log: str = "") -> dict:
    """Dedicated 'is this actually NEW?' gate, run before an autopost/draft goes out.

    Catches the case the age filter can't: a genuinely-recent article that merely RESTATES
    a long-known fact (e.g. "RDJ revealed as Doctor Doom" in 2026 — public since July 2024).
    Returns {"new": bool, "known_since": str, "reason": str}. FAILS OPEN (new=True) on any
    parser/LLM error so a flaky call never silently blocks the whole pipeline."""
    from agents.content import _text, extract_json
    if not history:
        history = _history_brief()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    prompt = (
        f"TODAY is {today}. You are a gate that stops a Marvel and gaming news page from posting OLD news "
        "as if it just happened.\n\n"
        f"FACTS ALREADY PUBLIC (since the dates shown):\n{history or '(none provided)'}\n\n"
        + (f"WE ALREADY POSTED (newest first):\n{posted_log}\n\n" if posted_log else "")
        + f"PROPOSED POST TOPIC: {topic}\n"
        f"ANGLE: {angle or '(none)'}\n\n"
        "Decide whether this topic is a GENUINELY NEW development (a new trailer/footage, a "
        "newly announced casting, a new/changed release date, a delay, a just-released "
        "product) OR a RESTATEMENT of something already publicly known for weeks, months or "
        "years — whether it's in the list above or is general knowledge from your own training. "
        "If it merely re-reports a long-known casting, plot point or date, it is NOT new. "
        "It is also NOT new if we already posted the same story or angle (see the posted "
        "list), even with slightly updated numbers, unless there is a big new official "
        "milestone. Your training data may be older than TODAY: trust the facts list over "
        "your own memory about what has or has not released. When "
        "genuinely unsure and it smells like an old, oft-repeated fact, treat it as OLD.\n"
        + _lock_gate_line() +
        'Return ONLY JSON: {"new": true|false, "known_since": "YYYY-MM or date or empty", '
        '"reason": "one short line"}.')
    try:
        d = extract_json(_text(prompt, timeout=90))
        if isinstance(d, dict) and "new" in d:
            return {"new": bool(d.get("new")), "known_since": str(d.get("known_since", "")),
                    "reason": str(d.get("reason", ""))}
    except Exception as e:
        print(f"[trends] novelty_check failed ({e!r}) — allowing.", flush=True)
    return {"new": True, "known_since": "", "reason": "novelty check unavailable"}
