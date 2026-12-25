# 𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ — 100% Private Telegram GitHub Manager

Private, owner-locked Telegram bot to manage your GitHub repositories safely without sharing your token with third-party bots.

## Features
- **Owner-Only Lock**: Only your numeric `OWNER_ID` can access the bot.
- **Auto-Clean Filenames**: Strips `(1)`, `(2)` phone-download suffixes before uploading.
- **1-Tap Replace**: Updates existing files in place using their `sha` (zero delete-then-upload downtime).
- **Bulk ZIP → Single Commit**: Send a `.zip` file to push all files in 1 atomic commit via Git Tree API.
- **`[skip ci]` Toggle**: Prevent unnecessary CI/Vercel builds when pushing data/config updates.
- **File Actions**: Browse, download, rename, or delete any file via inline buttons.
- **GitHub Actions**: Trigger workflows (`workflow_dispatch`) and inspect recent run statuses.

## Required Environment Variables
- `BOT_TOKEN` — From `@BotFather`
- `GITHUB_TOKEN` — Your Personal Access Token (`repo` + `workflow` scopes)
- `OWNER_ID` — Your numeric Telegram ID (from `@userinfobot`)
- `PORT` — Optional (default `8080`, used for Render/Koyeb health check)

## Run on Termux
```bash
pkg update && pkg install python -y
pip install -r requirements.txt
export BOT_TOKEN="..."
export GITHUB_TOKEN="..."
export OWNER_ID="..."
python bot.py
```

## Deploy on Render / Koyeb (Free)
Create a new Web Service from this folder/repo, set `BOT_TOKEN`, `GITHUB_TOKEN`, and `OWNER_ID` in Environment Variables, and start with `python bot.py`.

---
© 2026 𝐄ɢᴏ 𝐍ᴇᴛᴡᴏʀᴋs • `@EGOxCORE`
