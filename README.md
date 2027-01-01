# DSSSB → Telegram Auto-Updater (`@DSSSBUpdates24x7`)

Automatically monitors **https://dsssb.delhi.gov.in/** and posts every new **notification, result, exam notice, vacancy, answer key, order, and news update** directly to your Telegram channel **https://t.me/DSSSBUpdates24x7**.

- **Zero external dependencies** — pure Python 3 standard library.
- **Covers all key DSSSB sections:**
  - Homepage **What's New** ticker (including live `digialm.com` Answer Key / Objection links & `dsssbonline.nic.in` Admit Card links)
  - **Notifications** (`/notifications`)
  - **Results** (`/results`)
  - **Latest Result Table** (`/doit/dsssb/latest-result`)
  - **Current Vacancies** (`/dsssb-vacancies`)
  - **Notice of Exam & Circulars** (`/notice-of-exam`)
  - **Answer Keys** (`/doit/tab-content/answer-keys`)
  - **Orders** (`/orders`)
  - **News** (`/circulars-orders-notifications/news`)
  - **What's New Archive** (`/what-s-new`)
  - *(Optional)* **Tenders** (`--include-tenders` or `INCLUDE_TENDERS=true`)
- **Direct PDF upload** — resolves detail pages (`/dsssb/...`) to find official PDF links and uploads them straight to Telegram with a formatted HTML caption & inline buttons (automatically falls back to a text + button message if a PDF is unavailable or > 45 MB).
- **Smart deduplication** — matches by both canonical URL and normalized title so duplicate notices shown across Homepage + Notifications + Vacancies are posted **only once**.
- **No spam on first run** — comes pre-seeded with `state.json` (and also auto-initializes if `state.json` is missing).

---

## 1. Create a Telegram Bot & Add It to `@DSSSBUpdates24x7`

1. Open Telegram and message **[@BotFather](https://t.me/BotFather)**.
2. Send `/newbot`, choose a name (e.g., `DSSSB Updates Bot`) and a username ending in `bot` (e.g., `DSSSBUpdates24x7_bot`).
3. Copy the **Bot Token** that `@BotFather` gives you (keep it secret!).
4. Open your channel **`https://t.me/DSSSBUpdates24x7`** → **Manage Channel** → **Administrators** → **Add Admin**.
5. Search for your new bot, add it, and enable **Post Messages**.

---

## 2. Deploy Free on GitHub Actions (Recommended)

This runs automatically every **15 minutes** for free, with no server needed:

1. Create a GitHub repository (public or private) and push this folder to it.
2. Go to **Settings → Secrets and variables → Actions → New repository secret**:
   - Name: `TELEGRAM_BOT_TOKEN`
   - Value: your bot token from `@BotFather`
3. *(Optional)* Under **Variables**, you can customize:
   - `TELEGRAM_CHANNEL_ID` (defaults to `@DSSSBUpdates24x7`)
   - `SEND_PDF` (`true` or `false`, defaults to `true`)
   - `INCLUDE_TENDERS` (`false` by default)
   - `MAX_POSTS_PER_RUN` (`10` by default)
4. Go to **Actions → DSSSB Telegram Monitor → Run workflow** to verify it works immediately.
   - It automatically commits updated `state.json` back to the repo after each run.

> **Important:** Make sure **Settings → Actions → General → Workflow permissions** has **Read and write permissions** enabled (the workflow file already requests `contents: write`).

---

## 3. Run Locally, on a VPS, or via Docker

### Test Telegram connection
```bash
export TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
python3 monitor.py --test-telegram
```

### Dry-run preview (no posting, no state modification)
```bash
python3 monitor.py --dry-run
```

### One-shot check (great for `crontab`)
```bash
export TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
python3 monitor.py
```
Example crontab entry (every 10 minutes):
```cron
*/10 * * * * TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN" /usr/bin/python3 /path/to/monitor.py --state-file /path/to/state.json >> /var/log/dsssb_bot.log 2>&1
```

### Continuous daemon
```bash
export TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN"
python3 monitor.py --loop --interval 600
```

### Docker
```bash
docker build -t dsssb-telegram-bot .
docker run -d --restart unless-stopped \
  -e TELEGRAM_BOT_TOKEN="YOUR_BOT_TOKEN" \
  -e TELEGRAM_CHANNEL_ID="@DSSSBUpdates24x7" \
  -v dsssb_data:/data \
  dsssb-telegram-bot
```

---

## 4. Run Tests
```bash
python3 -m unittest discover -s tests -v
```
