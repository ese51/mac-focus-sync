# HiveFocus

**Lightweight macOS Focus → Webhook bridge.**

HiveFocus watches your macOS Focus state and POSTs a JSON event to any webhook endpoint when Focus turns on or off. No Shortcuts required. No paid automation tools. Runs quietly in the background.

---

## What it does

When you activate a Focus mode on your Mac (Work, Sleep, Do Not Disturb, Personal, etc.), HiveFocus:

1. Detects the change immediately via macOS system notifications
2. Sends a POST request to your configured webhook URL:

```json
{
  "enabled": true,
  "focus_name": "Work",
  "source": "hivefocus",
  "timestamp": "2026-03-28T14:22:35Z"
}
```

3. Sends a matching event when Focus turns off:

```json
{
  "enabled": false,
  "focus_name": "Work",
  "source": "hivefocus",
  "timestamp": "2026-03-28T18:05:12Z"
}
```

You configure the URL and any auth headers — HiveFocus doesn't care what's on the other end.

---

## Requirements

- macOS 12 (Monterey) or later
- Python 3.10+
- pyobjc (for macOS framework access)

---

## Installation

```bash
git clone https://github.com/yourname/hivefocus.git
cd hivefocus

pip3 install -r requirements.txt
```

---

## Configuration

Copy the example and fill in your values:

```bash
cp .env.example .env
```

**`.env`**

```env
# Full URL of the webhook to POST to when Focus changes
WEBHOOK_URL=https://example.com/hooks/focus

# HTTP headers as a JSON object (for auth tokens, API keys, etc.)
# Leave empty for unauthenticated webhooks
WEBHOOK_HEADERS_JSON={"Authorization": "Bearer your-token"}

# How often (seconds) to poll as a safety net in addition to live notifications
POLL_INTERVAL_SECONDS=10

# Collapse rapid successive changes into one (macOS fires multiple notifications
# for a single Focus switch)
DEBOUNCE_SECONDS=2

# Max retry attempts on failure
RETRY_ATTEMPTS=3

# Seconds between retries (doubles each time, capped at 60s)
RETRY_BACKOFF_SECONDS=5

# Optional: only trigger for these Focus mode names (comma-separated)
# Leave empty to trigger for ALL Focus changes
QUIET_FOCUS_NAMES=

# Fallback name when macOS does not report the Focus name (see Limitations)
DEFAULT_FOCUS_NAME=Focus
```

> **Never commit your `.env` file.** It is in `.gitignore` by default.

---

## Running

```bash
python3 run.py
```

On first run, macOS will show a one-time permission dialog asking whether the app (Python or Terminal) can access your Focus status. Accept it — it's stored permanently in **System Settings → Privacy & Security → Focus**.

---

## How it works

HiveFocus uses two complementary mechanisms:

### 1. Real-time notifications (primary)

Subscribes to the `com.apple.donotdisturb.state.changed` distributed notification via `NSDistributedNotificationCenter`. macOS posts this whenever Focus state changes, so most transitions are detected immediately without waiting for a poll.

### 2. Periodic poll (safety net)

Queries `INFocusStatusCenter` every `POLL_INTERVAL_SECONDS` seconds to catch any transitions that a notification might have missed.

Both paths feed into the same debounce + dedup pipeline before any webhook call is made.

---

## macOS API limitations

> **The Focus mode name is not available via public macOS APIs.**

`INFocusStatusCenter` — the only public, entitlement-free API for Focus status — reports a boolean only: *is Focus active, or not?* The mode name (Work, Sleep, Personal, etc.) is locked behind private frameworks that require Apple Developer entitlements and code signing.

**What HiveFocus does instead:**

- Attempts to extract the name from the system notification's `userInfo` dict (undocumented, may be empty depending on macOS version)
- Falls back to `DEFAULT_FOCUS_NAME` from your config

If knowing the exact mode name matters, you can:
- Set `DEFAULT_FOCUS_NAME` to your primary Focus name
- Use `QUIET_FOCUS_NAMES` to filter by name (assuming you know what it will be)
- Check the `focus_name` field in your webhook handler and treat `"Focus"` as "unknown mode"

---

## LaunchAgent (run at login)

To have HiveFocus start automatically when you log in:

```bash
# Create the log directory
mkdir -p ~/Library/Logs/HiveFocus

# Copy the plist to LaunchAgents
cp com.hivefocus.plist ~/Library/LaunchAgents/

# Load it (starts immediately)
launchctl load ~/Library/LaunchAgents/com.hivefocus.plist

# Check it is running
launchctl list | grep hivefocus

# View logs
tail -f ~/Library/Logs/HiveFocus/hivefocus.log

# Stop and unload
launchctl unload ~/Library/LaunchAgents/com.hivefocus.plist
```

> **Before installing**, open `com.hivefocus.plist` and update the four `YOUR_USERNAME` / path placeholders:
> - Python path (line 2 of `ProgramArguments`) — run `which python3` to find yours
> - `run.py` absolute path
> - `WorkingDirectory` absolute path (the folder containing `run.py`)
> - Log file paths (`StandardOutPath` / `StandardErrorPath`)

---

## Example integrations

### Generic webhook (n8n, Zapier, Make)

```env
WEBHOOK_URL=https://hook.eu1.make.com/abc123xyz
WEBHOOK_HEADERS_JSON={}
```

Point your automation tool's webhook trigger at the URL. HiveFocus will POST the standard payload on every Focus change.

### Slack (via incoming webhook)

```env
WEBHOOK_URL=https://hooks.slack.com/services/T00000000/B00000000/XXXX
WEBHOOK_HEADERS_JSON={"Content-Type": "application/json"}
```

Note: Slack webhooks expect a different payload shape (`{"text": "..."}`). You'd want a small middleware (n8n, a cloud function, etc.) to reshape the HiveFocus payload before forwarding to Slack.

### Custom backend API

HiveFocus works with any backend that accepts a POST request. If you have a home server, self-hosted automation system, or custom API, point `WEBHOOK_URL` at whichever endpoint should receive Focus events:

```env
WEBHOOK_URL=http://your-server:8000/api/focus
WEBHOOK_HEADERS_JSON={"X-Api-Secret": "your-secret"}
```

The payload (`enabled`, `focus_name`, `source`, `timestamp`) is intentionally simple — any backend can consume it directly or route it through a lightweight handler.

### Home automation / n8n flow example

```env
WEBHOOK_URL=http://192.168.1.x:5678/webhook/focus-changed
WEBHOOK_HEADERS_JSON={"X-N8N-Token": "your-token"}
QUIET_FOCUS_NAMES=Sleep,Do Not Disturb
```

Only send events for Sleep and Do Not Disturb modes — filter out Work and Personal.

---

## Running tests

```bash
python3 -m pytest tests/ -v
```

Tests do not require macOS or pyobjc — all macOS-specific code is isolated and tested with mocks.

---

## Project structure

```
hivefocus/
├── config.py           # Config from .env / environment variables
├── focus_detector.py   # macOS Focus detection (pyobjc + NSDistributedNotificationCenter)
├── webhook_client.py   # Generic HTTP POST client with retry
└── watcher.py          # State tracking, debounce, dedup, orchestration
tests/
├── test_focus_detector.py
├── test_webhook_client.py
└── test_watcher.py
run.py                  # Entry point
com.hivefocus.plist     # LaunchAgent example
.env.example
```

---

## License

MIT — see `LICENSE`.
