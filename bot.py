#!/usr/bin/env python3
"""
𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ — 100% Private Telegram GitHub Repository Manager
Built for EGO NETWORKS (@EGOxCORE)

Features:
- Strict OWNER_ID lock (all other users rejected)
- Browse public/private repos & folders, create repos, switch branch
- Smart file upload & 1-tap Replace (auto-strips phone duplicate suffixes like " (1)")
- Bulk .zip upload -> SINGLE atomic commit (Git Tree API)
- Optional [skip ci] toggle on commits
- Download, Rename, Delete files inline
- GitHub Actions workflow trigger & status checker
- Built-in lightweight HTTP health server for Render / Koyeb free tier
"""

import asyncio
import base64
import io
import logging
import os
import re
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

import aiohttp
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
)
log = logging.getLogger("EGO-GITBOT")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
GITHUB_TOKEN = os.getenv("GITHUB_TOKEN", "").strip()
OWNER_ID_RAW = os.getenv("OWNER_ID", "").strip()
PORT = int(os.getenv("PORT", "8080"))

if not BOT_TOKEN or not GITHUB_TOKEN or not OWNER_ID_RAW:
    raise SystemExit("ERROR: Set BOT_TOKEN, GITHUB_TOKEN, and OWNER_ID environment variables first.")

try:
    OWNER_ID = int(OWNER_ID_RAW)
except ValueError:
    raise SystemExit("ERROR: OWNER_ID must be a numeric Telegram user ID.")

GH_API = "https://api.github.com"

# In-memory owner session state
STATE = {
    "owner_login": None,
    "repo": None,        # e.g. "MrXjatav/dukey-app"
    "branch": "main",
    "path": "",          # e.g. "api"
    "skip_ci": False,
    "awaiting": None,    # None | "new_repo" | "rename_file" | "new_folder_path"
    "rename_target": None,
    "cached_repos": [],
    "cached_entries": [],
}


def clean_filename(name: str) -> str:
    """Remove phone download duplicate markers like 'index (1).html' -> 'index.html'."""
    name = name.strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"\s*\(\d+\)(?=\.[^.]+$|$)", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def is_owner(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == OWNER_ID)


def gh_headers() -> dict:
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "EGO-GitBot/1.0",
    }


async def gh_request(method: str, path: str, json_body: dict = None, params: dict = None, raw: bool = False):
    url = f"{GH_API}{path}"
    timeout = aiohttp.ClientTimeout(total=45)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, url, headers=gh_headers(), json=json_body, params=params) as resp:
            if raw:
                return resp.status, await resp.read()
            if resp.status == 204:
                return resp.status, {}
            try:
                data = await resp.json()
            except Exception:
                data = {"message": (await resp.text())[:240]}
            return resp.status, data


def make_commit_msg(msg: str) -> str:
    return f"{msg} [skip ci]" if STATE["skip_ci"] and "[skip ci]" not in msg else msg


def main_menu_text() -> str:
    repo = STATE["repo"] or "Not Selected"
    folder = f"/{STATE['path']}" if STATE["path"] else "/ (root)"
    skip_state = "ON ✅" if STATE["skip_ci"] else "OFF"
    return (
        "✦ <b>𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ — 𝐏ʀɪᴠᴀᴛᴇ 𝐌ᴀɴᴀɢᴇʀ</b> ✦\n\n"
        f"▸ <b>𝐀ᴄᴄᴏᴜɴᴛ:</b> <code>@{STATE['owner_login'] or 'Loading...'}</code>\n"
        f"▸ <b>𝐑ᴇᴘᴏ:</b> <code>{repo}</code>\n"
        f"▸ <b>𝐁ʀᴀɴᴄʜ:</b> <code>{STATE['branch']}</code>\n"
        f"▸ <b>𝐅ᴏʟᴅᴇʀ:</b> <code>{folder}</code>\n"
        f"▸ <b>[skip ci]:</b> <code>{skip_state}</code>\n\n"
        "<i>Send any file directly to upload/replace it, or send a .zip for 1-commit bulk upload.</i>\n\n"
        "<b>© 2026 𝐄ɢᴏ 𝐍ᴇᴛᴡᴏʀᴋs • @EGOxCORE</b>"
    )


def main_menu_kb() -> InlineKeyboardMarkup:
    skip_lbl = "[skip ci]: ON" if STATE["skip_ci"] else "[skip ci]: OFF"
    rows = [
        [
            InlineKeyboardButton("📂 My Repos", callback_data="repos:0"),
            InlineKeyboardButton("➕ New Repo", callback_data="new_repo"),
        ],
    ]
    if STATE["repo"]:
        rows.append([
            InlineKeyboardButton("🗂 Browse Files", callback_data="browse:"),
            InlineKeyboardButton("⚡ Actions", callback_data="actions"),
        ])
    rows.append([
        InlineKeyboardButton(f"🔕 {skip_lbl}", callback_data="toggle_skip_ci"),
        InlineKeyboardButton("🔄 Refresh", callback_data="home"),
    ])
    rows.append([
        InlineKeyboardButton("❓ Help", callback_data="help"),
    ])
    return InlineKeyboardMarkup(rows)


async def ensure_owner_login():
    if STATE["owner_login"]:
        return
    st, data = await gh_request("GET", "/user")
    if st == 200 and isinstance(data, dict):
        STATE["owner_login"] = data.get("login", "unknown")


async def reject_non_owner(update: Update):
    if update.callback_query:
        await update.callback_query.answer("⛔ Private Owner-Only Bot.", show_alert=True)
    elif update.effective_message:
        await update.effective_message.reply_text("⛔ <b>Access Denied.</b> This bot is locked to its owner.")


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)
    STATE["awaiting"] = None
    await ensure_owner_login()
    await update.effective_message.reply_text(
        main_menu_text(),
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_kb(),
    )


async def cmd_repos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)
    await show_repos(update.effective_message, 0, edit=False)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)
    STATE["awaiting"] = None
    STATE["rename_target"] = None
    await update.effective_message.reply_text(
        "✅ Action cancelled.",
        reply_markup=main_menu_kb(),
    )


async def show_repos(msg_target, page: int = 0, edit: bool = True):
    st, data = await gh_request("GET", "/user/repos", params={"per_page": 100, "sort": "updated"})
    if st != 200 or not isinstance(data, list):
        text = f"❌ Failed to load repos (HTTP {st}): {data.get('message', 'Error')}"
        if edit:
            return await msg_target.edit_text(text, reply_markup=main_menu_kb())
        return await msg_target.reply_text(text, reply_markup=main_menu_kb())

    STATE["cached_repos"] = data
    per_page = 8
    start = page * per_page
    chunk = data[start:start + per_page]

    kb = []
    for idx, r in enumerate(chunk, start=start):
        lock = "🔒" if r.get("private") else "🌐"
        kb.append([InlineKeyboardButton(f"{lock} {r['name']}", callback_data=f"selrepo:{idx}")])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"repos:{page-1}"))
    if start + per_page < len(data):
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"repos:{page+1}"))
    if nav:
        kb.append(nav)
    kb.append([InlineKeyboardButton("🏠 Menu", callback_data="home")])

    text = f"📂 <b>Your Repositories</b> ({len(data)} total) — Page {page+1}\nTap a repo to open it:"
    if edit:
        await msg_target.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
    else:
        await msg_target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))


async def show_folder(msg_target, folder_path: str = "", edit: bool = True):
    if not STATE["repo"]:
        return await show_repos(msg_target, 0, edit=edit)

    folder_path = folder_path.strip("/")
    STATE["path"] = folder_path
    encoded_path = "/".join(quote(p, safe="") for p in folder_path.split("/") if p)
    endpoint = f"/repos/{STATE['repo']}/contents/{encoded_path}" if encoded_path else f"/repos/{STATE['repo']}/contents"
    st, data = await gh_request("GET", endpoint, params={"ref": STATE["branch"]})

    if st == 404:
        STATE["cached_entries"] = []
        kb = [[InlineKeyboardButton("🏠 Menu", callback_data="home")]]
        text = f"🗂 <code>{STATE['repo']}</code> → <code>/{folder_path}</code>\n\n<i>Empty folder or repo. Send a file to upload here!</i>"
        return await (msg_target.edit_text if edit else msg_target.reply_text)(
            text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb)
        )
    if st != 200 or not isinstance(data, list):
        text = f"❌ Could not browse folder (HTTP {st}): {data.get('message', '')}"
        return await (msg_target.edit_text if edit else msg_target.reply_text)(
            text, reply_markup=main_menu_kb()
        )

    entries = sorted(data, key=lambda e: (0 if e.get("type") == "dir" else 1, e.get("name", "").lower()))
    STATE["cached_entries"] = entries

    kb = []
    for idx, e in enumerate(entries[:25]):
        icon = "📁" if e.get("type") == "dir" else "📄"
        kb.append([InlineKeyboardButton(f"{icon} {e['name']}", callback_data=f"entry:{idx}")])

    nav = []
    if folder_path:
        parent = "/".join(folder_path.split("/")[:-1])
        nav.append(InlineKeyboardButton("⬆️ Up", callback_data=f"browse_parent:{parent}"))
    nav.append(InlineKeyboardButton("🏠 Menu", callback_data="home"))
    kb.append(nav)

    kb.append([InlineKeyboardButton("📂 Set Custom Folder Path", callback_data="set_path")])

    text = (
        f"🗂 <b>{STATE['repo']}</b> (<code>{STATE['branch']}</code>)\n"
        f"Path: <code>/{folder_path or ''}</code>\n\n"
        "<i>Send any file right now to upload/replace into this folder!</i>"
    )
    if edit:
        await msg_target.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
    else:
        await msg_target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))


async def show_actions(msg_target, edit: bool = True):
    if not STATE["repo"]:
        return await show_repos(msg_target, 0, edit=edit)

    st, wf_data = await gh_request("GET", f"/repos/{STATE['repo']}/actions/workflows")
    st_r, run_data = await gh_request("GET", f"/repos/{STATE['repo']}/actions/runs", params={"per_page": 3})

    kb = []
    wfs = (wf_data.get("workflows", []) if st == 200 and isinstance(wf_data, dict) else [])
    for wf in wfs[:6]:
        wf_id = wf.get("id")
        wf_name = wf.get("name", "Workflow")
        kb.append([InlineKeyboardButton(f"▶️ Run: {wf_name}", callback_data=f"runwf:{wf_id}")])

    runs_text = ""
    if st_r == 200 and isinstance(run_data, dict):
        runs = run_data.get("workflow_runs", [])
        if runs:
            lines = []
            for r in runs:
                concl = r.get("conclusion") or r.get("status") or "queued"
                emoji = "✅" if concl == "success" else ("❌" if concl == "failure" else "⏳")
                lines.append(f"{emoji} {r.get('name', 'Run')} — <code>{concl}</code>")
            runs_text = "\n\n<b>Recent Runs:</b>\n" + "\n".join(lines)

    kb.append([InlineKeyboardButton("🔄 Refresh", callback_data="actions"), InlineKeyboardButton("🏠 Menu", callback_data="home")])
    text = f"⚡ <b>GitHub Actions — {STATE['repo']}</b>{runs_text}"
    if edit:
        await msg_target.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))
    else:
        await msg_target.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)

    q = update.callback_query
    await q.answer()
    data = q.data or ""

    if data == "home":
        STATE["awaiting"] = None
        await ensure_owner_login()
        return await q.message.edit_text(main_menu_text(), parse_mode=ParseMode.HTML, reply_markup=main_menu_kb())

    if data == "toggle_skip_ci":
        STATE["skip_ci"] = not STATE["skip_ci"]
        return await q.message.edit_text(main_menu_text(), parse_mode=ParseMode.HTML, reply_markup=main_menu_kb())

    if data == "help":
        text = (
            "❓ <b>How to Use 𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ</b>\n\n"
            "• <b>Upload / Replace 1 file:</b> Select repo & folder, then send the file directly. "
            "Phone suffixes like <code>index (1).html</code> are automatically cleaned to <code>index.html</code>.\n"
            "• <b>Bulk Upload (.zip):</b> Send a <code>.zip</code> file — all files commit in <b>1 single commit</b> "
            "(safe from GitHub spam flags & Vercel rate limits!).\n"
            "• <b>[skip ci]:</b> Turn ON when uploading data/notes so CI/Vercel skips unnecessary rebuilds.\n"
            "• <b>File Options:</b> Tap any file to Download, Rename, or Delete.\n"
            "• <b>Commands:</b> /start, /repos, /cancel"
        )
        return await q.message.edit_text(
            text, parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Menu", callback_data="home")]]),
        )

    if data.startswith("repos:"):
        page = int(data.split(":")[1])
        return await show_repos(q.message, page, edit=True)

    if data.startswith("selrepo:"):
        idx = int(data.split(":")[1])
        repos = STATE["cached_repos"]
        if 0 <= idx < len(repos):
            r = repos[idx]
            STATE["repo"] = r["full_name"]
            STATE["branch"] = r.get("default_branch", "main")
            STATE["path"] = ""
            return await show_folder(q.message, "", edit=True)

    if data == "browse:":
        return await show_folder(q.message, STATE["path"], edit=True)

    if data.startswith("browse_parent:"):
        parent = data.split(":", 1)[1]
        return await show_folder(q.message, parent, edit=True)

    if data == "set_path":
        STATE["awaiting"] = "new_folder_path"
        return await q.message.edit_text(
            "📂 Send the folder path you want to upload into (e.g. <code>api</code> or <code>.github/workflows</code>).\n"
            "Send <code>/</code> for root folder, or /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )

    if data.startswith("entry:"):
        idx = int(data.split(":")[1])
        entries = STATE["cached_entries"]
        if 0 <= idx < len(entries):
            e = entries[idx]
            if e.get("type") == "dir":
                return await show_folder(q.message, e["path"], edit=True)
            kb = [
                [
                    InlineKeyboardButton("⬇️ Download", callback_data=f"dl:{idx}"),
                    InlineKeyboardButton("✏️ Rename", callback_data=f"ren:{idx}"),
                ],
                [
                    InlineKeyboardButton("🗑 Delete", callback_data=f"del_ask:{idx}"),
                ],
                [
                    InlineKeyboardButton("⬅️ Back", callback_data="browse:"),
                ],
            ]
            size_kb = round((e.get("size", 0)) / 1024, 1)
            return await q.message.edit_text(
                f"📄 <b>{e['name']}</b>\nPath: <code>{e['path']}</code>\nSize: <code>{size_kb} KB</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup(kb),
            )

    if data.startswith("dl:"):
        idx = int(data.split(":")[1])
        e = STATE["cached_entries"][idx]
        st, fdata = await gh_request("GET", f"/repos/{STATE['repo']}/contents/{e['path']}", params={"ref": STATE["branch"]})
        if st == 200 and fdata.get("content"):
            raw = base64.b64decode(fdata["content"])
            bio = io.BytesIO(raw)
            bio.name = e["name"]
            await q.message.reply_document(document=bio, caption=f"📄 <code>{e['path']}</code>", parse_mode=ParseMode.HTML)
        elif fdata.get("download_url"):
            await q.message.reply_text(f"Large file download URL:\n{fdata['download_url']}")
        else:
            await q.message.reply_text(f"❌ Download failed (HTTP {st}).")
        return

    if data.startswith("ren:"):
        idx = int(data.split(":")[1])
        e = STATE["cached_entries"][idx]
        STATE["awaiting"] = "rename_file"
        STATE["rename_target"] = e
        return await q.message.edit_text(
            f"✏️ Send the new filename for <code>{e['name']}</code> (or /cancel):",
            parse_mode=ParseMode.HTML,
        )

    if data.startswith("del_ask:"):
        idx = int(data.split(":")[1])
        e = STATE["cached_entries"][idx]
        kb = [
            [
                InlineKeyboardButton("✅ Yes, Delete", callback_data=f"del_ok:{idx}"),
                InlineKeyboardButton("❌ Cancel", callback_data=f"entry:{idx}"),
            ]
        ]
        return await q.message.edit_text(
            f"🗑 Confirm delete:\n<code>{e['path']}</code>?",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(kb),
        )

    if data.startswith("del_ok:"):
        idx = int(data.split(":")[1])
        e = STATE["cached_entries"][idx]
        body = {
            "message": make_commit_msg(f"Delete {e['path']}"),
            "sha": e["sha"],
            "branch": STATE["branch"],
        }
        st, resp = await gh_request("DELETE", f"/repos/{STATE['repo']}/contents/{e['path']}", json_body=body)
        if st in (200, 204):
            await q.message.reply_text(f"✅ Deleted <code>{e['path']}</code>", parse_mode=ParseMode.HTML)
            return await show_folder(q.message, STATE["path"], edit=True)
        return await q.message.reply_text(f"❌ Delete failed (HTTP {st}): {resp.get('message', '')}")

    if data == "new_repo":
        STATE["awaiting"] = "new_repo"
        return await q.message.edit_text(
            "➕ Send the new repository name (e.g. <code>my-app</code> or <code>my-app private</code>).\n"
            "Default is <b>private</b>. Send /cancel to abort.",
            parse_mode=ParseMode.HTML,
        )

    if data == "actions":
        return await show_actions(q.message, edit=True)

    if data.startswith("runwf:"):
        wf_id = data.split(":")[1]
        st, resp = await gh_request(
            "POST",
            f"/repos/{STATE['repo']}/actions/workflows/{wf_id}/dispatches",
            json_body={"ref": STATE["branch"]},
        )
        if st == 204:
            await q.message.reply_text(f"🚀 Workflow triggered on <code>{STATE['branch']}</code>!", parse_mode=ParseMode.HTML)
        else:
            await q.message.reply_text(f"❌ Trigger failed (HTTP {st}): {resp.get('message', '')}")
        return await show_actions(q.message, edit=True)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)

    mode = STATE["awaiting"]
    txt = (update.effective_message.text or "").strip()
    if not mode:
        return

    if mode == "new_folder_path":
        STATE["awaiting"] = None
        clean = "" if txt in ("/", ".", "root") else txt.strip("/")
        return await show_folder(update.effective_message, clean, edit=False)

    if mode == "new_repo":
        STATE["awaiting"] = None
        parts = txt.split()
        name = re.sub(r"[^A-Za-z0-9._-]", "-", parts[0]).strip("-")
        is_private = True
        if len(parts) > 1 and parts[1].lower() == "public":
            is_private = False
        st, resp = await gh_request("POST", "/user/repos", json_body={
            "name": name,
            "private": is_private,
            "auto_init": True,
        })
        if st in (200, 201):
            STATE["repo"] = resp["full_name"]
            STATE["branch"] = resp.get("default_branch", "main")
            STATE["path"] = ""
            return await update.effective_message.reply_text(
                f"✅ Created <code>{resp['full_name']}</code> ({'private' if is_private else 'public'})!",
                parse_mode=ParseMode.HTML,
                reply_markup=main_menu_kb(),
            )
        return await update.effective_message.reply_text(
            f"❌ Repo creation failed (HTTP {st}): {resp.get('message', '')}",
            reply_markup=main_menu_kb(),
        )

    if mode == "rename_file" and STATE["rename_target"]:
        e = STATE["rename_target"]
        STATE["awaiting"] = None
        STATE["rename_target"] = None
        new_name = clean_filename(txt)
        parent = "/".join(e["path"].split("/")[:-1])
        new_path = f"{parent}/{new_name}" if parent else new_name

        st_get, fdata = await gh_request("GET", f"/repos/{STATE['repo']}/contents/{e['path']}", params={"ref": STATE["branch"]})
        if st_get != 200 or not fdata.get("content"):
            return await update.effective_message.reply_text(f"❌ Could not read original file (HTTP {st_get}).")

        b64_content = fdata["content"].replace("\n", "")
        st_put, r_put = await gh_request("PUT", f"/repos/{STATE['repo']}/contents/{new_path}", json_body={
            "message": make_commit_msg(f"Rename {e['path']} -> {new_path}"),
            "content": b64_content,
            "branch": STATE["branch"],
        })
        if st_put not in (200, 201):
            return await update.effective_message.reply_text(f"❌ Rename create failed (HTTP {st_put}): {r_put.get('message', '')}")

        st_del, _ = await gh_request("DELETE", f"/repos/{STATE['repo']}/contents/{e['path']}", json_body={
            "message": make_commit_msg(f"Remove old file after rename: {e['path']}"),
            "sha": e["sha"],
            "branch": STATE["branch"],
        })
        msg = f"✅ Renamed to <code>{new_path}</code>" if st_del in (200, 204) else f"⚠️ Created <code>{new_path}</code>, but old delete returned HTTP {st_del}"
        await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
        return await show_folder(update.effective_message, STATE["path"], edit=False)


async def upload_single_file(repo: str, branch: str, full_path: str, raw_bytes: bytes) -> tuple[bool, str]:
    encoded_path = "/".join(quote(p, safe="") for p in full_path.split("/") if p)
    st_get, existing = await gh_request("GET", f"/repos/{repo}/contents/{encoded_path}", params={"ref": branch})
    existing_sha = existing.get("sha") if st_get == 200 and isinstance(existing, dict) else None
    action = "Update" if existing_sha else "Add"

    payload = {
        "message": make_commit_msg(f"{action} {full_path}"),
        "content": base64.b64encode(raw_bytes).decode("ascii"),
        "branch": branch,
    }
    if existing_sha:
        payload["sha"] = existing_sha

    st, resp = await gh_request("PUT", f"/repos/{repo}/contents/{encoded_path}", json_body=payload)
    if st in (200, 201):
        return True, f"✅ <b>{action}d:</b> <code>{full_path}</code>"
    return False, f"❌ Failed (HTTP {st}): {resp.get('message', '')}"


async def upload_zip_single_commit(repo: str, branch: str, prefix: str, zip_bytes: bytes) -> tuple[bool, str]:
    """Commit all files inside a ZIP in ONE single atomic commit via Git Tree API."""
    st_ref, ref_data = await gh_request("GET", f"/repos/{repo}/git/ref/heads/{branch}")
    if st_ref != 200:
        return False, f"❌ Branch ref failed (HTTP {st_ref})"
    head_sha = ref_data["object"]["sha"]

    st_commit, commit_data = await gh_request("GET", f"/repos/{repo}/git/commits/{head_sha}")
    if st_commit != 200:
        return False, f"❌ Commit read failed (HTTP {st_commit})"
    base_tree_sha = commit_data["tree"]["sha"]

    tree_items = []
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        for info in zf.infolist():
            if info.is_dir() or info.filename.startswith("__MACOSX/"):
                continue
            rel = info.filename.strip("/")
            parts = [clean_filename(p) if i == len(rel.split("/")) - 1 else p for i, p in enumerate(rel.split("/"))]
            target_path = "/".join([p for p in [prefix.strip("/")] + parts if p])
            raw = zf.read(info.filename)
            st_b, b_data = await gh_request("POST", f"/repos/{repo}/git/blobs", json_body={
                "content": base64.b64encode(raw).decode("ascii"),
                "encoding": "base64",
            })
            if st_b not in (200, 201):
                return False, f"❌ Blob upload failed for {target_path} (HTTP {st_b})"
            tree_items.append({
                "path": target_path,
                "mode": "100644",
                "type": "blob",
                "sha": b_data["sha"],
            })

    if not tree_items:
        return False, "❌ ZIP contained no valid files."

    st_t, t_data = await gh_request("POST", f"/repos/{repo}/git/trees", json_body={
        "base_tree": base_tree_sha,
        "tree": tree_items,
    })
    if st_t not in (200, 201):
        return False, f"❌ Tree creation failed (HTTP {st_t})"

    st_c, c_data = await gh_request("POST", f"/repos/{repo}/git/commits", json_body={
        "message": make_commit_msg(f"Bulk upload {len(tree_items)} files"),
        "tree": t_data["sha"],
        "parents": [head_sha],
    })
    if st_c not in (200, 201):
        return False, f"❌ Commit creation failed (HTTP {st_c})"

    st_u, _ = await gh_request("PATCH", f"/repos/{repo}/git/refs/heads/{branch}", json_body={
        "sha": c_data["sha"],
    })
    if st_u != 200:
        return False, f"❌ Branch update failed (HTTP {st_u})"

    return True, f"✅ <b>Bulk Pushed {len(tree_items)} files in 1 commit!</b>"


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update):
        return await reject_non_owner(update)
    if not STATE["repo"]:
        return await update.effective_message.reply_text(
            "📂 Select a repository first using /repos.",
            reply_markup=main_menu_kb(),
        )

    doc = update.effective_message.document
    if not doc:
        return
    orig_name = doc.file_name or "file.bin"
    cleaned = clean_filename(orig_name)
    status_msg = await update.effective_message.reply_text(f"⏳ Uploading <code>{cleaned}</code>...", parse_mode=ParseMode.HTML)

    tg_file = await doc.get_file()
    raw_bytes = bytes(await tg_file.download_as_bytearray())

    if cleaned.lower().endswith(".zip") and zipfile.is_zipfile(io.BytesIO(raw_bytes)):
        ok, res_text = await upload_zip_single_commit(STATE["repo"], STATE["branch"], STATE["path"], raw_bytes)
    else:
        target = f"{STATE['path'].strip('/')}/{cleaned}" if STATE["path"].strip("/") else cleaned
        ok, res_text = await upload_single_file(STATE["repo"], STATE["branch"], target, raw_bytes)

    renamed_note = f"\n<i>(Auto-cleaned name from <code>{orig_name}</code>)</i>" if cleaned != orig_name else ""
    await status_msg.edit_text(
        f"{res_text}{renamed_note}\nRepo: <code>{STATE['repo']}</code> ({STATE['branch']})",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🗂 Browse Folder", callback_data="browse:")]]),
    )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"EGO-GITBOT Online")

    def log_message(self, format, *args):
        return


def start_health_server():
    server = HTTPServer(("0.0.0.0", PORT), HealthHandler)
    log.info("Health server listening on port %s", PORT)
    server.serve_forever()


def main():
    threading.Thread(target=start_health_server, daemon=True).start()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("repos", cmd_repos))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    log.info("EGO-GITBOT started — locked strictly to OWNER_ID=%s", OWNER_ID)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
