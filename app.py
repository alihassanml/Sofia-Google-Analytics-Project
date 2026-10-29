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
import time
from contextlib import asynccontextmanager
from typing import NamedTuple
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import logging

import httpx
from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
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
# Creator login is kept in the browser's signed session cookie.
# The Google refresh token inside it is encrypted, so no database is needed.
# This works the same on your computer and on serverless hosts like Vercel.
# ===========================================================================
class Creator(NamedTuple):
    cid: str
    rt: str  # encrypted refresh token


def forget_tokens(channel_id: str):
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
_http: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    """Created on first use, so it also works where startup events don't run (e.g. Vercel)."""
    global _http
    if _http is None or _http.is_closed:
        _http = httpx.AsyncClient(timeout=30)
    return _http


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    if _http is not None:
        await _http.aclose()


app = FastAPI(title="SofiaPulse API - Stage 1 + 2", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_KEY,
    session_cookie="creator_session",
    same_site="lax",
    https_only=OAUTH_REDIRECT_URI.startswith("https://"),
    max_age=60 * 60 * 24 * 30,
)

@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    log.exception("UNEXPECTED ERROR on %s", request.url.path)
    return JSONResponse({"detail": f"Server error: {type(exc).__name__}: {exc}"}, status_code=500)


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
        resp = await client().get(f"{YT_DATA}/{endpoint}", params={**params, "key": API_KEY})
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
    order: str = Query("relevance", pattern="^(relevance|viewCount|videoCount)$"),
    country: str = Query("", pattern="^([A-Z]{2})?$", description="Creator's country, e.g. PK"),
    lang: str = Query("", pattern="^([a-z]{2})?$", description="Content language, e.g. ur"),
    min_subs: int = Query(0, ge=0),
    max_subs: int = Query(0, ge=0, description="0 = no upper limit"),
):
    """Find creators by topic with filters. Always 1 search call + 1 unit.

    Fetches 50 channels in one search, then filters them by YouTube's own numbers.
    - country: YouTube is asked for results popular in that country (regionCode), then we keep
      creators whose channel country matches. Creators who never set a country are returned
      separately as "country_not_set" so the user can still see them.
    - lang: YouTube's relevanceLanguage (results most relevant to that language).
    """
    params = {"part": "snippet", "type": "channel", "q": q, "maxResults": 50, "order": order}
    if country:
        params["regionCode"] = country
    if lang:
        params["relevanceLanguage"] = lang
    found = await yt_public("search", params, is_search=True)
    ids = [it["id"]["channelId"] for it in found.get("items", []) if it.get("id", {}).get("channelId")]
    if not ids:
        return {"results": [], "country_not_set": [], "scanned": 0}
    details = await yt_public("channels", {"part": "snippet,statistics,contentDetails", "id": ",".join(ids)})
    by_id = {c["id"]: shape_channel(c) for c in details.get("items", [])}
    channels = [by_id[i] for i in ids if i in by_id]

    if min_subs or max_subs:
        def in_range(c):
            s = c["subscribers"]
            if s is None:
                return False  # hidden count: can't match a range
            return s >= min_subs and (not max_subs or s <= max_subs)
        channels = [c for c in channels if in_range(c)]

    not_set = []
    if country:
        not_set = [c for c in channels if not c["country"]]
        channels = [c for c in channels if c["country"] == country]

    return {"results": channels[:25], "country_not_set": not_set[:25], "scanned": len(ids)}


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
    if state.startswith("ads:"):
        return await ads_callback(code)

    resp = await client().post(GOOGLE_TOKEN, data={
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

    me = await client().get(f"{YT_DATA}/channels", params={"part": "snippet", "mine": "true"},
                        headers={"Authorization": f"Bearer {access}"})
    items = me.json().get("items", []) if me.status_code == 200 else []
    if not items:
        log.warning("LOGIN FAILED: Google account has no YouTube channel (status %s).", me.status_code)
        return RedirectResponse("/?connect=nochannel")
    ch = items[0]
    cid = ch["id"]

    if not refresh:
        log.warning("LOGIN FAILED: Google did not send a refresh token. Remove the app at "
                    "https://myaccount.google.com/permissions and connect again.")
        return RedirectResponse("/?connect=failed")
    request.session.update({
        "channel_id": cid,
        "title": ch["snippet"].get("title"),
        "logo": best_thumb(ch["snippet"].get("thumbnails", {})),
        "rt": fernet.encrypt(refresh.encode()).decode(),
    })
    _tokens[cid] = (access, time.time() + int(tok.get("expires_in", 3600)) - 60)
    return RedirectResponse("/?connect=ok")


async def ads_callback(code: str):
    resp = await client().post(GOOGLE_TOKEN, data={
        "code": code, "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "redirect_uri": OAUTH_REDIRECT_URI, "grant_type": "authorization_code",
    })
    tok = resp.json() if resp.status_code == 200 else {}
    refresh = tok.get("refresh_token")
    if not refresh:
        log.warning("ADS CONNECT FAILED: %s", resp.text)
        return HTMLResponse("<h2>Could not get a refresh token.</h2><p>Remove the app at "
                            "https://myaccount.google.com/permissions and try again.</p>", status_code=400)
    return HTMLResponse(
        "<div style='font-family:system-ui;max-width:640px;margin:40px auto;line-height:1.6'>"
        "<h2>Google Ads connected</h2><p>Copy this line into your <b>.env</b> (and Vercel environment "
        "variables), then restart the app:</p>"
        f"<pre style='background:#F3EEFE;padding:14px;border-radius:8px;white-space:pre-wrap;word-break:break-all'>"
        f"GOOGLE_ADS_REFRESH_TOKEN={refresh}</pre><p>Keep it secret. Close this page after copying.</p></div>")


@app.post("/auth/logout")
async def auth_logout(request: Request):
    request.session.clear()
    return {"ok": True}


@app.post("/auth/disconnect")
async def auth_disconnect(request: Request):
    """Revoke Google access and forget everything about this creator."""
    cid, rt = request.session.get("channel_id"), request.session.get("rt")
    if rt:
        try:
            token = fernet.decrypt(rt.encode()).decode()
            await client().post(GOOGLE_REVOKE, data={"token": token})
        except (InvalidToken, httpx.HTTPError):
            pass
    if cid:
        forget_tokens(cid)
    request.session.clear()
    return {"ok": True}


EXPIRED = "Your connection expired. Please connect your channel again."


async def access_token_for(who: Creator) -> str:
    cached = _tokens.get(who.cid)
    if cached and cached[1] > time.time():
        return cached[0]
    try:
        refresh = fernet.decrypt(who.rt.encode()).decode()
    except InvalidToken:
        raise HTTPException(401, EXPIRED)
    resp = await client().post(GOOGLE_TOKEN, data={
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": refresh, "grant_type": "refresh_token",
    })
    if resp.status_code != 200:
        # invalid_grant = creator removed access, or 7-day limit while the app is in Testing mode
        log.warning("Token refresh failed for %s: %s", who.cid, resp.text)
        forget_tokens(who.cid)
        raise HTTPException(401, EXPIRED)
    tok = resp.json()
    _tokens[who.cid] = (tok["access_token"], time.time() + int(tok.get("expires_in", 3600)) - 60)
    return tok["access_token"]


def current_creator(request: Request) -> Creator:
    cid, rt = request.session.get("channel_id"), request.session.get("rt")
    if not cid or not rt:
        request.session.clear()
        raise HTTPException(401, "Please connect your channel.")
    return Creator(cid, rt)


async def google_get(who: Creator, url: str, params: dict | None = None, raw: bool = False):
    token = await access_token_for(who)
    try:
        resp = await client().get(url, params=params, headers={"Authorization": f"Bearer {token}"})
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach Google. Check your internet connection.")
    if resp.status_code == 401:
        _tokens.pop(who.cid, None)
        raise HTTPException(401, EXPIRED)
    if resp.status_code != 200:
        raise_google_error(resp)
    return resp.text if raw else resp.json()


def date_range(days: int, offset: int = 0):
    end = datetime.now(PACIFIC).date() - timedelta(days=offset)
    return (end - timedelta(days=days - 1)).isoformat(), end.isoformat()


async def analytics(who: Creator, days: int, metrics: str, offset: int = 0, **extra) -> list[dict]:
    """Run one YouTube Analytics API query and return rows as dicts.
    offset=days gives the previous period of the same length (for "vs previous" changes)."""
    start, end = date_range(days, offset)
    params = {"ids": "channel==MINE", "startDate": start, "endDate": end, "metrics": metrics, **extra}
    key = f"me:{who.cid}:an:" + json.dumps(params, sort_keys=True)
    cached = cache_get(key)
    if cached is not None:
        return cached
    data = await google_get(who, YT_ANALYTICS, params)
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
    if not (request.session.get("channel_id") and request.session.get("rt")):
        return {"connected": False, "oauth_ready": OAUTH_READY}
    return {"connected": True, "oauth_ready": OAUTH_READY,
            "channel": {"id": request.session["channel_id"], "title": request.session.get("title"),
                        "logo": request.session.get("logo")}}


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
async def me_overview(days: int = DAYS, cid: Creator = Depends(current_creator)):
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
async def me_audience(days: int = DAYS, cid: Creator = Depends(current_creator)):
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
async def me_traffic(days: int = DAYS, cid: Creator = Depends(current_creator)):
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


async def video_titles(cid: Creator, ids: list[str]) -> dict:
    if not ids:
        return {}
    data = await google_get(cid, f"{YT_DATA}/videos", {"part": "snippet", "id": ",".join(ids[:50])})
    return {v["id"]: {"title": v["snippet"].get("title", ""), "thumbnail": best_thumb(v["snippet"].get("thumbnails", {}))}
            for v in data.get("items", [])}


@app.get("/api/me/top-videos")
async def me_top_videos(days: int = DAYS, cid: Creator = Depends(current_creator)):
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
async def me_retention(video_id: str, days: int = Query(365, ge=7, le=3650), cid: Creator = Depends(current_creator)):
    if not VIDEO_ID_RE.match(video_id):
        raise HTTPException(400, "That is not a valid video ID.")
    rows = await analytics(cid, days, "audienceWatchRatio", dimensions="elapsedVideoTimeRatio",
                           filters=f"video=={video_id}", sort="elapsedVideoTimeRatio")
    return {"points": [{"at": round((to_float(r["elapsedVideoTimeRatio"]) or 0) * 100),
                        "watching": round((to_float(r.get("audienceWatchRatio")) or 0) * 100, 1)} for r in rows]}


# ---------- Thumbnail CTR (YouTube Reporting API, bulk daily reports) ----------
@app.get("/api/me/ctr")
async def me_ctr(cid: Creator = Depends(current_creator)):
    key = f"me:{cid.cid}:ctr"
    cached = cache_get(key)
    if cached is not None:
        return cached

    jobs = await google_get(cid, f"{YT_REPORTING}/jobs")
    job_id = next((j["id"] for j in jobs.get("jobs", []) if j.get("reportTypeId") == REACH_REPORT_TYPE), None)
    if not job_id:
        token = await access_token_for(cid)
        resp = await client().post(f"{YT_REPORTING}/jobs", headers={"Authorization": f"Bearer {token}"},
                                   json={"reportTypeId": REACH_REPORT_TYPE, "name": "SofiaPulse thumbnail CTR"})
        if resp.status_code != 200:
            raise_google_error(resp)
        job_id = resp.json()["id"]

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


# ===========================================================================
# STAGE 3: Google Ads API (Creator Insights + Trending Insights)
# Needs Google approval (allowlist). Until then these routes explain what's missing.
# ===========================================================================
ADS_DEV_TOKEN = env("GOOGLE_ADS_DEVELOPER_TOKEN")
ADS_CUSTOMER_ID = env("GOOGLE_ADS_CUSTOMER_ID").replace("-", "")
ADS_LOGIN_CUSTOMER_ID = env("GOOGLE_ADS_LOGIN_CUSTOMER_ID").replace("-", "")
ADS_REFRESH_TOKEN = env("GOOGLE_ADS_REFRESH_TOKEN")
ADS_API_VERSION = env("GOOGLE_ADS_API_VERSION", "v26")
ADMIN_KEY = env("ADMIN_KEY")
ADS_SCOPE = "https://www.googleapis.com/auth/adwords"
ADS_BASE = f"https://googleads.googleapis.com/{ADS_API_VERSION}/customers"
ADS_GROUP = "SofiaPulse"  # customer_insights_group: a label Google asks for

# Google Ads country IDs ("geoTargetConstants/2000 + ISO number")
ADS_COUNTRIES = {
    "US": 2840, "GB": 2826, "CA": 2124, "AU": 2036, "IN": 2356, "PK": 2586, "AE": 2784,
    "SA": 2682, "DE": 2276, "FR": 2250, "BR": 2076, "MX": 2484, "ID": 2360, "PH": 2608, "NG": 2566,
}


def ads_missing() -> list[str]:
    need = {"GOOGLE_ADS_DEVELOPER_TOKEN": ADS_DEV_TOKEN, "GOOGLE_ADS_CUSTOMER_ID": ADS_CUSTOMER_ID,
            "GOOGLE_ADS_REFRESH_TOKEN": ADS_REFRESH_TOKEN, "GOOGLE_CLIENT_ID": GOOGLE_CLIENT_ID,
            "GOOGLE_CLIENT_SECRET": GOOGLE_CLIENT_SECRET}
    return [k for k, v in need.items() if not v]


_ads_token: tuple[str, float] = ("", 0.0)


async def ads_access_token() -> str:
    global _ads_token
    if _ads_token[0] and _ads_token[1] > time.time():
        return _ads_token[0]
    resp = await client().post(GOOGLE_TOKEN, data={
        "client_id": GOOGLE_CLIENT_ID, "client_secret": GOOGLE_CLIENT_SECRET,
        "refresh_token": ADS_REFRESH_TOKEN, "grant_type": "refresh_token",
    })
    if resp.status_code != 200:
        log.warning("Google Ads token refresh failed: %s", resp.text)
        raise HTTPException(401, "The Google Ads login expired. Open /admin/ads/connect again and update "
                                 "GOOGLE_ADS_REFRESH_TOKEN.")
    tok = resp.json()
    _ads_token = (tok["access_token"], time.time() + int(tok.get("expires_in", 3600)) - 60)
    return _ads_token[0]


ADS_FRIENDLY = {
    "CUSTOMER_NOT_ALLOWLISTED_FOR_THIS_FEATURE": "Your Google Ads account is not approved (allowlisted) for this "
        "feature yet. Ask your Google representative to enable it (Creator Insights or Audience Insights).",
    "DEVELOPER_TOKEN_NOT_APPROVED": "Your Google Ads developer token only has test access. Apply for Basic access "
        "in Google Ads → Tools → API Center.",
    "DEVELOPER_TOKEN_PROHIBITED": "This developer token can't be used with this Google Cloud project.",
    "USER_PERMISSION_DENIED": "The Google account used for Stage 3 can't access GOOGLE_ADS_CUSTOMER_ID. "
        "If the account is under a manager account, set GOOGLE_ADS_LOGIN_CUSTOMER_ID.",
    "CUSTOMER_NOT_ENABLED": "The Google Ads account is not active yet.",
}


def raise_ads_error(resp: httpx.Response):
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    for detail in err.get("details", []) or []:
        for e in detail.get("errors", []) or []:
            codes = [str(v) for v in (e.get("errorCode") or {}).values()]
            for code in codes:
                if code in ADS_FRIENDLY:
                    raise HTTPException(403, ADS_FRIENDLY[code])
            if "ALLOWLIST" in " ".join(codes).upper():
                raise HTTPException(403, ADS_FRIENDLY["CUSTOMER_NOT_ALLOWLISTED_FOR_THIS_FEATURE"])
            if e.get("message"):
                log.warning("Google Ads error %s: %s", codes, e.get("message"))
                raise HTTPException(resp.status_code, f"Google Ads: {e['message']}")
    raise HTTPException(resp.status_code, err.get("message") or "Google Ads returned an error.")


async def ads_post(method: str, body: dict) -> dict:
    missing = ads_missing()
    if missing:
        raise HTTPException(503, "Stage 3 is not set up yet. Missing in .env: " + ", ".join(missing))
    key = "ads:" + method + json.dumps(body, sort_keys=True)
    cached = cache_get(key)
    if cached is not None:
        return cached
    headers = {"Authorization": f"Bearer {await ads_access_token()}", "developer-token": ADS_DEV_TOKEN}
    if ADS_LOGIN_CUSTOMER_ID:
        headers["login-customer-id"] = ADS_LOGIN_CUSTOMER_ID
    try:
        resp = await client().post(f"{ADS_BASE}/{ADS_CUSTOMER_ID}:{method}", json=body, headers=headers)
    except httpx.HTTPError:
        raise HTTPException(502, "Could not reach Google Ads. Check your internet connection.")
    if resp.status_code != 200:
        raise_ads_error(resp)
    data = resp.json()
    cache_set(key, data, 6 * 3600)  # insights change slowly; saves quota (5 requests/second limit)
    return data


def country_loc(code: str) -> dict:
    if code not in ADS_COUNTRIES:
        raise HTTPException(400, "That country is not in the list yet.")
    return {"geoTargetConstant": f"geoTargetConstants/{ADS_COUNTRIES[code]}"}


async def find_topic(text: str, capability: str) -> dict:
    """Turn plain text ("skin care") into Google's topic ID (Knowledge Graph entity)."""
    data = await ads_post("searchAudienceInsightsAttributes", {
        "customerInsightsGroup": ADS_GROUP, "dimensions": ["KNOWLEDGE_GRAPH"], "queryText": text,
    })
    attrs = data.get("attributes", [])
    def caps(a):
        return set((a.get("knowledgeGraphAttributeMetadata") or {}).get("entityCapabilities", []))
    best = next((a for a in attrs if capability in caps(a)), None) or next(iter(attrs), None)
    if not best:
        raise HTTPException(404, f"Google has no topic matching “{text}”. Try a simpler word.")
    entity = ((best.get("attribute") or {}).get("entity") or {})
    if not entity.get("knowledgeGraphMachineId"):
        raise HTTPException(404, f"Google has no topic matching “{text}”. Try a simpler word.")
    return {"id": entity["knowledgeGraphMachineId"], "name": best.get("displayName", text),
            "capabilities": sorted(caps(best))}


def _num(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return None


def shape_attr(a: dict) -> dict:
    share = a.get("subscriberShare", a.get("score"))
    try:
        share = round(float(share) * 100, 1) if share is not None else None
    except (TypeError, ValueError):
        share = None
    return {"name": a.get("displayName", ""), "type": a.get("dimension", ""), "share": share}


def shape_creator(cr: dict, local: bool = False) -> list[dict]:
    out = []
    for ch in cr.get("creatorChannels", []) or cr.get("channels", []) or []:
        m = ch.get("channelMetrics") or {}
        partner = m.get("partnershipOpportunities") or []
        videos = []
        for v in (ch.get("topVideos") or [])[:5]:
            vm = v.get("youtubeVideoMetadata") or {}
            videos.append({"title": v.get("displayName") or vm.get("videoName", ""),
                           "url": vm.get("videoUri") or vm.get("videoUrl"),
                           "thumbnail": vm.get("thumbnailUri") or vm.get("thumbnailUrl"),
                           "views": _num(vm.get("viewCount"))})
        audience = [shape_attr(a) for a in (ch.get("channelAudienceAttributes") or [])]
        cid = (ch.get("youtubeChannel") or {}).get("channelId", "")
        out.append({
            "creator": cr.get("creatorName", ""),
            "id": cid,
            "title": ch.get("displayName", ""),
            "handle": ch.get("handle"),
            "logo": ch.get("thumbnailUrl"),
            "url": ch.get("channelUrl") or (f"https://www.youtube.com/channel/{cid}" if cid else None),
            "description": ch.get("channelDescription", ""),
            "subscribers": _num(m.get("subscriberCount")),
            "views": _num(m.get("viewsCount", m.get("viewCount"))),
            "videos": _num(m.get("videoCount")),
            "shorts_creator": bool(m.get("isActiveShortsCreator")),
            "open_to_brand_deals": "CREATOR_PARTNERSHIPS" in partner,
            "local": local,
            "languages": ch.get("contentLanguages") or ch.get("languages") or [],
            "audience": [a for a in audience if a["name"]][:12],
            "content": [shape_attr(a)["name"] for a in (ch.get("channelAttributes") or [])][:8],
            "top_videos": videos,
        })
    return out


@app.get("/api/stage3/status")
async def stage3_status():
    missing = ads_missing()
    return {"ready": not missing, "missing": missing,
            "countries": list(ADS_COUNTRIES.keys()), "api_version": ADS_API_VERSION}


@app.get("/api/stage3/creators")
async def stage3_creators(topic: str = Query(..., min_length=2, max_length=80),
                          country: str = Query("US", pattern="^[A-Z]{2}$")):
    """Find creators who make content about a topic in a country (incl. local creators)."""
    t = await find_topic(topic, "CREATOR_TOPIC_INSIGHTS")
    data = await ads_post("generateCreatorInsights", {
        "customerInsightsGroup": ADS_GROUP,
        "countryLocations": [country_loc(country)],
        "searchTopics": {"entities": [{"knowledgeGraphMachineId": t["id"]}]},
        "supplementalData": ["LOCAL_CREATOR_DATA"],
    })
    creators = [c for cr in data.get("creatorInsights", []) for c in shape_creator(cr)]
    local = [c for cr in data.get("localCreatorInsights", []) for c in shape_creator(cr, local=True)]
    local_ids = {c["id"] for c in local}
    for c in creators:
        c["local"] = c["id"] in local_ids
    extra_local = [c for c in local if c["id"] not in {x["id"] for x in creators}]
    return {"topic": t["name"], "country": country, "creators": creators, "local_creators": extra_local}


@app.get("/api/stage3/channel/{channel_id}")
async def stage3_channel(channel_id: str, country: str = Query("US", pattern="^[A-Z]{2}$")):
    """Google's audience insights for any channel (no creator login needed)."""
    if not CHANNEL_ID_RE.match(channel_id):
        raise HTTPException(400, "That is not a valid channel ID.")
    data = await ads_post("generateCreatorInsights", {
        "customerInsightsGroup": ADS_GROUP,
        "countryLocations": [country_loc(country)],
        "searchChannels": {"youtubeChannels": [{"channelId": channel_id}]},
    })
    found = [c for cr in data.get("creatorInsights", []) for c in shape_creator(cr)]
    if not found:
        raise HTTPException(404, "Google has no insights for this channel in that country.")
    return found[0]


@app.get("/api/stage3/trends")
async def stage3_trends(topic: str = Query(..., min_length=2, max_length=80),
                        country: str = Query("US", pattern="^[A-Z]{2}$")):
    """How a topic or brand is trending, with trending videos and brand sentiment."""
    t = await find_topic(topic, "CONTENT_TRENDING_INSIGHTS")
    supplemental = ["LOCAL_CREATOR_DATA"] + (["BRAND_SENTIMENT_DATA"] if "BRAND" in t["capabilities"] else [])
    data = await ads_post("generateTrendingInsights", {
        "customerInsightsGroup": ADS_GROUP,
        "countryLocation": country_loc(country),
        "searchTopics": {"entities": [{"knowledgeGraphMachineId": t["id"]}]},
        "supplementalData": supplemental,
    })
    trends = []
    for tr in data.get("trendInsights", []):
        metrics = {k: v for k, v in (tr.get("trendMetrics") or {}).items() if isinstance(v, (int, float, str))}
        videos = []
        for v in (tr.get("relatedVideos") or [])[:8]:
            vm = v.get("youtubeVideoMetadata") or {}
            videos.append({"title": v.get("displayName") or vm.get("videoName", ""),
                           "url": vm.get("videoUri") or vm.get("videoUrl"),
                           "thumbnail": vm.get("thumbnailUri") or vm.get("thumbnailUrl"),
                           "channel": vm.get("channelName", "")})
        sentiment = []
        for s in tr.get("brandSentimentInsights", []) or []:
            if s.get("hasInsufficientData"):
                continue
            dist = {}
            for d in s.get("sentimentDistributions", []) or []:
                try:
                    dist[str(d.get("sentiment", "")).lower()] = round(float(d.get("share", d.get("percentage", 0))) * 100, 1)
                except (TypeError, ValueError):
                    pass
            summaries = [{"sentiment": str(x.get("sentiment", "")).lower(), "text": x.get("summary", "")}
                         for x in s.get("sentimentSummaries", []) or [] if x.get("summary")]
            sentiment.append({"month": s.get("month"), "distribution": dist, "summaries": summaries})
        points = [{"date": p.get("date") or p.get("month"), "value": p.get("value") or p.get("views")}
                  for p in tr.get("trendDataPoints", []) or []]
        trends.append({
            "name": (tr.get("trendAttribute") or {}).get("displayName", t["name"]),
            "trend": tr.get("trend"),
            "metrics": metrics,
            "points": points,
            "videos": videos,
            "sentiment": sentiment,
            "local_creators": [c for cr in tr.get("relatedLocalCreators", []) or [] for c in shape_creator(cr, True)][:8],
        })
    return {"topic": t["name"], "country": country, "is_brand": "BRAND" in t["capabilities"], "trends": trends}


# ---------- Audience building blocks (shared by the features below) ----------
AGE_ENUMS = {"18-24": "AGE_RANGE_18_24", "25-34": "AGE_RANGE_25_34", "35-44": "AGE_RANGE_35_44",
             "45-54": "AGE_RANGE_45_54", "55-64": "AGE_RANGE_55_64", "65+": "AGE_RANGE_65_UP"}
GENDER_ENUMS = {"female": "FEMALE", "male": "MALE"}
AGE_Q = Query("", pattern=r"^(|18-24|25-34|35-44|45-54|55-64|65\+)$")
GENDER_Q = Query("", pattern="^(|female|male)$")


async def audience_parts(country: str, age: str, gender: str, interest: str) -> dict:
    """Turn simple choices into Google's audience pieces."""
    topic = await find_topic(interest, "") if interest.strip() else None
    return {"country": country_loc(country),
            "age": {"type": AGE_ENUMS[age]} if age else None,
            "gender": {"type": GENDER_ENUMS[gender]} if gender else None,
            "topic": topic}


def insights_audience(p: dict) -> dict:
    a = {"countryLocations": [p["country"]]}
    if p["age"]:
        a["ageRanges"] = [p["age"]]
    if p["gender"]:
        a["gender"] = p["gender"]
    if p["topic"]:
        a["topicAudienceCombinations"] = [{"attributes": [{"entity": {"knowledgeGraphMachineId": p["topic"]["id"]}}]}]
    return a


def describe(p: dict, country: str) -> str:
    bits = [{"FEMALE": "Women", "MALE": "Men"}[p["gender"]["type"]] if p["gender"] else "People",
            f"aged {[k for k, v in AGE_ENUMS.items() if v == p['age']['type']][0]}" if p["age"] else "",
            f"interested in {p['topic']['name']}" if p["topic"] else "", f"in {country}"]
    return " ".join(b for b in bits if b)


def meta_name(m: dict) -> str:
    m = m or {}
    return m.get("displayName") or (m.get("youtubeChannelMetadata") or {}).get("channelName", "") or ""


def pct(v):
    try:
        f = float(v)
        return round(f * 100, 1) if f <= 1 else round(f, 1)
    except (TypeError, ValueError):
        return None


def first_number(d: dict, *keys):
    for k in keys:
        if d.get(k) is not None:
            return _num(d[k])
    return None


# ---------- Gap 2: find creators by AUDIENCE (Creator Insights) ----------
@app.get("/api/stage3/creators-by-audience")
async def stage3_creators_by_audience(country: str = Query("US", pattern="^[A-Z]{2}$"),
                                      age: str = AGE_Q, gender: str = GENDER_Q,
                                      interest: str = Query("", max_length=80)):
    """Creators whose audience matches age / gender / interest in a country."""
    p = await audience_parts(country, age, gender, interest)
    attrs = [{"ageRange": p["age"]}] if p["age"] else []
    attrs += [{"gender": p["gender"]}] if p["gender"] else []
    attrs += [{"entity": {"knowledgeGraphMachineId": p["topic"]["id"]}}] if p["topic"] else []
    if not attrs:
        raise HTTPException(400, "Pick at least one: age, gender or interest.")
    data = await ads_post("generateCreatorInsights", {
        "customerInsightsGroup": ADS_GROUP,
        "countryLocations": [p["country"]],
        "searchAttributes": {"audienceAttributes": attrs},
    })
    return {"audience": describe(p, countryname(country)),
            "creators": [c for cr in data.get("creatorInsights", []) for c in shape_creator(cr)]}


# ---------- Gap 1: Audience Insights (separate Google allowlist) ----------
async def _section(coro):
    """Run one Audience Insights call; return its result or a friendly error, so one
    failing part doesn't hide the others."""
    try:
        return {"ok": True, "data": await coro}
    except HTTPException as e:
        return {"ok": False, "error": e.detail}


async def _reach(p: dict):
    data = await ads_post("generateTargetingSuggestionMetrics", {
        "customerInsightsGroup": ADS_GROUP, "audiences": [insights_audience(p)]})
    sug = (data.get("suggestions") or [{}])[0]
    return {"youtube_reach": first_number(sug, "potentialYoutubeReach", "potentialYouTubeReach"),
            "coverage": pct(sug.get("coverage")), "index": sug.get("index")}


async def _composition(p: dict):
    data = await ads_post("generateAudienceCompositionInsights", {
        "customerInsightsGroup": ADS_GROUP, "audience": insights_audience(p),
        "dimensions": ["AFFINITY_USER_INTEREST", "IN_MARKET_USER_INTEREST", "YOUTUBE_CHANNEL"]})
    labels = {"AFFINITY_USER_INTEREST": "Interests", "IN_MARKET_USER_INTEREST": "Shopping for",
              "YOUTUBE_CHANNEL": "YouTube channels they watch"}
    sections = []
    for sec in data.get("sections", []) or []:
        items = []
        for a in (sec.get("topAttributes") or [])[:10]:
            m = a.get("metrics") or {}
            items.append({"name": meta_name(a.get("attributeMetadata")),
                          "share": pct(m.get("audienceShare")),
                          "index": round(float(m["index"]), 1) if m.get("index") is not None else None})
        items = [i for i in items if i["name"]]
        if items:
            sections.append({"title": labels.get(sec.get("dimension"), prettify(sec.get("dimension", ""))), "items": items})
    return {"sections": sections}


async def _overlap(p: dict):
    primary = {"gender": p["gender"]} if p["gender"] else {"ageRange": p["age"]}
    data = await ads_post("generateAudienceOverlapInsights", {
        "customerInsightsGroup": ADS_GROUP, "countryLocation": p["country"], "primaryAttribute": primary,
        "dimensions": ["AFFINITY_USER_INTEREST", "IN_MARKET_USER_INTEREST"]})
    base = first_number(data.get("primaryAttributeMetadata") or {}, "potentialYoutubeReach")
    items = []
    for dim in data.get("dimensionResults", []) or []:
        for it in dim.get("items", []) or []:
            inter = first_number(it, "potentialYoutubeReachIntersection")
            name = meta_name(it.get("attributeMetadata"))
            if name and inter is not None:
                items.append({"name": name, "shared_reach": inter,
                              "percent": round(inter * 100 / base, 1) if base else None})
    items.sort(key=lambda x: -(x["shared_reach"] or 0))
    return {"primary": meta_name(data.get("primaryAttributeMetadata")) or ("Gender" if p["gender"] else "Age"),
            "primary_reach": base, "items": items[:12]}


def prettify(code: str) -> str:
    return code.replace("_", " ").title()


def countryname(code: str) -> str:
    names = {"US": "United States", "GB": "United Kingdom", "CA": "Canada", "AU": "Australia", "IN": "India",
             "PK": "Pakistan", "AE": "United Arab Emirates", "SA": "Saudi Arabia", "DE": "Germany", "FR": "France",
             "BR": "Brazil", "MX": "Mexico", "ID": "Indonesia", "PH": "Philippines", "NG": "Nigeria"}
    return names.get(code, code)


@app.get("/api/stage3/audience")
async def stage3_audience(country: str = Query("US", pattern="^[A-Z]{2}$"),
                          age: str = AGE_Q, gender: str = GENDER_Q,
                          interest: str = Query("", max_length=80)):
    """Reach, what the audience likes, and audience overlap, in one call."""
    import asyncio
    p = await audience_parts(country, age, gender, interest)
    tasks = [_section(_reach(p)), _section(_composition(p))]
    if p["gender"] or p["age"]:
        tasks.append(_section(_overlap(p)))
    results = await asyncio.gather(*tasks)
    return {"audience": describe(p, countryname(country)),
            "reach": results[0], "composition": results[1],
            "overlap": results[2] if len(results) > 2 else
            {"ok": False, "error": "Pick an age or gender to see audience overlap."}}


@app.get("/api/stage3/targeting-ideas")
async def stage3_targeting_ideas(description: str = Query(..., min_length=5, max_length=500),
                                 country: str = Query("US", pattern="^[A-Z]{2}$")):
    """Describe an audience in plain English, get ready-to-use YouTube ad audiences."""
    data = await ads_post("generateSuggestedTargetingInsights", {
        "customerInsightsGroup": ADS_GROUP,
        "audienceDescription": {"countryLocations": [country_loc(country)], "audienceDescription": description}})
    ideas = []
    for s in data.get("suggestions", []) or []:
        parts = [meta_name(x) for key in ("userInterests", "ageRanges", "gender", "parentalStatus", "locations")
                 for x in (s.get(key) if isinstance(s.get(key), list) else [s.get(key)] if s.get(key) else [])]
        ideas.append({"segments": [x for x in parts if x],
                      "youtube_reach": first_number(s, "potentialYoutubeReach", "potentialYouTubeReach"),
                      "coverage": pct(s.get("coverage")), "index": s.get("index")})
    return {"description": description, "country": country, "ideas": [i for i in ideas if i["segments"]]}


# ---------- One-time admin step: get GOOGLE_ADS_REFRESH_TOKEN ----------
@app.get("/admin/ads/connect")
async def admin_ads_connect(request: Request, key: str = ""):
    """Open /admin/ads/connect?key=YOUR_ADMIN_KEY once, log in with the Google account that
    has access to your Google Ads account, then copy the refresh token into .env."""
    require_oauth_ready()
    if not ADMIN_KEY or key != ADMIN_KEY:
        raise HTTPException(403, "Add ADMIN_KEY to .env and open /admin/ads/connect?key=YOUR_ADMIN_KEY")
    state = "ads:" + secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    params = {"client_id": GOOGLE_CLIENT_ID, "redirect_uri": OAUTH_REDIRECT_URI, "response_type": "code",
              "scope": ADS_SCOPE, "access_type": "offline", "prompt": "consent", "state": state}
    return RedirectResponse(f"{GOOGLE_AUTH}?{urlencode(params)}")
