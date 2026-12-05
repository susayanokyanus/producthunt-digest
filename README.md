# Product Hunt → Telegram (Gemini-powered)

Every 5 days, picks the Product Hunt launches that fit **your** interests and sends them to Telegram with a Turkish summary and practical ideas, powered by Gemini.

Sister project of [gh-trends-digest](https://github.com/susayanokyanus/gh-trends-digest).

## What you'll receive

- 1 header message
- 5 product messages, each with: Turkish tagline, votes/comments (with API token), **Sana uygunluk** score, **Özet** (3–4 sentences), **Fikirler** (4 ideas), product page and website
- A "⚠️ Bot uyarıları" message only if something went wrong

## Data source

- **With `PRODUCTHUNT_TOKEN`** (recommended): official GraphQL API — the last `PH_LOOKBACK_DAYS` (default 5) days of launches, ordered by votes, with topics and vote counts.
  Get a free token: https://www.producthunt.com/v2/oauth/applications → *Add an application* (redirect URI can be `https://localhost`) → *Create Token* (developer token).
- **Without a token**: the public Atom feed (`/feed`) of featured products — no votes or topics.

## Setup (GitHub Actions)

Add repository secrets in **Settings → Secrets and variables → Actions**:

- `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (required)
- `GEMINI_API_KEY` (recommended), `GEMINI_MODEL` (optional, e.g. `gemini-2.5-flash`)
- `PRODUCTHUNT_TOKEN` (optional, recommended)
- `INTEREST_PROFILE` (optional, overrides `profile.txt`)

Then **Actions → Product Hunt Digest → Run workflow** to test.

## Features

- **Interest profile**: edit `profile.txt`. Gemini scores candidates against it and sends the best 5.
- **No repeats**: sent products are stored in `seen_products.json` (committed back by the workflow) and skipped for 90 days (`SEEN_TTL_DAYS`).
- **Resilient Gemini calls**: model fallback on timeouts/503, a per-run time budget, one clear warning when Gemini is down.
- **Keepalive**: the workflow re-enables itself so GitHub doesn't disable it after 60 days.

## Run locally

```bash
python -m venv venv && source venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in values
DRY_RUN=1 python main.py   # prints messages instead of sending
```
