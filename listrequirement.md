# What You Need (Stage 1 + Stage 2 + Stage 3)

## Summary

| # | API / credential | Stage | `.env` name | Google approval |
|---|---|---|---|---|
| 1 | YouTube Data API v3 (API key) | 1 | `YOUTUBE_API_KEY` | No |
| 2 | YouTube Analytics API | 2 | (uses creator login) | Yes, OAuth app review |
| 3 | YouTube Reporting API | 2 | (uses creator login) | Yes, OAuth app review |
| 4 | OAuth Client ID + Secret | 2 | `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Yes, OAuth app review |
| 5 | App secret (you make it) | 2 | `APP_SECRET` | No |
| 6 | Google Ads API (developer token) | 3 | `GOOGLE_ADS_DEVELOPER_TOKEN` | Yes, Basic access |
| 7 | Google Ads account ID | 3 | `GOOGLE_ADS_CUSTOMER_ID` (+ `GOOGLE_ADS_LOGIN_CUSTOMER_ID`) | No |
| 8 | Google Ads login token | 3 | `GOOGLE_ADS_REFRESH_TOKEN` | No |
| 9 | Admin password (you make it) | 3 | `ADMIN_KEY` | No |
| 10 | Creator Insights allowlist | 3 | — | **Yes, via Google rep** |
| 11 | Audience Insights allowlist | 3 | — | **Yes, via Google rep (separate)** |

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

## Stage 3: Google Ads Creator Insights

Stage 3 powers the **Discover** page (find creators by topic + country, local creators,
who is open to brand deals, trends, brand sentiment) and the **Audience insights from Google**
card on every channel page. It turns on by itself once every key below is in `.env`.

### Step 1: Google Ads manager account
1. Go to https://ads.google.com/home/tools/manager-accounts and create a **manager account** (free).
2. Note the 10-digit ID at the top (looks like `123-456-7890`).
3. If you run ads from a separate normal Google Ads account, link it under the manager account.

### Step 2: Developer token
1. Sign in to the **manager account** → **Tools → API Center**.
2. Fill in the form and accept the terms. You get a **developer token**.
3. A new token has limited access. Click **Apply for Basic access** in API Center.
4. Paste into `.env` → `GOOGLE_ADS_DEVELOPER_TOKEN=...`

### Step 3: Account IDs
- `GOOGLE_ADS_CUSTOMER_ID` = the Google Ads account the requests run under (10 digits, dashes optional).
- `GOOGLE_ADS_LOGIN_CUSTOMER_ID` = the **manager** account ID, only if the customer account sits under a manager. Leave empty otherwise.

### Step 4: Google Cloud (same project as Stage 1 and 2)
1. **APIs & Services → Library** → search **Google Ads API** → **Enable**.
2. **Google Auth Platform → Data Access → Add or remove scopes** → add `https://www.googleapis.com/auth/adwords` → **Save**.
3. **Audience → Test users** → make sure the Google account that has access to the Google Ads account is listed.

### Step 5: Login token (one time)
1. Choose any private password and put it in `.env` → `ADMIN_KEY=...`, then restart.
2. Open `http://localhost:8000/admin/ads/connect?key=YOUR_ADMIN_KEY` (or your live domain).
3. Log in with the Google account that has access to the Google Ads account and allow access.
4. The page shows a line like `GOOGLE_ADS_REFRESH_TOKEN=1//0g...`. Copy it into `.env` (and Vercel), restart.

> While the Google Cloud app is in **Testing** mode, this token expires after 7 days. Repeat Step 5, or publish / verify the app to stop that.

### Step 6: Google approval (the important one)
Creator Insights is a **private beta**. Contact your **Google representative** and ask to allowlist your Google Ads account for **YouTube Creator Insights**. Google requires:
- A planning tool or user interface that uses the Google Ads API (SofiaPulse is this).
- Using it to explore YouTube creators for advertising opportunities.
- A pre-screen assessment.
- A signed data-licensing agreement and following data usage rules (with periodic audits).
- Accepting the Google Ads API terms of service.

Until approval, the Discover page shows "Waiting for Google approval", and any request explains what's missing.

### Step 7: Audience Insights approval (separate)
The **Audience research** tab (reach, what an audience likes, overlap, ad audience ideas) uses **AudienceInsightsService**, which needs its **own** allowlist. Ask the Google representative for it at the same time as Creator Insights. Google requires:
- Existing access, or eligibility for access, to **Insights Finder** (https://ads.google.com/intl/en_us/home/tools/insights-finder/).
- A planning tool or user interface that uses the API (SofiaPulse is this).
- Using it for media planning or similar.
- A pre-screen assessment, following data usage rules, and periodic audits.
- Accepting the Google Ads API terms and data usage policy.

No new keys are needed: it uses the same Stage 3 keys. Creator Insights access already includes the topic search this app uses.

---

## Daily limits

| API | Default limit |
|---|---|
| YouTube Data API: search | 100 calls/day |
| YouTube Data API: everything else | 10,000 units/day |
| YouTube Analytics / Reporting API | Separate limits; see **APIs & Services → Quotas** |
| Google Ads Creator / Trending Insights | 5 requests per second (the app caches results for 6 hours) |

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
