# What You Need for Stage 1

Stage 1 needs **only one API**: the **YouTube Data API v3**.

| What | Needed? | Cost |
|---|---|---|
| Google account | Yes | Free |
| Google Cloud project | Yes | Free |
| YouTube Data API v3 key | Yes | Free (daily limit) |
| Creator login (OAuth) | No, that is Stage 2 | — |
| Google Ads account | No, that is Stage 3 | — |
| Google approval | No | — |

---

## API 1: YouTube Data API v3

**What it does for us:** reads public YouTube data: channels, subscribers, views, videos, comments, and search.

**Name in `.env`:** `YOUTUBE_API_KEY`

### How to get the key (about 5 minutes)

1. Go to **https://console.cloud.google.com** and sign in with your Google account.
2. At the top, click the **project dropdown**, then **New Project**. Name it (e.g. `creator-lookup`) and click **Create**. Make sure the new project is selected.
3. In the left menu open **APIs & Services → Library**.
4. Search **YouTube Data API v3**, open it, and click **Enable**.
5. Go to **APIs & Services → Credentials**.
6. Click **+ Create credentials → API key**. Copy the key that appears.
7. **Protect the key (recommended):** click the key name → under **API restrictions** choose **Restrict key** → tick **YouTube Data API v3** → **Save**.
8. Open the `.env` file in this project and paste it:
   ```
   YOUTUBE_API_KEY=AIza...your key...
   ```
9. Restart the app.

> Keep the key private. Anyone with it can use your daily quota. Never upload `.env` to GitHub.

### Daily limits (Google defaults)

| Action | Limit |
|---|---|
| Search (`search.list`) | **100 calls per day** (separate bucket) |
| Everything else | **10,000 units per day** |
| Open channel / videos / comments / compare | 1 unit per call |

- Limits reset at **midnight Pacific Time**.
- Check usage: **APIs & Services → YouTube Data API v3 → Quotas**.
- Need more? Submit Google's **YouTube API quota extension form**. Google reviews your app for policy compliance (audit) before granting more.

### How many calls each screen uses in this app

| Screen | Calls |
|---|---|
| Search creators | 1 search + 1 unit |
| Open channel (link / @handle / channel ID) | 1 unit |
| Open channel (video link) | 2 units |
| Open channel (plain name with spaces or `/c/` link) | 1 search + 1 unit |
| Latest videos + averages | 3 units |
| Comments on a video | 1 unit |
| Compare channels | 1 unit |

Same request within 1 hour is reused from memory and costs nothing.

---

## Software on your computer

- **Python 3.10 or newer** → https://www.python.org/downloads/
- Python packages (installed with one command, see README):
  - `fastapi`: the web server framework
  - `uvicorn`: runs the server
  - `httpx`: talks to the YouTube API
  - `python-dotenv`: reads the `.env` file
