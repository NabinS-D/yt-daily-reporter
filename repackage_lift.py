#!/usr/bin/env python3
"""Post-Repackage 7-Day Lift Tracker for yt-daily-reporter.

Reads `logs/repackage_log.jsonl`, checks live YouTube view counts for every
repackaged video across all 4 channels, and:
1. Finalizes any repackage attempt that has reached >= EVAL_DAYS (default 7d),
   classifying its outcome (REVIVED / MODERATE_LIFT / NEEDS_ATTEMPT_2 / STALLED_MAX)
   and hook style, and appends the scorecard to `logs/repackage_lift.{jsonl,csv}`.
2. Writes a live monitoring snapshot to `state/repackage_lift_snapshot.json`
   containing both:
   - finalized 7-day evaluations + hook-style leaderboard, and
   - active in-flight repackages (<7d elapsed) with live `views_before -> views_now`.
"""

import argparse
import base64
import csv
import json
import os
import pickle
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from google.auth.transport.requests import Request
from googleapiclient.discovery import build

ROOT = Path(__file__).resolve().parent
LOG_DIR = ROOT / "logs"
STATE_DIR = ROOT / "state"
REPACKAGE_JSONL = LOG_DIR / "repackage_log.jsonl"
LIFT_JSONL = LOG_DIR / "repackage_lift.jsonl"
LIFT_CSV = LOG_DIR / "repackage_lift.csv"
SNAPSHOT_PATH = STATE_DIR / "repackage_lift_snapshot.json"

EVAL_DAYS = float(os.environ.get("REPACKAGE_EVAL_DAYS", "7") or "7")
REVIVED_MIN_LIFT = int(os.environ.get("REVIVED_MIN_LIFT", "150") or "150")
MODERATE_MIN_LIFT = int(os.environ.get("MODERATE_MIN_LIFT", "30") or "30")

CHANNEL_ENV_MAP = {
    "ND Explains": "YT_TOKEN_ND_EXPLAINS",
    "Soulbound Studio": "YT_TOKEN_SOULBOUND_STUDIO",
    "Renu's Divine Diary": "YT_TOKEN_RENUS_DIVINE_DIARY",
    "Simply Explained 3D": "YT_TOKEN_SIMPLY_EXPLAINED_3D",
}

LIFT_FIELDS = [
    "evaluated_utc",
    "repackaged_utc",
    "days_elapsed",
    "channel",
    "video_id",
    "video_url",
    "attempt",
    "hook_style",
    "views_before",
    "views_after",
    "views_lift",
    "lift_pct",
    "verdict",
    "needs_attempt_2",
    "old_title",
    "new_title",
]


def parse_dt(s: str) -> Optional[datetime]:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_credentials(env_var: str):
    raw_b64 = (os.environ.get(env_var) or "").strip()
    if not raw_b64:
        raise RuntimeError(f"Missing secret: {env_var}")
    creds = pickle.loads(base64.b64decode(raw_b64))
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def classify_hook_style(title: str) -> str:
    """Categorize a repackaged title's hook pattern for lift-rate comparison."""
    t = (title or "").strip()
    tl = t.lower()
    has_q = "?" in t
    has_num = bool(re.search(r"(?:\b\d[\d,.]*\b|[₹$€]\s*\d)", t))
    has_why_how = bool(
        re.search(
            r"\b(why|how|what happens|secret|hidden|real reason|truth)\b|क्यों|कैसे|रहस्य|सच|असली",
            tl,
        )
    )
    has_neg_twist = bool(
        re.search(
            r"\b(never|stop|don't|doesn't|nobody|banned|canceled|impossible|mistake)\b|नहीं|बंद|गलती|कोई नहीं",
            tl,
        )
    )
    if has_q and has_num:
        return "Number + Question"
    if has_q and has_neg_twist:
        return "Negative/Twist Question"
    if has_q and has_why_how:
        return "Why/How Mystery (?)"
    if has_q:
        return "Direct Question (?)"
    if has_num:
        return "Number/Stat Hook"
    if has_neg_twist:
        return "Contrast/Twist Hook"
    if has_why_how:
        return "Mystery Statement"
    return "Story/Direct Hook"


def evaluate_verdict(views_before: int, views_after: int, attempt: int) -> tuple[str, bool]:
    lift = views_after - views_before
    ratio = (views_after / views_before) if views_before > 0 else (float(views_after) if views_after > 0 else 0.0)
    if lift >= REVIVED_MIN_LIFT or (views_before >= 10 and ratio >= 2.5 and lift >= 50):
        return "REVIVED", False
    if lift >= MODERATE_MIN_LIFT:
        return "MODERATE_LIFT", False
    if attempt < 2:
        return "NEEDS_ATTEMPT_2", True
    return "STALLED_MAX", False


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def append_lift_record(rec: Dict[str, Any]) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    with LIFT_JSONL.open("a", encoding="utf-8") as jf:
        jf.write(json.dumps(rec, ensure_ascii=False) + "\n")
    write_header = not LIFT_CSV.exists() or LIFT_CSV.stat().st_size == 0
    with LIFT_CSV.open("a", encoding="utf-8", newline="") as cf:
        writer = csv.DictWriter(cf, fieldnames=LIFT_FIELDS)
        if write_header:
            writer.writeheader()
        writer.writerow({k: rec.get(k, "") for k in LIFT_FIELDS})


def fetch_live_views(channel_vids: Dict[str, List[str]]) -> Dict[str, int]:
    """Batch-fetch current public view counts via YouTube Data API (1 unit per 50 videos)."""
    views_map: Dict[str, int] = {}
    for ch_name, vids in channel_vids.items():
        env_var = CHANNEL_ENV_MAP.get(ch_name)
        if not env_var or not vids:
            continue
        try:
            creds = load_credentials(env_var)
            yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
            unique_vids = list(dict.fromkeys(vids))
            for i in range(0, len(unique_vids), 50):
                chunk = unique_vids[i : i + 50]
                resp = yt.videos().list(part="statistics", id=",".join(chunk)).execute()
                for item in resp.get("items", []):
                    views_map[item["id"]] = int((item.get("statistics") or {}).get("viewCount", 0) or 0)
        except Exception as e:
            print(f"[{ch_name}] [warn] failed fetching live views for lift check: {e}")
    return views_map


def build_hook_leaderboard(evaluated: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    stats: Dict[str, Dict[str, Any]] = {}
    for rec in evaluated:
        style = rec.get("hook_style") or "Story/Direct Hook"
        s = stats.setdefault(style, {"style": style, "count": 0, "revived": 0, "total_lift": 0})
        s["count"] += 1
        if rec.get("verdict") == "REVIVED":
            s["revived"] += 1
        s["total_lift"] += int(rec.get("views_lift", 0) or 0)
    board = []
    for s in stats.values():
        cnt = s["count"]
        board.append(
            {
                "style": s["style"],
                "count": cnt,
                "revived": s["revived"],
                "revival_rate_pct": round(s["revived"] * 100.0 / cnt, 1) if cnt else 0.0,
                "avg_lift": round(s["total_lift"] / cnt, 1) if cnt else 0.0,
            }
        )
    board.sort(key=lambda x: (-x["revival_rate_pct"], -x["avg_lift"], -x["count"]))
    return board


def run(eval_days: float = EVAL_DAYS, dry_run: bool = False) -> Dict[str, Any]:
    now_utc = datetime.now(timezone.utc)
    repacks = load_jsonl(REPACKAGE_JSONL)
    existing_lifts = load_jsonl(LIFT_JSONL)

    evaluated_keys = {
        (r.get("video_id", ""), int(r.get("attempt", 1) or 1))
        for r in existing_lifts
    }

    # Group pending (not yet finalized) repackages by channel for live view lookup
    pending_by_channel: Dict[str, List[str]] = {}
    for rec in repacks:
        vid = rec.get("video_id", "")
        att = int(rec.get("attempt", 1) or 1)
        if not vid or (vid, att) in evaluated_keys:
            continue
        pending_by_channel.setdefault(rec.get("channel", ""), []).append(vid)

    live_views = fetch_live_views(pending_by_channel) if pending_by_channel else {}

    newly_evaluated: List[Dict[str, Any]] = []
    in_flight: List[Dict[str, Any]] = []

    for rec in repacks:
        vid = rec.get("video_id", "")
        att = int(rec.get("attempt", 1) or 1)
        if not vid or (vid, att) in evaluated_keys:
            continue
        ts = parse_dt(rec.get("timestamp_utc", ""))
        if not ts:
            continue

        elapsed_days = round((now_utc - ts).total_seconds() / 86400.0, 1)
        v_before = int(rec.get("views_before", 0) or 0)
        v_now = live_views.get(vid)
        if v_now is None:
            continue
        v_lift = v_now - v_before
        lift_pct = round((v_lift * 100.0 / v_before), 1) if v_before > 0 else (100.0 * v_lift if v_lift > 0 else 0.0)
        hook_style = classify_hook_style(rec.get("new_title", ""))

        if elapsed_days >= eval_days:
            verdict, needs_a2 = evaluate_verdict(v_before, v_now, att)
            lift_rec = {
                "evaluated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "repackaged_utc": rec.get("timestamp_utc", ""),
                "days_elapsed": elapsed_days,
                "channel": rec.get("channel", ""),
                "video_id": vid,
                "video_url": rec.get("video_url") or f"https://www.youtube.com/watch?v={vid}",
                "attempt": att,
                "hook_style": hook_style,
                "views_before": v_before,
                "views_after": v_now,
                "views_lift": v_lift,
                "lift_pct": lift_pct,
                "verdict": verdict,
                "needs_attempt_2": needs_a2,
                "old_title": rec.get("old_title", ""),
                "new_title": rec.get("new_title", ""),
            }
            if not dry_run:
                append_lift_record(lift_rec)
            newly_evaluated.append(lift_rec)
            evaluated_keys.add((vid, att))
        else:
            in_flight.append(
                {
                    "repackaged_utc": rec.get("timestamp_utc", ""),
                    "days_elapsed": elapsed_days,
                    "eval_days": eval_days,
                    "channel": rec.get("channel", ""),
                    "video_id": vid,
                    "video_url": rec.get("video_url") or f"https://www.youtube.com/watch?v={vid}",
                    "attempt": att,
                    "hook_style": hook_style,
                    "views_before": v_before,
                    "views_now": v_now,
                    "views_lift": v_lift,
                    "old_title": rec.get("old_title", ""),
                    "new_title": rec.get("new_title", ""),
                }
            )

    all_evaluated = existing_lifts + newly_evaluated
    # Flag videos whose latest evaluated attempt needs Attempt #2 and hasn't been attempted a 2nd time yet
    max_attempt_seen: Dict[str, int] = {}
    for rec in repacks:
        vid = rec.get("video_id", "")
        att = int(rec.get("attempt", 1) or 1)
        if vid:
            max_attempt_seen[vid] = max(max_attempt_seen.get(vid, 0), att)

    needs_attempt_2 = [
        r for r in all_evaluated
        if r.get("needs_attempt_2") and max_attempt_seen.get(r.get("video_id", ""), 1) < 2
    ]

    snapshot = {
        "updated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "eval_days": eval_days,
        "summary": {
            "total_evaluated": len(all_evaluated),
            "revived": sum(1 for r in all_evaluated if r.get("verdict") == "REVIVED"),
            "moderate_lift": sum(1 for r in all_evaluated if r.get("verdict") == "MODERATE_LIFT"),
            "needs_attempt_2": len(needs_attempt_2),
            "in_flight": len(in_flight),
        },
        "hook_leaderboard": build_hook_leaderboard(all_evaluated),
        "newly_evaluated": newly_evaluated,
        "recent_evaluated": all_evaluated[-10:][::-1],
        "needs_attempt_2_list": needs_attempt_2,
        "in_flight": sorted(in_flight, key=lambda x: (-x["days_elapsed"], -x["views_lift"])),
    }

    if not dry_run:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_PATH.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")

    s = snapshot["summary"]
    print(
        f"=== Repackage 7-Day Lift Tracker | DRY_RUN={dry_run} | "
        f"evaluated={s['total_evaluated']} (new={len(newly_evaluated)}) | "
        f"revived={s['revived']} | needs_attempt_2={s['needs_attempt_2']} | in_flight={s['in_flight']} ==="
    )
    for r in newly_evaluated:
        print(
            f"  [7D {r['verdict']}] {r['channel']} {r['video_id']} "
            f"{r['views_before']}v -> {r['views_after']}v ({r['views_lift']:+d}v) | {r['hook_style']}"
        )
    for r in in_flight[:8]:
        print(
            f"  [WATCH {r['days_elapsed']:.1f}/{eval_days:.0f}d] {r['channel']} {r['video_id']} "
            f"{r['views_before']}v -> {r['views_now']}v ({r['views_lift']:+d}v) | {r['hook_style']}"
        )
    return snapshot


def main() -> int:
    parser = argparse.ArgumentParser(description="Track 7-day view lift on auto-repackaged YouTube videos.")
    parser.add_argument("--eval-days", type=float, default=EVAL_DAYS, help="Days after repackage to finalize lift")
    parser.add_argument("--dry-run", action="store_true", help="Compute and print without writing logs/snapshot")
    args = parser.parse_args()
    run(eval_days=args.eval_days, dry_run=args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
