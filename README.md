# SofiaPulse: YouTube Creator Intelligence (Stage 1 + 2 + 3)

One FastAPI app with two parts:

- **Stage 1: Public creator lookup.** Anyone can search creators or open any public channel.
- **Stage 2: Creator dashboard.** A creator clicks **Connect my channel**, logs in with Google, and sees their private YouTube stats.

Later this connects to **Sofia Loop**.

---

## The 3-stage plan

| Stage | What it does | APIs | Google approval |
|---|---|---|---|
| 1 · Public creator data | Look up any public channel | YouTube Data API v3 | Not needed |
| 2 · Creator connected analytics | Creator logs in, sees private stats | YouTube Analytics API + YouTube Reporting API | OAuth app review (3–5 business days) |
| **3 · Advanced creator intelligence (this update)** | Discover creators by topic + country, local creators, brand-deal readiness, any channel's audience, trends, brand sentiment | Google Ads Creator Insights | Allowlist via Google rep |

---

## Stage 1 features (unchanged)

| Feature | API |
|---|---|
| One search box: type a topic or paste a YouTube link | `search.list`, `channels.list` |
| Channel profile + stats | `channels.list` |
| Latest 12 videos + averages | `playlistItems.list`, `videos.list` |
| Comments per video | `commentThreads.list` |
| Compare 2–5 channels | `channels.list` |

## Stage 1 filters (new)

| Filter | How it works |
|---|---|
| **Creator country** | Asks YouTube for results popular in that country, then keeps creators whose channel country matches. Creators who never set a country appear behind a "Show more" button. |
| **Language** | YouTube's `relevanceLanguage`: results most relevant to that language |
| **Subscribers** | 1K–10K, 10K–100K, 100K–1M, 1M+ (hidden counts are excluded when a range is chosen) |
| **Sort by** | Best match, most views, most videos |

Each search reads 50 channels in **one** search call, then filters, so filters never use extra searches.

## Stage 3 features (new, needs Google approval)

| Feature | Where | Google Ads API method |
|---|---|---|
| **Find creators by topic + country** | Discover → Find creators | `generateCreatorInsights` (`searchTopics`) |
| **Local creators** (based in and watched in that country) | Discover → Find creators | `supplementalData: LOCAL_CREATOR_DATA` |
| **Open to brand deals** badge | Discover + channel page | `partnershipOpportunities` |
| **Audience insights for any channel** (no login) | "Audience insights from Google" card on channel page | `generateCreatorInsights` (`searchChannels`) |
| **Trends** for a topic or brand + trending videos | Discover → Trends | `generateTrendingInsights` |
| **Brand sentiment** (positive / neutral / negative + summaries) | Discover → Trends (brands only) | `supplementalData: BRAND_SENTIMENT_DATA` |
| **Find creators by audience** (age, gender, interest) | Discover → By audience | `generateCreatorInsights` (`searchAttributes`) |
| **Reach estimate**: how many people you can reach on YouTube | Discover → Audience research | `generateTargetingSuggestionMetrics` * |
| **What an audience likes** (interests, shopping for, channels they watch) | Discover → Audience research | `generateAudienceCompositionInsights` * |
| **Audience overlap** | Discover → Audience research | `generateAudienceOverlapInsights` * |
| **Ad audience ideas** from a plain-English description | Discover → Audience research | `generateSuggestedTargetingInsights` * |
| Topic lookup (text → Google topic ID) | automatic | `searchAudienceInsightsAttributes` |

\* Audience Insights: needs its **own** Google allowlist (separate from Creator Insights). Each part of Audience research shows its own message if it isn't approved yet, so the rest still works.

Until the keys are added and Google approves, the Discover page shows what's still needed.

> Stage 3 was built from Google's documentation and tested against simulated responses. Real responses can only be checked after approval; if Google names a field differently, only the small `shape_creator` / `stage3_trends` functions in `app.py` need adjusting.

## Stage 2 features

| Feature | What the creator sees | API |
|---|---|---|
| **Connect my channel** | Google login, read-only permission | Google OAuth 2.0 |
| **Overview** | Views, watch hours, average view duration, average % watched, subscribers gained / lost / net | Analytics API |
| **Daily views chart** | Views per day for the chosen period | Analytics API (`day`) |
| **Who watches** | Age groups, gender, top 10 countries | Analytics API (`ageGroup`, `gender`, `country`) |
| **Where viewers come from** | YouTube search, suggested videos, external sites, etc. | Analytics API (`insightTrafficSourceType`) |
| **Top videos** | Top 10 videos by views with watch hours and % watched | Analytics API (`video`) |
| **Where viewers stop watching** | Retention curve for any top video | Analytics API (`elapsedVideoTimeRatio`) |
| **Thumbnail click rate** | Impressions + CTR, overall and per video | Reporting API (`channel_reach_basic_a1`) |
| **Period buttons** | 7 days, 28 days, 90 days, 1 year | — |
| **Log out / Disconnect** | Disconnect revokes Google access and deletes saved data | Google revoke endpoint |

### Important YouTube behaviour

- **Thumbnail click rate takes about 2 days the first time.** The Reporting API only starts making reports after the app asks for them; the first report is ready about 2 days later, then updates daily. The dashboard shows a "preparing" message until then.
- **Age and gender** come only from signed-in viewers, and YouTube hides them on channels with too few views.
- **Recent days** may show lower numbers because YouTube Analytics updates with a short delay.
- **Check CTR once against YouTube Studio** after the first reports arrive, to confirm the numbers match.

### Privacy and security (built in)

- Dashboard data is shown **only to the creator who logged in**.
- **No database.** The creator's login (channel ID, name, logo, and the **encrypted** Google refresh token) is kept in a signed cookie in their own browser. Works the same locally and on Vercel.
- Analytics are **fetched live** and kept in memory for 15 minutes; nothing analytic is written to disk.
- **Disconnect** revokes the Google token and clears the login cookie.
- Read-only permissions: the app can never upload, edit, or delete anything on the channel.

---

## Project files

```
stage2/
├── app.py               # FastAPI backend (Stage 1 + Stage 2)
├── index.html           # Frontend
├── .env                 # Your keys go here
├── requirements.txt     # Python packages
├── listrequirement.md   # Which APIs you need + exact steps to get each key
└── README.md            # This file
```

> `.env` starts with a dot, so some computers hide it. Turn on "show hidden files" if you can't see it.

---

## How to run

**1. Get your keys.** Follow `listrequirement.md`.

**2. Fill in `.env`:**
```
YOUTUBE_API_KEY=...
GOOGLE_CLIENT_ID=...
GOOGLE_CLIENT_SECRET=...
OAUTH_REDIRECT_URI=http://localhost:8000/auth/callback
APP_SECRET=...
```

**3. Install** (Python 3.10+):
```bash
cd stage2
python -m venv venv
# Windows:
venv\Scripts\activate
# Mac / Linux:
source venv/bin/activate

pip install -r requirements.txt
```

**4. Start:**
```bash
uvicorn app:app --reload --port 8000
```

**5. Open http://localhost:8000**

> Use **localhost**, not 127.0.0.1. The login cookie and Google redirect must use the same address.

**6. Test login:** click **Connect my channel**, pick a Google account that you added as a **test user** and that owns a YouTube channel, tick both permission boxes.

---

## API routes

### Stage 1 (public)
| Method | Route | Returns |
|---|---|---|
| GET | `/api/status` | Keys set? Searches left today |
| GET | `/api/search?q=fitness&country=PK&lang=ur&min_subs=10000&max_subs=100000&order=relevance` | Filtered creators (+ `country_not_set`) |
| GET | `/api/channel?q=@handle` | One channel (link, @handle, ID, video link) |
| GET | `/api/channel/{channel_id}/videos` | Latest videos + averages |
| GET | `/api/video/{video_id}/comments` | Comments |
| GET | `/api/compare?ids=UC...,UC...` | 2–5 channels side by side |

### Stage 3 (Google Ads, after approval)
| Method | Route | Returns |
|---|---|---|
| GET | `/api/stage3/status` | Ready? Which keys are missing |
| GET | `/api/stage3/creators?topic=skin care&country=PK` | Creators + local creators |
| GET | `/api/stage3/channel/{channel_id}?country=US` | Google audience insights for one channel |
| GET | `/api/stage3/trends?topic=Nike&country=US` | Trends, videos, brand sentiment |
| GET | `/api/stage3/creators-by-audience?country=US&age=25-34&gender=female&interest=skin care` | Creators by audience |
| GET | `/api/stage3/audience?country=US&age=25-34&gender=female&interest=travel` | Reach + what they like + overlap |
| GET | `/api/stage3/targeting-ideas?description=fathers in their 30s who fish&country=US` | Ad audience ideas |
| GET | `/admin/ads/connect?key=ADMIN_KEY` | One-time: get `GOOGLE_ADS_REFRESH_TOKEN` |

### Stage 2 (logged-in creator only)
| Method | Route | Returns |
|---|---|---|
| GET | `/auth/login` | Sends the creator to Google login |
| GET | `/auth/callback` | Google sends the creator back here |
| POST | `/auth/logout` | Ends the session (stays connected) |
| POST | `/auth/disconnect` | Revokes access + deletes saved data |
| GET | `/api/me` | Connected? Channel name + logo |
| GET | `/api/me/overview?days=28` | Totals + daily views |
| GET | `/api/me/audience?days=28` | Age, gender, top countries |
| GET | `/api/me/traffic?days=28` | Traffic sources |
| GET | `/api/me/top-videos?days=28` | Top 10 videos |
| GET | `/api/me/retention/{video_id}` | Retention curve |
| GET | `/api/me/ctr` | Thumbnail impressions + click rate |

`days` can be 7 to 365. Interactive docs: http://localhost:8000/docs

---

## Troubleshooting

| Problem | Fix |
|---|---|
| No **Connect my channel** button | Fill `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `APP_SECRET` in `.env`, restart |
| Google says **redirect_uri_mismatch** | The redirect URI in Google Cloud must match `OAUTH_REDIRECT_URI` exactly |
| Google says **access blocked / not a test user** | Add that Gmail under **Audience → Test users** |
| "Please tick every permission box" | Connect again and tick both boxes |
| "This Google account has no YouTube channel" | Choose the account (or Brand Account) that owns the channel |
| "Your connection expired" | Normal in Testing mode after 7 days; connect again |
| "A required API is not enabled" | Enable YouTube Analytics API and YouTube Reporting API |
| Thumbnail section says "preparing" | Normal for the first ~2 days |

---

## Before going live

- [ ] Deploy on an **HTTPS domain** and add `https://yourdomain.com/auth/callback` in Google Cloud and `.env`
- [ ] Add **homepage** + **privacy policy** pages
- [ ] Submit **OAuth verification** (see `listrequirement.md`)
- [ ] Keep `APP_SECRET` safe and never change it (changing it logs every creator out)
- [ ] Add every `.env` value in Vercel → Settings → Environment Variables

---

## Next

- Connect to **Sofia Loop** using the API routes above.
