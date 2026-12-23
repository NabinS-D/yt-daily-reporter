#!/usr/bin/env python3
"""Sunday Comment-Driven Topic Generator for all 4 YouTube channels.

Mines real viewer comments & thread replies (via YouTube Data API), recent
winning videos, and 7-day repackage hook winners, then synthesizes 4–5
ready-to-script video ideas per channel using the 4-model free LLM chain
(Gemini -> Groq) and emails a mobile-first Sunday Topic Brief.
"""

import argparse
import base64
import datetime as dt
import html
import json
import os
import pickle
import random
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Dict, List, Tuple

from google.auth.transport.requests import Request
from googleapiclient.discovery import build

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
TOPICS_DIR = LOG_DIR / "weekly_topics"
LIFT_JSONL = LOG_DIR / "repackage_lift.jsonl"
STATE_DIR = ROOT / "state"
HTML_OUT_PATH = STATE_DIR / "weekly_topics_latest.html"

NPT = dt.timezone(dt.timedelta(hours=5, minutes=45))

GEMINI_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
GEMINI_FALLBACK_MODEL = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-2.5-flash").strip()
GROQ_KEY = (os.environ.get("GROQ_API_KEY") or "").strip()
GROQ_MODEL = (os.environ.get("GROQ_MODEL") or "openai/gpt-oss-120b").strip()
GROQ_FALLBACK_MODEL = (os.environ.get("GROQ_FALLBACK_MODEL") or "qwen/qwen3.8-27b").strip()

CHANNELS = [
    {
        "key": "nd_explains",
        "name": "ND Explains",
        "env_var": "YT_TOKEN_ND_EXPLAINS",
        "accent": "#2563eb",
        "brief": (
            "Language: Crisp, punchy English. "
            "Niche: Everyday science, human body quirks, hidden tricks, cinema & pop-culture business mysteries. "
            "Format mix: Mostly 25–35s Shorts + 1 breakout Long-form angle if comments spark a deeper debate. "
            "Title style: Sharp curiosity-gap under 62 chars (1 emoji max)."
        ),
    },
    {
        "key": "soulbound_studio",
        "name": "Soulbound Studio",
        "env_var": "YT_TOKEN_SOULBOUND_STUDIO",
        "accent": "#d97706",
        "brief": (
            "Language: Cinematic, emotional English. "
            "Niche: Original Minecraft-style 3D voxel superhero action-drama (SOULBOUND — Aarav, Maa, Kalaar / Ash King). "
            "Format mix: Episode continuation beats, character backstory Shorts, behind-the-scenes 3D craft teasers. "
            "Title style: High-stakes story hook under 65 chars."
        ),
    },
    {
        "key": "renus_divine_diary",
        "name": "Renu's Divine Diary",
        "env_var": "YT_TOKEN_RENUS_DIVINE_DIARY",
        "accent": "#ea580c",
        "brief": (
            "Language: Warm, respectful Hindi in Devanagari script (NO Romanized Hinglish for titles or hooks). "
            "Niche: Hanuman Ji leelas, Ramayana untold episodes, Hanuman Chalisa mysteries, Sanatan Dharma bhakti. "
            "Format mix: 45–60s devotional storytelling Shorts. "
            "Title style: Devotional curiosity hook under 60 chars with 1 fitting emoji (🚩🙏🏹)."
        ),
    },
    {
        "key": "simply_explained_3d",
        "name": "Simply Explained 3D",
        "env_var": "YT_TOKEN_SIMPLY_EXPLAINED_3D",
        "accent": "#7c3aed",
        "brief": (
            "Language: High-curiosity Hindi in Devanagari script (keep '(3D)' natural where helpful). "
            "Niche: Ancient Indian temples, forts, stepwells, lost engineering feats explained in 3D cutaways. "
            "Format mix: 45–60s 3D cutaway Shorts + 1 deep-dive documentary idea. "
            "Title style: Concrete architectural/historical mystery under 62 chars."
        ),
    },
]


def load_credentials(env_var: str):
    raw_b64 = (os.environ.get(env_var) or "").strip()
    if not raw_b64:
        raise RuntimeError(f"Missing secret: {env_var}")
    creds = pickle.loads(base64.b64decode(raw_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def load_winning_hooks() -> List[str]:
    if not LIFT_JSONL.exists():
        return []
    stats: Dict[str, List[int]] = {}
    for line in LIFT_JSONL.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            if rec.get("verdict") == "REVIVED":
                style = rec.get("hook_style") or ""
                if style:
                    stats.setdefault(style, []).append(int(rec.get("views_lift", 0) or 0))
        except Exception:
            continue
    ranked = sorted(stats.items(), key=lambda kv: (-len(kv[1]), -(sum(kv[1]) / len(kv[1]))))
    return [f"{k} (revived {len(v)}x, avg +{sum(v)//len(v)}v)" for k, v in ranked[:4]]


def collect_channel_signals(ch: Dict[str, Any], scan_videos: int = 20) -> Dict[str, Any]:
    """Pull recent public videos, winners, and live viewer comments + replies for one channel."""
    creds = load_credentials(ch["env_var"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    ch_resp = yt.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
    if not ch_resp.get("items"):
        raise RuntimeError("No channel found for token")
    own_cid = ch_resp["items"][0]["id"]
    subs = int(ch_resp["items"][0]["statistics"].get("subscriberCount", 0))
    uploads_id = ch_resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]

    # Pull 50 from uploads so scheduled/private Shorts at the top never crowd out public videos
    pl_items = yt.playlistItems().list(
        part="snippet", playlistId=uploads_id, maxResults=50
    ).execute().get("items", [])
    vids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]

    videos: List[Dict[str, Any]] = []
    comments: List[Dict[str, str]] = []
    seen_texts: set[str] = set()

    if vids:
        v_resp = yt.videos().list(part="snippet,statistics,status", id=",".join(vids)).execute()
        for v in v_resp.get("items", []):
            if v.get("status", {}).get("privacyStatus") != "public":
                continue
            st = v.get("statistics", {})
            videos.append(
                {
                    "video_id": v["id"],
                    "title": v["snippet"].get("title", ""),
                    "views": int(st.get("viewCount", 0) or 0),
                    "likes": int(st.get("likeCount", 0) or 0),
                    "comments": int(st.get("commentCount", 0) or 0),
                    "published": (v["snippet"].get("publishedAt") or "")[:10],
                }
            )
        videos.sort(key=lambda x: x["published"], reverse=True)
        videos = videos[:scan_videos]

        comment_targets = sorted(videos, key=lambda x: (-x["comments"], -x["views"]))[:12]
        for v in comment_targets:
            if v["comments"] == 0:
                continue
            try:
                ct_resp = yt.commentThreads().list(
                    part="snippet,replies",
                    videoId=v["video_id"],
                    order="relevance",
                    maxResults=12,
                    textFormat="plainText",
                ).execute()
            except Exception:
                continue
            for item in ct_resp.get("items", []):
                candidates = [item["snippet"]["topLevelComment"]["snippet"]]
                for rep in (item.get("replies") or {}).get("comments", []):
                    candidates.append(rep["snippet"])
                for snip in candidates:
                    author_cid = (snip.get("authorChannelId") or {}).get("value", "")
                    if author_cid == own_cid:
                        continue
                    txt = re.sub(r"\s+", " ", (snip.get("textDisplay") or "")).strip()
                    if len(txt) < 8:
                        continue
                    key = txt.lower()[:80]
                    if key in seen_texts:
                        continue
                    seen_texts.add(key)
                    comments.append(
                        {
                            "author": snip.get("authorDisplayName", "Viewer"),
                            "video_title": v["title"],
                            "text": txt[:280],
                        }
                    )

    top_videos = sorted(videos, key=lambda x: -x["views"])[:8]
    recent_titles = [v["title"] for v in videos[:16]]
    return {
        "channel": ch["name"],
        "subs": subs,
        "top_videos": top_videos,
        "recent_titles": recent_titles,
        "comments": comments[:35],
    }


def _call_llm_json(prompt: str) -> Dict[str, Any]:
    providers: List[Tuple[str, str]] = []
    if GEMINI_KEY:
        providers.append(("gemini", GEMINI_MODEL))
        if GEMINI_FALLBACK_MODEL and GEMINI_FALLBACK_MODEL != GEMINI_MODEL:
            providers.append(("gemini", GEMINI_FALLBACK_MODEL))
    if GROQ_KEY:
        providers.append(("groq", GROQ_MODEL))
        if GROQ_FALLBACK_MODEL and GROQ_FALLBACK_MODEL != GROQ_MODEL:
            providers.append(("groq", GROQ_FALLBACK_MODEL))
    if not providers:
        raise RuntimeError("Neither GEMINI_API_KEY nor GROQ_API_KEY is set")

    last_err = "unknown"
    for provider, model in providers:
        for attempt in range(3):
            try:
                if provider == "gemini":
                    url = (
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                        f"?key={urllib.parse.quote(GEMINI_KEY)}"
                    )
                    body = {
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": 0.8,
                            "maxOutputTokens": 3000,
                            "responseMimeType": "application/json",
                        },
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=35) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                    parts = out["candidates"][0]["content"]["parts"]
                    raw = "".join(
                        p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")
                    ).strip()
                else:
                    body = {
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.8,
                        "max_tokens": 3200,
                        "response_format": {"type": "json_object"},
                    }
                    req = urllib.request.Request(
                        "https://api.groq.com/openai/v1/chat/completions",
                        data=json.dumps(body).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                            "Authorization": f"Bearer {GROQ_KEY}",
                            "User-Agent": "curl/8.7.1",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=35) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                    raw = (out["choices"][0]["message"].get("content") or "").strip()
                    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()

                raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
                return json.loads(raw)
            except urllib.error.HTTPError as e:
                last_err = f"{provider}/{model} HTTP {e.code}"
                if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                    time.sleep(2 ** (attempt + 1) + random.uniform(0.2, 0.7))
                    continue
                break
            except Exception as e:
                last_err = f"{provider}/{model}: {e}"
                if attempt < 2:
                    time.sleep(1.5)
                    continue
                break
    raise RuntimeError(f"All LLM providers failed topic synthesis: {last_err}")


def generate_channel_topics(
    ch: Dict[str, Any],
    signals: Dict[str, Any],
    winning_hooks: List[str],
    ideas_count: int = 5,
) -> List[Dict[str, str]]:
    top_block = "\n".join(
        f"- {v['title']} ({v['views']:,} views, {v['comments']} cmts)"
        for v in signals["top_videos"]
    ) or "(No public videos yet)"
    avoid_block = "\n".join(f"- {t}" for t in signals["recent_titles"]) or "(None)"
    cmt_block = "\n".join(
        f"- [{c['author']} on \"{c['video_title'][:45]}\"]: \"{c['text']}\""
        for c in signals["comments"][:28]
    ) or "(No viewer comments yet — derive ideas from winning/adjacent angles for this niche.)"
    hook_block = ", ".join(winning_hooks) if winning_hooks else "Question hooks & curiosity gaps"

    prompt = f"""You are the Head of Content Strategy for the YouTube channel "{ch['name']}".

CHANNEL BRIEF:
{ch['brief']}

PROVEN WINNING HOOK STYLES:
{hook_block}

TOP-PERFORMING RECENT VIDEOS (replicate their curiosity mechanics, NOT their exact topic):
{top_block}

ALREADY COVERED TOPICS (DO NOT suggest duplicates or minor rewordings of these):
{avoid_block}

REAL VIEWER COMMENTS & DEBATES MINED THIS WEEK:
{cmt_block}

TASK:
Generate EXACTLY {ideas_count} fresh, ready-to-script video ideas for next week.
Prioritize ideas directly sparked by viewer questions, debates, or follow-up curiosity in the comments above. Where comments are sparse, propose high-CTR adjacent winners that match the channel's best-performing topics.

Return ONLY valid JSON with exact shape:
{{
  "ideas": [
    {{
      "title": "High-CTR channel-native title (strictly in the channel's required language/script)",
      "format": "Short" or "Long-form",
      "hook_3s": "Exact spoken opening 1-sentence hook for the first 3 seconds",
      "angle": "1 crisp sentence explaining the core twist/payoff",
      "evidence": "Short note naming the viewer comment/debate or winning video pattern that sparked this",
      "cta_question": "1 sharp 2-second opinion question for the end of the video to drive comments"
    }}
  ]
}}"""
    data = _call_llm_json(prompt)
    raw_ideas = data.get("ideas") if isinstance(data, dict) else []
    cleaned: List[Dict[str, str]] = []
    for item in (raw_ideas or []):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip().strip('"\'')
        hook = str(item.get("hook_3s") or "").strip().strip('"\'')
        if len(title) < 10 or len(hook) < 10:
            continue
        cleaned.append(
            {
                "title": title,
                "format": "Long-form" if "long" in str(item.get("format") or "").lower() else "Short",
                "hook_3s": hook,
                "angle": str(item.get("angle") or "").strip(),
                "evidence": str(item.get("evidence") or "Audience Signal").strip(),
                "cta_question": str(item.get("cta_question") or "").strip(),
            }
        )
    return cleaned[:ideas_count]


def build_email_html(
    channel_results: List[Dict[str, Any]],
    winning_hooks: List[str],
) -> Tuple[str, str]:
    now_npt = dt.datetime.now(NPT)
    date_label = now_npt.strftime("%a, %b %d, %Y • %H:%M NPT")
    total_ideas = sum(len(r.get("ideas", [])) for r in channel_results)
    total_comments = sum(r.get("comments_mined", 0) for r in channel_results)
    ok_channels = sum(1 for r in channel_results if r.get("status") == "ok")

    subject = (
        f"💡 Sunday Topic Brief ({now_npt.strftime('%b %d')}) • "
        f"{total_ideas} ready-to-script ideas from {total_comments} viewer comments"
    )

    hook_banner = ""
    if winning_hooks:
        pills = "".join(
            f'<span style="display:inline-block;background:#ffffff;border:1px solid #ddd6fe;border-radius:999px;padding:3px 9px;margin:2px 4px 2px 0;font-size:11px;color:#4c1d95;">{html.escape(h)}</span>'
            for h in winning_hooks
        )
        hook_banner = (
            '<div class="card-pad" style="background:#f5f3ff;border:1px solid #ddd6fe;border-radius:12px;padding:12px 14px;margin-bottom:16px;">'
            '<div style="font-size:11px;font-weight:800;color:#5b21b6;text-transform:uppercase;letter-spacing:0.04em;margin-bottom:5px;">📈 Proven Hook Styles Applied</div>'
            f'{pills}</div>'
        )

    blocks: List[str] = []
    for res in channel_results:
        accent = res.get("accent", "#2563eb")
        if res.get("status") != "ok":
            blocks.append(
                f'<div style="background:#fef2f2;border:1px solid #fecaca;border-radius:12px;padding:14px;margin-bottom:16px;font-size:13px;">'
                f'<b>{html.escape(res["channel"])}</b> — Error: {html.escape(str(res.get("error", "")))}</div>'
            )
            continue

        idea_cards: List[str] = []
        for idx, idea in enumerate(res.get("ideas", []), start=1):
            border_top = "border-top:1px solid #e2e8f0;" if idx > 1 else ""
            fmt_bg = "#dbeafe" if idea["format"] == "Short" else "#fef3c7"
            fmt_col = "#1d4ed8" if idea["format"] == "Short" else "#b45309"
            idea_cards.append(
                f'<div style="padding:13px 0;{border_top}">'
                '<div style="margin-bottom:5px;">'
                f'<span style="display:inline-block;background:{fmt_bg};color:{fmt_col};padding:2px 8px;border-radius:999px;font-size:10px;font-weight:800;">#{idx} {idea["format"].upper()}</span> '
                f'<span style="display:inline-block;background:#f1f5f9;color:#475569;padding:2px 8px;border-radius:999px;font-size:10px;font-weight:600;">{html.escape(idea["evidence"][:70])}</span>'
                '</div>'
                f'<div style="font-size:15px;font-weight:800;color:#0f172a;line-height:1.35;">{html.escape(idea["title"])}</div>'
                '<div style="margin-top:7px;padding:8px 11px;background:#f8fafc;border-left:3px solid ' + accent + ';border-radius:6px;font-size:13px;color:#0f172a;line-height:1.4;">'
                f'<span style="font-size:10px;font-weight:800;color:{accent};text-transform:uppercase;letter-spacing:0.04em;display:block;margin-bottom:2px;">3-Second Opening Hook</span>'
                f'“{html.escape(idea["hook_3s"])}”'
                '</div>'
                f'<div style="margin-top:6px;font-size:12px;color:#334155;line-height:1.45;"><b>Payoff:</b> {html.escape(idea["angle"])}</div>'
                + (
                    f'<div style="margin-top:4px;font-size:12px;color:#475569;line-height:1.4;"><b>End CTA:</b> {html.escape(idea["cta_question"])}</div>'
                    if idea.get("cta_question")
                    else ""
                )
                + "</div>"
            )

        blocks.append(
            '<div class="card-pad" style="background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;padding:16px 18px;margin-bottom:16px;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;margin-bottom:4px;"><tr>'
            f'<td style="text-align:left;vertical-align:baseline;"><div style="font-size:16px;font-weight:800;color:#0f172a;">{html.escape(res["channel"])}</div></td>'
            f'<td style="text-align:right;vertical-align:baseline;white-space:nowrap;"><div style="font-size:11px;font-weight:700;color:#64748b;">{res.get("comments_mined", 0)} comments mined</div></td>'
            '</tr></table>'
            + "".join(idea_cards)
            + "</div>"
        )

    hero_kpis = [
        ("CHANNELS", str(ok_channels), "#ffffff"),
        ("IDEAS READY", str(total_ideas), "#4ade80"),
        ("COMMENTS MINED", str(total_comments), "#93c5fd"),
        ("CADENCE", "Weekly", "#e2e8f0"),
    ]
    kpi_cells = "".join(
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
  <title>Sunday Comment-Driven Topic Brief</title>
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
    }}
  </style>
</head>
<body class="outer-wrap" style="margin:0;padding:16px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;-webkit-text-size-adjust:100%;">
  <div style="max-width:740px;margin:0 auto;">
    <div class="hero-pad" style="background:linear-gradient(135deg,#1e1b4b 0%,#312e81 100%);background-color:#1e1b4b;color:#ffffff;border-radius:14px;padding:22px 20px;margin-bottom:16px;">
      <div style="font-size:11px;font-weight:700;letter-spacing:0.08em;text-transform:uppercase;color:#a5b4fc;">Sunday Comment-Driven Content Radar</div>
      <div style="font-size:22px;font-weight:800;margin-top:3px;line-height:1.2;">Next Week's Ready-to-Script Ideas</div>
      <div style="font-size:12px;color:#c7d2fe;margin-top:4px;">{date_label} &bull; Built from viewer comments &amp; top winners</div>
      <table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;border-collapse:collapse;margin-top:12px;"><tr>
        {kpi_cells}
      </tr></table>
    </div>
    {hook_banner}
    {''.join(blocks)}
    <div style="text-align:center;font-size:11px;color:#64748b;padding:8px 0 18px 0;">
      Archived automatically in <code>logs/weekly_topics/</code> &bull; Powered by GitHub Actions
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
    msg["From"] = f"YT TOPIC GENERATOR <{user}>"
    msg["To"] = to_email
    msg.attach(MIMEText(html_body, "html", "utf-8"))
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=25) as server:
        server.starttls()
        server.login(user, passwd)
        server.sendmail(user, [to_email], msg.as_string())
    print(f"[EMAIL SENT] Delivered Sunday Topic Brief to {to_email}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sunday Comment-Driven YouTube Topic Generator.")
    parser.add_argument("--ideas", type=int, default=5, help="Ideas per channel (default 5)")
    parser.add_argument("--dry-run", action="store_true", help="Generate & print preview without emailing or archiving")
    args = parser.parse_args()

    winning_hooks = load_winning_hooks()
    results: List[Dict[str, Any]] = []
    errors = 0

    for ch in CHANNELS:
        try:
            signals = collect_channel_signals(ch)
            ideas = generate_channel_topics(ch, signals, winning_hooks, ideas_count=args.ideas)
            results.append(
                {
                    "channel": ch["name"],
                    "accent": ch["accent"],
                    "status": "ok",
                    "comments_mined": len(signals["comments"]),
                    "ideas": ideas,
                }
            )
            print(f"[{ch['name']}] mined {len(signals['comments'])} comments -> {len(ideas)} ideas")
            for idx, i in enumerate(ideas, 1):
                print(f"  {idx}. [{i['format']}] {i['title']}")
        except Exception as e:
            print(f"[{ch['name']}] ERROR: {type(e).__name__}: {e}")
            results.append({"channel": ch["name"], "accent": ch["accent"], "status": "error", "error": str(e), "ideas": []})
            errors += 1

    subject, html_doc = build_email_html(results, winning_hooks)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HTML_OUT_PATH.write_text(html_doc, encoding="utf-8")

    if not args.dry_run:
        TOPICS_DIR.mkdir(parents=True, exist_ok=True)
        today_str = dt.datetime.now(NPT).strftime("%Y-%m-%d")
        archive_path = TOPICS_DIR / f"{today_str}.json"
        archive_path.write_text(
            json.dumps(
                {
                    "generated_npt": dt.datetime.now(NPT).isoformat(),
                    "winning_hooks": winning_hooks,
                    "channels": results,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        send_email(subject, html_doc)
    else:
        print(f"[DRY-RUN] Skipped email & archive. Preview HTML saved to {HTML_OUT_PATH}")

    return 1 if errors >= len(CHANNELS) else 0


if __name__ == "__main__":
    sys.exit(main())
