# Bertha — Railway Webhook Server

Receives Terrakotta call events and syncs contacts to HubSpot in real time.

## How it works

1. Jack finishes a call in Terrakotta
2. Terrakotta fires a webhook to Bertha's Railway URL
3. Bertha finds or creates the contact in HubSpot
4. Bertha associates the contact to the correct Real Estate Property
5. Bertha writes disposition, cadence, notes, and recording URL to the contact

## Deployment to Railway

### Step 1 — Push to GitHub
1. Create a new GitHub repository called `bertha`
2. Upload all files in this folder to that repo
3. Do NOT upload .env.template with real values in it

### Step 2 — Connect Railway to GitHub
1. Go to railway.app → your project
2. Click **New Service → GitHub Repo**
3. Select your `bertha` repository
4. Railway will auto-detect Python and deploy

### Step 3 — Add environment variables
1. In Railway → your service → **Variables** tab
2. Add each variable from .env.template with your real values:
   - `HUBSPOT_API_KEY` — your HubSpot private app token
   - `ANTHROPIC_API_KEY` — your Anthropic API key
   - `JACK_OWNER_ID` — Jack's HubSpot owner ID
   - `RE_PROPERTY_OBJECT_TYPE` — leave as 2-224646036 unless changed
   - `WEBHOOK_SECRET` — make up any random string, e.g. "bertha2026"
   - `PORT` — leave as 8080

### Step 4 — Get your Railway URL
1. Railway → your service → **Settings** tab
2. Under **Domains** click **Generate Domain**
3. You'll get a URL like: `https://bertha-production.up.railway.app`

### Step 5 — Paste URL into Terrakotta
1. Go to Terrakotta → Settings → Webhooks
2. Paste your Railway URL + `/webhook/terrakotta`:
   `https://bertha-production.up.railway.app/webhook/terrakotta`
3. Enable: Call Completed, Call Recorded, Voicemail Dropped
4. Save

### Step 6 — Test it
1. In Terrakotta → Webhook Tester → Call Completed → Send Test
2. Check Railway logs to confirm Bertha received it
3. Check HubSpot to confirm contact was created/updated

## Webhook endpoint

```
POST https://your-railway-url.up.railway.app/webhook/terrakotta
```

## Health check

```
GET https://your-railway-url.up.railway.app/
```
Returns: `{"status": "Bertha is running", "time": "..."}`

## Files

- `main.py` — the server
- `requirements.txt` — Python dependencies
- `Procfile` — tells Railway how to start the server
- `.env.template` — environment variable reference (never put real values here)
