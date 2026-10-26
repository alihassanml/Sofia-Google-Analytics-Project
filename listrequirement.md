# What You Need (Stage 1 + Stage 2)

## Summary

| # | API / credential | Stage | `.env` name | Google approval |
|---|---|---|---|---|
| 1 | YouTube Data API v3 (API key) | 1 | `YOUTUBE_API_KEY` | No |
| 2 | YouTube Analytics API | 2 | (uses creator login) | Yes, OAuth app review |
| 3 | YouTube Reporting API | 2 | (uses creator login) | Yes, OAuth app review |
| 4 | OAuth Client ID + Secret | 2 | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Yes, OAuth app review |
| 5 | App secret (you make it) | 2 | `APP_SECRET` | No |

Everything lives in **one Google Cloud project**. All free, with daily limits.

---

## 1. YouTube Data API v3 (Stage 1)

Already done in Stage 1. If not:

1. Go to https://console.cloud.google.com and pick (or create) your project.
2. **APIs & Services → Library** → search **YouTube Data API v3** → **Enable**.
3. **APIs & Services → Credentials → + Create credentials → API key**. Copy it.
4. Click the key → **API restrictions → Restrict key** → tick **YouTube Data API v3** → **Save**.
5. Paste into `.env` → `YOUTUBE_API_KEY=...`

---

## 2 + 3. Enable the two analytics APIs (Stage 2)

Same project:

1. **APIs & Services → Library** → search **YouTube Analytics API** → **Enable**.
2. **APIs & Services → Library** → search **YouTube Reporting API** → **Enable**.

No new key is needed. These work through the creator's login.

| API | What we use it for |
|---|---|
| YouTube Analytics API | Views, watch time, average view duration, subscribers gained/lost, age, gender, country, traffic sources, top videos, retention curve |
| YouTube Reporting API | Thumbnail impressions and click rate (CTR), which YouTube only offers as daily bulk reports |

---

## 4. OAuth login (Stage 2)

Google's console calls this section **Google Auth Platform** (older name: *OAuth consent screen*).

### a) Branding
1. Left menu: **Google Auth Platform → Branding** (click **Get started** if asked).
2. App name: your product name. Don't put "YouTube" in the name.
3. User support email and developer contact email: your email.

### b) Audience
1. **Audience → User type: External**.
2. Publishing status stays **Testing** for now.
3. **Test users → + Add users** → add the Gmail of every creator who will test (max 100).

### c) Data access (scopes)
1. **Data Access → Add or remove scopes**.
2. Add these two:
   - `https://www.googleapis.com/auth/youtube.readonly`
   - `https://www.googleapis.com/auth/yt-analytics.readonly`
3. **Save**.

### d) Client ID
1. **Clients → + Create client**.
2. Application type: **Web application**.
3. **Authorized redirect URIs → + Add URI**:
   ```
   http://localhost:8000/auth/callback
   ```
   When you go live, also add `https://yourdomain.com/auth/callback`.
4. **Create**. Copy the **Client ID** and **Client secret**. Download the JSON as a backup, since Google may not show the secret again.
5. Paste into `.env`:
   ```
   GOOGLE_CLIENT_ID=....apps.googleusercontent.com
   GOOGLE_CLIENT_SECRET=....
   ```

---

## 5. App secret

Run once and paste the result into `.env` as `APP_SECRET`:
```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```
Don't change it later, or connected creators must log in again.

---

## Testing mode vs going live

| | Testing (now) | Live (after Google review) |
|---|---|---|
| Who can connect | Only test users you added (max 100) | Any YouTube creator |
| Login screen | Shows an "unverified app" warning (click Continue) | Normal screen |
| How long a login lasts | **7 days**, then the creator connects again | Until the creator disconnects |

### Getting Google approval (needed before real creators use it)

Our two scopes are **sensitive**, so Google must review the app. Prepare:

1. A live **HTTPS domain** you own, verified in Google Search Console.
2. A **homepage** that explains what the app does.
3. A **privacy policy** page on that domain: what data you read, why, and how creators delete it.
4. A **demo video** (unlisted YouTube is fine) showing the login screen, the permissions, and how the app uses the data.
5. A short written reason for each scope.
6. **Audience → Publish app**, then submit for verification.

Google says review usually takes **3–5 business days**.

---

## Daily limits

| API | Default limit |
|---|---|
| YouTube Data API: search | 100 calls/day |
| YouTube Data API: everything else | 10,000 units/day |
| YouTube Analytics / Reporting API | Separate limits; see **APIs & Services → Quotas** |

---

## Software

- **Python 3.10+**
- Packages (installed with one command, see README):
  - `fastapi`: web server framework
  - `uvicorn`: runs the server
  - `httpx`: talks to Google APIs
  - `python-dotenv`: reads `.env`
  - `itsdangerous`: secure login sessions
  - `cryptography`: encrypts saved login tokens
