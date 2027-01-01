#!/usr/bin/env python3
"""Daily visual YouTube Analytics report generator & emailer (GitHub Actions + local friendly).

Reads the 4 channel OAuth tokens from base64-encoded environment variables:
  - YT_TOKEN_ND_EXPLAINS
  - YT_TOKEN_SOULBOUND_STUDIO
  - YT_TOKEN_RENUS_DIVINE_DIARY
  - YT_TOKEN_SIMPLY_EXPLAINED_3D

Optional:
  - GEMINI_API_KEY (enables 2 ready-to-paste title rewrites for 48h stalled videos)

And emails a clean HTML report via Gmail SMTP using:
  - SMTP_USERNAME
  - SMTP_PASSWORD (16-char Gmail App Password)
  - NOTIFY_EMAIL_TO (recipient email address)
"""
import argparse
import base64
import datetime as dt
import html
import json
import os
import pickle
import re
import smtplib
import sys
import urllib.error
import urllib.parse
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "state"
STATE_PATH = STATE_DIR / "yt_daily_report_state.json"
HTML_OUT_PATH = STATE_DIR / "yt_daily_report_latest.html"

CHANNELS = [
    ("ND Explains", "YT_TOKEN_ND_EXPLAINS"),
    ("Soulbound Studio", "YT_TOKEN_SOULBOUND_STUDIO"),
    ("Renu's Divine Diary", "YT_TOKEN_RENUS_DIVINE_DIARY"),
    ("Simply Explained 3D", "YT_TOKEN_SIMPLY_EXPLAINED_3D"),
]

CHANNEL_TITLE_RULES = {
    "ND Explains": "Punchy English curiosity-gap YouTube title (45–65 chars), zero clickbait fluff.",
    "Soulbound Studio": "Cinematic English voxel superhero drama title (45–65 chars), emotional or stakes-driven.",
    "Renu's Divine Diary": "Tight <=60-char bilingual/Hindi (Devanagari + English hook) devotional title with 1 subtle emoji.",
    "Simply Explained 3D": "Engaging Hindi (Devanagari) or Hinglish 3D history/engineering curiosity title (<=65 chars).",
}

NPT = dt.timezone(dt.timedelta(hours=5, minutes=45))
STALLED_MIN_HOURS = float(os.environ.get("STALLED_MIN_HOURS", "48") or "48")
STALLED_MAX_DAYS = float(os.environ.get("STALLED_MAX_DAYS", "14") or "14")
STALLED_VIEWS_THRESHOLD = int(os.environ.get("STALLED_VIEWS_THRESHOLD", "300") or "300")
MAX_COMMENTS_SHOWN = 40
LOW_RUNWAY_DAYS = float(os.environ.get("LOW_RUNWAY_DAYS", "2.0") or "2.0")
GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
GEMINI_FALLBACK_MODEL = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-2.5-flash").strip()
GROQ_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
GROQ_MODEL = (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()
GROQ_FALLBACK_MODEL = (os.environ.get("GROQ_FALLBACK_MODEL") or "qwen/qwen3.8-27b").strip()


def country_flag(code: str) -> str:
    if not code or len(code) != 2 or not code.isalpha():
        return "🌍"
    base = 0x1F1E6
    return chr(base + ord(code[0].upper()) - ord("A")) + chr(base + ord(code[1].upper()) - ord("A"))


def parse_iso_duration(iso: str) -> int:
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso or "")
    if not m:
        return 0
    h, mn, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mn * 60 + s


def parse_iso_dt(iso: str) -> Optional[dt.datetime]:
    if not iso:
        return None
    try:
        return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except Exception:
        return None


def fmt_sec(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    sec = max(0, int(round(seconds)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_delta(val: Optional[int]) -> str:
    if val is None or val == 0:
        return ""
    return f"+{val:,}" if val > 0 else f"{val:,}"


def load_credentials_from_env(env_var: str):
    raw_b64 = (os.environ.get(env_var) or "").strip()
    if not raw_b64:
        raise RuntimeError(f"Missing secret/env var: {env_var}")
    creds = pickle.loads(base64.b64decode(raw_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def load_state() -> Dict[str, Any]:
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"videos": {}, "seen_comment_ids": [], "last_run": None}


def save_state(state: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # Oldest first, so trimming only ever drops the oldest ids
    state["seen_comment_ids"] = list(dict.fromkeys(state.get("seen_comment_ids", [])))[-8000:]
    state["last_run"] = dt.datetime.now(NPT).isoformat()
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def suggest_stalled_titles(channel: str, current_title: str, desc: str) -> List[str]:
    """Generate 2 sharper YouTube title alternatives via Gemini -> Groq fallback."""
    if not GEMINI_KEY and not GROQ_KEY:
        return []
    style = CHANNEL_TITLE_RULES.get(channel, "Punchy, high-CTR YouTube title (45–65 chars).")
    prompt = (
        f"You are a YouTube packaging strategist for '{channel}'.\n"
        f"Style rule: {style}\n"
        f"This video stalled under {STALLED_VIEWS_THRESHOLD} views after 48h.\n"
        f"Current title: {current_title}\n"
        f"Description snippet: {(desc or '')[:450]}\n\n"
        "Give EXACTLY 2 stronger, scroll-stopping alternative titles that keep the exact topic accurate. "
        "Output ONLY the 2 titles, one per line, no numbering, no quotes, no Markdown."
    )
    providers: List[Tuple[str, str]] = []
    if GEMINI_KEY:
        providers.append(("gemini", GEMINI_MODEL))
        if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
            providers.append(("gemini", GEMINI_FALLBACK_MODEL))
    if GROQ_KEY:
        providers.append(("groq", GROQ_MODEL))
        if GROQ_FALLBACK_MODEL and GROQ_FALLBACK_MODEL != GROQ_MODEL:
            providers.append(("groq", GROQ_FALLBACK_MODEL))

    for provider, model in providers:
        try:
            if provider == "gemini":
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                    f"?key={urllib.parse.quote(GEMINI_KEY)}"
                )
                body = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.8, "maxOutputTokens": 220},
                }
                req = urllib.request.Request(
                    url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"}, method="POST"
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    out = json.loads(resp.read().decode())
                parts = out["candidates"][0]["content"]["parts"]
                raw = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
            else:
                body = {
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.8,
                    "max_tokens": 800,
                }
                req = urllib.request.Request(
                    "https://api.groq.com/openai/v1/chat/completions",
                    data=json.dumps(body).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Authorization": f"Bearer {GROQ_KEY}",
                        "User-Agent": "curl/8.7.1",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=20) as resp:
                    out = json.loads(resp.read().decode())
                raw = (out["choices"][0]["message"].get("content") or "").strip()
                raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
            lines = []
            for ln in raw.splitlines():
                cleaned = re.sub(r"^\s*[-*\d.)]+\s*", "", ln).strip().strip('"\'')
                if len(cleaned) >= 12:
                    lines.append(cleaned)
            if lines:
                return lines[:2]
        except Exception:
            continue
    return []


def analyze_retention(
    yta, vid: str, start_date: str, end_date: str, duration_sec: int
) -> Optional[Dict[str, Any]]:
    try:
        resp = yta.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            dimensions="elapsedVideoTimeRatio",
            filters=f"video=={vid}",
            metrics="audienceWatchRatio,relativeRetentionPerformance",
            sort="elapsedVideoTimeRatio",
        ).execute()
    except HttpError:
        return None
    except Exception:
        return None

    rows = resp.get("rows", [])
    if not rows or duration_sec <= 0:
        return None

    points: List[Tuple[float, float, Optional[float]]] = [
        (float(r[0]), float(r[1]), float(r[2]) if len(r) > 2 and r[2] is not None else None)
        for r in rows
    ]
    if len(points) < 4:
        return None

    hook_pt = min(points, key=lambda p: abs(p[0] - 0.10))
    hook_pct = round(hook_pt[1] * 100.0, 1)

    step = max(1, len(points) // 12)
    worst_drop = 0.0
    worst_span = (0.0, 0.0)
    for i in range(len(points) - step):
        r1, a1, _ = points[i]
        r2, a2, _ = points[i + step]
        drop = (a1 - a2) * 100.0
        if drop > worst_drop:
            worst_drop = drop
            worst_span = (r1, r2)

    trim_span = None
    low_idxs = [
        i for i, (r, _, rrp) in enumerate(points)
        if r >= 0.12 and rrp is not None and rrp < 0.80
    ]
    if low_idxs:
        best_run: List[int] = []
        cur_run: List[int] = [low_idxs[0]]
        for idx in low_idxs[1:]:
            if idx == cur_run[-1] + 1:
                cur_run.append(idx)
            else:
                if len(cur_run) > len(best_run):
                    best_run = cur_run
                cur_run = [idx]
        if len(cur_run) > len(best_run):
            best_run = cur_run
        if len(best_run) >= 3:
            s_r = points[best_run[0]][0]
            e_r = points[best_run[-1]][0]
            avg_rrp = sum(points[k][2] for k in best_run if points[k][2] is not None) / len(best_run)
            trim_span = {
                "label": f"{fmt_sec(s_r * duration_sec)}–{fmt_sec(e_r * duration_sec)}",
                "avg_rrp": round(avg_rrp, 2),
            }

    buckets: List[int] = []
    for b in range(10):
        lo, hi = b * 0.1, (b + 1) * 0.1
        vals = [a for r, a, _ in points if lo <= r < hi or (b == 9 and r == 1.0)]
        avg_a = (sum(vals) / len(vals)) if vals else 0.0
        buckets.append(min(100, max(0, int(round(avg_a * 100)))))

    return {
        "hook_pct": hook_pct,
        "worst_drop_pts": round(worst_drop, 1),
        "worst_drop_label": f"{fmt_sec(worst_span[0] * duration_sec)}–{fmt_sec(worst_span[1] * duration_sec)}",
        "trim_zone": trim_span,
        "buckets": buckets,
    }


def fetch_top_countries(yta, vid: str, start_date: str, end_date: str) -> List[Dict[str, Any]]:
    try:
        resp = yta.reports().query(
            ids="channel==MINE",
            startDate=start_date,
            endDate=end_date,
            dimensions="country",
            filters=f"video=={vid}",
            metrics="views",
            sort="-views",
            maxResults=5,
        ).execute()
    except Exception:
        return []
    rows = resp.get("rows", [])
    total = sum(int(r[1]) for r in rows) or 0
    if total == 0:
        return []
    return [
        {"code": str(r[0]), "views": int(r[1]), "pct": round(int(r[1]) * 100.0 / total, 1)}
        for r in rows
    ]


def fetch_new_comments(
    yt, own_channel_id: str, seen_ids: set, since: dt.datetime, max_pages: int = 3
) -> List[Dict[str, Any]]:
    """New viewer comments AND replies across the whole channel (any video, any age).

    Looks through the newest 300 threads. A reply on a thread older than those is not found.
    Errors are raised, so the caller can report them instead of showing "no comments".
    """
    found: Dict[str, Dict[str, Any]] = {}

    def consider(cid: str, snip: Dict[str, Any], video_id: str, is_reply: bool) -> None:
        if cid in seen_ids or cid in found:
            return
        if (snip.get("authorChannelId") or {}).get("value", "") == own_channel_id:
            return
        published = parse_iso_dt(snip.get("publishedAt", ""))
        if not published or published < since:
            return
        found[cid] = {
            "id": cid,
            "video_id": video_id,
            "author": snip.get("authorDisplayName", "Viewer"),
            "text": (snip.get("textDisplay") or "").strip(),
            "published_at": snip.get("publishedAt", ""),
            "likes": int(snip.get("likeCount", 0) or 0),
            "is_reply": is_reply,
        }

    token = None
    for _ in range(max_pages):
        resp = yt.commentThreads().list(
            part="snippet,replies", allThreadsRelatedToChannelId=own_channel_id,
            order="time", maxResults=100, textFormat="plainText", pageToken=token,
        ).execute()
        for item in resp.get("items", []):
            sn = item["snippet"]
            vid = sn.get("videoId", "")
            consider(item["id"], sn["topLevelComment"]["snippet"], vid, False)
            replies = (item.get("replies") or {}).get("comments", [])
            # YouTube only includes a few replies in the thread: load the rest when some are missing
            if int(sn.get("totalReplyCount", 0) or 0) > len(replies):
                replies, r_token = [], None
                while True:
                    r_resp = yt.comments().list(
                        part="snippet", parentId=item["id"], maxResults=100,
                        textFormat="plainText", pageToken=r_token,
                    ).execute()
                    replies.extend(r_resp.get("items", []))
                    r_token = r_resp.get("nextPageToken")
                    if not r_token:
                        break
            for rep in replies:
                consider(rep["id"], rep["snippet"], vid, True)
        token = resp.get("nextPageToken")
        if not token:
            break
    return sorted(found.values(), key=lambda c: c["published_at"], reverse=True)


def find_schedule_gaps(
    scheduled: List[dt.datetime], published: List[dt.datetime], now: dt.datetime
) -> List[Dict[str, Any]]:
    """Stretches with no upload that are longer than this channel's usual rhythm."""
    recent = sorted(published, reverse=True)[:11]
    steps = sorted((a - b).total_seconds() / 3600.0 for a, b in zip(recent, recent[1:]))
    usual = steps[len(steps) // 2] if steps else 24.0
    limit_h = max(36.0, usual * 1.5)
    gaps: List[Dict[str, Any]] = []
    prev = recent[0] if recent else now
    for nxt in sorted(scheduled):
        hours = (nxt - prev).total_seconds() / 3600.0
        if hours > limit_h:
            gaps.append({"from": max(prev, now), "to": nxt, "days": round(hours / 24.0, 1)})
        prev = nxt
    return gaps


def fetch_channel_totals(yta, days: int) -> Dict[str, Any]:
    """Whole-channel numbers for the last `days` full days (not just the newest videos)."""
    today = dt.datetime.now(dt.timezone.utc).date()
    resp = yta.reports().query(
        ids="channel==MINE",
        startDate=(today - dt.timedelta(days=days)).isoformat(),
        endDate=(today - dt.timedelta(days=1)).isoformat(),
        metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost",
    ).execute()
    row = (resp.get("rows") or [[0, 0, 0, 0]])[0]
    return {"views": int(row[0]), "watch_min": float(row[1]), "subs_net": int(row[2]) - int(row[3])}


def fetch_channel_data(
    label: str, env_var: str, limit: int, days: int, state: Dict[str, Any]
) -> Dict[str, Any]:
    now_utc = dt.datetime.now(dt.timezone.utc)
    out: Dict[str, Any] = {
        "channel": label,
        "status": "ok",
        "error": None,
        "subs": 0,
        "queue": {"count": 0, "runway_days": 0.0, "next_npt": None, "last_npt": None, "gaps": []},
        "totals": None,
        "life_views": None,
        "life_views_delta": None,
        "warnings": [],
        "new_comments": [],
        "comments_ok": False,
        "stalled_videos": [],
        "videos": [],
    }
    try:
        creds = load_credentials_from_env(env_var)
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)

        ch_resp = yt.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
        if not ch_resp.get("items"):
            raise RuntimeError("No channel found for token")
        ch = ch_resp["items"][0]
        ch_id = ch["id"]
        out["channel_id"] = ch_id
        out["subs"] = int(ch["statistics"].get("subscriberCount", 0))
        uploads_id = ch["contentDetails"]["relatedPlaylists"]["uploads"]

        out["life_views"] = int(ch["statistics"].get("viewCount", 0))
        prev_channel = (state.get("channels") or {}).get(label) or {}
        if prev_channel.get("life_views") is not None:
            out["life_views_delta"] = out["life_views"] - prev_channel["life_views"]
        try:
            out["totals"] = fetch_channel_totals(yta, days)
        except Exception as e:
            out["warnings"].append(f"28-day numbers could not be read ({type(e).__name__})")

        # Pull up to 50 from uploads playlist AND 50 from search(forMine=True, order=date)
        # because YouTube's uploads playlist can omit or bury scheduled/private Shorts
        pl_items = yt.playlistItems().list(
            part="snippet", playlistId=uploads_id, maxResults=50
        ).execute().get("items", [])
        pl_ids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]

        search_ids: List[str] = []
        try:
            s_items = yt.search().list(
                part="snippet", forMine=True, type="video", order="date", maxResults=50
            ).execute().get("items", [])
            search_ids = [i["id"]["videoId"] for i in s_items if (i.get("id") or {}).get("videoId")]
        except Exception as e:
            out["warnings"].append(f"Schedule may be incomplete ({type(e).__name__})")

        all_video_ids = list(dict.fromkeys(pl_ids + search_ids))

        vid_map: Dict[str, Any] = {}
        for i in range(0, len(all_video_ids), 50):
            vid_resp = yt.videos().list(
                part="snippet,statistics,contentDetails,status", id=",".join(all_video_ids[i:i + 50])
            ).execute()
            for v in vid_resp.get("items", []):
                vid_map[v["id"]] = v

        # 1. Queue Runway: count future scheduled uploads (private + publishAt > now)
        scheduled_dts: List[dt.datetime] = []
        public_pairs: List[Tuple[str, str]] = []
        for vid in all_video_ids:
            v = vid_map.get(vid)
            if not v:
                continue
            st = v.get("status", {})
            privacy = st.get("privacyStatus", "")
            pub_at_dt = parse_iso_dt(st.get("publishAt", ""))
            if pub_at_dt and pub_at_dt > now_utc:
                scheduled_dts.append(pub_at_dt)
            elif privacy == "public":
                public_pairs.append((v.get("snippet", {}).get("publishedAt", ""), vid))

        public_pairs.sort(key=lambda pair: pair[0], reverse=True)
        public_ids = [vid for _, vid in public_pairs]

        if scheduled_dts:
            scheduled_dts.sort()
            pub_dts = [d for d in (parse_iso_dt(p) for p, _ in public_pairs) if d]
            runway_days = round((scheduled_dts[-1] - now_utc).total_seconds() / 86400.0, 1)
            out["queue"] = {
                "count": len(scheduled_dts),
                "runway_days": max(0.0, runway_days),
                "next_npt": scheduled_dts[0].astimezone(NPT).strftime("%b %d, %H:%M"),
                "last_npt": scheduled_dts[-1].astimezone(NPT).strftime("%b %d"),
                "gaps": find_schedule_gaps(scheduled_dts, pub_dts, now_utc),
            }

        # Comments: 72h overlap with the last good check, already-shown ids are skipped
        checked = parse_iso_dt(prev_channel.get("comments_checked_at", "")) or now_utc
        try:
            out["new_comments"] = fetch_new_comments(
                yt, ch_id, set(state.get("seen_comment_ids", [])), checked - dt.timedelta(hours=72)
            )
            out["comments_ok"] = True
            missing = list(dict.fromkeys(
                c["video_id"] for c in out["new_comments"] if c["video_id"] and c["video_id"] not in vid_map
            ))
            titles = {k: v["snippet"]["title"] for k, v in vid_map.items()}
            for i in range(0, len(missing), 50):
                for v in yt.videos().list(part="snippet", id=",".join(missing[i:i + 50])).execute().get("items", []):
                    titles[v["id"]] = v["snippet"]["title"]
            for c in out["new_comments"]:
                c["video_title"] = titles.get(c["video_id"], "your channel")
        except Exception as e:
            out["warnings"].append(f"Comments could not be fully read ({type(e).__name__})")

        # Use top `limit` public videos for detailed cards, and up to 12 public videos for stalled radar
        report_ids = public_ids[:limit]
        radar_ids = public_ids[:max(limit, 12)]
        if not radar_ids:
            return out

        end_date = dt.date.today().isoformat()
        start_date = (dt.date.today() - dt.timedelta(days=days)).isoformat()

        analytics_map: Dict[str, Dict[str, Any]] = {}
        try:
            a_resp = yta.reports().query(
                ids="channel==MINE",
                startDate=start_date,
                endDate=end_date,
                dimensions="video",
                filters=f"video=={','.join(radar_ids)}",
                metrics=(
                    "views,estimatedMinutesWatched,averageViewDuration,"
                    "averageViewPercentage,likes,comments,shares,"
                    "subscribersGained,subscribersLost"
                ),
            ).execute()
            headers = [h["name"] for h in a_resp.get("columnHeaders", [])]
            for row in a_resp.get("rows", []):
                rd = dict(zip(headers, row))
                analytics_map[rd["video"]] = rd
        except Exception as e:
            out["warnings"].append(f"Video stats could not be read ({type(e).__name__})")

        prev_videos = state.get("videos", {})

        # 2. 48h Stalled-Video Radar (public videos 48h..14d old with low views)
        for vid in radar_ids:
            v = vid_map.get(vid)
            if not v:
                continue
            pub_dt = parse_iso_dt(v["snippet"].get("publishedAt", ""))
            if not pub_dt:
                continue
            age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
            if age_hours < STALLED_MIN_HOURS or age_hours > STALLED_MAX_DAYS * 24.0:
                continue
            stats = v.get("statistics", {})
            live_views = int(stats.get("viewCount", 0))
            arow = analytics_map.get(vid)
            apv_pct = float(arow.get("averageViewPercentage", 0)) if arow else None
            is_stalled = (live_views < STALLED_VIEWS_THRESHOLD) or (
                apv_pct is not None and apv_pct < 45.0 and live_views < 500
            )
            if is_stalled:
                out["stalled_videos"].append({
                    "video_id": vid,
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
                    "title": v["snippet"]["title"],
                    "description": v["snippet"].get("description", ""),
                    "age_days": round(age_hours / 24.0, 1),
                    "views": live_views,
                    "apv_pct": round(apv_pct, 1) if apv_pct is not None else None,
                    "suggested_titles": [],
                })

        for vid in report_ids:
            v = vid_map.get(vid)
            if not v:
                continue
            stats = v.get("statistics", {})
            dur_sec = parse_iso_duration(v.get("contentDetails", {}).get("duration", ""))
            live_views = int(stats.get("viewCount", 0))
            live_likes = int(stats.get("likeCount", 0))
            live_comments = int(stats.get("commentCount", 0))

            prev_entry = prev_videos.get(vid)
            views_delta = (live_views - prev_entry["views"]) if prev_entry else None

            arow = analytics_map.get(vid)
            analytics_ready = arow is not None
            retention = None
            countries: List[Dict[str, Any]] = []
            if analytics_ready:
                retention = analyze_retention(yta, vid, start_date, end_date, dur_sec)
                countries = fetch_top_countries(yta, vid, start_date, end_date)

            out["videos"].append({
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": v["snippet"]["title"],
                "published_at": v["snippet"]["publishedAt"],
                "duration_sec": dur_sec,
                "format": "Short" if 0 < dur_sec <= 180 else "Long-form",
                "views": live_views,
                "views_delta": views_delta,
                "likes": live_likes,
                "comments": live_comments,
                "analytics_ready": analytics_ready,
                "watch_min": float(arow.get("estimatedMinutesWatched", 0)) if arow else None,
                "avd_sec": float(arow.get("averageViewDuration", 0)) if arow else None,
                "apv_pct": float(arow.get("averageViewPercentage", 0)) if arow else None,
                "shares": int(arow.get("shares", 0)) if arow else None,
                "subs_gained": int(arow.get("subscribersGained", 0)) if arow else None,
                "subs_lost": int(arow.get("subscribersLost", 0)) if arow else None,
                "retention": retention,
                "countries": countries,
            })

    except Exception as e:
        out["status"] = "error"
        login = type(e).__name__ == "RefreshError" or "Missing secret" in str(e)
        out["login_problem"] = login
        out["error"] = (
            f"Login not working. Make a new token and update the GitHub secret {env_var}."
            if login else f"{type(e).__name__}: {e}"
        )
    return out


def render_retention_bars(buckets: List[int]) -> str:
    cells = []
    for i, pct in enumerate(buckets):
        bar_h = max(4, int(round(pct * 0.38)))
        color = "#16a34a" if pct >= 70 else ("#f59e0b" if pct >= 45 else "#dc2626")
        cells.append(
            f'<td style="vertical-align:bottom;text-align:center;padding:0 2px;width:10%;">'
            f'<div style="height:{bar_h}px;background:{color};border-radius:3px 3px 0 0;margin:0 auto;"></div>'
            f'<div style="font-size:9px;color:#64748b;margin-top:3px;line-height:1;">{(i+1)*10}%</div>'
            f'</td>'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:420px;margin:10px 0 2px 0;border-collapse:collapse;">'
        '<tr>' + "".join(cells) + '</tr></table>'
    )


def build_html_report(reports: List[Dict[str, Any]], days: int) -> Tuple[str, str]:
    now_npt = dt.datetime.now(NPT)
    date_label = now_npt.strftime("%a, %b %d, %Y • %H:%M NPT")

    total_views = 0
    total_delta = 0
    gap_count = 0
    problems: List[str] = []
    broken = [rep for rep in reports if rep["status"] != "ok"]
    total_watch = 0.0
    total_subs_net = 0
    low_queue_count = 0
    all_new_comments: List[Tuple[str, Dict[str, Any]]] = []
    trim_alerts: List[Tuple[str, Dict[str, Any]]] = []
    stalled_alerts: List[Tuple[str, Dict[str, Any]]] = []

    # Exclude videos already auto-repackaged within the last 7d from manual Stalled Radar
    recently_repackaged_ids: set[str] = set()
    repack_log_path = Path(__file__).parent / "logs" / "repackage_log.jsonl"
    if repack_log_path.exists():
        cutoff_7d = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
        for ln in repack_log_path.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
                ts = parse_iso_dt(rec.get("timestamp_utc", ""))
                if ts and ts >= cutoff_7d and rec.get("video_id"):
                    recently_repackaged_ids.add(rec["video_id"])
            except Exception:
                continue

    for rep in reports:
        if rep["status"] != "ok":
            problems.append(f'{rep["channel"]}: {rep["error"]}')
            continue
        problems.extend(f'{rep["channel"]}: {w}' for w in rep["warnings"])
        if rep["totals"]:
            total_views += rep["totals"]["views"]
            total_watch += rep["totals"]["watch_min"]
            total_subs_net += rep["totals"]["subs_net"]
        total_delta += rep["life_views_delta"] or 0
        gap_count += len(rep["queue"].get("gaps", []))
        all_new_comments.extend((rep["channel"], c) for c in rep["new_comments"])
        q = rep.get("queue", {})
        if q.get("count", 0) == 0 or q.get("runway_days", 0.0) < LOW_RUNWAY_DAYS:
            low_queue_count += 1
        for sv in rep.get("stalled_videos", []):
            if sv.get("video_id") not in recently_repackaged_ids:
                stalled_alerts.append((rep["channel"], sv))
        for v in rep["videos"]:
            ret = v.get("retention")
            if ret and (ret.get("trim_zone") or (ret.get("worst_drop_pts", 0) >= 18)):
                trim_alerts.append((rep["channel"], v))

    # Enrich all 6 displayed stalled videos with 2 ready-to-paste Gemini title rewrites
    stalled_alerts.sort(key=lambda pair: pair[1]["views"])
    for ch_name, sv in stalled_alerts[:6]:
        sv["suggested_titles"] = suggest_stalled_titles(ch_name, sv["title"], sv.get("description", ""))
        if not sv["suggested_titles"]:
            break  # AI is unavailable right now: send the report without title ideas

    delta_badge = f" ({fmt_delta(total_delta)})" if total_delta else ""
    cmt_count = len(all_new_comments)
    all_new_comments.sort(key=lambda pair: pair[1]["published_at"], reverse=True)
    alert_parts = []
    for rep in broken:
        alert_parts.append(f'🔴 {rep["channel"]} {"login" if rep.get("login_problem") else "check"} failed')
    if gap_count:
        alert_parts.append(f"📅 {gap_count} schedule gap{'s' if gap_count > 1 else ''}")
    if low_queue_count:
        alert_parts.append(f"⚠️ {low_queue_count} low queue")
    if stalled_alerts:
        alert_parts.append(f"🚨 {len(stalled_alerts)} stalled")
    alert_prefix = f"{' • '.join(alert_parts)} • " if alert_parts else ""
    subject = (
        f"📊 YouTube {now_npt.strftime('%b %d')} • {alert_prefix}"
        f"{total_views:,}v in {days}d{delta_badge} • {cmt_count} new cmt"
    )

    problems_html = ""
    if problems:
        problems_html = (
            '<div class="card-pad" style="background:#fef2f2;border:2px solid #dc2626;border-radius:12px;padding:14px 16px;margin-bottom:16px;">'
            '<div style="font-size:13px;font-weight:800;color:#b91c1c;margin-bottom:6px;">🔴 Needs fixing (some numbers below are missing)</div>'
            + "".join(f'<div style="font-size:13px;color:#334155;margin:4px 0;">{html.escape(p)}</div>' for p in problems)
            + '</div>'
        )

    # 1. Queue Runway strip (4-col on desktop, 2x2 grid on mobile)
    queue_cards = []
    for rep in reports:
        if rep["status"] != "ok":
            continue
        q = rep.get("queue", {})
        cnt = q.get("count", 0)
        r_days = q.get("runway_days", 0.0)
        if cnt == 0 or r_days < 2.0:
            bg, border, badge_col, status_txt = "#fef2f2", "#fecaca", "#b91c1c", "REFILL NOW"
        elif r_days < 5.0:
            bg, border, badge_col, status_txt = "#fffbeb", "#fde68a", "#b45309", f"{r_days:.1f}d runway"
        else:
            bg, border, badge_col, status_txt = "#f0fdf4", "#bbf7d0", "#15803d", f"{r_days:.1f}d runway"
        sub_line = f'Until {q["last_npt"]}' if q.get("last_npt") else "0 scheduled"
        gaps = q.get("gaps", [])
        gap_line = ""
        if gaps:
            if r_days >= 2.0:
                bg, border, badge_col = "#fffbeb", "#fde68a", "#b45309"
            gap_line = "".join(
                f'<div style="font-size:10px;font-weight:700;color:#b91c1c;margin-top:3px;">Gap: '
                f'{g["from"].astimezone(NPT).strftime("%b %d %H:%M")} to {g["to"].astimezone(NPT).strftime("%b %d %H:%M")}</div>'
                for g in gaps[:3]
            )
        queue_cards.append(
            f'<td class="grid-2-mobile" style="width:25%;padding:4px;vertical-align:top;">'
            f'<div style="background:{bg};border:1px solid {border};border-radius:10px;padding:10px 8px;text-align:center;">'
            f'<div style="font-size:11px;font-weight:700;color:#0f172a;line-height:1.3;">{html.escape(rep["channel"])}</div>'
            f'<div style="font-size:16px;font-weight:800;color:{badge_col};margin-top:4px;line-height:1.2;">{cnt} queued</div>'
            f'<div style="font-size:10px;font-weight:700;color:{badge_col};margin-top:3px;letter-spacing:0.02em;">{status_txt}</div>'
            f'<div style="font-size:10px;color:#64748b;margin-top:2px;">{html.escape(sub_line)}</div>'
            f'{gap_line}'
            f'</div></td>'
        )
    queue_html = (
        '<div class="card-pad" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:14px 14px 10px 14px;margin-bottom:16px;">'
        '<div style="font-size:13px;font-weight:800;color:#0f172a;margin-bottom:8px;padding-left:4px;">📅 Upload Queue Runway</div>'
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>'
        + "".join(queue_cards)
        + '</tr></table></div>'
    )

    # 1b. Auto-Repackaged Today (reads logs/repackage_log.jsonl from last 24h)
    repackaged_html = ""
    repack_log = Path(__file__).parent / "logs" / "repackage_log.jsonl"
    if repack_log.exists():
        recent_repacks = []
        cutoff_24h = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
        for line in repack_log.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
                ts = dt.datetime.fromisoformat(rec.get("timestamp_utc", "").replace("Z", "+00:00"))
                if ts >= cutoff_24h:
                    recent_repacks.append(rec)
            except Exception:
                continue
        if recent_repacks:
            rp_rows = []
            for idx, r in enumerate(recent_repacks[-8:]):
                border_top = 'border-top:1px solid #dcfce7;' if idx > 0 else ''
                studio_url = f'https://studio.youtube.com/video/{r["video_id"]}/edit'
                tag_count = len([x for x in (r.get("new_tags") or "").split("|") if x.strip()])
                rp_rows.append(
                    f'<tr><td style="padding:12px 14px;{border_top}font-size:13px;">'
                    '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>'
                    '<td style="vertical-align:middle;text-align:left;padding-right:8px;">'
                    f'<span style="font-size:12px;font-weight:800;color:#0f172a;">{html.escape(r.get("channel", ""))}</span>'
                    f'<span style="color:#64748b;font-size:11px;"> &bull; {r.get("views_before", 0)}v before &bull; {tag_count} tags updated</span>'
                    '</td>'
                    '<td style="vertical-align:middle;text-align:right;white-space:nowrap;">'
                    f'<a href="{studio_url}" style="display:inline-block;background:#16a34a;color:#ffffff;padding:5px 10px;border-radius:6px;font-size:11px;font-weight:700;text-decoration:none;white-space:nowrap;">View in Studio</a>'
                    '</td></tr></table>'
                    f'<div style="margin-top:6px;font-size:12px;color:#64748b;text-decoration:line-through;line-height:1.35;">{html.escape(r.get("old_title", ""))}</div>'
                    f'<div style="margin-top:3px;font-size:14px;font-weight:700;color:#14532d;line-height:1.4;">→ {html.escape(r.get("new_title", ""))}</div>'
                    '</td></tr>'
                )
            repackaged_html = (
                '<div class="card-pad" style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:12px;padding:14px 16px;margin-bottom:16px;">'
                f'<div style="font-size:13px;font-weight:800;color:#15803d;margin-bottom:8px;">⚡ Auto-Repackaged Today ({len(recent_repacks)} live title + desc + tags upgrades)</div>'
                '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;border:1px solid #dcfce7;">'
                + "".join(rp_rows)
                + '</table></div>'
            )

    # 1c. Post-Repackage 7-Day Lift Tracker (reads state/repackage_lift_snapshot.json)
    lift_html = ""
    lift_snap_path = STATE_DIR / "repackage_lift_snapshot.json"
    if lift_snap_path.exists():
        try:
            snap = json.loads(lift_snap_path.read_text(encoding="utf-8"))
        except Exception:
            snap = {}
        eval_rows = snap.get("recent_evaluated") or []
        watch_rows = snap.get("in_flight") or []
        board = snap.get("hook_leaderboard") or []
        s_meta = snap.get("summary") or {}
        if eval_rows or watch_rows:
            parts_lift: List[str] = []
            if board:
                pills = []
                for b in board[:4]:
                    pills.append(
                        '<span style="display:inline-block;background:#ffffff;border:1px solid #ddd6fe;border-radius:999px;padding:3px 9px;margin:2px 4px 2px 0;font-size:11px;color:#4c1d95;">'
                        f'<b>{html.escape(b["style"])}</b> &bull; {b["revival_rate_pct"]:.0f}% revived (avg {b["avg_lift"]:+.0f}v)</span>'
                    )
                parts_lift.append(
                    '<div style="margin-bottom:10px;font-size:11px;color:#5b21b6;">'
                    '<div style="font-size:10px;font-weight:800;text-transform:uppercase;letter-spacing:0.04em;margin-bottom:4px;">Winning Hook Styles (7-Day Lift)</div>'
                    + "".join(pills)
                    + '</div>'
                )
            if eval_rows:
                e_trs = []
                for idx, r in enumerate(eval_rows[:6]):
                    border_top = 'border-top:1px solid #ede9fe;' if idx > 0 else ''
                    verdict = r.get("verdict", "")
                    if verdict == "REVIVED":
                        v_bg, v_col, v_lbl = "#dcfce7", "#15803d", "REVIVED"
                    elif verdict == "MODERATE_LIFT":
                        v_bg, v_col, v_lbl = "#fef3c7", "#b45309", "MODERATE"
                    elif verdict == "NEEDS_ATTEMPT_2":
                        v_bg, v_col, v_lbl = "#fee2e2", "#b91c1c", "NEEDS ATTEMPT #2"
                    else:
                        v_bg, v_col, v_lbl = "#f1f5f9", "#475569", "MAX ATTEMPTS"
                    studio_url = f'https://studio.youtube.com/video/{r["video_id"]}/edit'
                    lift_val = int(r.get("views_lift", 0) or 0)
                    lift_col = "#15803d" if lift_val >= 30 else "#b91c1c"
                    e_trs.append(
                        f'<tr><td style="padding:10px 12px;{border_top}font-size:12px;">'
                        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>'
                        '<td style="vertical-align:middle;text-align:left;padding-right:8px;">'
                        f'<span style="display:inline-block;background:{v_bg};color:{v_col};padding:2px 7px;border-radius:999px;font-size:10px;font-weight:800;">{v_lbl}</span> '
                        f'<span style="font-weight:800;color:#0f172a;">{html.escape(r.get("channel", ""))}</span>'
                        f'<span style="color:#64748b;font-size:11px;"> &bull; #{r.get("attempt", 1)} &bull; {html.escape(r.get("hook_style", ""))}</span>'
                        '</td>'
                        '<td style="vertical-align:middle;text-align:right;white-space:nowrap;">'
                        f'<span style="font-weight:800;color:{lift_col};">{r.get("views_before", 0):,}v &rarr; {r.get("views_after", 0):,}v ({lift_val:+,}v)</span>'
                        '</td></tr></table>'
                        f'<div style="margin-top:4px;font-size:13px;font-weight:700;color:#0f172a;line-height:1.35;"><a href="{studio_url}" style="color:#0f172a;text-decoration:none;">{html.escape(r.get("new_title", ""))}</a></div>'
                        '</td></tr>'
                    )
                parts_lift.append(
                    '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;border:1px solid #ddd6fe;margin-bottom:8px;">'
                    + "".join(e_trs)
                    + '</table>'
                )
            if watch_rows:
                w_trs = []
                for idx, r in enumerate(watch_rows[:6]):
                    border_top = 'border-top:1px solid #ede9fe;' if idx > 0 else ''
                    lift_val = int(r.get("views_lift", 0) or 0)
                    lift_col = "#15803d" if lift_val > 0 else "#64748b"
                    w_trs.append(
                        f'<tr><td style="padding:9px 12px;{border_top}font-size:12px;">'
                        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>'
                        '<td style="vertical-align:middle;text-align:left;padding-right:8px;">'
                        f'<span style="display:inline-block;background:#ede9fe;color:#5b21b6;padding:2px 7px;border-radius:999px;font-size:10px;font-weight:800;">DAY {r.get("days_elapsed", 0):.1f}/{r.get("eval_days", 7):.0f}</span> '
                        f'<span style="font-weight:800;color:#0f172a;">{html.escape(r.get("channel", ""))}</span>'
                        f'<span style="color:#64748b;font-size:11px;"> &bull; {html.escape(r.get("hook_style", ""))}</span>'
                        '</td>'
                        '<td style="vertical-align:middle;text-align:right;white-space:nowrap;">'
                        f'<span style="font-weight:800;color:{lift_col};">{r.get("views_before", 0):,}v &rarr; {r.get("views_now", 0):,}v ({lift_val:+,}v)</span>'
                        '</td></tr></table>'
                        f'<div style="margin-top:4px;font-size:12px;color:#334155;line-height:1.35;">{html.escape(r.get("new_title", ""))}</div>'
                        '</td></tr>'
                    )
                parts_lift.append(
                    '<div style="font-size:11px;font-weight:700;color:#5b21b6;margin:6px 0 4px 2px;">Active 7-Day Watchlist (tracking early lift)</div>'
                    '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;border:1px solid #ddd6fe;">'
                    + "".join(w_trs)
                    + '</table>'
                )
            sub_bits = []
            if s_meta.get("total_evaluated"):
                sub_bits.append(f'{s_meta.get("revived", 0)}/{s_meta.get("total_evaluated", 0)} revived')
            if s_meta.get("needs_attempt_2"):
                sub_bits.append(f'{s_meta.get("needs_attempt_2")} need Attempt #2')
            if s_meta.get("in_flight"):
                sub_bits.append(f'{s_meta.get("in_flight")} watching')
            sub_hdr = f' ({ " • ".join(sub_bits) })' if sub_bits else ''
            lift_html = (
                '<div class="card-pad" style="background:#f5f3ff;border:1px solid #ddd6fe;border-radius:12px;padding:14px 16px;margin-bottom:16px;">'
                f'<div style="font-size:13px;font-weight:800;color:#5b21b6;margin-bottom:8px;">📈 Repackage 7-Day Lift Tracker{sub_hdr}</div>'
                + "".join(parts_lift)
                + '</div>'
            )

    # 2. 48h Stalled-Video Radar (Gmail-safe 2-col table header so button aligns right)
    if stalled_alerts:
        stalled_rows = []
        for idx, (ch_name, sv) in enumerate(stalled_alerts[:6]):
            apv_bit = f' &bull; APV <b>{sv["apv_pct"]}%</b>' if sv.get("apv_pct") is not None else ""
            ideas_html = ""
            if sv.get("suggested_titles"):
                idea_lis = "".join(
                    f'<li style="margin:4px 0;color:#0f172a;line-height:1.4;">{html.escape(t)}</li>'
                    for t in sv["suggested_titles"]
                )
                ideas_html = (
                    '<div style="margin-top:8px;padding:8px 12px;background:#fff7ed;border-left:3px solid #f97316;border-radius:6px;font-size:12px;">'
                    '<div style="font-size:10px;font-weight:800;color:#c2410c;letter-spacing:0.04em;text-transform:uppercase;margin-bottom:3px;">Title Rewrite Ideas</div>'
                    f'<ul style="margin:0 0 0 16px;padding:0;">{idea_lis}</ul></div>'
                )
            border_top = 'border-top:1px solid #fee2e2;' if idx > 0 else ''
            stalled_rows.append(
                f'<tr><td style="padding:12px 14px;{border_top}font-size:13px;">'
                '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>'
                f'<td style="vertical-align:middle;text-align:left;padding-right:8px;">'
                f'<span style="font-size:12px;font-weight:800;color:#0f172a;">{html.escape(ch_name)}</span>'
                f'<span style="color:#64748b;font-size:11px;"> &bull; {sv["age_days"]}d old &bull; <b style="color:#b91c1c;">{sv["views"]:,}v</b>{apv_bit}</span>'
                '</td>'
                f'<td style="vertical-align:middle;text-align:right;white-space:nowrap;">'
                f'<a href="{sv["studio_url"]}" style="display:inline-block;background:#dc2626;color:#ffffff;padding:5px 10px;border-radius:6px;font-size:11px;font-weight:700;text-decoration:none;white-space:nowrap;">Edit in Studio</a>'
                '</td>'
                '</tr></table>'
                f'<div style="margin-top:6px;font-size:14px;line-height:1.4;"><a href="{sv["url"]}" style="color:#0f172a;font-weight:700;text-decoration:none;">{html.escape(sv["title"])}</a></div>'
                + ideas_html
                + '</td></tr>'
            )
        stalled_html = (
            '<div class="card-pad" style="background:#fef2f2;border:1px solid #fecaca;border-radius:12px;padding:14px 16px;margin-bottom:16px;">'
            f'<div style="font-size:13px;font-weight:800;color:#b91c1c;margin-bottom:8px;">🚨 48h Stalled-Video Radar ({len(stalled_alerts)} under {STALLED_VIEWS_THRESHOLD}v or &lt;45% APV)</div>'
            '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;border:1px solid #fee2e2;">'
            + "".join(stalled_rows)
            + '</table></div>'
        )
    else:
        stalled_html = (
            '<div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;padding:11px 14px;margin-bottom:16px;font-size:13px;color:#15803d;">'
            '✅ <b>No stalled videos</b> in the 48h–14d window across the channels checked.</div>'
        )

    # 3. New Viewer Comments
    if all_new_comments:
        rows = [
            f'<tr><td style="padding:11px 14px;border-bottom:1px solid #e2e8f0;font-size:13px;line-height:1.45;">'
            f'<div style="color:#0f172a;"><b>{html.escape(c["author"])}</b>{" replied" if c["is_reply"] else ""} '
            f'<span style="color:#64748b;font-size:11px;">on {html.escape(ch_name)} &bull; '
            f'<a href="https://www.youtube.com/watch?v={c["video_id"]}&amp;lc={c["id"]}" style="color:#2563eb;text-decoration:none;">{html.escape(c.get("video_title", "your channel")[:45])}</a></span></div>'
            f'<div style="margin-top:4px;color:#334155;">{html.escape(c["text"])}</div>'
            f'</td></tr>'
            for ch_name, c in all_new_comments[:MAX_COMMENTS_SHOWN]
        ]
        comments_html = (
            '<div class="card-pad" style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:12px;padding:14px 16px;margin-bottom:16px;">'
            f'<div style="font-size:13px;font-weight:800;color:#1d4ed8;margin-bottom:8px;">💬 New Viewer Comments ({cmt_count})</div>'
            '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;">'
            + "".join(rows) + '</table>'
            + (f'<div style="font-size:12px;color:#475569;margin-top:8px;">{cmt_count - MAX_COMMENTS_SHOWN} more will come in the next report.</div>'
               if cmt_count > MAX_COMMENTS_SHOWN else "")
            + '</div>'
        )
    else:
        comments_html = (
            '<div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:10px;padding:11px 14px;margin-bottom:16px;font-size:13px;color:#475569;">'
            '💬 <b>No new viewer comments</b> since the last check.</div>'
        )

    # 4. Drop-Off & Trim Watchlist
    trim_html = ""
    if trim_alerts:
        items = []
        for ch_name, v in trim_alerts[:6]:
            ret = v["retention"]
            if ret.get("trim_zone"):
                tz = ret["trim_zone"]
                note = f'Drop/boring zone: <b>{tz["label"]}</b> (rel. retention {tz["avg_rrp"]}× peer avg) — tighten or trim here.'
            else:
                note = f'Steepest drop: <b>{ret["worst_drop_label"]}</b> (-{ret["worst_drop_pts"]} pts) — strengthen visual/hook beat there.'
            items.append(
                f'<li style="margin:6px 0;font-size:13px;color:#334155;line-height:1.45;">'
                f'<b>{html.escape(ch_name)}</b> — <a href="{v["url"]}" style="color:#b45309;text-decoration:none;font-weight:700;">{html.escape(v["title"][:44])}</a>: {note}</li>'
            )
        trim_html = (
            '<div class="card-pad" style="background:#fffbeb;border:1px solid #fde68a;border-radius:12px;padding:14px 16px;margin-bottom:18px;">'
            '<div style="font-size:13px;font-weight:800;color:#b45309;margin-bottom:6px;">✂️ Drop-Off &amp; Trim Watchlist</div>'
            '<ul style="margin:4px 0 0 18px;padding:0;">' + "".join(items) + '</ul></div>'
        )

    # 5. Per-channel video cards (6-col KPI strip -> 3x2 grid on mobile)
    channel_blocks = []
    for rep in reports:
        if rep["status"] != "ok":
            channel_blocks.append(
                f'<div style="background:#fef2f2;border:1px solid #fecaca;border-radius:10px;padding:14px;margin-bottom:16px;">'
                f'<b>{html.escape(rep["channel"])}</b> — Error: {html.escape(str(rep["error"]))}</div>'
            )
            continue

        video_cards = []
        for v in rep["videos"]:
            delta_html = (
                f'<span style="color:#16a34a;font-size:11px;font-weight:700;"> ({fmt_delta(v["views_delta"])})</span>'
                if v["views_delta"] and v["views_delta"] > 0
                else ""
            )
            status_badge = (
                '<span style="display:inline-block;background:#dcfce7;color:#15803d;padding:2px 8px;border-radius:999px;font-size:10px;font-weight:800;">OK</span>'
                if v["analytics_ready"]
                else '<span style="display:inline-block;background:#f1f5f9;color:#64748b;padding:2px 8px;border-radius:999px;font-size:10px;font-weight:800;">LAG 24-48H</span>'
            )
            fmt_badge = f'<span style="display:inline-block;background:#e2e8f0;color:#334155;padding:2px 7px;border-radius:5px;font-size:10px;font-weight:600;margin-left:4px;">{v["format"]} &bull; {fmt_sec(v["duration_sec"])}</span>'

            if v["analytics_ready"]:
                avd_val = fmt_sec(v["avd_sec"])
                apv_val = f'{v["apv_pct"]:.1f}%'
                apv_color = "#15803d" if v["apv_pct"] >= 65 else ("#b45309" if v["apv_pct"] >= 45 else "#b91c1c")
                watch_val = f'{v["watch_min"]:.1f}m'
                shares_val = str(v["shares"])
                subs_val = f'+{v["subs_gained"]}/-{v["subs_lost"]}'
            else:
                avd_val = apv_val = watch_val = shares_val = subs_val = "—"
                apv_color = "#64748b"

            kpi_items = [
                ("VIEWS", f'{v["views"]:,}{delta_html}', "#0f172a"),
                ("AVD", avd_val, "#0f172a"),
                ("APV%", apv_val, apv_color),
                ("WATCH", watch_val, "#0f172a"),
                ("LIKES / CMT", f'{v["likes"]} / {v["comments"]}', "#0f172a"),
                ("SUBS / SHR", f'{subs_val} &bull; {shares_val}', "#0f172a"),
            ]
            kpi_cells = "".join(
                f'<td class="grid-3-mobile" style="width:16.66%;padding:3px;vertical-align:top;">'
                f'<div style="background:#f8fafc;border:1px solid #f1f5f9;border-radius:7px;padding:6px 4px;text-align:center;">'
                f'<div style="font-size:9px;font-weight:700;color:#64748b;letter-spacing:0.03em;">{lbl}</div>'
                f'<div style="font-size:13px;font-weight:800;color:{col};margin-top:2px;white-space:nowrap;">{val}</div>'
                f'</div></td>'
                for lbl, val, col in kpi_items
            )
            kpi_row = (
                '<table role="presentation" cellpadding="0" cellspacing="0" '
                'style="width:100%;border-collapse:collapse;margin:8px 0 4px 0;"><tr>'
                + kpi_cells + '</tr></table>'
            )

            ret_block = ""
            if v.get("retention"):
                ret = v["retention"]
                trim_line = ""
                if ret.get("trim_zone"):
                    tz = ret["trim_zone"]
                    trim_line = f' &bull; <span style="color:#b45309;"><b>Trim zone:</b> {tz["label"]} (rel {tz["avg_rrp"]}×)</span>'
                ret_block = (
                    '<div style="margin-top:8px;padding:10px 12px;background:#fcfcfd;border:1px solid #e2e8f0;border-radius:8px;">'
                    f'<div style="font-size:11px;color:#334155;line-height:1.45;"><b>Retention curve</b> &bull; Hook (10%): <b>{ret["hook_pct"]}%</b> &bull; '
                    f'Steepest drop: <b>{ret["worst_drop_label"]}</b> (-{ret["worst_drop_pts"]} pts){trim_line}</div>'
                    + render_retention_bars(ret["buckets"])
                    + '</div>'
                )

            country_block = ""
            if v.get("countries"):
                pills = [
                    f'<span style="display:inline-block;background:#f1f5f9;border-radius:999px;padding:3px 9px;margin:3px 4px 2px 0;font-size:11px;color:#334155;">'
                    f'{country_flag(c["code"])} {c["code"]} <b>{c["pct"]}%</b></span>'
                    for c in v["countries"]
                ]
                country_block = f'<div style="margin-top:7px;font-size:11px;color:#64748b;">Audience: {"".join(pills)}</div>'

            video_cards.append(
                '<div style="border-top:1px solid #e2e8f0;padding:14px 0;">'
                f'<div style="margin-bottom:5px;">{status_badge}{fmt_badge}<span style="font-size:11px;color:#64748b;margin-left:6px;">{v["published_at"][:10]}</span></div>'
                f'<div style="font-size:15px;font-weight:700;line-height:1.35;margin-bottom:4px;"><a href="{v["url"]}" style="color:#0f172a;text-decoration:none;">{html.escape(v["title"])}</a></div>'
                + kpi_row + ret_block + country_block + '</div>'
            )

        views_note = f' &bull; {rep["totals"]["views"]:,} views in {days}d' if rep["totals"] else ""
        channel_blocks.append(
            '<div class="card-pad" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:16px 18px;margin-bottom:18px;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;margin-bottom:6px;"><tr>'
            f'<td style="text-align:left;vertical-align:baseline;"><div style="font-size:16px;font-weight:800;color:#0f172a;">{html.escape(rep["channel"])}</div></td>'
            f'<td style="text-align:right;vertical-align:baseline;white-space:nowrap;"><div style="font-size:12px;font-weight:600;color:#64748b;">{rep["subs"]:,} subscribers{views_note}</div></td>'
            '</tr></table>'
            + "".join(video_cards) + '</div>'
        )

    hero_kpis = [
        (f"VIEWS, {days} DAYS", f'{total_views:,}{f" <span style=font-size:11px;color:#4ade80;>{fmt_delta(total_delta)}</span>" if total_delta else ""}', "#ffffff"),
        (f"WATCH TIME, {days} DAYS", f"{total_watch / 60:,.1f}h", "#ffffff"),
        (f"NET SUBS, {days} DAYS", f"{total_subs_net:+d}", "#ffffff"),
        ("NEW COMMENTS", str(cmt_count), "#93c5fd" if cmt_count else "#e2e8f0"),
    ]
    hero_kpi_cells = "".join(
        f'<td class="grid-2-mobile" style="width:25%;padding:4px;vertical-align:top;">'
        f'<div style="background:rgba(255,255,255,0.09);border-radius:8px;padding:10px 8px;text-align:center;">'
        f'<div style="font-size:10px;font-weight:700;color:#94a3b8;letter-spacing:0.04em;">{lbl}</div>'
        f'<div style="font-size:18px;font-weight:800;color:{col};margin-top:3px;">{val}</div>'
        f'</div></td>'
        for lbl, val, col in hero_kpis
    )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>YouTube Daily Report</title>
  <style>
    @media only screen and (max-width: 600px) {{
      .outer-wrap {{ padding: 8px !important; }}
      .hero-pad {{ padding: 16px 14px !important; }}
      .card-pad {{ padding: 12px !important; }}
      .grid-2-mobile {{
        display: inline-block !important;
        width: 50% !important;
        box-sizing: border-box !important;
      }}
      .grid-3-mobile {{
        display: inline-block !important;
        width: 33.33% !important;
        box-sizing: border-box !important;
      }}
    }}
  </style>
</head>
<body class="outer-wrap" style="margin:0;padding:16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;-webkit-text-size-adjust:100%;">
  <div style="max-width:740px;margin:0 auto;">
    <div class="hero-pad" style="background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);background-color:#0f172a;color:#ffffff;border-radius:14px;padding:22px 20px;margin-bottom:16px;">
      <div style="font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#94a3b8;">Daily YouTube Performance Brief</div>
      <div style="font-size:22px;font-weight:800;margin-top:3px;line-height:1.2;">{"All " + str(len(reports)) + " channels" if not broken else f"{len(reports) - len(broken)} of {len(reports)} channels"}</div>
      <div style="font-size:12px;color:#cbd5e1;margin-top:4px;">{date_label} &bull; Whole-channel numbers. Green = new views since the last report</div>
      <table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;margin-top:12px;"><tr>
        {hero_kpi_cells}
      </tr></table>
    </div>
    {problems_html}
    {queue_html}
    {repackaged_html}
    {lift_html}
    {stalled_html}
    {comments_html}
    {trim_html}
    {''.join(channel_blocks)}
    <div style="text-align:center;font-size:11px;color:#64748b;padding:8px 0 18px 0;line-height:1.6;">
      Retention: <span style="color:#16a34a;">&#9632; &ge;70%</span> &nbsp; <span style="color:#f59e0b;">&#9632; 45&ndash;69%</span> &nbsp; <span style="color:#dc2626;">&#9632; &lt;45%</span> &nbsp;&bull;&nbsp; Automated via GitHub Actions
    </div>
  </div>
</body>
</html>"""
    return subject, doc


def send_email(subject: str, html_body: str) -> None:
    user = (os.environ.get("SMTP_USERNAME") or "").strip()
    passwd = (os.environ.get("SMTP_PASSWORD") or "").strip()
    to_email = (os.environ.get("NOTIFY_EMAIL_TO") or user).strip()

    if not user or not passwd:
        raise RuntimeError("SMTP_USERNAME and SMTP_PASSWORD secrets must be configured.")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"YT DAILY REPORTER <{user}>"
    msg["To"] = to_email
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=25) as server:
        server.starttls()
        server.login(user, passwd)
        server.sendmail(user, [to_email], msg.as_string())
    print(f"[EMAIL SENT] Delivered report to {to_email}")


def update_state(state: Dict[str, Any], reports: List[Dict[str, Any]]) -> None:
    """Remember what was shown. Broken channels keep their old values."""
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    shown: List[Dict[str, Any]] = []
    for rep in reports:
        if rep["status"] != "ok":
            continue
        shown.extend(rep["new_comments"])
        ch_state = state.setdefault("channels", {}).setdefault(rep["channel"], {})
        ch_state["life_views"] = rep["life_views"]
        if rep["comments_ok"]:
            ch_state["comments_checked_at"] = now_iso
        for v in rep["videos"]:
            state.setdefault("videos", {})[v["video_id"]] = {
                "views": v["views"], "likes": v["likes"], "comments": v["comments"]
            }
    shown.sort(key=lambda c: c["published_at"], reverse=True)
    state.setdefault("seen_comment_ids", []).extend(c["id"] for c in reversed(shown[:MAX_COMMENTS_SHOWN]))


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily YouTube Analytics HTML report + emailer.")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--days", type=int, default=28)
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()

    reports = [
        fetch_channel_data(label, env_var, limit=args.limit, days=args.days, state=state)
        for label, env_var in CHANNELS
    ]

    subject, html_doc = build_html_report(reports, days=args.days)
    HTML_OUT_PATH.write_text(html_doc, encoding="utf-8")
    print(f"[HTML SAVED] {HTML_OUT_PATH}")

    # Email first. If sending fails, nothing is marked as seen and the next run shows it again.
    send_email(subject, html_doc)
    update_state(state, reports)
    save_state(state)


if __name__ == "__main__":
    main()
