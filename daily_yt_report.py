#!/usr/bin/env python3
"""Short daily YouTube email for 4 channels: what to do today, winners, comments, one line per video.

It only reads YouTube. It never changes a video.

Secrets (environment variables): one base64 token pickle per channel (see CHANNELS),
SMTP_USERNAME, SMTP_PASSWORD (Gmail app password) and NOTIFY_EMAIL_TO.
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
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from statistics import median
from typing import Any, Dict, List, Optional, Tuple

from google.auth.transport.requests import Request
from googleapiclient.discovery import build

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

NPT = dt.timezone(dt.timedelta(hours=5, minutes=45))
REFILL_DAYS = float(os.environ.get("REFILL_DAYS", "3") or "3")  # warn when the queue ends sooner than this
GAP_WARN_DAYS = 7          # only gaps starting this soon become a task
WINNER_SCORE = 2.0         # times the channel's normal views
WINNER_MIN_VIEWS = 100
WINNER_MAX_AGE_DAYS = 7
REVIVAL_MIN_VIEWS = 100    # new views on an older video since the last report
MIN_VIDEOS_FOR_NORMAL = 5
MAX_COMMENTS_SHOWN = 15


# ---------- small helpers ----------

def parse_iso_duration(iso: str) -> int:
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", iso or "")
    if not m:
        return 0
    h, mn, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mn * 60 + s


def parse_iso_dt(iso: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat((iso or "").replace("Z", "+00:00"))
    except ValueError:
        return None


def day_label(d: dt.datetime, with_time: bool = False) -> str:
    d = d.astimezone(NPT)
    return f"{d:%a} {d.day} {d:%b}" + (f", {d:%I:%M %p}".replace(", 0", ", ") if with_time else "")


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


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
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"videos": {}, "channels": {}, "seen_comment_ids": [], "last_run": None}


def save_state(state: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # Oldest first, so trimming only ever drops the oldest entries
    state["seen_comment_ids"] = list(dict.fromkeys(state.get("seen_comment_ids", [])))[-8000:]
    state["winners_told"] = state.get("winners_told", [])[-500:]
    state["videos"] = dict(list(state.get("videos", {}).items())[-800:])
    state["last_run"] = dt.datetime.now(NPT).isoformat()
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- reading YouTube ----------

def fetch_new_comments(
    yt, own_channel_id: str, seen_ids: set, since: dt.datetime, max_pages: int = 3
) -> List[Dict[str, Any]]:
    """New viewer comments AND replies across the whole channel (any video, any age).

    Looks through the newest 300 threads. A reply on a thread older than those is not found.
    Errors are raised, so the caller can report them instead of showing "no comments".
    """
    found: Dict[str, Dict[str, Any]] = {}
    token = None
    for _ in range(max_pages):
        resp = yt.commentThreads().list(
            part="snippet,replies", allThreadsRelatedToChannelId=own_channel_id,
            order="time", maxResults=100, textFormat="plainText", pageToken=token,
        ).execute()
        for item in resp.get("items", []):
            sn = item["snippet"]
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
            thread = [(item["id"], sn["topLevelComment"]["snippet"], False)]
            thread += [(r["id"], r["snippet"], True) for r in replies]
            is_mine = lambda s: (s.get("authorChannelId") or {}).get("value", "") == own_channel_id
            my_times = [parse_iso_dt(s.get("publishedAt", "")) for _, s, _ in thread if is_mine(s)]
            for cid, snip, is_reply in thread:
                published = parse_iso_dt(snip.get("publishedAt", ""))
                if cid in seen_ids or is_mine(snip) or not published or published < since:
                    continue
                found[cid] = {
                    "id": cid,
                    "video_id": sn.get("videoId", ""),
                    "author": snip.get("authorDisplayName", "Viewer"),
                    "text": (snip.get("textDisplay") or "").strip(),
                    "published_at": snip.get("publishedAt", ""),
                    "is_reply": is_reply,
                    "answered": any(t and t > published for t in my_times),
                }
        token = resp.get("nextPageToken")
        if not token:
            break
    return sorted(found.values(), key=lambda c: c["published_at"], reverse=True)


def find_schedule_gaps(
    scheduled: List[dt.datetime], published: List[dt.datetime], now: dt.datetime
) -> List[Dict[str, Any]]:
    """Stretches with no upload that are longer than this channel's usual rhythm."""
    recent = sorted(published, reverse=True)[:11]
    steps = [(a - b).total_seconds() / 3600.0 for a, b in zip(recent, recent[1:])]
    limit_h = max(42.0, (median(steps) if steps else 24.0) * 1.75)
    gaps: List[Dict[str, Any]] = []
    prev = recent[0] if recent else now
    for nxt in sorted(scheduled):
        if (nxt - prev).total_seconds() / 3600.0 > limit_h:
            gaps.append({"from": max(prev, now), "to": nxt})
        prev = nxt
    return gaps


def fetch_channel_totals(yta, days: int) -> Dict[str, Any]:
    """Whole-channel numbers for the last `days` full days, plus the views of a usual day."""
    today = dt.datetime.now(dt.timezone.utc).date()
    rows = yta.reports().query(
        ids="channel==MINE",
        startDate=(today - dt.timedelta(days=days)).isoformat(),
        endDate=(today - dt.timedelta(days=1)).isoformat(),
        dimensions="day",
        sort="day",
        metrics="views,estimatedMinutesWatched,subscribersGained,subscribersLost",
    ).execute().get("rows") or []
    return {
        "views": sum(int(r[1]) for r in rows),
        "watch_min": sum(float(r[2]) for r in rows),
        "subs_net": sum(int(r[3]) - int(r[4]) for r in rows),
        "usual_day": median(int(r[1]) for r in rows) if rows else None,
    }


def add_scores(videos: List[Dict[str, Any]]) -> None:
    """score = views divided by the normal (middle) views of this channel's other videos of the same kind."""
    for v in videos:
        peers = [
            p["views"] for p in videos
            if p is not v and p["is_short"] == v["is_short"] and 3 <= p["age_days"] <= 90
        ]
        normal = median(peers) if len(peers) >= MIN_VIDEOS_FOR_NORMAL else None
        v["normal"] = normal
        v["score"] = v["views"] / normal if normal else None


def fetch_channel_data(label: str, env_var: str, limit: int, days: int, state: Dict[str, Any]) -> Dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc)
    out: Dict[str, Any] = {
        "channel": label, "status": "ok", "error": None, "warnings": [],
        "subs": 0, "life_views": None, "new_views": None, "totals": None,
        "queue": {"count": 0, "last": None, "gaps": []},
        "videos": [], "limit": limit, "new_comments": [], "comments_ok": False,
    }
    try:
        creds = load_credentials_from_env(env_var)
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)

        ch_resp = yt.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
        if not ch_resp.get("items"):
            raise RuntimeError("No channel found for token")
        ch = ch_resp["items"][0]
        out["subs"] = int(ch["statistics"].get("subscriberCount", 0))
        out["life_views"] = int(ch["statistics"].get("viewCount", 0))
        prev_channel = (state.get("channels") or {}).get(label) or {}
        try:
            out["totals"] = fetch_channel_totals(yta, days)
        except Exception as e:
            out["warnings"].append(f"{days}-day numbers could not be read ({type(e).__name__})")

        # The uploads playlist can miss scheduled Shorts, so search is used as well
        uploads_id = ch["contentDetails"]["relatedPlaylists"]["uploads"]
        ids = [
            i["snippet"]["resourceId"]["videoId"]
            for i in yt.playlistItems().list(part="snippet", playlistId=uploads_id, maxResults=50).execute().get("items", [])
        ]
        try:
            found = yt.search().list(part="snippet", forMine=True, type="video", order="date", maxResults=50).execute()
            ids += [i["id"]["videoId"] for i in found.get("items", []) if (i.get("id") or {}).get("videoId")]
        except Exception as e:
            out["warnings"].append(f"Schedule may be incomplete ({type(e).__name__})")
        ids = list(dict.fromkeys(ids))

        scheduled: List[dt.datetime] = []
        titles: Dict[str, str] = {}
        prev_videos = state.get("videos", {})
        for i in range(0, len(ids), 50):
            resp = yt.videos().list(part="snippet,statistics,contentDetails,status", id=",".join(ids[i:i + 50])).execute()
            for v in resp.get("items", []):
                titles[v["id"]] = v["snippet"]["title"]
                st = v.get("status", {})
                publish_at = parse_iso_dt(st.get("publishAt", ""))
                if publish_at and publish_at > now:
                    scheduled.append(publish_at)
                    continue
                published = parse_iso_dt(v["snippet"].get("publishedAt", ""))
                if st.get("privacyStatus") != "public" or not published:
                    continue
                views = int(v.get("statistics", {}).get("viewCount", 0))
                prev = prev_videos.get(v["id"])
                seconds = parse_iso_duration(v.get("contentDetails", {}).get("duration", ""))
                out["videos"].append({
                    "video_id": v["id"], "title": v["snippet"]["title"], "published": published,
                    "age_days": (now - published).total_seconds() / 86400.0,
                    "is_short": 0 < seconds <= 180, "views": views,
                    "new_views": views - prev["views"] if prev else None, "watched_pct": None,
                })
        out["videos"].sort(key=lambda v: v["published"], reverse=True)
        add_scores(out["videos"])

        # YouTube updates the channel total slower than the videos, so take the higher of the two
        known = [v["new_views"] for v in out["videos"] if v["new_views"] is not None]
        if prev_channel.get("life_views") is not None:
            out["new_views"] = max(out["life_views"] - prev_channel["life_views"], sum(known), 0)

        if scheduled:
            scheduled.sort()
            out["queue"] = {
                "count": len(scheduled), "last": scheduled[-1],
                "gaps": find_schedule_gaps(scheduled, [v["published"] for v in out["videos"]], now),
            }

        # Detailed stats arrive 1-3 days late: only show them when they cover at least half of the views
        newest = out["videos"][:limit]
        if newest:
            try:
                resp = yta.reports().query(
                    ids="channel==MINE", dimensions="video",
                    startDate=min(v["published"] for v in newest).date().isoformat(), endDate=now.date().isoformat(),
                    filters=f"video=={','.join(v['video_id'] for v in newest)}",
                    metrics="views,averageViewPercentage",
                ).execute()
                stats = {r[0]: (int(r[1]), float(r[2])) for r in resp.get("rows") or []}
                for v in newest:
                    counted, pct = stats.get(v["video_id"], (0, 0.0))
                    if counted >= 20 and counted >= v["views"] * 0.5:
                        v["watched_pct"] = pct
            except Exception as e:
                out["warnings"].append(f"Watched % could not be read ({type(e).__name__})")

        # Comments: 72h overlap with the last good check, already-shown ids are skipped
        checked = parse_iso_dt(prev_channel.get("comments_checked_at", "")) or now
        try:
            out["new_comments"] = fetch_new_comments(
                yt, ch["id"], set(state.get("seen_comment_ids", [])), checked - dt.timedelta(hours=72)
            )
            out["comments_ok"] = True
            missing = list(dict.fromkeys(
                c["video_id"] for c in out["new_comments"] if c["video_id"] and c["video_id"] not in titles
            ))
            for i in range(0, len(missing), 50):
                for v in yt.videos().list(part="snippet", id=",".join(missing[i:i + 50])).execute().get("items", []):
                    titles[v["id"]] = v["snippet"]["title"]
        except Exception as e:
            out["warnings"].append(f"Comments could not be fully read ({type(e).__name__})")
        for c in out["new_comments"]:
            c["video_title"] = titles.get(c["video_id"], "your channel")

    except Exception as e:
        out["status"] = "error"
        out["login_problem"] = type(e).__name__ == "RefreshError" or "Missing secret" in str(e)
        out["error"] = (
            f"The login stopped working. Make a new token and update the GitHub secret {env_var}"
            if out["login_problem"] else f"It could not be read ({type(e).__name__}: {str(e)[:160]})"
        )
    return out


# ---------- deciding what matters ----------

def find_winners(reports: List[Dict[str, Any]]) -> List[Tuple[str, Dict[str, Any], str]]:
    """(channel, video, kind): 'new' = a fresh video far above normal, 'back' = an older one picking up again."""
    found = []
    for rep in reports:
        for v in rep["videos"]:
            if v["age_days"] <= WINNER_MAX_AGE_DAYS:
                if (v["score"] or 0) >= WINNER_SCORE and v["views"] >= WINNER_MIN_VIEWS:
                    found.append((rep["channel"], v, "new"))
            elif (v["new_views"] or 0) >= REVIVAL_MIN_VIEWS:
                found.append((rep["channel"], v, "back"))
    fresh = sorted((w for w in found if w[2] == "new"), key=lambda w: -w[1]["score"])
    back = sorted((w for w in found if w[2] == "back"), key=lambda w: -w[1]["new_views"])
    return fresh[:4] + back[:2]


def find_tasks(reports, winners, comments, told: set, now: dt.datetime) -> List[Dict[str, Any]]:
    """The things to do today, most urgent first. Only the first 3 are shown."""
    tasks: List[Dict[str, Any]] = []
    for rep in reports:
        if rep["status"] != "ok":
            tasks.append({"title": f'Fix {rep["channel"]}', "why": f'{rep["error"]}.'})
    refill = []
    for rep in reports:
        last = rep["queue"]["last"]
        if rep["status"] == "ok" and (not last or (last - now).total_seconds() < REFILL_DAYS * 86400):
            refill.append((last or now, rep["channel"], f"last video is {day_label(last)}" if last else "nothing is scheduled"))
    if refill:
        refill.sort()
        tasks.append({
            "title": "Refill " + " and ".join(r[1] for r in refill) if len(refill) < 3 else f"Refill {len(refill)} channels",
            "why": ". ".join(f"{r[1]}: {r[2]}" for r in refill) + ".",
        })
    for rep in reports:
        for g in rep["queue"]["gaps"]:
            if (g["from"] - now).days < GAP_WARN_DAYS:
                tasks.append({
                    "title": f'Fill a gap on {rep["channel"]}',
                    "why": f'Nothing goes out between {day_label(g["from"], True)} and {day_label(g["to"], True)}.',
                })
                break
    asked = set()
    for channel, v, kind in winners:  # best first, one task per channel
        if kind == "new" and v["video_id"] not in told and channel not in asked:
            asked.add(channel)
            tasks.append({
                "title": f"Make a follow-up on {channel}",
                "why": f'"{v["title"]}" has {v["score"]:.1f}x its normal views. Make the next one in the same style.',
                "winner_ids": [w["video_id"] for c, w, _ in winners if c == channel],
            })
    waiting = [c for _, c in comments if not c["answered"]]
    if waiting:
        tasks.append({"title": f"Reply to {plural(len(waiting), 'comment')}", "why": "They are listed below without an answer from you."})
    return tasks[:3]


# ---------- the email ----------

GREEN, RED, AMBER, GREY, INK = "#15803d", "#b91c1c", "#b45309", "#64748b", "#0f172a"


def esc(s: Any) -> str:
    return html.escape(str(s))


def short(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


def section(title: str, body: str, border: str = "#e2e8f0", bg: str = "#ffffff") -> str:
    return (
        f'<div style="background:{bg};border:1px solid {border};border-radius:12px;padding:14px 16px;margin:0 0 14px 0;">'
        f'<div style="font-size:15px;font-weight:700;color:{INK};margin:0 0 8px 0;">{title}</div>{body}</div>'
    )


def score_text(v: Dict[str, Any]) -> Tuple[str, str]:
    """(text, colour) for how a video does against its own channel's normal."""
    score = v["score"]
    if score is None:
        return "no normal yet", GREY
    if score >= WINNER_SCORE:
        return f"{score:.1f}x normal", GREEN
    if v["age_days"] < 3:
        return ("above normal", GREEN) if score >= 1 else ("too early", GREY)
    if score >= 0.7:
        return "normal", GREY
    return "below normal", RED if score < 0.3 else AMBER


def build_html_report(
    reports: List[Dict[str, Any]], days: int, state: Dict[str, Any]
) -> Tuple[str, str, Dict[str, Any]]:
    """Returns (subject, html, shown). `shown` is what update_state must remember after the email is sent."""
    now = dt.datetime.now(dt.timezone.utc)
    ok = [r for r in reports if r["status"] == "ok"]
    comments = sorted(
        ((r["channel"], c) for r in ok for c in r["new_comments"]), key=lambda p: p[1]["published_at"], reverse=True
    )
    winners = find_winners(ok)
    tasks = find_tasks(reports, winners, comments, set(state.get("winners_told", [])), now)
    last_run = parse_iso_dt(state.get("last_run") or "")
    hours = (now - last_run).total_seconds() / 3600.0 if last_run else None

    measured = [r for r in ok if r["new_views"] is not None]
    new_views = sum(r["new_views"] for r in measured) if measured else None
    with_totals = [r["totals"] for r in ok if r["totals"]]
    usual = sum(t["usual_day"] or 0 for t in with_totals)

    # Top: three numbers
    numbers = [
        (f"+{new_views:,}" if new_views is not None else "-", "new views"),
        (f"{sum(t['views'] for t in with_totals):,}" if with_totals else "-", f"views in {days} days"),
        (f"{sum(t['subs_net'] for t in with_totals):+,}" if with_totals else "-", f"subscribers in {days} days"),
    ]
    number_cells = "".join(
        f'<td style="width:33%;vertical-align:top;padding:0 6px 0 0;"><div style="font-size:22px;font-weight:700;color:#ffffff;">{n}</div>'
        f'<div style="font-size:12px;color:#cbd5e1;">{label}</div></td>' for n, label in numbers
    )
    since = ""
    if hours is not None:
        since = f"New views are since {day_label(last_run, True)} ({hours:.0f} hours). A usual full day is about {usual:,.0f}."
    top = (
        f'<div style="background:{INK};border-radius:12px;padding:18px 16px;margin:0 0 14px 0;">'
        f'<div style="font-size:13px;color:#cbd5e1;margin:0 0 10px 0;">{day_label(now)} &middot; '
        f'{"all " + str(len(reports)) if len(ok) == len(reports) else f"{len(ok)} of {len(reports)}"} channels</div>'
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;"><tr>{number_cells}</tr></table>'
        f'<div style="font-size:12px;color:#94a3b8;margin:10px 0 0 0;">{since}</div></div>'
    )

    # Do this today
    if tasks:
        rows = "".join(
            f'<tr><td style="width:26px;vertical-align:top;font-size:15px;font-weight:700;color:{AMBER};padding:6px 0;">{i}.</td>'
            f'<td style="vertical-align:top;padding:6px 0;"><div style="font-size:15px;font-weight:700;color:{INK};">{esc(t["title"])}</div>'
            f'<div style="font-size:13px;color:#475569;line-height:1.45;">{esc(t["why"])}</div></td></tr>'
            for i, t in enumerate(tasks, 1)
        )
        todo = section("Do this today", f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;">{rows}</table>', "#fcd34d", "#fffbeb")
    else:
        todo = section("Nothing urgent today", '<div style="font-size:13px;color:#475569;">Every channel has videos scheduled and no comment is waiting.</div>', "#bbf7d0", "#f0fdf4")

    warnings = [f'{r["channel"]}: {w}' for r in ok for w in r["warnings"]]
    warn_html = section(
        "Some numbers are missing",
        "".join(f'<div style="font-size:13px;color:#475569;">{esc(w)}</div>' for w in warnings), "#fecaca", "#fef2f2",
    ) if warnings else ""

    # Winners
    win_html = ""
    if winners:
        rows = ""
        for channel, v, kind in winners:
            if kind == "new":
                note = f'{v["views"]:,} views, {v["score"]:.1f}x normal ({v["normal"]:,.0f})'
            else:
                note = f'Older video picking up again: +{v["new_views"]:,} views, {v["views"]:,} in total'
            rows += (
                f'<div style="padding:6px 0;"><a href="{watch_url(v["video_id"])}" style="font-size:14px;font-weight:700;color:{INK};text-decoration:none;">{esc(short(v["title"], 80))}</a>'
                f'<div style="font-size:13px;color:{GREEN};">{note} <span style="color:{GREY};">&middot; {esc(channel)}</span></div></div>'
            )
        win_html = section("Winners", rows, "#bbf7d0", "#f0fdf4")

    # Comments
    if comments:
        rows = ""
        for channel, c in comments[:MAX_COMMENTS_SHOWN]:
            link = f'{watch_url(c["video_id"])}&amp;lc={esc(c["id"])}'
            status = f'<span style="color:{GREEN};">answered</span>' if c["answered"] else f'<a href="{link}" style="color:#2563eb;">reply</a>'
            rows += (
                f'<div style="padding:7px 0;border-top:1px solid #e2e8f0;"><div style="font-size:14px;color:{INK};line-height:1.45;">{esc(short(c["text"], 260))}</div>'
                f'<div style="font-size:12px;color:{GREY};">{esc(c["author"])}{" (reply)" if c["is_reply"] else ""} &middot; {esc(channel)}, {esc(short(c["video_title"], 45))} &middot; {status}</div></div>'
            )
        extra = len(comments) - MAX_COMMENTS_SHOWN
        if extra > 0:
            rows += f'<div style="font-size:12px;color:{GREY};padding:7px 0 0 0;">{extra} more will come in the next report.</div>'
        comments_html = section(f"New comments ({len(comments)})", rows)
    else:
        comments_html = ""

    # One block per channel, one line per video
    blocks = ""
    for r in reports:
        if r["status"] != "ok":
            blocks += section(esc(r["channel"]), f'<div style="font-size:13px;color:{RED};">No numbers today: {esc(r["error"])}.</div>', "#fecaca")
            continue
        q = r["queue"]
        queue = f'{plural(q["count"], "video")} scheduled, until {day_label(q["last"])}' if q["last"] else "Nothing scheduled"
        q_low = not q["last"] or (q["last"] - now).total_seconds() < REFILL_DAYS * 86400
        facts = [f'<span style="color:{RED if q_low else GREY};">{queue}</span>']
        if q["gaps"]:
            facts.append(f'<span style="color:{RED};">{plural(len(q["gaps"]), "gap")}, first after {day_label(q["gaps"][0]["from"], True)}</span>')
        if r["new_views"] is not None:
            facts.append(f'+{r["new_views"]:,} new views')
        facts.append(f'{r["subs"]:,} subscribers')
        rows = ""
        for v in r["videos"][: r["limit"]]:
            text, colour = score_text(v)
            new = f' <span style="color:{GREEN};">+{v["new_views"]:,}</span>' if (v["new_views"] or 0) > 0 else ""
            watched = f' &middot; {v["watched_pct"]:.0f}% watched' if v["watched_pct"] is not None else ""
            rows += (
                f'<tr><td style="padding:7px 8px 7px 0;border-top:1px solid #e2e8f0;vertical-align:top;">'
                f'<a href="{watch_url(v["video_id"])}" style="font-size:13px;color:{INK};text-decoration:none;line-height:1.35;">{esc(short(v["title"], 70))}</a>'
                f'<div style="font-size:12px;color:{GREY};">{"Short" if v["is_short"] else "Long"}, {day_label(v["published"])}{watched}</div></td>'
                f'<td style="padding:7px 0;border-top:1px solid #e2e8f0;vertical-align:top;text-align:right;white-space:nowrap;">'
                f'<div style="font-size:13px;font-weight:700;color:{INK};">{v["views"]:,}{new}</div>'
                f'<div style="font-size:12px;color:{colour};">{text}</div></td></tr>'
            )
        blocks += section(
            esc(r["channel"]),
            f'<div style="font-size:12px;color:{GREY};margin:-4px 0 8px 0;line-height:1.5;">{" &middot; ".join(facts)}</div>'
            f'<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;">{rows}</table>',
        )

    bits = []
    broken = [r["channel"] for r in reports if r["status"] != "ok"]
    if broken:
        bits.append("🔴 " + ", ".join(broken) + " not working")
    bits.append(f"{len(tasks)} to do" if tasks else "nothing urgent")
    if winners:
        bits.append(plural(len(winners), "winner"))
    if new_views is not None:
        bits.append(f"+{new_views:,} views")
    if comments:
        bits.append(plural(len(comments), "new comment"))
    subject = f"📊 YouTube {day_label(now)}: " + ", ".join(bits)

    doc = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>YouTube daily report</title></head>'
        '<body style="margin:0;padding:12px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\',Roboto,Helvetica,Arial,sans-serif;">'
        f'<div style="max-width:620px;margin:0 auto;">{top}{todo}{warn_html}{win_html}{comments_html}{blocks}'
        f'<div style="font-size:12px;color:{GREY};line-height:1.5;padding:0 4px 12px 4px;">Normal = the middle view count of the channel\'s other recent Shorts (or long videos). '
        'This report never changes your videos.</div></div></body></html>'
    )
    shown = {
        "comments": [c for _, c in comments[:MAX_COMMENTS_SHOWN]],
        "hidden_comments": [(ch, c) for ch, c in comments[MAX_COMMENTS_SHOWN:]],
        "winners": [i for t in tasks for i in t.get("winner_ids", [])],
    }
    return subject, doc, shown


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


def update_state(state: Dict[str, Any], reports: List[Dict[str, Any]], shown: Dict[str, Any]) -> None:
    """Remember what was shown. Broken channels keep their old values."""
    now = dt.datetime.now(dt.timezone.utc)
    for rep in reports:
        if rep["status"] != "ok":
            continue
        ch_state = state.setdefault("channels", {}).setdefault(rep["channel"], {})
        ch_state["life_views"] = rep["life_views"]
        if rep["comments_ok"]:
            # Comments that did not fit must still be inside the 72h window next time
            waiting = [parse_iso_dt(c["published_at"]) for ch, c in shown["hidden_comments"] if ch == rep["channel"]]
            ch_state["comments_checked_at"] = min([now] + [t + dt.timedelta(hours=71) for t in waiting]).isoformat()
        videos = state.setdefault("videos", {})
        for v in rep["videos"]:
            videos.pop(v["video_id"], None)
            videos[v["video_id"]] = {"views": v["views"]}
    state.setdefault("seen_comment_ids", []).extend(c["id"] for c in reversed(shown["comments"]))
    state.setdefault("winners_told", []).extend(shown["winners"])


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily YouTube email.")
    parser.add_argument("--limit", type=int, default=5, help="newest videos listed per channel")
    parser.add_argument("--days", type=int, default=28)
    args = parser.parse_args()

    state = load_state()
    reports = [fetch_channel_data(label, env, args.limit, args.days, state) for label, env in CHANNELS]
    subject, html_doc, shown = build_html_report(reports, args.days, state)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HTML_OUT_PATH.write_text(html_doc, encoding="utf-8")
    print(f"[HTML SAVED] {len(html_doc.encode()) / 1024:.0f} KB (Gmail cuts at 102 KB)")

    # Email first. If sending fails, nothing is marked as seen and the next run shows it again.
    send_email(subject, html_doc)
    update_state(state, reports, shown)
    save_state(state)


if __name__ == "__main__":
    main()
