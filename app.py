"""
Creator Intelligence - Stage 1 + Stage 2

Stage 1: Public creator lookup (YouTube Data API v3, API key)
Stage 2: Creator connects their own channel (Google OAuth) and sees private stats
         (YouTube Analytics API + YouTube Reporting API)

Run:  uvicorn app:app --reload --port 8000
Open: http://localhost:8000
"""

import base64
import csv
import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import logging

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

# ===========================================================================
# Settings (.env)
# ===========================================================================
BASE_DIR = Path(__file__).resolve().parent
log = logging.getLogger("uvicorn.error")
load_dotenv(BASE_DIR / ".env")

PLACEHOLDER = "paste_"  # any value starting with this is treated as empty


def env(name: str, default: str = "") -> str:
    value = os.getenv(name, default).strip()
    return "" if value.startswith(PLACEHOLDER) else value


API_KEY = env("YOUTUBE_API_KEY")
GOOGLE_CLIENT_ID = env("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = env("GOOGLE_CLIENT_SECRET")
OAUTH_REDIRECT_URI = env("OAUTH_REDIRECT_URI", "http://localhost:8000/auth/callback")
APP_SECRET = env("APP_SECRET")
SEARCH_DAILY_LIMIT = int(os.getenv("SEARCH_DAILY_LIMIT", "100"))
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "3600"))
ANALYTICS_CACHE_SECONDS = 900  # 15 minutes for private analytics
DB_PATH = BASE_DIR / os.getenv("DATABASE_FILE", "creators.db")

OAUTH_READY = bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET and APP_SECRET)

YT_DATA = "https://www.googleapis.com/youtube/v3"
YT_ANALYTICS = "https://youtubeanalytics.googleapis.com/v2/reports"
YT_REPORTING = "https://youtubereporting.googleapis.com/v1"
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE = "https://oauth2.googleapis.com/revoke"

SCOPES = [
    "https://www.googleapis.com/auth/youtube.readonly",       # read the creator's own channel
    "https://www.googleapis.com/auth/yt-analytics.readonly",  # Analytics + Reporting API
]
REACH_REPORT_TYPE = "channel_reach_basic_a1"  # thumbnail impressions + CTR (Reporting API)
PACIFIC = ZoneInfo("America/Los_Angeles")

# Session + token encryption keys are derived from one APP_SECRET
_secret = APP_SECRET or secrets.token_urlsafe(32)
SESSION_KEY = hashlib.sha256(("session:" + _secret).encode()).hexdigest()
fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(("tokens:" + _secret).encode()).digest()))

# ===========================================================================
# Database (only stores who is connected + their encrypted refresh token)
# ===========================================================================
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS creators (
                channel_id     TEXT PRIMARY KEY,
                title          TEXT,
                logo           TEXT,
                refresh_token  TEXT NOT NULL,
                reach_job_id   TEXT,
                connected_at   TEXT NOT NULL
            )""")


def get_creator(channel_id: str):
    with db() as conn:
        return conn.execute("SELECT * FROM creators WHERE channel_id = ?", (channel_id,)).fetchone()


def delete_creator(channel_id: str):
    with db() as conn:
        conn.execute("DELETE FROM creators WHERE channel_id = ?", (channel_id,))
    _tokens.pop(channel_id, None)
    for key in [k for k in _cache if k.startswith(f"me:{channel_id}:")]:
        _cache.pop(key, None)


# ===========================================================================
# Memory caches + usage counter
# ===========================================================================
_cache: dict[str, tuple[float, object]] = {}
_tokens: dict[str, tuple[str, float]] = {}  # channel_id -> (access_token, expires_at)
usage = {"day": None, "search_calls": 0, "other_units": 0}


def cache_get(key):
    hit = _cache.get(key)
    if hit and hit[0] > time.time():
        return hit[1]
    _cache.pop(key, None)
    return None


def cache_set(key, value, ttl=CACHE_TTL_SECONDS):
    _cache[key] = (time.time() + ttl, value)


def roll_day():
    today = datetime.now(PACIFIC).date().isoformat()
    if usage["day"] != today:
        usage.update(day=today, search_calls=0, other_units=0)


# ===========================================================================
# App
# ===========================================================================
http: httpx.AsyncClient | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http
    init_db()
    http = httpx.AsyncClient(timeout=30)
    yield
    await http.aclose()


app = FastAPI(title="SofiaPulse API - Stage 1 + 2", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_KEY,
    session_cookie="creator_session",
    same_site="lax",
    https_only=OAUTH_REDIRECT_URI.startswith("https://"),
    max_age=60 * 60 * 24 * 30,
)

# ===========================================================================
# Error helpers
# ===========================================================================
FRIENDLY = {
    "quotaExceeded": (429, "Daily YouTube quota is used up. It resets at midnight Pacific Time."),
    "dailyLimitExceeded": (429, "Daily YouTube quota is used up. It resets at midnight Pacific Time."),
    "rateLimitExceeded": (429, "Too many requests in a short time. Wait a moment and try again."),
    "keyInvalid": (401, "The API key in .env is not valid. Copy it again from Google Cloud Console."),
    "accessNotConfigured": (403, "A required API is not enabled in Google Cloud. See listrequirement.md."),
    "SERVICE_DISABLED": (403, "A required API is not enabled in Google Cloud. See listrequirement.md."),
    "commentsDisabled": (403, "Comments are turned off for this video."),
    "videoNotFound": (404, "Video not found."),
    "channelNotFound": (404, "Channel not found."),
    "playlistNotFound": (404, "This channel has no public uploads."),
    "insufficientPermissions": (403, "Permission missing. Disconnect and connect your channel again, ticking every box."),
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT": (403, "Permission missing. Disconnect and connect your channel again, ticking every box."),
}


def raise_google_error(resp: httpx.Response):
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    if isinstance(err, str):  # OAuth endpoints return {"error": "invalid_grant"}
        raise HTTPException(resp.status_code, err)
    reasons = [e.get("reason") for e in err.get("errors", [])]
    reasons += [d.get("reason") for d in err.get("details", []) if isinstance(d, dict)]
    message = err.get("message", "")
    if "API key not valid" in message:
        reasons.append("keyInvalid")
    for reason in reasons:
        if reason in FRIENDLY:
            code, text = FRIENDLY[reason]
            raise HTTPException(code, text)
    raise HTTPException(resp.status_code, message or "Google returned an error.")


# ===========================================================================
# STAGE 1: public data with API key
# ===========================================================================
async def yt_public(endpoint: str, params: dict, is_search: bool = False) -> dict:
    if not API_KEY:
        raise HTTPException(500, "YOUTUBE_API_KEY is missing. Paste your key into the .env file and restart.")
    key = "pub:" + endpoint + json.dumps(params, sort_keys=True)
    cached = cache_get(key)
    if cached is not None:
        return cached
    roll_day()
    if is_search and usage["search_calls"] >= SEARCH_DAILY_LIMIT:
        raise HTTPException(429, f"You reached {SEARCH_DAILY_LIMIT} topic searches today. Pasting links still works.")
    try:
        resp = await http.get(f"{YT_DATA}/{endpoint}", params={**params, "key": API_KEY})
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach YouTube. Check your internet connection.")
    usage["search_calls" if is_search else "other_units"] += 1
    if resp.status_code != 200:
        raise_google_error(resp)
    data = resp.json()
    cache_set(key, data)
    return data


def to_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def best_thumb(thumbs: dict):
    for size in ("medium", "high", "default"):
        if thumbs.get(size, {}).get("url"):
            return thumbs[size]["url"]
    return None


def shape_channel(item: dict) -> dict:
    sn, st, cd = item.get("snippet", {}), item.get("statistics", {}), item.get("contentDetails", {})
    hidden = bool(st.get("hiddenSubscriberCount", False))
    return {
        "id": item["id"],
        "title": sn.get("title", ""),
        "description": sn.get("description", ""),
        "handle": sn.get("customUrl"),
        "logo": best_thumb(sn.get("thumbnails", {})),
        "country": sn.get("country"),
        "joined": sn.get("publishedAt"),
        "subscribers": None if hidden else to_int(st.get("subscriberCount")),
        "subscribers_hidden": hidden,
        "views": to_int(st.get("viewCount")),
        "videos": to_int(st.get("videoCount")),
        "uploads_playlist": cd.get("relatedPlaylists", {}).get("uploads"),
        "url": f"https://www.youtube.com/channel/{item['id']}",
    }


DURATION_RE = re.compile(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def duration_seconds(iso):
    m = DURATION_RE.fullmatch(iso or "")
    if not iso or not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def duration_text(seconds):
    if seconds is None:
        return ""
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def shape_video(item: dict) -> dict:
    sn, st = item.get("snippet", {}), item.get("statistics", {})
    secs = duration_seconds(item.get("contentDetails", {}).get("duration"))
    return {
        "id": item["id"],
        "title": sn.get("title", ""),
        "published": sn.get("publishedAt"),
        "thumbnail": best_thumb(sn.get("thumbnails", {})),
        "views": to_int(st.get("viewCount")),
        "likes": to_int(st.get("likeCount")),
        "comments": to_int(st.get("commentCount")),
        "duration_seconds": secs,
        "duration": duration_text(secs),
        "url": f"https://www.youtube.com/watch?v={item['id']}",
    }


def average(values):
    nums = [v for v in values if v is not None]
    return round(sum(nums) / len(nums)) if nums else None


CHANNEL_ID_RE = re.compile(r"^UC[\w-]{22}$")
VIDEO_ID_RE = re.compile(r"^[\w-]{11}$")


def parse_channel_input(raw: str):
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


@app.get("/")
async def home():
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/status")
async def status():
    roll_day()
    return {
        "api_key_set": bool(API_KEY),
        "oauth_ready": OAUTH_READY,
        "search_used": usage["search_calls"],
        "search_limit": SEARCH_DAILY_LIMIT,
        "other_units_used": usage["other_units"],
    }


@app.get("/api/search")
async def search_channels(
    q: str = Query(..., min_length=2, max_length=100),
    max_results: int = Query(10, ge=1, le=25),
    order: str = Query("relevance", pattern="^(relevance|viewCount|videoCount|date|title)$"),
):
    found = await yt_public("search", {"part": "snippet", "type": "channel", "q": q,
                                       "maxResults": max_results, "order": order}, is_search=True)
    ids = [it["id"]["channelId"] for it in found.get("items", []) if it.get("id", {}).get("channelId")]
    if not ids:
        return {"results": []}
    details = await yt_public("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
    by_id = {c["id"]: shape_channel(c) for c in details.get("items", [])}
    return {"results": [by_id[i] for i in ids if i in by_id]}


@app.get("/api/channel")
async def get_channel(q: str = Query(..., min_length=1, max_length=300)):
    kind, value = parse_channel_input(q)
    if kind == "video":
        v = await yt_public("videos", {"part": "snippet", "id": value})
        if not v.get("items"):
            raise HTTPException(404, "Video not found.")
        kind, value = "id", v["items"][0]["snippet"]["channelId"]
    if kind == "search":
        found = await yt_public("search", {"part": "snippet", "type": "channel", "q": value, "maxResults": 1},
                                is_search=True)
        if not found.get("items"):
            raise HTTPException(404, f"No channel found for “{value}”.")
        kind, value = "id", found["items"][0]["id"]["channelId"]
    params = {"part": "snippet,statistics,contentDetails",
              {"id": "id", "handle": "forHandle", "username": "forUsername"}[kind]: value}
    data = await yt_public("channels", params)
    if not data.get("items"):
        raise HTTPException(404, f"No channel found for “{q.strip()}”.")
    return shape_channel(data["items"][0])


@app.get("/api/channel/{channel_id}/videos")
async def channel_videos(channel_id: str, max_results: int = Query(12, ge=1, le=50)):
    if not CHANNEL_ID_RE.match(channel_id):
        raise HTTPException(400, "That is not a valid channel ID.")
    ch = await yt_public("channels", {"part": "snippet,statistics,contentDetails", "id": channel_id})
    if not ch.get("items"):
        raise HTTPException(404, "Channel not found.")
    uploads = ch["items"][0].get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads")
    empty = {"videos": [], "metrics": None}
    if not uploads:
        return empty
    try:
        pl = await yt_public("playlistItems", {"part": "contentDetails", "playlistId": uploads,
                                               "maxResults": max_results})
    except HTTPException as e:
        if e.status_code == 404:
            return empty
        raise
    ids = [it["contentDetails"]["videoId"] for it in pl.get("items", [])]
    if not ids:
        return empty
    vd = await yt_public("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
    by_id = {v["id"]: shape_video(v) for v in vd.get("items", [])}
    videos = [by_id[i] for i in ids if i in by_id]
    return {"videos": videos, "metrics": {
        "videos_counted": len(videos),
        "avg_views": average(v["views"] for v in videos),
        "avg_likes": average(v["likes"] for v in videos),
        "avg_comments": average(v["comments"] for v in videos),
        "avg_duration": duration_text(average(v["duration_seconds"] for v in videos)),
        "total_views": sum(v["views"] or 0 for v in videos),
    }}


@app.get("/api/video/{video_id}/comments")
async def video_comments(video_id: str, max_results: int = Query(20, ge=1, le=100),
                         order: str = Query("relevance", pattern="^(relevance|time)$")):
    if not VIDEO_ID_RE.match(video_id):
        raise HTTPException(400, "That is not a valid video ID.")
    data = await yt_public("commentThreads", {"part": "snippet", "videoId": video_id, "maxResults": max_results,
                                              "order": order, "textFormat": "plainText"})
    out = []
    for t in data.get("items", []):
        top = t["snippet"]["topLevelComment"]["snippet"]
        out.append({"author": top.get("authorDisplayName", ""), "text": top.get("textDisplay", ""),
                    "likes": to_int(top.get("likeCount")), "published": top.get("publishedAt"),
                    "replies": to_int(t["snippet"].get("totalReplyCount"))})
    return {"comments": out}


@app.get("/api/compare")
async def compare(ids: str = Query(...)):
    id_list = [i.strip() for i in ids.split(",") if i.strip()]
    if not 2 <= len(id_list) <= 5 or not all(CHANNEL_ID_RE.match(i) for i in id_list):
        raise HTTPException(400, "Choose between 2 and 5 valid channels to compare.")
    data = await yt_public("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(id_list)})
    by_id = {c["id"]: shape_channel(c) for c in data.get("items", [])}
    return {"channels": [by_id[i] for i in id_list if i in by_id]}


# ===========================================================================
# STAGE 2: creator login (Google OAuth 2.0)
# ===========================================================================
def require_oauth_ready():
    if not OAUTH_READY:
        raise HTTPException(500, "Creator login is not set up. Add GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET "
                                 "and APP_SECRET to .env, then restart.")


@app.get("/auth/login")
async def auth_login(request: Request):
    require_oauth_ready()
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    params = {
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",      # gives a refresh token
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
        "state": state,
    }
    return RedirectResponse(f"{GOOGLE_AUTH}?{urlencode(params)}")


@app.get("/auth/callback")
async def auth_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    require_oauth_ready()
    expected = request.session.pop("oauth_state", None)
    if error:
        log.warning("LOGIN: user cancelled or Google refused: %s", error)
        return RedirectResponse("/?connect=cancelled")
    if not expected:
        log.warning("LOGIN FAILED: login cookie missing. Open the app at the SAME address as "
                    "OAUTH_REDIRECT_URI (%s), e.g. http://localhost:8000, not 127.0.0.1.", OAUTH_REDIRECT_URI)
        return RedirectResponse("/?connect=address")
    if not code or state != expected:
        log.warning("LOGIN FAILED: state did not match. Start the login again.")
        return RedirectResponse("/?connect=failed")

    resp = await http.post(GOOGLE_TOKEN, data={
        "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": OAUTH_REDIRECT_URI, "grant_type": "authorization_code",
    })
    if resp.status_code != 200:
        log.warning("LOGIN FAILED: Google token exchange error %s: %s. Check GOOGLE_CLIENT_ID, "
                    "GOOGLE_CLIENT_SECRET and OAUTH_REDIRECT_URI in .env.", resp.status_code, resp.text)
        return RedirectResponse("/?connect=keys")
    tok = resp.json()
    granted = set(tok.get("scope", "").split())
    if not set(SCOPES).issubset(granted):
        log.warning("LOGIN FAILED: permissions not ticked. Granted: %s", granted)
        return RedirectResponse("/?connect=noscope")  # user unticked a permission box
    refresh = tok.get("refresh_token")
    access = tok["access_token"]

    me = await http.get(f"{YT_DATA}/channels", params={"part": "snippet", "mine": "true"},
                        headers={"Authorization": f"Bearer {access}"})
    items = me.json().get("items", []) if me.status_code == 200 else []
    if not items:
        log.warning("LOGIN FAILED: Google account has no YouTube channel (status %s).", me.status_code)
        return RedirectResponse("/?connect=nochannel")
    ch = items[0]
    cid = ch["id"]

    title = ch["snippet"].get("title")
    logo = best_thumb(ch["snippet"].get("thumbnails", {}))
    existing = get_creator(cid)
    if not refresh and not existing:
        log.warning("LOGIN FAILED: Google did not send a refresh token. Remove the app at "
                    "https://myaccount.google.com/permissions and connect again.")
        return RedirectResponse("/?connect=failed")
    with db() as conn:
        if existing:
            conn.execute("UPDATE creators SET title = ?, logo = ? WHERE channel_id = ?", (title, logo, cid))
            if refresh:
                conn.execute("UPDATE creators SET refresh_token = ? WHERE channel_id = ?",
                             (fernet.encrypt(refresh.encode()).decode(), cid))
        else:
            conn.execute(
                "INSERT INTO creators (channel_id, title, logo, refresh_token, connected_at) VALUES (?, ?, ?, ?, ?)",
                (cid, title, logo, fernet.encrypt(refresh.encode()).decode(), datetime.now(PACIFIC).isoformat()))
    _tokens[cid] = (access, time.time() + int(tok.get("expires_in", 3600)) - 60)
    request.session["channel_id"] = cid
    return RedirectResponse("/?connect=ok")


@app.post("/auth/logout")
async def auth_logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.post("/auth/disconnect")
async def auth_disconnect(request: Request):
    """Revoke Google access and delete everything stored for this creator."""
    cid = request.session.get("channel_id")
    row = get_creator(cid) if cid else None
    if row:
        try:
            token = fernet.decrypt(row["refresh_token"].encode()).decode()
            await http.post(GOOGLE_REVOKE, data={"token": token})
        except (InvalidToken, httpx.HTTPError):
            pass
        delete_creator(cid)
    request.session.clear()
    return {"ok": True}


async def access_token_for(cid: str) -> str:
    cached = _tokens.get(cid)
    if cached and cached[1] > time.time():
        return cached[0]
    row = get_creator(cid)
    if not row:
        raise HTTPException(401, "Please connect your channel.")
    try:
        refresh = fernet.decrypt(row["refresh_token"].encode()).decode()
    except InvalidToken:
        delete_creator(cid)
        raise HTTPException(401, "Your connection expired. Please connect your channel again.")
    resp = await http.post(GOOGLE_TOKEN, data={
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": refresh, "grant_type": "refresh_token",
    })
    if resp.status_code != 200:
        # invalid_grant = user removed access, or 7-day limit while the app is in Testing mode
        delete_creator(cid)
        raise HTTPException(401, "Your connection expired. Please connect your channel again.")
    tok = resp.json()
    _tokens[cid] = (tok["access_token"], time.time() + int(tok.get("expires_in", 3600)) - 60)
    return tok["access_token"]


def current_creator(request: Request) -> str:
    cid = request.session.get("channel_id")
    if not cid or not get_creator(cid):
        request.session.clear()
        raise HTTPException(401, "Please connect your channel.")
    return cid


async def google_get(cid: str, url: str, params: dict | None = None, raw: bool = False):
    token = await access_token_for(cid)
    try:
        resp = await http.get(url, params=params, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach Google. Check your internet connection.")
    if resp.status_code == 401:
        _tokens.pop(cid, None)
        raise HTTPException(401, "Your connection expired. Please connect your channel again.")
    if resp.status_code != 200:
        raise_google_error(resp)
    return resp.text if raw else resp.json()


def date_range(days: int, offset: int = 0):
    end = datetime.now(PACIFIC).date() - timedelta(days=offset)
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


async def analytics(cid: str, days: int, metrics: str, offset: int = 0, **extra) -> list[dict]:
    """Run one YouTube Analytics API query and return rows as dicts.
    offset=days gives the previous period of the same length (for "vs previous" changes)."""
    start, end = date_range(days, offset)
    params = {"ids": "channel==MINE", "startDate": start, "endDate": end, "metrics": metrics, **extra}
    key = f"me:{cid}:an:" + json.dumps(params, sort_keys=True)
    cached = cache_get(key)
    if cached is not None:
        return cached
    data = await google_get(cid, YT_ANALYTICS, params)
    cols = [h["name"] for h in data.get("columnHeaders", [])]
    rows = [dict(zip(cols, r)) for r in data.get("rows", []) or []]
    cache_set(key, rows, ANALYTICS_CACHE_SECONDS)
    return rows


DAYS = Query(28, description="7, 28, 90 or 365", ge=7, le=365)

AGE_LABELS = {"age13-17": "13–17", "age18-24": "18–24", "age25-34": "25–34", "age35-44": "35–44",
              "age45-54": "45–54", "age55-64": "55–64", "age65-": "65+"}
GENDER_LABELS = {"female": "Female", "male": "Male", "user_specified": "Other"}
TRAFFIC_LABELS = {
    "ADVERTISING": "YouTube ads", "ANNOTATION": "Annotations", "CAMPAIGN_CARD": "Campaign cards",
    "END_SCREEN": "End screens", "EXT_URL": "Other websites", "HASHTAGS": "Hashtag pages",
    "LIVE_REDIRECT": "Live redirects", "NO_LINK_EMBEDDED": "Embedded players",
    "NO_LINK_OTHER": "Direct or unknown", "NOTIFICATION": "Notifications", "PLAYLIST": "Playlists",
    "PRODUCT_PAGE": "Product pages", "PROMOTED": "Promotions", "RELATED_VIDEO": "Suggested videos",
    "SHORTS": "Shorts feed", "SOUND_PAGE": "Sound pages", "SUBSCRIBER": "Browse features",
    "VIDEO_REMIXES": "Remixes", "YT_CHANNEL": "Channel pages", "YT_OTHER_PAGE": "Other YouTube pages",
    "YT_PLAYLIST_PAGE": "Playlist pages", "YT_SEARCH": "YouTube search",
}


@app.get("/api/me")
async def me(request: Request):
    cid = request.session.get("channel_id")
    row = get_creator(cid) if cid else None
    if not row:
        return {"connected": False, "oauth_ready": OAUTH_READY}
    return {"connected": True, "oauth_ready": OAUTH_READY,
            "channel": {"id": row["channel_id"], "title": row["title"], "logo": row["logo"]}}


def pct_change(now, before):
    if not before:
        return None
    return round((now - before) * 100 / abs(before), 1)


def summarize(row: dict) -> dict:
    gained, lost = to_int(row.get("subscribersGained")) or 0, to_int(row.get("subscribersLost")) or 0
    return {
        "views": to_int(row.get("views")) or 0,
        "watch_hours": round((to_float(row.get("estimatedMinutesWatched")) or 0) / 60),
        "avg_view_seconds": to_float(row.get("averageViewDuration")) or 0,
        "avg_percent_viewed": round(to_float(row.get("averageViewPercentage")) or 0, 1),
        "subscribers_gained": gained,
        "subscribers_lost": lost,
        "subscribers_net": gained - lost,
        "likes": to_int(row.get("likes")) or 0,
        "shares": to_int(row.get("shares")) or 0,
    }


@app.get("/api/me/overview")
async def me_overview(days: int = DAYS, cid: str = Depends(current_creator)):
    m = ("views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,"
         "subscribersGained,subscribersLost,likes,shares")
    now_rows = await analytics(cid, days, m)
    prev_rows = await analytics(cid, days, m, offset=days)
    daily = await analytics(cid, days, "views,estimatedMinutesWatched,subscribersGained,subscribersLost",
                            dimensions="day", sort="day")
    now = summarize(now_rows[0] if now_rows else {})
    prev = summarize(prev_rows[0] if prev_rows else {})
    return {
        "days": days,
        **now,
        "avg_view_duration": duration_text(now["avg_view_seconds"]),
        "change": {k: pct_change(now[k], prev[k]) for k in
                   ("views", "watch_hours", "avg_view_seconds", "avg_percent_viewed", "subscribers_net",
                    "likes", "shares")},
        "daily": [{"date": r["day"], "views": to_int(r.get("views")) or 0,
                   "watch_hours": round((to_float(r.get("estimatedMinutesWatched")) or 0) / 60, 1),
                   "net_subscribers": (to_int(r.get("subscribersGained")) or 0) - (to_int(r.get("subscribersLost")) or 0)}
                  for r in daily],
    }


@app.get("/api/me/audience")
async def me_audience(days: int = DAYS, cid: str = Depends(current_creator)):
    demo = await analytics(cid, days, "viewerPercentage", dimensions="ageGroup,gender", sort="gender,ageGroup")
    countries = await analytics(cid, days, "views,estimatedMinutesWatched", dimensions="country",
                                sort="-views", maxResults=10)
    ages, genders = {}, {}
    for r in demo:
        pct = to_float(r.get("viewerPercentage")) or 0
        a = AGE_LABELS.get(r.get("ageGroup"), r.get("ageGroup"))
        g = GENDER_LABELS.get(r.get("gender"), r.get("gender"))
        ages[a] = ages.get(a, 0) + pct
        genders[g] = genders.get(g, 0) + pct
    age_order = list(AGE_LABELS.values())
    return {
        "age": [{"label": k, "percent": round(ages[k], 1)} for k in age_order if k in ages],
        "gender": [{"label": k, "percent": round(v, 1)} for k, v in sorted(genders.items(), key=lambda x: -x[1])],
        "countries": [{"code": r["country"], "views": to_int(r.get("views")) or 0} for r in countries],
        "note": "YouTube only shows age and gender for signed-in viewers, and hides it when there are too few views.",
    }


@app.get("/api/me/traffic")
async def me_traffic(days: int = DAYS, cid: str = Depends(current_creator)):
    rows = await analytics(cid, days, "views,estimatedMinutesWatched", dimensions="insightTrafficSourceType",
                           sort="-views")
    total = sum(to_int(r.get("views")) or 0 for r in rows) or 1
    return {"sources": [{
        "label": TRAFFIC_LABELS.get(r["insightTrafficSourceType"],
                                    r["insightTrafficSourceType"].replace("_", " ").title()),
        "views": to_int(r.get("views")) or 0,
        "percent": round((to_int(r.get("views")) or 0) * 100 / total, 1),
        "watch_hours": round((to_float(r.get("estimatedMinutesWatched")) or 0) / 60, 1),
    } for r in rows]}


async def video_titles(cid: str, ids: list[str]) -> dict:
    if not ids:
        return {}
    data = await google_get(cid, f"{YT_DATA}/videos", {"part": "snippet", "id": ",".join(ids[:50])})
    return {v["id"]: {"title": v["snippet"].get("title", ""), "thumbnail": best_thumb(v["snippet"].get("thumbnails", {}))}
            for v in data.get("items", [])}


@app.get("/api/me/top-videos")
async def me_top_videos(days: int = DAYS, cid: str = Depends(current_creator)):
    rows = await analytics(cid, days, "views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage",
                           dimensions="video", sort="-views", maxResults=10)
    info = await video_titles(cid, [r["video"] for r in rows])
    return {"videos": [{
        "id": r["video"],
        "title": info.get(r["video"], {}).get("title", r["video"]),
        "thumbnail": info.get(r["video"], {}).get("thumbnail"),
        "views": to_int(r.get("views")) or 0,
        "watch_hours": round((to_float(r.get("estimatedMinutesWatched")) or 0) / 60, 1),
        "avg_view_duration": duration_text(to_float(r.get("averageViewDuration")) or 0),
        "avg_percent_viewed": round(to_float(r.get("averageViewPercentage")) or 0, 1),
        "url": f"https://www.youtube.com/watch?v={r['video']}",
    } for r in rows]}


@app.get("/api/me/retention/{video_id}")
async def me_retention(video_id: str, days: int = Query(365, ge=7, le=3650), cid: str = Depends(current_creator)):
    if not VIDEO_ID_RE.match(video_id):
        raise HTTPException(400, "That is not a valid video ID.")
    rows = await analytics(cid, days, "audienceWatchRatio", dimensions="elapsedVideoTimeRatio",
                           filters=f"video=={video_id}", sort="elapsedVideoTimeRatio")
    return {"points": [{"at": round((to_float(r["elapsedVideoTimeRatio"]) or 0) * 100),
                        "watching": round((to_float(r.get("audienceWatchRatio")) or 0) * 100, 1)} for r in rows]}


# ---------- Thumbnail CTR (YouTube Reporting API, bulk daily reports) ----------
@app.get("/api/me/ctr")
async def me_ctr(cid: str = Depends(current_creator)):
    key = f"me:{cid}:ctr"
    cached = cache_get(key)
    if cached is not None:
        return cached

    row = get_creator(cid)
    job_id = row["reach_job_id"]
    if not job_id:
        jobs = await google_get(cid, f"{YT_REPORTING}/jobs")
        job_id = next((j["id"] for j in jobs.get("jobs", []) if j.get("reportTypeId") == REACH_REPORT_TYPE), None)
        if not job_id:
            token = await access_token_for(cid)
            resp = await http.post(f"{YT_REPORTING}/jobs", headers={"Authorization": f"Bearer {token}"},
                                   json={"reportTypeId": REACH_REPORT_TYPE, "name": "Creator Lookup thumbnail CTR"})
            if resp.status_code != 200:
                raise_google_error(resp)
            job_id = resp.json()["id"]
        with db() as conn:
            conn.execute("UPDATE creators SET reach_job_id = ? WHERE channel_id = ?", (job_id, cid))

    listing = await google_get(cid, f"{YT_REPORTING}/jobs/{job_id}/reports")
    reports = listing.get("reports", [])
    if not reports:
        result = {"ready": False, "message": "YouTube is preparing your thumbnail report. "
                                             "It is usually ready about 2 days after you first connect."}
        cache_set(key, result, ANALYTICS_CACHE_SECONDS)
        return result

    # one report per day; if a day was re-issued, keep the newest one
    by_day = {}
    for r in reports:
        if r["startTime"] not in by_day or r["createTime"] > by_day[r["startTime"]]["createTime"]:
            by_day[r["startTime"]] = r
    latest = sorted(by_day.values(), key=lambda r: r["startTime"], reverse=True)[:7]

    per_video, raw_ctr = {}, []
    for rep in latest:
        text = await google_get(cid, rep["downloadUrl"], raw=True)
        for line in csv.DictReader(io.StringIO(text)):
            imp = to_float(line.get("video_thumbnail_impressions")) or 0
            ctr = to_float(line.get("video_thumbnail_impressions_ctr"))
            if ctr is None or imp <= 0:
                continue
            raw_ctr.append(ctr)
            v = per_video.setdefault(line.get("video_id"), {"impressions": 0, "weighted": 0})
            v["impressions"] += imp
            v["weighted"] += imp * ctr

    # The docs call CTR a percentage calculated as clicks / impressions.
    # Normalise either format (0.05 or 5.0) to a percent.
    scale = 1 if raw_ctr and max(raw_ctr) > 1 else 100
    total_imp = sum(v["impressions"] for v in per_video.values())
    total_w = sum(v["weighted"] for v in per_video.values())
    top = sorted(per_video.items(), key=lambda kv: -kv[1]["impressions"])[:10]
    info = await video_titles(cid, [vid for vid, _ in top if vid])
    result = {
        "ready": True,
        "period": f"{latest[-1]['startTime'][:10]} to {latest[0]['startTime'][:10]}",
        "days": len(latest),
        "impressions": round(total_imp),
        "ctr_percent": round(total_w / total_imp * scale, 2) if total_imp else None,
        "videos": [{"id": vid, "title": info.get(vid, {}).get("title", vid),
                    "impressions": round(v["impressions"]),
                    "ctr_percent": round(v["weighted"] / v["impressions"] * scale, 2)} for vid, v in top],
    }
    cache_set(key, result, ANALYTICS_CACHE_SECONDS)
    return result