#!/usr/bin/env python3
"""Daily visual YouTube Analytics report generator & emailer (GitHub Actions + local friendly).

Reads the 4 channel OAuth tokens from base64-encoded environment variables:
  - YT_TOKEN_ND_EXPLAINS
  - YT_TOKEN_SOULBOUND_STUDIO
  - YT_TOKEN_RENUS_DIVINE_DIARY
  - YT_TOKEN_SIMPLY_EXPLAINED_3D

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

NPT = dt.timezone(dt.timedelta(hours=5, minutes=45))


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
    state["seen_comment_ids"] = state.get("seen_comment_ids", [])[-2000:]
    state["last_run"] = dt.datetime.now(NPT).isoformat()
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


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
    yt, vid: str, own_channel_id: str, seen_ids: set, is_first_run: bool
) -> Tuple[List[Dict[str, Any]], List[str]]:
    new_comments: List[Dict[str, Any]] = []
    discovered_ids: List[str] = []
    try:
        resp = yt.commentThreads().list(
            part="snippet", videoId=vid, order="time", maxResults=15, textFormat="plainText"
        ).execute()
    except Exception:
        return [], []

    for item in resp.get("items", []):
        cid = item["id"]
        discovered_ids.append(cid)
        if cid in seen_ids:
            continue
        top = item["snippet"]["topLevelComment"]["snippet"]
        author_cid = (top.get("authorChannelId") or {}).get("value", "")
        if author_cid == own_channel_id:
            continue
        published = top.get("publishedAt", "")
        if is_first_run and published:
            try:
                p_dt = dt.datetime.fromisoformat(published.replace("Z", "+00:00"))
                if (dt.datetime.now(dt.timezone.utc) - p_dt).total_seconds() > 48 * 3600:
                    continue
            except Exception:
                pass
        new_comments.append({
            "id": cid,
            "author": top.get("authorDisplayName", "Viewer"),
            "text": (top.get("textDisplay") or "").strip(),
            "published_at": published,
            "likes": int(top.get("likeCount", 0)),
        })
    return new_comments, discovered_ids


def fetch_channel_data(
    label: str, env_var: str, limit: int, days: int, state: Dict[str, Any], is_first_run: bool
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "channel": label,
        "status": "ok",
        "error": None,
        "subs": 0,
        "videos": [],
        "all_seen_ids": [],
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

        pl_items = yt.playlistItems().list(
            part="snippet", playlistId=uploads_id, maxResults=max(1, min(limit, 50))
        ).execute().get("items", [])
        video_ids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]
        if not video_ids:
            return out

        vid_resp = yt.videos().list(
            part="snippet,statistics,contentDetails", id=",".join(video_ids)
        ).execute()
        vid_map = {v["id"]: v for v in vid_resp.get("items", [])}

        end_date = dt.date.today().isoformat()
        start_date = (dt.date.today() - dt.timedelta(days=days)).isoformat()

        analytics_map: Dict[str, Dict[str, Any]] = {}
        try:
            a_resp = yta.reports().query(
                ids="channel==MINE",
                startDate=start_date,
                endDate=end_date,
                dimensions="video",
                filters=f"video=={','.join(video_ids)}",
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
            out["analytics_warning"] = str(e)

        prev_videos = state.get("videos", {})
        seen_ids = set(state.get("seen_comment_ids", []))

        for vid in video_ids:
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

            new_cmts, disc_ids = fetch_new_comments(yt, vid, ch_id, seen_ids, is_first_run)
            out["all_seen_ids"].extend(disc_ids)

            out["videos"].append({
                "video_id": vid,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "title": v["snippet"]["title"],
                "published_at": v["snippet"]["publishedAt"],
                "duration_sec": dur_sec,
                "format": "Short" if 0 < dur_sec <= 75 else "Long-form",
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
                "new_comments": new_cmts,
            })

    except Exception as e:
        out["status"] = "error"
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def render_retention_bars(buckets: List[int]) -> str:
    cells = []
    for i, pct in enumerate(buckets):
        bar_h = max(3, int(round(pct * 0.34)))
        color = "#16a34a" if pct >= 70 else ("#f59e0b" if pct >= 45 else "#dc2626")
        cells.append(
            f'<td style="vertical-align:bottom;text-align:center;padding:0 2px;width:10%;">'
            f'<div style="height:{bar_h}px;background:{color};border-radius:3px 3px 0 0;margin:0 auto;"></div>'
            f'<div style="font-size:9px;color:#64748b;margin-top:2px;">{(i+1)*10}%</div>'
            f'</td>'
        )
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        'style="width:100%;max-width:340px;margin:8px 0 4px 0;border-collapse:collapse;">'
        '<tr>' + "".join(cells) + '</tr></table>'
    )


def build_html_report(reports: List[Dict[str, Any]], days: int) -> Tuple[str, str]:
    now_npt = dt.datetime.now(NPT)
    date_label = now_npt.strftime("%a, %b %d, %Y • %H:%M NPT")

    total_views = 0
    total_delta = 0
    total_watch = 0.0
    total_subs_net = 0
    all_new_comments: List[Tuple[str, Dict[str, Any], Dict[str, Any]]] = []
    trim_alerts: List[Tuple[str, Dict[str, Any]]] = []

    for rep in reports:
        if rep["status"] != "ok":
            continue
        for v in rep["videos"]:
            total_views += v["views"]
            if v["views_delta"] is not None:
                total_delta += v["views_delta"]
            if v["watch_min"] is not None:
                total_watch += v["watch_min"]
            if v["subs_gained"] is not None:
                total_subs_net += v["subs_gained"] - (v["subs_lost"] or 0)
            for c in v["new_comments"]:
                all_new_comments.append((rep["channel"], v, c))
            ret = v.get("retention")
            if ret and (ret.get("trim_zone") or (ret.get("worst_drop_pts", 0) >= 18)):
                trim_alerts.append((rep["channel"], v))

    delta_badge = f" ({fmt_delta(total_delta)})" if total_delta else ""
    cmt_count = len(all_new_comments)
    subject = f"📊 YouTube Daily Report ({now_npt.strftime('%b %d')}) • {total_views:,}v{delta_badge} • {cmt_count} new cmt"

    if all_new_comments:
        rows = [
            f'<tr><td style="padding:10px 12px;border-bottom:1px solid #e2e8f0;font-size:13px;">'
            f'<div style="color:#0f172a;"><b>{html.escape(c["author"])}</b> '
            f'<span style="color:#64748b;font-size:11px;">on {html.escape(ch_name)} • '
            f'<a href="{v["url"]}" style="color:#2563eb;text-decoration:none;">{html.escape(v["title"][:45])}</a></span></div>'
            f'<div style="margin-top:4px;color:#334155;">{html.escape(c["text"])}</div>'
            f'</td></tr>'
            for ch_name, v, c in all_new_comments[:12]
        ]
        comments_html = (
            '<div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;padding:14px 16px;margin-bottom:16px;">'
            f'<div style="font-size:13px;font-weight:700;color:#1d4ed8;margin-bottom:6px;">💬 New Viewer Comments ({cmt_count})</div>'
            '<table role="presentation" style="width:100%;border-collapse:collapse;background:#ffffff;border-radius:8px;overflow:hidden;">'
            + "".join(rows) + '</table></div>'
        )
    else:
        comments_html = (
            '<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:10px 14px;margin-bottom:16px;font-size:13px;color:#475569;">'
            '💬 <b>No new viewer comments</b> since the last check.</div>'
        )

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
                f'<li style="margin:6px 0;font-size:13px;color:#334155;">'
                f'<b>{html.escape(ch_name)}</b> — <a href="{v["url"]}" style="color:#b45309;text-decoration:none;font-weight:600;">{html.escape(v["title"][:42])}</a>: {note}</li>'
            )
        trim_html = (
            '<div style="background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:14px 16px;margin-bottom:20px;">'
            '<div style="font-size:13px;font-weight:700;color:#b45309;margin-bottom:4px;">✂️ Drop-Off & Trim Watchlist</div>'
            '<ul style="margin:4px 0 0 18px;padding:0;">' + "".join(items) + '</ul></div>'
        )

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
                f'<span style="color:#16a34a;font-size:11px;font-weight:600;"> ({fmt_delta(v["views_delta"])})</span>'
                if v["views_delta"] and v["views_delta"] > 0
                else ""
            )
            status_badge = (
                '<span style="background:#dcfce7;color:#15803d;padding:2px 7px;border-radius:999px;font-size:10px;font-weight:700;">OK</span>'
                if v["analytics_ready"]
                else '<span style="background:#f1f5f9;color:#64748b;padding:2px 7px;border-radius:999px;font-size:10px;font-weight:700;">LAG 24-48H</span>'
            )
            fmt_badge = f'<span style="background:#e2e8f0;color:#334155;padding:2px 6px;border-radius:4px;font-size:10px;">{v["format"]} • {fmt_sec(v["duration_sec"])}</span>'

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

            kpi_row = (
                '<table role="presentation" style="width:100%;border-collapse:collapse;margin:8px 0;"><tr>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">VIEWS</div><div style="font-size:14px;font-weight:700;color:#0f172a;">{v["views"]:,}{delta_html}</div></td>'
                '<td style="width:4px;"></td>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">AVD</div><div style="font-size:14px;font-weight:700;color:#0f172a;">{avd_val}</div></td>'
                '<td style="width:4px;"></td>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">APV%</div><div style="font-size:14px;font-weight:700;color:{apv_color};">{apv_val}</div></td>'
                '<td style="width:4px;"></td>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">WATCH</div><div style="font-size:14px;font-weight:700;color:#0f172a;">{watch_val}</div></td>'
                '<td style="width:4px;"></td>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">LIKES / CMT</div><div style="font-size:13px;font-weight:700;color:#0f172a;">{v["likes"]} / {v["comments"]}</div></td>'
                '<td style="width:4px;"></td>'
                f'<td style="padding:4px 6px;background:#f8fafc;border-radius:6px;text-align:center;"><div style="font-size:10px;color:#64748b;">SUBS / SHR</div><div style="font-size:13px;font-weight:700;color:#0f172a;">{subs_val} • {shares_val}</div></td>'
                '</tr></table>'
            )

            ret_block = ""
            if v.get("retention"):
                ret = v["retention"]
                trim_line = ""
                if ret.get("trim_zone"):
                    tz = ret["trim_zone"]
                    trim_line = f' • <span style="color:#b45309;"><b>Trim zone:</b> {tz["label"]} (rel {tz["avg_rrp"]}×)</span>'
                ret_block = (
                    '<div style="margin-top:6px;padding:8px 10px;background:#fcfcfd;border:1px solid #e2e8f0;border-radius:8px;">'
                    f'<div style="font-size:11px;color:#334155;"><b>Retention curve</b> • Hook (10%): <b>{ret["hook_pct"]}%</b> • '
                    f'Steepest drop: <b>{ret["worst_drop_label"]}</b> (-{ret["worst_drop_pts"]} pts){trim_line}</div>'
                    + render_retention_bars(ret["buckets"])
                    + '</div>'
                )

            country_block = ""
            if v.get("countries"):
                pills = [
                    f'<span style="display:inline-block;background:#f1f5f9;border-radius:999px;padding:2px 8px;margin:2px 4px 2px 0;font-size:11px;color:#334155;">'
                    f'{country_flag(c["code"])} {c["code"]} <b>{c["pct"]}%</b></span>'
                    for c in v["countries"]
                ]
                country_block = f'<div style="margin-top:6px;font-size:11px;color:#64748b;">Audience: {"".join(pills)}</div>'

            video_cards.append(
                '<div style="border-top:1px solid #e2e8f0;padding:12px 0;">'
                f'<div style="margin-bottom:4px;">{status_badge} {fmt_badge} <span style="font-size:11px;color:#64748b;margin-left:4px;">{v["published_at"][:10]}</span></div>'
                f'<div style="font-size:14px;font-weight:700;margin-bottom:4px;"><a href="{v["url"]}" style="color:#0f172a;text-decoration:none;">{html.escape(v["title"])}</a></div>'
                + kpi_row + ret_block + country_block + '</div>'
            )

        channel_blocks.append(
            '<div style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:16px 18px;margin-bottom:18px;">'
            f'<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;">'
            f'<div style="font-size:16px;font-weight:800;color:#0f172a;">{html.escape(rep["channel"])}</div>'
            f'<div style="font-size:12px;color:#64748b;">{rep["subs"]:,} subscribers</div>'
            '</div>' + "".join(video_cards) + '</div>'
        )

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>YouTube Daily Report</title></head>
<body style="margin:0;padding:16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;">
  <div style="max-width:740px;margin:0 auto;">
    <div style="background:linear-gradient(135deg,#0f172a 0%,#1e293b 100%);color:#ffffff;border-radius:14px;padding:22px 24px;margin-bottom:16px;">
      <div style="font-size:11px;letter-spacing:0.08em;text-transform:uppercase;color:#94a3b8;">Daily YouTube Performance Brief</div>
      <div style="font-size:22px;font-weight:800;margin-top:2px;">All 4 Active Channels</div>
      <div style="font-size:12px;color:#cbd5e1;margin-top:2px;">{date_label} • Analytics window: last {days} days</div>
      <table role="presentation" style="width:100%;border-collapse:collapse;margin-top:14px;"><tr>
        <td style="padding:8px 10px;background:rgba(255,255,255,0.08);border-radius:8px;text-align:center;">
          <div style="font-size:10px;color:#94a3b8;">TOTAL VIEWS</div>
          <div style="font-size:18px;font-weight:800;">{total_views:,}{f' <span style="font-size:11px;color:#4ade80;">{fmt_delta(total_delta)}</span>' if total_delta else ''}</div>
        </td>
        <td style="width:8px;"></td>
        <td style="padding:8px 10px;background:rgba(255,255,255,0.08);border-radius:8px;text-align:center;">
          <div style="font-size:10px;color:#94a3b8;">WATCH TIME</div>
          <div style="font-size:18px;font-weight:800;">{total_watch:.1f}m</div>
        </td>
        <td style="width:8px;"></td>
        <td style="padding:8px 10px;background:rgba(255,255,255,0.08);border-radius:8px;text-align:center;">
          <div style="font-size:10px;color:#94a3b8;">NET SUBS</div>
          <div style="font-size:18px;font-weight:800;">{total_subs_net:+d}</div>
        </td>
        <td style="width:8px;"></td>
        <td style="padding:8px 10px;background:rgba(255,255,255,0.08);border-radius:8px;text-align:center;">
          <div style="font-size:10px;color:#94a3b8;">NEW COMMENTS</div>
          <div style="font-size:18px;font-weight:800;color:{'#93c5fd' if cmt_count else '#e2e8f0'};">{cmt_count}</div>
        </td>
      </tr></table>
    </div>
    {comments_html}
    {trim_html}
    {''.join(channel_blocks)}
    <div style="text-align:center;font-size:11px;color:#64748b;padding:8px 0 18px 0;">
      Retention colors: <span style="color:#16a34a;">■ ≥70%</span> &nbsp; <span style="color:#f59e0b;">■ 45–69%</span> &nbsp; <span style="color:#dc2626;">■ &lt;45%</span> &nbsp;•&nbsp; Automated via GitHub Actions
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Daily YouTube Analytics HTML report + emailer.")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--days", type=int, default=28)
    args = parser.parse_args()

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state = load_state()
    is_first_run = state.get("last_run") is None

    reports = [
        fetch_channel_data(label, env_var, limit=args.limit, days=args.days, state=state, is_first_run=is_first_run)
        for label, env_var in CHANNELS
    ]

    subject, html_doc = build_html_report(reports, days=args.days)
    HTML_OUT_PATH.write_text(html_doc, encoding="utf-8")
    print(f"[HTML SAVED] {HTML_OUT_PATH}")

    prev_videos = state.setdefault("videos", {})
    seen_set = set(state.get("seen_comment_ids", []))
    for rep in reports:
        if rep["status"] != "ok":
            continue
        seen_set.update(rep.get("all_seen_ids", []))
        for v in rep["videos"]:
            prev_videos[v["video_id"]] = {"views": v["views"], "likes": v["likes"], "comments": v["comments"]}
    state["seen_comment_ids"] = list(seen_set)
    save_state(state)

    send_email(subject, html_doc)


if __name__ == "__main__":
    main()
