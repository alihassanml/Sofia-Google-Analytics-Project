"""
Creator Intelligence - Stage 1 (Public Creator Data)

FastAPI backend that talks to the YouTube Data API v3 using only an API key.
Run:  uvicorn app:app --reload
Open: http://127.0.0.1:8000
"""

import json
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse

# ---------------------------------------------------------------------------
# Settings (from .env)
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

API_KEY = os.getenv("YOUTUBE_API_KEY", "").strip()
SEARCH_DAILY_LIMIT = int(os.getenv("SEARCH_DAILY_LIMIT", "100"))
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "3600"))

YT_BASE = "https://www.googleapis.com/youtube/v3"
PACIFIC = ZoneInfo("America/Los_Angeles")  # YouTube quota resets at midnight Pacific Time
PLACEHOLDER_KEYS = {"", "paste_your_youtube_api_key_here"}

# ---------------------------------------------------------------------------
# Usage counter (this app only, resets at midnight Pacific Time)
# ---------------------------------------------------------------------------
usage = {"day": None, "search_calls": 0, "other_units": 0}


def _roll_day() -> None:
    today = datetime.now(PACIFIC).date().isoformat()
    if usage["day"] != today:
        usage.update(day=today, search_calls=0, other_units=0)


# ---------------------------------------------------------------------------
# Small in-memory cache (saves quota; cleared on restart, never kept 30+ days)
# ---------------------------------------------------------------------------
_cache: dict[str, tuple[float, dict]] = {}


def _cache_get(key: str):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    _cache.pop(key, None)
    return None


def _cache_set(key: str, value: dict) -> None:
    _cache[key] = (time.time() + CACHE_TTL_SECONDS, value)


# ---------------------------------------------------------------------------
# App + HTTP client
# ---------------------------------------------------------------------------
http: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http
    http = httpx.AsyncClient(timeout=20)
    yield
    await http.aclose()


app = FastAPI(title="Creator Intelligence - Stage 1", lifespan=lifespan)


# ---------------------------------------------------------------------------
# YouTube request helper with friendly errors
# ---------------------------------------------------------------------------
FRIENDLY_ERRORS = {
    "quotaExceeded": (429, "Daily YouTube quota is used up. It resets at midnight Pacific Time."),
    "dailyLimitExceeded": (429, "Daily YouTube quota is used up. It resets at midnight Pacific Time."),
    "rateLimitExceeded": (429, "Too many requests in a short time. Wait a moment and try again."),
    "keyInvalid": (401, "The API key in .env is not valid. Copy it again from Google Cloud Console."),
    "accessNotConfigured": (403, "YouTube Data API v3 is not enabled in your Google Cloud project."),
    "commentsDisabled": (403, "Comments are turned off for this video."),
    "videoNotFound": (404, "Video not found."),
    "channelNotFound": (404, "Channel not found."),
    "playlistNotFound": (404, "This channel has no public uploads."),
}


def _require_key() -> None:
    if API_KEY in PLACEHOLDER_KEYS:
        raise HTTPException(500, "YOUTUBE_API_KEY is missing. Paste your key into the .env file and restart.")


async def yt_get(endpoint: str, params: dict, is_search: bool = False) -> dict:
    """GET a YouTube Data API endpoint. Cached, counted, and with clear error messages."""
    _require_key()
    cache_key = endpoint + json.dumps(params, sort_keys=True)
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    _roll_day()
    if is_search and usage["search_calls"] >= SEARCH_DAILY_LIMIT:
        raise HTTPException(
            429,
            f"You reached {SEARCH_DAILY_LIMIT} searches today. Open channels by link or @handle instead "
            "(no search needed), or wait until midnight Pacific Time.",
        )

    try:
        resp = await http.get(f"{YT_BASE}/{endpoint}", params={**params, "key": API_KEY})
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach YouTube. Check your internet connection.")

    if is_search:
        usage["search_calls"] += 1
    else:
        usage["other_units"] += 1

    if resp.status_code != 200:
        try:
            err = resp.json().get("error", {})
        except ValueError:
            err = {}
        reasons = [e.get("reason") for e in err.get("errors", [])]
        message = err.get("message", "")
        if "API key not valid" in message:
            reasons.append("keyInvalid")
        for reason in reasons:
            if reason in FRIENDLY_ERRORS:
                code, text = FRIENDLY_ERRORS[reason]
                raise HTTPException(code, text)
        raise HTTPException(resp.status_code, message or "YouTube returned an error.")

    data = resp.json()
    _cache_set(cache_key, data)
    return data


# ---------------------------------------------------------------------------
# Data shaping
# ---------------------------------------------------------------------------
def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _best_thumb(thumbs: dict):
    for size in ("medium", "high", "default"):
        if thumbs.get(size, {}).get("url"):
            return thumbs[size]["url"]
    return None


def shape_channel(item: dict) -> dict:
    sn = item.get("snippet", {})
    st = item.get("statistics", {})
    cd = item.get("contentDetails", {})
    hidden = bool(st.get("hiddenSubscriberCount", False))
    return {
        "id": item["id"],
        "title": sn.get("title", ""),
        "description": sn.get("description", ""),
        "handle": sn.get("customUrl"),
        "logo": _best_thumb(sn.get("thumbnails", {})),
        "country": sn.get("country"),
        "joined": sn.get("publishedAt"),
        "subscribers": None if hidden else _to_int(st.get("subscriberCount")),
        "subscribers_hidden": hidden,
        "views": _to_int(st.get("viewCount")),
        "videos": _to_int(st.get("videoCount")),
        "uploads_playlist": cd.get("relatedPlaylists", {}).get("uploads"),
        "url": f"https://www.youtube.com/channel/{item['id']}",
    }


_DURATION_RE = re.compile(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def _duration_seconds(iso: str | None):
    if not iso:
        return None
    m = _DURATION_RE.fullmatch(iso)
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def _duration_text(seconds):
    if seconds is None:
        return ""
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def shape_video(item: dict) -> dict:
    sn = item.get("snippet", {})
    st = item.get("statistics", {})
    secs = _duration_seconds(item.get("contentDetails", {}).get("duration"))
    return {
        "id": item["id"],
        "title": sn.get("title", ""),
        "published": sn.get("publishedAt"),
        "thumbnail": _best_thumb(sn.get("thumbnails", {})),
        "views": _to_int(st.get("viewCount")),
        "likes": _to_int(st.get("likeCount")),          # missing if creator hides likes
        "comments": _to_int(st.get("commentCount")),    # missing if comments are off
        "duration_seconds": secs,
        "duration": _duration_text(secs),
        "url": f"https://www.youtube.com/watch?v={item['id']}",
    }


def _average(values):
    nums = [v for v in values if v is not None]
    return round(sum(nums) / len(nums)) if nums else None


# ---------------------------------------------------------------------------
# Input parsing: link, @handle, channel ID, video link, or name
# ---------------------------------------------------------------------------
CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")


def parse_channel_input(raw: str) -> tuple[str, str]:
    s = raw.strip()
    patterns = [
        (r"youtube\.com/channel/(UC[\w-]{22})", "id"),
        (r"youtube\.com/@([\w.\-]+)", "handle"),
        (r"youtube\.com/user/([\w.\-]+)", "username"),
        (r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/)|youtu\.be/)([\w-]{11})", "video"),
        (r"youtube\.com/c/([^/?#]+)", "search"),
    ]
    for pattern, kind in patterns:
        m = re.search(pattern, s)
        if m:
            return kind, m.group(1)
    if CHANNEL_ID_RE.match(s):
        return "id", s
    if s.startswith("@"):
        return "handle", s[1:]
    if re.fullmatch(r"[\w.\-]{3,30}", s):
        return "handle", s
    return "search", s


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.get("/")
async def home():
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/status")
async def status():
    _roll_day()
    return {
        "api_key_set": API_KEY not in PLACEHOLDER_KEYS,
        "search_used": usage["search_calls"],
        "search_limit": SEARCH_DAILY_LIMIT,
        "other_units_used": usage["other_units"],
        "resets": "midnight Pacific Time",
    }


@app.get("/api/search")
async def search_channels(
    q: str = Query(..., min_length=2, max_length=100),
    max_results: int = Query(10, ge=1, le=25),
    order: str = Query("relevance", pattern="^(relevance|viewCount|videoCount|date|title)$"),
):
    """Find channels by keyword. Uses 1 search call + 1 unit."""
    found = await yt_get(
        "search",
        {"part": "snippet", "type": "channel", "q": q, "maxResults": max_results, "order": order},
        is_search=True,
    )
    ids = [it["id"]["channelId"] for it in found.get("items", []) if it.get("id", {}).get("channelId")]
    if not ids:
        return {"results": []}
    details = await yt_get("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
    by_id = {c["id"]: shape_channel(c) for c in details.get("items", [])}
    return {"results": [by_id[i] for i in ids if i in by_id]}


@app.get("/api/channel")
async def get_channel(q: str = Query(..., min_length=1, max_length=300)):
    """Open one channel from a link, @handle, channel ID or video link. Usually 1 unit, no search."""
    kind, value = parse_channel_input(q)

    if kind == "video":
        v = await yt_get("videos", {"part": "snippet", "id": value})
        if not v.get("items"):
            raise HTTPException(404, "Video not found.")
        kind, value = "id", v["items"][0]["snippet"]["channelId"]

    if kind == "search":
        found = await yt_get(
            "search", {"part": "snippet", "type": "channel", "q": value, "maxResults": 1}, is_search=True
        )
        items = found.get("items", [])
        if not items:
            raise HTTPException(404, f"No channel found for “{value}”.")
        kind, value = "id", items[0]["id"]["channelId"]

    params = {"part": "snippet,statistics,contentDetails"}
    params[{"id": "id", "handle": "forHandle", "username": "forUsername"}[kind]] = value
    data = await yt_get("channels", params)
    if not data.get("items"):
        raise HTTPException(404, f"No channel found for “{q.strip()}”. Try Search creators instead.")
    return shape_channel(data["items"][0])


@app.get("/api/channel/{channel_id}/videos")
async def channel_videos(channel_id: str, max_results: int = Query(12, ge=1, le=50)):
    """Latest uploads with stats and simple averages. Uses 3 units."""
    if not CHANNEL_ID_RE.match(channel_id):
        raise HTTPException(400, "That is not a valid channel ID.")
    ch = await yt_get("channels", {"part": "snippet,statistics,contentDetails", "id": channel_id})
    if not ch.get("items"):
        raise HTTPException(404, "Channel not found.")
    uploads = ch["items"][0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    empty = {"videos": [], "metrics": None}
    if not uploads:
        return empty

    try:
        pl = await yt_get("playlistItems", {"part": "contentDetails", "playlistId": uploads, "maxResults": max_results})
    except HTTPException as e:
        if e.status_code == 404:
            return empty
        raise
    ids = [it["contentDetails"]["videoId"] for it in pl.get("items", [])]
    if not ids:
        return empty

    vd = await yt_get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
    by_id = {v["id"]: shape_video(v) for v in vd.get("items", [])}
    videos = [by_id[i] for i in ids if i in by_id]

    metrics = {
        "videos_counted": len(videos),
        "avg_views": _average(v["views"] for v in videos),
        "avg_likes": _average(v["likes"] for v in videos),
        "avg_comments": _average(v["comments"] for v in videos),
        "avg_duration": _duration_text(_average(v["duration_seconds"] for v in videos)),
        "total_views": sum(v["views"] or 0 for v in videos),
    }
    return {"videos": videos, "metrics": metrics}


@app.get("/api/video/{video_id}/comments")
async def video_comments(
    video_id: str,
    max_results: int = Query(20, ge=1, le=100),
    order: str = Query("relevance", pattern="^(relevance|time)$"),
):
    """Top-level comments on a video. Uses 1 unit."""
    if not re.fullmatch(r"[\w-]{11}", video_id):
        raise HTTPException(400, "That is not a valid video ID.")
    data = await yt_get(
        "commentThreads",
        {"part": "snippet", "videoId": video_id, "maxResults": max_results, "order": order, "textFormat": "plainText"},
    )
    comments = []
    for t in data.get("items", []):
        top = t["snippet"]["topLevelComment"]["snippet"]
        comments.append({
            "author": top.get("authorDisplayName", ""),
            "author_url": top.get("authorChannelUrl"),
            "text": top.get("textDisplay", ""),
            "likes": _to_int(top.get("likeCount")),
            "published": top.get("publishedAt"),
            "replies": _to_int(t["snippet"].get("totalReplyCount")),
        })
    return {"comments": comments}


@app.get("/api/compare")
async def compare(ids: str = Query(..., description="Comma-separated channel IDs, 2 to 5")):
    """Side-by-side public numbers for 2-5 channels. Uses 1 unit."""
    id_list = [i.strip() for i in ids.split(",") if i.strip()]
    if not 2 <= len(id_list) <= 5 or not all(CHANNEL_ID_RE.match(i) for i in id_list):
        raise HTTPException(400, "Choose between 2 and 5 valid channels to compare.")
    data = await yt_get("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(id_list)})
    by_id = {c["id"]: shape_channel(c) for c in data.get("items", [])}
    return {"channels": [by_id[i] for i in id_list if i in by_id]}
