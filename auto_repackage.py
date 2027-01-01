#!/usr/bin/env python3
"""Automated YouTube Underperformer Repackager (Title, Description & Tags).

Scans all 4 active YouTube channels for stalled public videos (48h–21d old with
<300 views), generates high-CTR channel-native title, description, and SEO tags
using Gemini, validates every field strictly, applies updates via YouTube Data
API (`videos.update`), and appends full Before/After records to
`logs/repackage_log.{csv,jsonl}` so any change can be audited or reverted.

Safety guardrails:
- Public videos only (never touches scheduled, private, or unlisted videos).
- Age window: MIN_AGE_HOURS (48h) to MAX_AGE_DAYS (21d).
- Views threshold: < STALLED_MAX_VIEWS (300) — never touches winners.
- Cooldown: COOLDOWN_DAYS (7d) between repackages on the same video.
- Lifetime cap: MAX_REPACKAGES_PER_VIDEO (2) per video.
- Per-run cap: MAX_UPDATES_PER_RUN (4) total, MAX_UPDATES_PER_CHANNEL (2).
"""

import argparse
import base64
import csv
import json
import os
import pickle
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
GEMINI_FALLBACK_MODEL = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GROQ_KEY = os.environ.get("GROQ_API_KEY", "").strip()
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
GROQ_FALLBACK_MODEL = os.environ.get("GROQ_FALLBACK_MODEL", "qwen/qwen3.8-27b").strip() or "qwen/qwen3.8-27b"

MIN_AGE_HOURS = float(os.environ.get("MIN_AGE_HOURS", "48") or "48")
MAX_AGE_DAYS = float(os.environ.get("MAX_AGE_DAYS", "21") or "21")
STALLED_MAX_VIEWS = int(os.environ.get("STALLED_MAX_VIEWS", "300") or "300")
COOLDOWN_DAYS = float(os.environ.get("COOLDOWN_DAYS", "7") or "7")
MAX_REPACKAGES_PER_VIDEO = int(os.environ.get("MAX_REPACKAGES_PER_VIDEO", "2") or "2")
MAX_UPDATES_PER_RUN = int(os.environ.get("MAX_UPDATES_PER_RUN", "4") or "4")
MAX_UPDATES_PER_CHANNEL = int(os.environ.get("MAX_UPDATES_PER_CHANNEL", "2") or "2")
SCAN_VIDEOS_PER_CHANNEL = int(os.environ.get("SCAN_VIDEOS_PER_CHANNEL", "50") or "50")

LOG_DIR = Path(__file__).parent / "logs"
REPACKAGE_JSONL = LOG_DIR / "repackage_log.jsonl"
REPACKAGE_CSV = LOG_DIR / "repackage_log.csv"
REPACKAGE_FIELDS = [
    "timestamp_utc",
    "channel",
    "video_id",
    "video_url",
    "age_days",
    "views_before",
    "attempt",
    "old_title",
    "new_title",
    "old_description",
    "new_description",
    "old_tags",
    "new_tags",
]

CHANNELS = [
    {
        "key": "nd_explains",
        "name": "ND Explains",
        "env_var": "YT_TOKEN_ND_EXPLAINS",
        "default_lang": "en",
        "style_guide": (
            "Language: Crisp, punchy English. "
            "Niche: Everyday science, human body quirks, pop-culture & cinema business mysteries. "
            "Title: Curiosity-gap hook under 62 chars (1 fitting emoji max; add #shorts at end ONLY if it is a Short). "
            "Description: 2 tight paragraphs — hook explaining the real mechanism/stakes, then 1 short viewer question CTA, "
            "then a blank line and 4–5 relevant hashtags (#ndexplains + topic tags, plus #shorts if Short). "
            "Tags: 8–12 high-intent English search keywords."
        ),
    },
    {
        "key": "soulbound_studio",
        "name": "Soulbound Studio",
        "env_var": "YT_TOKEN_SOULBOUND_STUDIO",
        "default_lang": "en",
        "style_guide": (
            "Language: Cinematic, emotional English (preserve character/series names like Aarav, Maa, Ash King, Part 1/2). "
            "Niche: Original Minecraft-style 3D voxel superhero drama & animation. "
            "Title: Dramatic story hook under 65 chars (1 fitting emoji max; add #shorts ONLY if it is a Short). "
            "Description: 2 tight paragraphs — story stakes + tease of what happens next, then 1 viewer question CTA, "
            "then a blank line and 4–5 hashtags (#soulboundstudio #minecraftanimation + topic tags). "
            "Tags: 8–12 animation/storytelling keywords."
        ),
    },
    {
        "key": "renus_divine_diary",
        "name": "Renu's Divine Diary",
        "env_var": "YT_TOKEN_RENUS_DIVINE_DIARY",
        "default_lang": "hi",
        "style_guide": (
            "Language: Warm, respectful Hindi in Devanagari script (NEVER use Romanized Hinglish for the title or main description). "
            "Niche: Hanuman Ji stories, Ramayana mysteries, Hanuman Chalisa, Sanatan Dharma bhakti. "
            "Title: Devotional curiosity hook under 62 chars (1 fitting emoji like 🚩🙏🏹; add #shorts ONLY if Short). "
            "Description: 2 tight Devanagari paragraphs — sacred story hook without spoiling the ending, then warm bhakti CTA "
            "('कमेंट में जय श्री राम लिखें'), then a blank line and 4–5 hashtags (#hanuman #ramayan #renusdivinediary + topic tags). "
            "Tags: 8–12 bilingual Hindi/English devotional search keywords."
        ),
    },
    {
        "key": "simply_explained_3d",
        "name": "Simply Explained 3D",
        "env_var": "YT_TOKEN_SIMPLY_EXPLAINED_3D",
        "default_lang": "hi",
        "style_guide": (
            "Language: High-curiosity Hindi in Devanagari script (keep '(3D)' or '3D' natural where it fits). "
            "Niche: Indian history, ancient temple/fort architecture, wild engineering mysteries in 3D cutaway animations. "
            "Title: Sharp mystery/engineering hook under 62 chars (1 fitting emoji max; add #shorts ONLY if Short). "
            "Description: 2 tight Devanagari paragraphs — concrete architectural/historical mystery hook, then 1 question CTA asking "
            "what 3D mystery to cover next, then a blank line and 4–5 hashtags (#3danimation #indianhistory + topic tags). "
            "Tags: 8–12 bilingual Hindi/English history & 3D animation keywords."
        ),
    },
]

_ISO_DUR_RE = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def parse_dt(s: str) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def parse_duration_seconds(iso_dur: str) -> int:
    m = _ISO_DUR_RE.match(iso_dur or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def load_credentials(env_var: str):
    raw_b64 = (os.environ.get(env_var) or "").strip()
    if not raw_b64:
        raise RuntimeError(f"Missing secret: {env_var}")
    creds = pickle.loads(base64.b64decode(raw_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def load_history() -> dict[str, list[dict]]:
    """Load prior repackage records keyed by video_id."""
    hist: dict[str, list[dict]] = {}
    if not REPACKAGE_JSONL.exists():
        return hist
    for line in REPACKAGE_JSONL.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            vid = rec.get("video_id")
            if vid:
                hist.setdefault(vid, []).append(rec)
        except Exception:
            continue
    return hist


def log_repackage(record: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with REPACKAGE_JSONL.open("a", encoding="utf-8") as jf:
        jf.write(json.dumps(record, ensure_ascii=False) + "\n")
    write_header = not REPACKAGE_CSV.exists() or REPACKAGE_CSV.stat().st_size == 0
    with REPACKAGE_CSV.open("a", encoding="utf-8", newline="") as cf:
        writer = csv.DictWriter(cf, fieldnames=REPACKAGE_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: record.get(k, "") for k in REPACKAGE_FIELDS})


def _call_groq_json(prompt: str, model: str) -> dict:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.75,
        "max_tokens": 3000,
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
    with urllib.request.urlopen(req, timeout=30) as resp:
        out = json.loads(resp.read().decode("utf-8"))
    raw_c = out["choices"][0]["message"].get("content")
    if isinstance(raw_c, list):
        raw = "".join(p.get("text", "") for p in raw_c if isinstance(p, dict) and p.get("type") == "text").strip()
    else:
        raw = (raw_c or "").strip()
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL | re.IGNORECASE).strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
    return json.loads(raw)


def _call_gemini_json(prompt: str) -> dict:
    providers: list[tuple[str, str]] = []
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
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(GEMINI_KEY)}"
                    body = {
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {
                            "temperature": 0.75,
                            "maxOutputTokens": 2400,
                            "responseMimeType": "application/json",
                        },
                    }
                    req = urllib.request.Request(
                        url,
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=30) as resp:
                        out = json.loads(resp.read().decode("utf-8"))
                    parts = out["candidates"][0]["content"]["parts"]
                    raw = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and not p.get("thought")).strip()
                    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE).strip()
                    return json.loads(raw)
                return _call_groq_json(prompt, model)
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
    raise RuntimeError(f"All LLM providers failed JSON generation: {last_err}")


def _clean_tags(raw_tags: list, channel_name: str, is_short: bool) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    total_chars = 0
    for t in raw_tags:
        s = re.sub(r"[#<>\"']", "", str(t or "")).strip()
        s = re.sub(r"\s+", " ", s)
        if not s or len(s) < 2 or len(s) > 45:
            continue
        low = s.lower()
        if low in seen:
            continue
        if total_chars + len(s) + 3 > 440:
            break
        seen.add(low)
        cleaned.append(s)
        total_chars += len(s) + 3
        if len(cleaned) >= 13:
            break
    for extra in ([channel_name] + (["shorts"] if is_short else [])):
        if extra.lower() not in seen and total_chars + len(extra) + 3 <= 460:
            cleaned.append(extra)
            seen.add(extra.lower())
            total_chars += len(extra) + 3
    return cleaned


def _validate_package(pkg: dict, old_title: str, is_short: bool, channel_name: str) -> tuple[dict | None, str | None]:
    if not isinstance(pkg, dict):
        return None, "not a JSON object"
    title = re.sub(r"\s+", " ", str(pkg.get("title") or "")).strip().strip('"\'')
    desc = str(pkg.get("description") or "").strip()
    desc = re.sub(r"\*\*(.+?)\*\*", r"\1", desc)
    desc = re.sub(r"(?m)^#{1,6}\s+", "", desc)
    raw_tags = pkg.get("tags") or []
    if not isinstance(raw_tags, list):
        return None, "tags is not a list"

    if len(title) < 15 or len(title) > 95:
        return None, f"title length out of bounds ({len(title)} chars)"
    if title.lower() == old_title.strip().lower():
        return None, "new title identical to old title"
    if any(bad in title for bad in ("**", "```", "[Insert", "TBD")):
        return None, "title contains placeholder or markdown"
    if len(desc) < 60 or len(desc) > 2500:
        return None, f"description length out of bounds ({len(desc)} chars)"
    if any(bad in desc for bad in ("```", "[Insert", "TBD")):
        return None, "description contains placeholder or code fence"

    tags = _clean_tags(raw_tags, channel_name, is_short)
    if len(tags) < 5:
        return None, f"too few valid tags ({len(tags)})"

    return {"title": title, "description": desc, "tags": tags}, None


def generate_repackage(
    ch: dict,
    old_title: str,
    old_desc: str,
    old_tags: list[str],
    is_short: bool,
    views: int,
    age_days: float,
    prior_titles: list[str],
) -> dict:
    fmt = "YouTube Short (vertical, <= 3 min)" if is_short else "Long-form YouTube Video"
    avoid_block = ""
    if prior_titles:
        avoid_block = "\nPREVIOUS TITLES THAT ALREADY FAILED (do NOT reuse these angles):\n" + "\n".join(
            f"- {t}" for t in prior_titles
        )

    prompt = f"""You are a top YouTube packaging strategist upgrading a stalled video's metadata to rescue CTR and discovery.

CHANNEL: {ch['name']}
FORMAT: {fmt}
PERFORMANCE: {views} views after {age_days:.1f} days (stalled — needs a much stronger curiosity-gap hook).
CHANNEL STYLE GUIDE:
{ch['style_guide']}

STRICT FACTUAL & QUALITY RULES:
1. NEVER invent fake numbers, dates, or claims that aren't supported by the existing title or description below.
2. Keep the title punchy, concrete, and curiosity-driven — under 65 characters (never clickbait lies, never generic AI hype like "Unlock the Secret" or "Mind-Blowing Truth").
3. Preserve any real series/episode marker (like Part 1 / Part 2) if present in the original.
4. Keep description clean plain text (no Markdown bold/headers).
5. Return ONLY valid JSON with exact keys: "title" (string), "description" (string), "tags" (array of 8–12 strings without #).
{avoid_block}

CURRENT TITLE:
{old_title}

CURRENT DESCRIPTION:
{old_desc[:1500]}

CURRENT TAGS:
{', '.join(old_tags[:15])}
"""
    last_err = "unknown"
    for attempt in range(2):
        extra = "" if attempt == 0 else f"\n\nRETRY NOTE: Previous output failed validation ({last_err}). Fix strictly."
        raw_pkg = _call_gemini_json(prompt + extra)
        pkg, err = _validate_package(raw_pkg, old_title, is_short, ch["name"])
        if pkg:
            return pkg
        last_err = err or "validation failed"
    raise RuntimeError(f"Repackage validation failed: {last_err}")


def run(dry_run: bool, max_updates: int) -> int:
    now_utc = datetime.now(timezone.utc)
    history = load_history()

    print(
        f"=== Auto Underperformer Repackager | DRY_RUN={dry_run} | "
        f"cap={max_updates} | stalled<{STALLED_MAX_VIEWS}v | age={MIN_AGE_HOURS/24:.1f}d–{MAX_AGE_DAYS:.0f}d ==="
    )

    candidates: list[dict] = []
    clients: dict[str, object] = {}
    errors = 0

    for ch in CHANNELS:
        try:
            creds = load_credentials(ch["env_var"])
            yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
            clients[ch["key"]] = yt

            ch_resp = yt.channels().list(part="contentDetails", mine=True).execute()
            uploads_id = ch_resp["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
            pl_items = yt.playlistItems().list(
                part="snippet", playlistId=uploads_id, maxResults=SCAN_VIDEOS_PER_CHANNEL
            ).execute().get("items", [])
            vids = [i["snippet"]["resourceId"]["videoId"] for i in pl_items]
            if not vids:
                continue

            v_resp = yt.videos().list(
                part="snippet,statistics,status,contentDetails",
                id=",".join(vids),
            ).execute()

            ch_found = 0
            for v in v_resp.get("items", []):
                if v.get("status", {}).get("privacyStatus") != "public":
                    continue
                vid = v["id"]
                sn = v["snippet"]
                pub_dt = parse_dt(sn.get("publishedAt", ""))
                if not pub_dt:
                    continue
                age_hours = (now_utc - pub_dt).total_seconds() / 3600.0
                if age_hours < MIN_AGE_HOURS or age_hours > MAX_AGE_DAYS * 24.0:
                    continue

                views = int((v.get("statistics") or {}).get("viewCount", 0) or 0)
                if views >= STALLED_MAX_VIEWS:
                    continue

                prev = history.get(vid, [])
                if len(prev) >= MAX_REPACKAGES_PER_VIDEO:
                    continue
                if prev:
                    last_dt = parse_dt(prev[-1].get("timestamp_utc", ""))
                    if last_dt and (now_utc - last_dt) < timedelta(days=COOLDOWN_DAYS):
                        continue

                dur_sec = parse_duration_seconds((v.get("contentDetails") or {}).get("duration", ""))
                is_short = dur_sec > 0 and dur_sec <= 180

                candidates.append(
                    {
                        "ch": ch,
                        "vid": vid,
                        "snippet": sn,
                        "views": views,
                        "age_days": round(age_hours / 24.0, 1),
                        "is_short": is_short,
                        "attempt": len(prev) + 1,
                        "prior_titles": [p.get("old_title", "") for p in prev if p.get("old_title")],
                    }
                )
                ch_found += 1
            print(f"[{ch['name']}] eligible stalled candidates: {ch_found}")
        except Exception as e:
            print(f"[{ch['name']}] ERROR scanning: {type(e).__name__}: {e}")
            errors += 1

    # Prioritize lowest views first (most stalled), then newest inside the window
    candidates.sort(key=lambda c: (c["views"], c["age_days"]))

    updated_total = 0
    per_channel_counts: dict[str, int] = {}

    for c in candidates:
        if updated_total >= max_updates:
            break
        ch = c["ch"]
        if per_channel_counts.get(ch["key"], 0) >= MAX_UPDATES_PER_CHANNEL:
            continue

        vid = c["vid"]
        sn = c["snippet"]
        old_title = sn.get("title", "")
        old_desc = sn.get("description", "")
        old_tags = sn.get("tags") or []

        try:
            pkg = generate_repackage(
                ch=ch,
                old_title=old_title,
                old_desc=old_desc,
                old_tags=old_tags,
                is_short=c["is_short"],
                views=c["views"],
                age_days=c["age_days"],
                prior_titles=c["prior_titles"],
            )
        except Exception as e:
            print(f"  [warn] Gemini failed on {ch['name']} {vid}: {e}")
            errors += 1
            continue

        print(f"\n[{ch['name']}] {vid} ({c['views']}v, {c['age_days']}d old, attempt #{c['attempt']})")
        print(f"  OLD TITLE: {old_title}")
        print(f"  NEW TITLE: {pkg['title']}")
        print(f"  NEW TAGS ({len(pkg['tags'])}): {', '.join(pkg['tags'][:6])}...")

        if dry_run:
            print(f"  [DRY-RUN] desc preview: {pkg['description'][:140].replace(chr(10), ' ')}...")
            updated_total += 1
            per_channel_counts[ch["key"]] = per_channel_counts.get(ch["key"], 0) + 1
            continue

        yt = clients[ch["key"]]
        body = {
            "id": vid,
            "snippet": {
                "title": pkg["title"],
                "description": pkg["description"],
                "categoryId": sn.get("categoryId") or "22",
                "defaultLanguage": sn.get("defaultLanguage") or ch["default_lang"],
                "tags": pkg["tags"],
            },
        }
        # YouTube resets any snippet field that is left out, so send the audio language back
        if sn.get("defaultAudioLanguage"):
            body["snippet"]["defaultAudioLanguage"] = sn["defaultAudioLanguage"]
        try:
            yt.videos().update(part="snippet", body=body).execute()
            log_repackage(
                {
                    "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "channel": ch["name"],
                    "video_id": vid,
                    "video_url": f"https://www.youtube.com/watch?v={vid}",
                    "age_days": c["age_days"],
                    "views_before": c["views"],
                    "attempt": c["attempt"],
                    "old_title": old_title,
                    "new_title": pkg["title"],
                    "old_description": old_desc,
                    "new_description": pkg["description"],
                    "old_tags": "|".join(old_tags),
                    "new_tags": "|".join(pkg["tags"]),
                }
            )
            print("  -> [UPDATED LIVE + LOGGED]")
            updated_total += 1
            per_channel_counts[ch["key"]] = per_channel_counts.get(ch["key"], 0) + 1
            time.sleep(1.5)
        except HttpError as he:
            print(f"  -> [ERR] videos.update failed on {vid}: {he.reason}")
            errors += 1

    print(f"\n=== SUMMARY === candidates: {len(candidates)} | updated: {updated_total} | errors: {errors}")
    return 1 if errors >= 4 else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Auto-repackage stalled YouTube videos.")
    parser.add_argument("--apply", action="store_true", help="Apply metadata updates live to YouTube")
    parser.add_argument("--max-updates", type=int, default=MAX_UPDATES_PER_RUN, help="Max videos to update this run")
    args = parser.parse_args()
    dry_run = (not args.apply) and (os.environ.get("DRY_RUN", "1") != "0")
    return run(dry_run=dry_run, max_updates=args.max_updates)


if __name__ == "__main__":
    sys.exit(main())
