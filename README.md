# Jarvis AI Call Assistant

Multilingual AI phone calling assistant powered by **Google Gemini** (with optional OpenAI fallback) that supports **Hindi (हिन्दी)**, **Gujarati (ગુજરાતી)**, and **English**.

## Download Android App (APK)
- **Direct APK Download:** [JarvisAI.apk](https://github.com/ravalveer98-pixel/jarvis-ai-caller/raw/main/releases/JarvisAI.apk)
- Install on your Android phone (allow "Install unknown apps" if asked).
- Open **Settings**, paste your **Gemini API key**, and tap **Save Settings**.

## What it does
1. **Answers incoming calls** via Plivo (India) or Twilio (International) and talks live over bidirectional WebSockets using Gemini Live API.
2. **Urgent call escalation:** Detects emergencies in English, Hindi, or Gujarati and automatically places an outbound alert call to your personal number with a spoken summary.
3. **Call anyone & speak your words:** Dial any phone number from the dashboard or `POST /api/calls/outbound` to either:
   - `speak_message`: speak your exact words in Hindi, Gujarati, or English.
   - `ai_conversation`: connect a live Gemini conversation to convey your message and listen to their reply.
4. **Post-call work automation:** Summarizes every call, saves markdown notes and email/message drafts in `data/`, queues reminders, and optionally POSTs the JSON payload to `WORK_WEBHOOK_URL` (n8n, Zapier, Make, Slack, etc.).

## Quick Start (Local Simulator — no phone number needed)
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --port 8000
```
Open `http://localhost:8000` to test outbound calling, live Hindi/Gujarati/English call simulation, urgent escalation, and post-call tasks.

## Going Live 24/7 (Works even when your phone is switched off)
1. **Deploy to a cloud host** (Render, Railway, Fly.io, Google Cloud Run, or a VPS).
2. **Add API keys in `.env` / host environment:**
   - `GEMINI_API_KEY` (from Google AI Studio)
   - `TELEPHONY_PROVIDER=plivo` (recommended for Indian numbers; KYC required) or `twilio` (international)
   - `PLIVO_AUTH_ID`, `PLIVO_AUTH_TOKEN`, `PLIVO_FROM_NUMBER` (or Twilio equivalents)
   - `OWNER_PHONE_NUMBER` (your personal phone number for urgent alerts)
   - `PUBLIC_BASE_URL` (your deployed HTTPS domain)
3. **Connect your phone number webhooks:**
   - Incoming Answer URL: `https://<your-domain>/telephony/incoming-call`
   - Hangup / Status URL: `https://<your-domain>/telephony/call-status`

## Running Tests
```bash
pytest -q
```
