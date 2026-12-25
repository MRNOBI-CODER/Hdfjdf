#!/usr/bin/env python3
"""
𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ v2.1 — Multi-User Telegram GitHub Manager + Owner Panel
Built for EGO NETWORKS (@EGOxCORE)

Features:
- Multi-User Login: Every Telegram user connects their own GitHub token safely
  (token message auto-deleted immediately; stored encrypted-at-rest in SQLite).
- Owner Panel (locked to OWNER_ID): Set/Clear Start Photo, Video, or GIF banner,
  Broadcast Text/Photo/Video/GIF to ALL users, and view live user counts.
- Full Repository Dashboard (Files, Upload Queue, New File, Branches, Commits,
  Issues, Pull Requests, Actions, Releases, Collaborators, README, Star, Fork,
  ZIP Download, Settings, Open on GitHub).
- Bulk Pending Upload Queue: Send multiple files or a .zip -> "+N pending" ->
  commit ALL files in ONE atomic commit via Git Tree API (auto-cleans "(1)" suffixes).
- Zero extra Termux dependencies (uses stdlib sqlite3, hashlib, hmac, zipfile).
- Optional [skip ci] toggle per user.
- Built-in lightweight HTTP health server for Render / Koyeb free tier.
"""

import base64
import hashlib
import hmac
import io
import logging
import os
import re
import secrets
import sqlite3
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
log = logging.getLogger("EGO-GITBOT-V2.1")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0").strip() or "0")
PORT = int(os.getenv("PORT", "8080"))
DB_PATH = os.getenv("DB_PATH", "ego_gitbot.db")
SECRET_FILE = os.getenv("SECRET_FILE", ".ego_gitbot_secret")

if not BOT_TOKEN:
    raise SystemExit("ERROR: Set BOT_TOKEN environment variable first.")

GH_API = "https://api.github.com"


# ---------------------------------------------------------------------------
# Lightweight Stdlib At-Rest Token Encryption + SQLite Storage
# ---------------------------------------------------------------------------
def _load_master_key() -> bytes:
    env_key = os.getenv("MASTER_SECRET", "").strip()
    if env_key:
        return hashlib.sha256(env_key.encode("utf-8")).digest()
    if os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "rb") as f:
            raw = f.read().strip()
            if len(raw) >= 32:
                return hashlib.sha256(raw).digest()
    raw = secrets.token_bytes(32)
    with open(SECRET_FILE, "wb") as f:
        f.write(raw)
    try:
        os.chmod(SECRET_FILE, 0o600)
    except Exception:
        pass
    return hashlib.sha256(raw).digest()


MASTER_KEY = _load_master_key()


def _keystream(nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(MASTER_KEY, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def encrypt_token(plain: str) -> str:
    data = plain.encode("utf-8")
    nonce = secrets.token_bytes(16)
    ks = _keystream(nonce, len(data))
    ct = bytes(a ^ b for a, b in zip(data, ks))
    tag = hmac.new(MASTER_KEY, nonce + ct, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + ct).decode("ascii")


def decrypt_token(blob: str) -> str:
    raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    nonce, tag, ct = raw[:16], raw[16:32], raw[32:]
    expected = hmac.new(MASTER_KEY, nonce + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Token integrity check failed")
    ks = _keystream(nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8")


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                gh_login TEXT,
                enc_token TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_users (
                user_id INTEGER PRIMARY KEY,
                first_name TEXT,
                username TEXT,
                joined_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        conn.commit()


def is_owner_id(uid: int) -> bool:
    return bool(OWNER_ID and uid == OWNER_ID)


def touch_bot_user(user):
    if not user:
        return
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO bot_users (user_id, first_name, username)
            VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              first_name=excluded.first_name,
              username=excluded.username
            """,
            (user.id, user.first_name or "", user.username or ""),
        )
        conn.commit()


def get_all_bot_user_ids() -> list[int]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute("SELECT user_id FROM bot_users").fetchall()
        rows2 = conn.execute("SELECT user_id FROM users").fetchall()
    return sorted({int(r[0]) for r in rows + rows2})


def count_bot_users() -> int:
    return len(get_all_bot_user_ids())


def set_setting(key: str, value: str | None):
    with sqlite3.connect(DB_PATH) as conn:
        if value is None:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
        else:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
        conn.commit()


def get_setting(key: str) -> str | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def save_user_token(user_id: int, gh_login: str, token: str):
    enc = encrypt_token(token)
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, gh_login, enc_token, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(user_id) DO UPDATE SET
              gh_login=excluded.gh_login,
              enc_token=excluded.enc_token,
              updated_at=CURRENT_TIMESTAMP
            """,
            (user_id, gh_login, enc),
        )
        conn.commit()


def get_user_record(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT gh_login, enc_token FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
    if not row:
        return None
    try:
        return {"login": row[0], "token": decrypt_token(row[1])}
    except Exception:
        return None


def delete_user_record(user_id: int):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM users WHERE user_id=?", (user_id,))
        conn.commit()


def count_users() -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
    return int(row[0] if row else 0)


# Per-user in-memory UI/session state
SESSIONS: dict[int, dict] = {}


def get_sess(uid: int) -> dict:
    if uid not in SESSIONS:
        SESSIONS[uid] = {
            "repo": None,
            "branch": "main",
            "path": "",
            "skip_ci": False,
            "awaiting": None,
            "temp": {},
            "pending_files": [],
            "cached_repos": [],
            "cached_entries": [],
            "cached_branches": [],
            "cached_wfs": [],
        }
    return SESSIONS[uid]


def clean_filename(name: str) -> str:
    name = name.strip().replace("\\", "/").split("/")[-1]
    name = re.sub(r"\s*\(\d+\)(?=\.[^.]+$|$)", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def esc(text) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def gh_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "EGO-GitBot/2.1",
    }


async def gh_req(
    token: str,
    method: str,
    path: str,
    json_body: dict = None,
    params: dict = None,
    raw: bool = False,
):
    url = f"{GH_API}{path}"
    timeout = aiohttp.ClientTimeout(total=50)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(
            method, url, headers=gh_headers(token), json=json_body, params=params, allow_redirects=True
        ) as resp:
            if raw:
                return resp.status, await resp.read()
            if resp.status == 204:
                return resp.status, {}
            try:
                data = await resp.json()
            except Exception:
                data = {"message": (await resp.text())[:260]}
            return resp.status, data


def commit_msg(sess: dict, msg: str) -> str:
    return f"{msg} [skip ci]" if sess.get("skip_ci") and "[skip ci]" not in msg else msg


# ---------------------------------------------------------------------------
# UI Builders
# ---------------------------------------------------------------------------
def home_text(user_rec: dict | None, sess: dict) -> str:
    if not user_rec:
        return (
            "✦ <b>𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ v2.1 — 𝐌ᴜʟᴛɪ-𝐔sᴇʀ 𝐌ᴀɴᴀɢᴇʀ</b> ✦\n\n"
            "Manage your GitHub repositories, upload files/ZIPs, trigger Actions, "
            "issues, PRs, releases, and more — directly from Telegram.\n\n"
            "🔒 <i>Your token is stored encrypted per-user &amp; your login message is auto-deleted.</i>\n\n"
            "Tap <b>🔑 Connect GitHub Token</b> below to get started!\n\n"
            "<b>© 2026 𝐄ɢᴏ 𝐍ᴇᴛᴡᴏʀᴋs • @EGOxCORE</b>"
        )
    repo_line = f"<code>{esc(sess['repo'])}</code>" if sess.get("repo") else "<i>None selected</i>"
    skip_lbl = "ON ✅" if sess.get("skip_ci") else "OFF"
    return (
        "✦ <b>𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ v2.1 — 𝐆ɪᴛ𝐇ᴜʙ 𝐌ᴀɴᴀɢᴇʀ</b> ✦\n\n"
        f"▸ <b>𝐀ᴄᴄᴏᴜɴᴛ:</b> <code>@{esc(user_rec['login'])}</code>\n"
        f"▸ <b>𝐑ᴇᴘᴏ:</b> {repo_line}\n"
        f"▸ <b>𝐁ʀᴀɴᴄʜ:</b> <code>{esc(sess['branch'])}</code>\n"
        f"▸ <b>[skip ci]:</b> <code>{skip_lbl}</code>\n\n"
        "<b>© 2026 𝐄ɢᴏ 𝐍ᴇᴛᴡᴏʀᴋs • @EGOxCORE</b>"
    )


def home_kb(user_rec: dict | None, sess: dict) -> InlineKeyboardMarkup:
    if not user_rec:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 Connect GitHub Token", callback_data="login")],
            [InlineKeyboardButton("❓ How to Get Token", callback_data="token_help")],
        ])
    rows = [
        [
            InlineKeyboardButton("📂 Repositories", callback_data="repos:0"),
            InlineKeyboardButton("➕ New Repo", callback_data="new_repo"),
        ]
    ]
    if sess.get("repo"):
        rows.append([InlineKeyboardButton("🧰 Open Repo Dashboard", callback_data="repo_dash")])
    skip_lbl = "[skip ci]: ON" if sess.get("skip_ci") else "[skip ci]: OFF"
    rows.append([
        InlineKeyboardButton(f"🔕 {skip_lbl}", callback_data="toggle_skip_ci"),
        InlineKeyboardButton("🔄 Switch Token", callback_data="login"),
    ])
    rows.append([
        InlineKeyboardButton("🚪 Logout", callback_data="logout"),
        InlineKeyboardButton("❓ Help", callback_data="token_help"),
    ])
    return InlineKeyboardMarkup(rows)


def attach_owner_btn(kb: InlineKeyboardMarkup, uid: int) -> InlineKeyboardMarkup:
    if not is_owner_id(uid):
        return kb
    rows = [list(r) for r in kb.inline_keyboard]
    rows.append([InlineKeyboardButton("👑 Owner Panel", callback_data="owner_panel")])
    return InlineKeyboardMarkup(rows)


def owner_panel_text() -> str:
    has_pic = "SET ✅" if get_setting("start_media_id") else "Default (Text)"
    return (
        "👑 <b>𝐄ɢᴏ 𝐆ɪᴛ𝐁ᴏᴛ — 𝐎ᴡɴᴇʀ 𝐏ᴀɴᴇʟ</b>\n\n"
        f"▸ <b>Total Bot Users:</b> <code>{count_bot_users()}</code>\n"
        f"▸ <b>GitHub Connected:</b> <code>{count_users()}</code>\n"
        f"▸ <b>Start Banner/Pic:</b> <code>{has_pic}</code>\n\n"
        "<i>Choose an owner action below:</i>"
    )


def owner_panel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🖼 Set Start Pic/Video", callback_data="owner_set_media"),
            InlineKeyboardButton("🗑 Clear Pic", callback_data="owner_clear_media"),
        ],
        [
            InlineKeyboardButton("📢 Broadcast to All", callback_data="owner_broadcast"),
        ],
        [
            InlineKeyboardButton("📊 Refresh Stats", callback_data="owner_panel"),
            InlineKeyboardButton("🏠 Home", callback_data="home"),
        ],
    ])


async def _send_or_edit(msg_target, text: str, kb: InlineKeyboardMarkup | None, edit: bool = True):
    if edit:
        try:
            if (
                getattr(msg_target, "photo", None)
                or getattr(msg_target, "video", None)
                or getattr(msg_target, "animation", None)
            ):
                return await msg_target.edit_caption(caption=text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return await msg_target.edit_text(
                text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
            )
        except Exception:
            pass
    return await msg_target.reply_text(
        text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True
    )


async def render_repo_dashboard(msg_target, uid: int, edit: bool = True):
    rec = get_user_record(uid)
    sess = get_sess(uid)
    if not rec:
        return await _send_or_edit(msg_target, home_text(None, sess), attach_owner_btn(home_kb(None, sess), uid), edit)
    if not sess.get("repo"):
        return await show_repos(msg_target, uid, 0, edit=edit)

    st, r = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}")
    if st != 200 or not isinstance(r, dict):
        return await _send_or_edit(
            msg_target,
            f"❌ Could not load repo (HTTP {st}): {esc(r.get('message', ''))}",
            attach_owner_btn(home_kb(rec, sess), uid),
            edit,
        )

    vis = "🔒 Private" if r.get("private") else "🌐 Public"
    desc = esc(r.get("description") or "— no description —")
    stars = r.get("stargazers_count", 0)
    forks = r.get("forks_count", 0)
    issues = r.get("open_issues_count", 0)
    updated = str(r.get("updated_at", "")).replace("T", " ")[:16]
    html_url = r.get("html_url", f"https://github.com/{sess['repo']}")

    text = (
        f"🧰 <b>{esc(r.get('full_name', sess['repo']))}</b>\n"
        f"{desc}\n\n"
        f"{vis} • ⭐ {stars} • 🍴 {forks} • 🐛 {issues}\n"
        f"🌿 Branch: <code>{esc(sess['branch'])}</code>\n"
        f"🕒 Updated: <code>{updated}</code>"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🗂 Files", callback_data="browse:"),
            InlineKeyboardButton("⬆️ Upload", callback_data="upload_mode"),
        ],
        [
            InlineKeyboardButton("📝 New file", callback_data="new_file"),
            InlineKeyboardButton("🌿 Branches", callback_data="branches"),
            InlineKeyboardButton("📋 Commits", callback_data="commits"),
        ],
        [
            InlineKeyboardButton("🐛 Issues", callback_data="issues"),
            InlineKeyboardButton("🔀 Pull reqs", callback_data="prs"),
            InlineKeyboardButton("⚡ Actions", callback_data="actions"),
        ],
        [
            InlineKeyboardButton("🏷 Releases", callback_data="releases"),
            InlineKeyboardButton("👥 Collabs", callback_data="collabs"),
            InlineKeyboardButton("📖 README", callback_data="readme"),
        ],
        [
            InlineKeyboardButton("⭐ Star", callback_data="star_repo"),
            InlineKeyboardButton("🍴 Fork", callback_data="fork_repo"),
            InlineKeyboardButton("📦 ZIP", callback_data="dl_zip"),
        ],
        [
            InlineKeyboardButton("⚙️ Settings", callback_data="settings"),
            InlineKeyboardButton("↗️ Open on GitHub", url=html_url),
        ],
        [
            InlineKeyboardButton("📂 Repositories", callback_data="repos:0"),
            InlineKeyboardButton("🏠 Home", callback_data="home"),
        ],
    ])
    await _send_or_edit(msg_target, text, kb, edit)


async def show_repos(msg_target, uid: int, page: int = 0, edit: bool = True):
    rec = get_user_record(uid)
    sess = get_sess(uid)
    if not rec:
        return await _send_or_edit(msg_target, home_text(None, sess), attach_owner_btn(home_kb(None, sess), uid), edit)
    st, data = await gh_req(rec["token"], "GET", "/user/repos", params={"per_page": 100, "sort": "updated"})
    if st != 200 or not isinstance(data, list):
        return await _send_or_edit(
            msg_target,
            f"❌ Failed to load repos (HTTP {st}): {esc(data.get('message', ''))}",
            attach_owner_btn(home_kb(rec, sess), uid),
            edit,
        )
    sess["cached_repos"] = data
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
    kb.append([
        InlineKeyboardButton("➕ New Repo", callback_data="new_repo"),
        InlineKeyboardButton("🏠 Home", callback_data="home"),
    ])
    await _send_or_edit(
        msg_target,
        f"📂 <b>Your Repositories</b> ({len(data)} total) — Page {page+1}\nTap a repo to open its dashboard:",
        InlineKeyboardMarkup(kb),
        edit,
    )


async def show_folder(msg_target, uid: int, folder_path: str = "", edit: bool = True):
    rec = get_user_record(uid)
    sess = get_sess(uid)
    folder_path = folder_path.strip("/")
    sess["path"] = folder_path
    enc_path = "/".join(quote(p, safe="") for p in folder_path.split("/") if p)
    ep = f"/repos/{sess['repo']}/contents/{enc_path}" if enc_path else f"/repos/{sess['repo']}/contents"
    st, data = await gh_req(rec["token"], "GET", ep, params={"ref": sess["branch"]})

    if st == 404:
        sess["cached_entries"] = []
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬆️ Upload Files", callback_data="upload_mode"), InlineKeyboardButton("📝 New file", callback_data="new_file")],
            [InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")],
        ])
        return await _send_or_edit(
            msg_target,
            f"🗂 <code>{esc(sess['repo'])}</code> → <code>/{esc(folder_path)}</code>\n\n<i>Empty folder or repo.</i>",
            kb, edit,
        )
    if st != 200 or not isinstance(data, list):
        return await _send_or_edit(
            msg_target,
            f"❌ Could not browse (HTTP {st}): {esc(data.get('message', ''))}",
            InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]),
            edit,
        )

    entries = sorted(data, key=lambda e: (0 if e.get("type") == "dir" else 1, e.get("name", "").lower()))
    sess["cached_entries"] = entries
    kb = []
    for idx, e in enumerate(entries[:24]):
        icon = "📁" if e.get("type") == "dir" else "📄"
        kb.append([InlineKeyboardButton(f"{icon} {e['name']}", callback_data=f"entry:{idx}")])
    nav = []
    if folder_path:
        parent = "/".join(folder_path.split("/")[:-1])
        nav.append(InlineKeyboardButton("⬆️ Up", callback_data=f"bparent:{parent}"))
    nav.append(InlineKeyboardButton("⬆️ Upload", callback_data="upload_mode"))
    kb.append(nav)
    kb.append([
        InlineKeyboardButton("📝 New file", callback_data="new_file"),
        InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash"),
    ])
    await _send_or_edit(
        msg_target,
        f"🗂 <b>{esc(sess['repo'])}</b> (<code>{esc(sess['branch'])}</code>)\nPath: <code>/{esc(folder_path)}</code>",
        InlineKeyboardMarkup(kb),
        edit,
    )


async def show_upload_prompt(msg_target, uid: int, is_new_repo: bool = False, edit: bool = True):
    sess = get_sess(uid)
    sess["awaiting"] = "upload_queue"
    sess["temp"]["create_repo_after"] = is_new_repo
    n = len(sess["pending_files"])
    done_label = "✅ Done — create repo" if is_new_repo else f"✅ Done — upload ({n})"
    rows = []
    if n > 0 or is_new_repo:
        rows.append([InlineKeyboardButton(done_label, callback_data="upload_done")])
    rows.append([InlineKeyboardButton("🚫 Cancel", callback_data="upload_cancel")])
    text = (
        f"⬆️ <b>Upload Queue</b> — <code>+{n} file(s) pending</code>\n\n"
        "Send one or more files, OR send a <b>.zip</b> archive.\n"
        "• Caption = custom destination folder (optional, e.g. <code>api</code>)\n"
        "• Phone duplicates like <code>index (1).html</code> auto-clean to <code>index.html</code>\n"
        "• When finished, tap <b>Done</b> to commit ALL files in <b>1 single commit</b>."
    )
    await _send_or_edit(msg_target, text, InlineKeyboardMarkup(rows), edit)


# ---------------------------------------------------------------------------
# Git Tree Bulk Atomic Commit
# ---------------------------------------------------------------------------
async def commit_files_atomic(token: str, repo: str, branch: str, files: list[dict], message: str) -> tuple[bool, str]:
    st_ref, ref_data = await gh_req(token, "GET", f"/repos/{repo}/git/ref/heads/{branch}")
    if st_ref != 200:
        return False, f"Branch ref failed (HTTP {st_ref})"
    head_sha = ref_data["object"]["sha"]
    st_c0, c0 = await gh_req(token, "GET", f"/repos/{repo}/git/commits/{head_sha}")
    if st_c0 != 200:
        return False, f"Head commit read failed (HTTP {st_c0})"
    base_tree = c0["tree"]["sha"]

    tree_items = []
    for item in files:
        st_b, b_data = await gh_req(
            token, "POST", f"/repos/{repo}/git/blobs",
            json_body={"content": base64.b64encode(item["bytes"]).decode("ascii"), "encoding": "base64"},
        )
        if st_b not in (200, 201):
            return False, f"Blob failed for {item['path']} (HTTP {st_b}): {b_data.get('message', '')}"
        tree_items.append({"path": item["path"], "mode": "100644", "type": "blob", "sha": b_data["sha"]})

    st_t, t_data = await gh_req(token, "POST", f"/repos/{repo}/git/trees", json_body={"base_tree": base_tree, "tree": tree_items})
    if st_t not in (200, 201):
        return False, f"Tree failed (HTTP {st_t}): {t_data.get('message', '')}"

    st_cm, cm_data = await gh_req(
        token, "POST", f"/repos/{repo}/git/commits",
        json_body={"message": message, "tree": t_data["sha"], "parents": [head_sha]},
    )
    if st_cm not in (200, 201):
        return False, f"Commit failed (HTTP {st_cm}): {cm_data.get('message', '')}"

    st_u, u_data = await gh_req(
        token, "PATCH", f"/repos/{repo}/git/refs/heads/{branch}",
        json_body={"sha": cm_data["sha"]},
    )
    if st_u != 200:
        return False, f"Ref update failed (HTTP {st_u}): {u_data.get('message', '')}"
    return True, f"Pushed {len(files)} file(s) in 1 commit ({cm_data['sha'][:7]})"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    uid = update.effective_user.id
    sess = get_sess(uid)
    sess["awaiting"] = None
    rec = get_user_record(uid)
    text = home_text(rec, sess)
    kb = attach_owner_btn(home_kb(rec, sess), uid)
    media_id = get_setting("start_media_id")
    media_type = get_setting("start_media_type") or "photo"
    if media_id:
        try:
            if media_type == "video":
                return await update.effective_message.reply_video(video=media_id, caption=text, parse_mode=ParseMode.HTML, reply_markup=kb)
            if media_type == "animation":
                return await update.effective_message.reply_animation(animation=media_id, caption=text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return await update.effective_message.reply_photo(photo=media_id, caption=text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def cmd_owner(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_owner_id(uid):
        return await update.effective_message.reply_text("⛔ Owner only command.")
    get_sess(uid)["awaiting"] = None
    await update.effective_message.reply_text(owner_panel_text(), parse_mode=ParseMode.HTML, reply_markup=owner_panel_kb())


async def cmd_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    uid = update.effective_user.id
    sess = get_sess(uid)
    sess["awaiting"] = "token"
    await update.effective_message.reply_text(
        "🔑 <b>Send your GitHub Classic Token (<code>ghp_...</code>)</b>\n\n"
        "• Scopes required: <b><code>repo</code></b> + <b><code>workflow</code></b>\n"
        "• Your message will be <b>auto-deleted</b> immediately after saving.\n"
        "• Send /cancel to abort.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_logout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    delete_user_record(uid)
    SESSIONS.pop(uid, None)
    await update.effective_message.reply_text(
        "🚪 Logged out &amp; token wiped.",
        parse_mode=ParseMode.HTML,
        reply_markup=attach_owner_btn(home_kb(None, get_sess(uid)), uid),
    )


async def cmd_repos(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    await show_repos(update.effective_message, update.effective_user.id, 0, edit=False)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    sess = get_sess(uid)
    sess["awaiting"] = None
    sess["pending_files"] = []
    sess["temp"] = {}
    await update.effective_message.reply_text("✅ Cancelled.", reply_markup=attach_owner_btn(home_kb(get_user_record(uid), sess), uid))


# ---------------------------------------------------------------------------
# Callback Router
# ---------------------------------------------------------------------------
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    q = update.callback_query
    await q.answer()
    uid = update.effective_user.id
    rec = get_user_record(uid)
    sess = get_sess(uid)
    data = q.data or ""

    if data == "owner_panel":
        if not is_owner_id(uid):
            return await q.answer("⛔ Owner only.", show_alert=True)
        sess["awaiting"] = None
        return await _send_or_edit(q.message, owner_panel_text(), owner_panel_kb())

    if data == "owner_set_media":
        if not is_owner_id(uid):
            return await q.answer("⛔ Owner only.", show_alert=True)
        sess["awaiting"] = "owner_media"
        return await _send_or_edit(
            q.message,
            "🖼 <b>Send Start Banner</b>\n\nSend any <b>Photo</b>, <b>GIF</b>, or <b>Video</b> now — it will be shown on /start for every user.\nSend /cancel to abort.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="owner_panel")]]),
        )

    if data == "owner_clear_media":
        if not is_owner_id(uid):
            return await q.answer("⛔ Owner only.", show_alert=True)
        set_setting("start_media_id", None)
        set_setting("start_media_type", None)
        await q.message.reply_text("✅ Start banner cleared (text-only /start restored).")
        return await _send_or_edit(q.message, owner_panel_text(), owner_panel_kb())

    if data == "owner_broadcast":
        if not is_owner_id(uid):
            return await q.answer("⛔ Owner only.", show_alert=True)
        sess["awaiting"] = "owner_broadcast"
        return await _send_or_edit(
            q.message,
            f"📢 <b>Broadcast to {count_bot_users()} Users</b>\n\nSend any <b>Text</b>, <b>Photo</b>, <b>GIF</b>, or <b>Video</b> (with caption) right now to broadcast to ALL users.\nSend /cancel to abort.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="owner_panel")]]),
        )

    if data == "login":
        sess["awaiting"] = "token"
        return await _send_or_edit(
            q.message,
            "🔑 <b>Send your GitHub Classic Token (<code>ghp_...</code>)</b>\n\n"
            "• Scopes: <b><code>repo</code></b> + <b><code>workflow</code></b>\n"
            "• Your message is <b>auto-deleted</b> right after saving.\n"
            "• Send /cancel to abort.",
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home")]]),
        )

    if data == "token_help":
        return await _send_or_edit(
            q.message,
            "❓ <b>How to get your GitHub Token</b>\n\n"
            "1. GitHub → Settings → Developer settings → Personal access tokens → <b>Tokens (classic)</b>\n"
            "2. Click <b>Generate new token (classic)</b>\n"
            "3. Tick <b>✅ repo</b> and <b>✅ workflow</b>\n"
            "4. Copy the <code>ghp_...</code> key and tap <b>Connect GitHub Token</b>.\n\n"
            f"<i>Total Users: {count_bot_users()} • Connected: {count_users()}</i>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home")]]),
        )

    if data == "logout":
        delete_user_record(uid)
        SESSIONS.pop(uid, None)
        return await _send_or_edit(q.message, home_text(None, get_sess(uid)), attach_owner_btn(home_kb(None, get_sess(uid)), uid))

    if data == "home":
        sess["awaiting"] = None
        return await _send_or_edit(q.message, home_text(rec, sess), attach_owner_btn(home_kb(rec, sess), uid))

    if not rec:
        return await _send_or_edit(q.message, home_text(None, sess), attach_owner_btn(home_kb(None, sess), uid))

    if data == "toggle_skip_ci":
        sess["skip_ci"] = not sess.get("skip_ci", False)
        return await _send_or_edit(q.message, home_text(rec, sess), attach_owner_btn(home_kb(rec, sess), uid))

    if data.startswith("repos:"):
        return await show_repos(q.message, uid, int(data.split(":")[1]), edit=True)

    if data.startswith("selrepo:"):
        idx = int(data.split(":")[1])
        r = sess["cached_repos"][idx]
        sess["repo"] = r["full_name"]
        sess["branch"] = r.get("default_branch", "main")
        sess["path"] = ""
        return await render_repo_dashboard(q.message, uid, edit=True)

    if data == "repo_dash":
        sess["awaiting"] = None
        return await render_repo_dashboard(q.message, uid, edit=True)

    if data == "browse:":
        return await show_folder(q.message, uid, sess.get("path", ""), edit=True)

    if data.startswith("bparent:"):
        return await show_folder(q.message, uid, data.split(":", 1)[1], edit=True)

    if data == "new_repo":
        sess["awaiting"] = "new_repo_name"
        return await _send_or_edit(
            q.message,
            "➕ <b>Create New Repository</b>\n\nSend repo name (add <code>public</code> for public, default is <b>private</b>):\nExample: <code>my-app</code> or <code>my-app public</code>",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="home")]]),
        )

    if data == "upload_mode":
        sess["pending_files"] = []
        return await show_upload_prompt(q.message, uid, is_new_repo=False, edit=True)

    if data == "upload_cancel":
        sess["awaiting"] = None
        sess["pending_files"] = []
        sess["temp"] = {}
        return await render_repo_dashboard(q.message, uid, edit=True)

    if data == "upload_done":
        create_after = bool(sess["temp"].get("create_repo_after"))
        if create_after:
            rname = sess["temp"].get("new_repo_name")
            is_priv = bool(sess["temp"].get("new_repo_private", True))
            st_r, rd = await gh_req(
                rec["token"], "POST", "/user/repos",
                json_body={"name": rname, "private": is_priv, "auto_init": True},
            )
            if st_r not in (200, 201):
                return await _send_or_edit(
                    q.message,
                    f"❌ Repo creation failed (HTTP {st_r}): {esc(rd.get('message', ''))}",
                    attach_owner_btn(home_kb(rec, sess), uid),
                )
            sess["repo"] = rd["full_name"]
            sess["branch"] = rd.get("default_branch", "main")
            sess["path"] = ""

        files = list(sess["pending_files"])
        sess["awaiting"] = None
        sess["pending_files"] = []
        sess["temp"] = {}
        if not files:
            return await render_repo_dashboard(q.message, uid, edit=True)

        await _send_or_edit(q.message, f"⏳ Committing <b>{len(files)} file(s)</b> in 1 atomic commit...", None)
        ok, info = await commit_files_atomic(
            rec["token"], sess["repo"], sess["branch"], files,
            commit_msg(sess, f"Upload {len(files)} file(s)"),
        )
        prefix = "✅" if ok else "🚨 GitHub error\n"
        await q.message.reply_text(f"{prefix} {esc(info)}", parse_mode=ParseMode.HTML)
        return await render_repo_dashboard(q.message, uid, edit=False)

    if data.startswith("entry:"):
        idx = int(data.split(":")[1])
        e = sess["cached_entries"][idx]
        if e.get("type") == "dir":
            return await show_folder(q.message, uid, e["path"], edit=True)
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("⬇️ Download", callback_data=f"dl:{idx}"), InlineKeyboardButton("✏️ Rename", callback_data=f"ren:{idx}")],
            [InlineKeyboardButton("🗑 Delete", callback_data=f"del_ask:{idx}"), InlineKeyboardButton("⬅️ Back", callback_data="browse:")],
        ])
        return await _send_or_edit(
            q.message,
            f"📄 <b>{esc(e['name'])}</b>\nPath: <code>{esc(e['path'])}</code>\nSize: <code>{round(e.get('size',0)/1024,1)} KB</code>",
            kb,
        )

    if data.startswith("dl:"):
        idx = int(data.split(":")[1])
        e = sess["cached_entries"][idx]
        st, fd = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/contents/{e['path']}", params={"ref": sess["branch"]})
        if st == 200 and fd.get("content"):
            bio = io.BytesIO(base64.b64decode(fd["content"]))
            bio.name = e["name"]
            await q.message.reply_document(document=bio, caption=f"📄 <code>{esc(e['path'])}</code>", parse_mode=ParseMode.HTML)
        elif fd.get("download_url"):
            await q.message.reply_text(f"Download URL:\n{fd['download_url']}")
        return

    if data.startswith("ren:"):
        idx = int(data.split(":")[1])
        e = sess["cached_entries"][idx]
        sess["awaiting"] = "rename_file"
        sess["temp"]["rename_target"] = e
        return await _send_or_edit(
            q.message,
            f"✏️ Send the new filename for <code>{esc(e['name'])}</code> (or /cancel):",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="browse:")]]),
        )

    if data.startswith("del_ask:"):
        idx = int(data.split(":")[1])
        e = sess["cached_entries"][idx]
        return await _send_or_edit(
            q.message,
            f"🗑 Confirm delete <code>{esc(e['path'])}</code>?",
            InlineKeyboardMarkup([[InlineKeyboardButton("✅ Delete", callback_data=f"del_ok:{idx}"), InlineKeyboardButton("❌ Cancel", callback_data=f"entry:{idx}")]]),
        )

    if data.startswith("del_ok:"):
        idx = int(data.split(":")[1])
        e = sess["cached_entries"][idx]
        st, resp = await gh_req(
            rec["token"], "DELETE", f"/repos/{sess['repo']}/contents/{e['path']}",
            json_body={"message": commit_msg(sess, f"Delete {e['path']}"), "sha": e["sha"], "branch": sess["branch"]},
        )
        if st in (200, 204):
            await q.message.reply_text(f"✅ Deleted <code>{esc(e['path'])}</code>", parse_mode=ParseMode.HTML)
        else:
            await q.message.reply_text(f"❌ Delete failed (HTTP {st}): {esc(resp.get('message', ''))}")
        return await show_folder(q.message, uid, sess.get("path", ""), edit=True)

    if data == "new_file":
        sess["awaiting"] = "new_file_name"
        return await _send_or_edit(
            q.message,
            "📝 Send the file path to create (e.g. <code>notes.txt</code> or <code>src/app.js</code>):",
            InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="repo_dash")]]),
        )

    if data == "branches":
        st, bdata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/branches")
        branches = bdata if st == 200 and isinstance(bdata, list) else []
        sess["cached_branches"] = [b["name"] for b in branches]
        kb = [[InlineKeyboardButton(("✅ " if b == sess["branch"] else "🌿 ") + b, callback_data=f"selbr:{i}")] for i, b in enumerate(sess["cached_branches"][:15])]
        kb.append([InlineKeyboardButton("➕ New Branch", callback_data="new_branch"), InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")])
        return await _send_or_edit(q.message, f"🌿 <b>Branches — {esc(sess['repo'])}</b>", InlineKeyboardMarkup(kb))

    if data.startswith("selbr:"):
        sess["branch"] = sess["cached_branches"][int(data.split(":")[1])]
        sess["path"] = ""
        return await render_repo_dashboard(q.message, uid, edit=True)

    if data == "new_branch":
        sess["awaiting"] = "new_branch"
        return await _send_or_edit(q.message, f"🌿 Send new branch name (branched from <code>{esc(sess['branch'])}</code>):", InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="branches")]]))

    if data == "commits":
        st, cdata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/commits", params={"sha": sess["branch"], "per_page": 8})
        lines = []
        if st == 200 and isinstance(cdata, list):
            for c in cdata:
                sha = c.get("sha", "")[:7]
                m = esc((c.get("commit", {}).get("message", "") or "").splitlines()[0][:60])
                lines.append(f"• <code>{sha}</code> — {m}")
        text = f"📋 <b>Recent Commits ({esc(sess['branch'])})</b>\n\n" + ("\n".join(lines) or "No commits found.")
        return await _send_or_edit(q.message, text, InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]))

    if data == "issues":
        st, idata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/issues", params={"state": "open", "per_page": 10})
        items = [i for i in (idata if st == 200 and isinstance(idata, list) else []) if "pull_request" not in i]
        lines = [f"• <b>#{i['number']}</b> {esc(i['title'][:55])}" for i in items]
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ New Issue", callback_data="new_issue")],
            [InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")],
        ])
        return await _send_or_edit(q.message, f"🐛 <b>Open Issues ({len(items)})</b>\n\n" + ("\n".join(lines) or "No open issues."), kb)

    if data == "new_issue":
        sess["awaiting"] = "new_issue"
        return await _send_or_edit(q.message, "🐛 Send issue title (optional second line = body):", InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="issues")]]))

    if data == "prs":
        st, pdata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/pulls", params={"state": "open", "per_page": 10})
        items = pdata if st == 200 and isinstance(pdata, list) else []
        lines = [f"• <b>#{p['number']}</b> {esc(p['title'][:55])}" for p in items]
        return await _send_or_edit(
            q.message,
            f"🔀 <b>Open Pull Requests ({len(items)})</b>\n\n" + ("\n".join(lines) or "No open pull requests."),
            InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]),
        )

    if data == "actions":
        st, wf_data = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/actions/workflows")
        st_r, run_data = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/actions/runs", params={"per_page": 4})
        wfs = wf_data.get("workflows", []) if st == 200 and isinstance(wf_data, dict) else []
        sess["cached_wfs"] = wfs
        kb = [[InlineKeyboardButton(f"▶️ Run: {w['name']}", callback_data=f"runwf:{i}")] for i, w in enumerate(wfs[:6])]
        runs = run_data.get("workflow_runs", []) if st_r == 200 and isinstance(run_data, dict) else []
        lines = []
        for r in runs:
            concl = r.get("conclusion") or r.get("status") or "queued"
            em = "✅" if concl == "success" else ("❌" if concl == "failure" else "⏳")
            lines.append(f"{em} {esc(r.get('name', 'Run'))} — <code>{concl}</code>")
        kb.append([InlineKeyboardButton("🔄 Refresh", callback_data="actions"), InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")])
        return await _send_or_edit(q.message, "⚡ <b>GitHub Actions</b>\n\n" + ("\n".join(lines) or "No recent runs."), InlineKeyboardMarkup(kb))

    if data.startswith("runwf:"):
        wf = sess["cached_wfs"][int(data.split(":")[1])]
        st, resp = await gh_req(rec["token"], "POST", f"/repos/{sess['repo']}/actions/workflows/{wf['id']}/dispatches", json_body={"ref": sess["branch"]})
        await q.message.reply_text("🚀 Workflow triggered!" if st == 204 else f"❌ Failed (HTTP {st}): {esc(resp.get('message', ''))}")
        return await render_repo_dashboard(q.message, uid, edit=False)

    if data == "releases":
        st, rdata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/releases", params={"per_page": 6})
        items = rdata if st == 200 and isinstance(rdata, list) else []
        lines = [f"• <code>{esc(r['tag_name'])}</code> — {esc(r.get('name') or '')}" for r in items]
        return await _send_or_edit(
            q.message,
            f"🏷 <b>Releases ({len(items)})</b>\n\n" + ("\n".join(lines) or "No releases yet."),
            InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]),
        )

    if data == "collabs":
        st, cdata = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/collaborators")
        items = cdata if st == 200 and isinstance(cdata, list) else []
        lines = [f"• @{esc(u['login'])}" for u in items]
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Add Collaborator", callback_data="add_collab")],
            [InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")],
        ])
        return await _send_or_edit(q.message, f"👥 <b>Collaborators ({len(items)})</b>\n\n" + ("\n".join(lines) or "None."), kb)

    if data == "add_collab":
        sess["awaiting"] = "add_collab"
        return await _send_or_edit(q.message, "👥 Send GitHub username to invite:", InlineKeyboardMarkup([[InlineKeyboardButton("🚫 Cancel", callback_data="collabs")]]))

    if data == "readme":
        st, rd = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/readme", params={"ref": sess["branch"]})
        if st == 200 and rd.get("content"):
            content = base64.b64decode(rd["content"]).decode("utf-8", errors="replace")[:3500]
            return await _send_or_edit(q.message, f"📖 <b>README.md</b>\n\n<pre>{esc(content)}</pre>", InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]))
        return await _send_or_edit(q.message, "📖 No README found.", InlineKeyboardMarkup([[InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")]]))

    if data == "star_repo":
        st_c, _ = await gh_req(rec["token"], "GET", f"/user/starred/{sess['repo']}")
        if st_c == 204:
            await gh_req(rec["token"], "DELETE", f"/user/starred/{sess['repo']}")
            await q.message.reply_text("💔 Unstarred repo.")
        else:
            await gh_req(rec["token"], "PUT", f"/user/starred/{sess['repo']}")
            await q.message.reply_text("⭐ Starred repo!")
        return await render_repo_dashboard(q.message, uid, edit=False)

    if data == "fork_repo":
        st, resp = await gh_req(rec["token"], "POST", f"/repos/{sess['repo']}/forks")
        await q.message.reply_text(f"🍴 Forked to <code>{esc(resp.get('full_name', ''))}</code>!" if st in (200, 202) else f"❌ Fork failed (HTTP {st}).", parse_mode=ParseMode.HTML)
        return

    if data == "dl_zip":
        await q.message.reply_text("⏳ Downloading repository ZIP...")
        st, zbytes = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/zipball/{sess['branch']}", raw=True)
        if st == 200 and zbytes:
            bio = io.BytesIO(zbytes)
            bio.name = f"{sess['repo'].split('/')[-1]}-{sess['branch']}.zip"
            await q.message.reply_document(document=bio, caption=f"📦 <code>{esc(sess['repo'])}</code> ({esc(sess['branch'])})", parse_mode=ParseMode.HTML)
        else:
            await q.message.reply_text(f"❌ ZIP download failed (HTTP {st}).")
        return

    if data == "settings":
        st, r = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}")
        is_priv = r.get("private", False) if st == 200 else False
        vis_btn = "🌐 Make Public" if is_priv else "🔒 Make Private"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(vis_btn, callback_data="toggle_vis")],
            [InlineKeyboardButton("🗑 Delete Repository", callback_data="del_repo_ask")],
            [InlineKeyboardButton("🧰 Dashboard", callback_data="repo_dash")],
        ])
        return await _send_or_edit(q.message, f"⚙️ <b>Settings — {esc(sess['repo'])}</b>\nVisibility: <code>{'Private' if is_priv else 'Public'}</code>", kb)

    if data == "toggle_vis":
        st, r = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}")
        new_priv = not r.get("private", False)
        st2, _ = await gh_req(rec["token"], "PATCH", f"/repos/{sess['repo']}", json_body={"private": new_priv})
        await q.message.reply_text(f"✅ Repo is now <b>{'Private' if new_priv else 'Public'}</b>." if st2 == 200 else f"❌ Failed (HTTP {st2}).", parse_mode=ParseMode.HTML)
        return await render_repo_dashboard(q.message, uid, edit=False)

    if data == "del_repo_ask":
        return await _send_or_edit(
            q.message,
            f"⚠️ <b>PERMANENTLY DELETE</b> <code>{esc(sess['repo'])}</code>?\nThis cannot be undone!",
            InlineKeyboardMarkup([[InlineKeyboardButton("🗑 YES, DELETE", callback_data="del_repo_ok"), InlineKeyboardButton("❌ Cancel", callback_data="settings")]]),
        )

    if data == "del_repo_ok":
        st, _ = await gh_req(rec["token"], "DELETE", f"/repos/{sess['repo']}")
        if st == 204:
            old = sess["repo"]
            sess["repo"] = None
            await q.message.reply_text(f"✅ Deleted <code>{esc(old)}</code>.", parse_mode=ParseMode.HTML)
            return await show_repos(q.message, uid, 0, edit=False)
        return await q.message.reply_text(f"❌ Delete failed (HTTP {st}) — check `delete_repo` scope.")


# ---------------------------------------------------------------------------
# Text, Media & Document Handlers
# ---------------------------------------------------------------------------
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    uid = update.effective_user.id
    sess = get_sess(uid)
    mode = sess.get("awaiting")
    txt = (update.effective_message.text or "").strip()
    if not mode:
        return

    if mode == "owner_broadcast" and is_owner_id(uid):
        sess["awaiting"] = None
        ids = get_all_bot_user_ids()
        sent = 0
        failed = 0
        status = await update.effective_message.reply_text(f"⏳ Broadcasting to {len(ids)} users...")
        for target_id in ids:
            try:
                await update.effective_message.copy(chat_id=target_id)
                sent += 1
            except Exception:
                failed += 1
        return await status.edit_text(
            f"📢 <b>Broadcast Complete!</b>\n✅ Sent: <code>{sent}</code>\n❌ Failed: <code>{failed}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=owner_panel_kb(),
        )

    if mode == "token":
        try:
            await update.effective_message.delete()
        except Exception:
            pass
        sess["awaiting"] = None
        if not (txt.startswith("ghp_") or txt.startswith("github_pat_")):
            return await update.effective_message.chat.send_message(
                "❌ Invalid token format. Use a GitHub Classic Token starting with <code>ghp_...</code>",
                parse_mode=ParseMode.HTML,
                reply_markup=attach_owner_btn(home_kb(get_user_record(uid), sess), uid),
            )
        st, udata = await gh_req(txt, "GET", "/user")
        if st != 200 or not isinstance(udata, dict) or not udata.get("login"):
            return await update.effective_message.chat.send_message(
                f"❌ GitHub rejected token (HTTP {st}). Check token &amp; try again.",
                parse_mode=ParseMode.HTML,
                reply_markup=attach_owner_btn(home_kb(get_user_record(uid), sess), uid),
            )
        login = udata["login"]
        save_user_token(uid, login, txt)
        sess["repo"] = None
        rec = get_user_record(uid)
        return await update.effective_message.chat.send_message(
            f"✅ Connected as <b>@{esc(login)}</b>!\n<i>(Your token message was auto-deleted.)</i>\n\n" + home_text(rec, sess),
            parse_mode=ParseMode.HTML,
            reply_markup=attach_owner_btn(home_kb(rec, sess), uid),
        )

    rec = get_user_record(uid)
    if not rec:
        return

    if mode == "new_repo_name":
        parts = txt.split()
        rname = re.sub(r"[^A-Za-z0-9._-]", "-", parts[0]).strip("-")
        is_priv = not (len(parts) > 1 and parts[1].lower() == "public")
        sess["temp"] = {"new_repo_name": rname, "new_repo_private": is_priv, "create_repo_after": True}
        sess["pending_files"] = []
        sess["awaiting"] = "upload_queue"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("✅ Create empty repo", callback_data="upload_done")],
            [InlineKeyboardButton("🚫 Cancel", callback_data="upload_cancel")],
        ])
        return await update.effective_message.reply_text(
            f"➕ Ready to create <code>{esc(rname)}</code> ({'Private' if is_priv else 'Public'}).\n\n"
            "Send files or a <b>.zip</b> now to include them on creation, or tap <b>Create empty repo</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )

    if mode == "new_file_name":
        sess["temp"]["new_file_path"] = txt.strip("/")
        sess["awaiting"] = "new_file_body"
        return await update.effective_message.reply_text(f"📝 Now send the content for <code>{esc(sess['temp']['new_file_path'])}</code>:", parse_mode=ParseMode.HTML)

    if mode == "new_file_body":
        fpath = sess["temp"].pop("new_file_path", "note.txt")
        sess["awaiting"] = None
        ok, info = await commit_files_atomic(
            rec["token"], sess["repo"], sess["branch"],
            [{"path": fpath, "bytes": txt.encode("utf-8")}],
            commit_msg(sess, f"Create {fpath}"),
        )
        await update.effective_message.reply_text(("✅ " if ok else "❌ ") + esc(info), parse_mode=ParseMode.HTML)
        return await render_repo_dashboard(update.effective_message, uid, edit=False)

    if mode == "rename_file":
        e = sess["temp"].pop("rename_target", None)
        sess["awaiting"] = None
        if not e:
            return
        new_name = clean_filename(txt)
        parent = "/".join(e["path"].split("/")[:-1])
        new_path = f"{parent}/{new_name}" if parent else new_name
        st_g, fd = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/contents/{e['path']}", params={"ref": sess["branch"]})
        if st_g != 200 or not fd.get("content"):
            return await update.effective_message.reply_text(f"❌ Read failed (HTTP {st_g}).")
        st_p, _ = await gh_req(rec["token"], "PUT", f"/repos/{sess['repo']}/contents/{new_path}", json_body={
            "message": commit_msg(sess, f"Rename {e['path']} -> {new_path}"),
            "content": fd["content"].replace("\n", ""),
            "branch": sess["branch"],
        })
        if st_p in (200, 201):
            await gh_req(rec["token"], "DELETE", f"/repos/{sess['repo']}/contents/{e['path']}", json_body={
                "message": commit_msg(sess, f"Remove old {e['path']}"),
                "sha": e["sha"],
                "branch": sess["branch"],
            })
            await update.effective_message.reply_text(f"✅ Renamed to <code>{esc(new_path)}</code>", parse_mode=ParseMode.HTML)
        else:
            await update.effective_message.reply_text(f"❌ Rename failed (HTTP {st_p}).")
        return await show_folder(update.effective_message, uid, sess.get("path", ""), edit=False)

    if mode == "new_branch":
        sess["awaiting"] = None
        st_ref, ref_d = await gh_req(rec["token"], "GET", f"/repos/{sess['repo']}/git/ref/heads/{sess['branch']}")
        if st_ref != 200:
            return await update.effective_message.reply_text("❌ Failed to read source branch.")
        st_n, nd = await gh_req(rec["token"], "POST", f"/repos/{sess['repo']}/git/refs", json_body={
            "ref": f"refs/heads/{txt.strip()}",
            "sha": ref_d["object"]["sha"],
        })
        if st_n in (200, 201):
            sess["branch"] = txt.strip()
            await update.effective_message.reply_text(f"✅ Created &amp; switched to <code>{esc(sess['branch'])}</code>", parse_mode=ParseMode.HTML)
        else:
            await update.effective_message.reply_text(f"❌ Branch failed (HTTP {st_n}): {esc(nd.get('message', ''))}")
        return await render_repo_dashboard(update.effective_message, uid, edit=False)

    if mode == "new_issue":
        sess["awaiting"] = None
        lines = txt.splitlines()
        title, body = lines[0], "\n".join(lines[1:])
        st_i, id_d = await gh_req(rec["token"], "POST", f"/repos/{sess['repo']}/issues", json_body={"title": title, "body": body})
        await update.effective_message.reply_text(f"✅ Created Issue #{id_d.get('number')}" if st_i in (200, 201) else f"❌ Issue failed (HTTP {st_i}).")
        return await render_repo_dashboard(update.effective_message, uid, edit=False)

    if mode == "add_collab":
        sess["awaiting"] = None
        username = txt.lstrip("@").strip()
        st_c, cd = await gh_req(rec["token"], "PUT", f"/repos/{sess['repo']}/collaborators/{username}")
        await update.effective_message.reply_text(f"✅ Invited @{esc(username)}!" if st_c in (201, 204) else f"❌ Invite failed (HTTP {st_c}): {esc(cd.get('message', ''))}", parse_mode=ParseMode.HTML)
        return await render_repo_dashboard(update.effective_message, uid, edit=False)


async def on_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_owner_id(uid):
        return
    sess = get_sess(uid)
    mode = sess.get("awaiting")
    msg = update.effective_message
    if not msg:
        return

    if mode == "owner_media":
        sess["awaiting"] = None
        if msg.photo:
            set_setting("start_media_id", msg.photo[-1].file_id)
            set_setting("start_media_type", "photo")
        elif msg.video:
            set_setting("start_media_id", msg.video.file_id)
            set_setting("start_media_type", "video")
        elif msg.animation:
            set_setting("start_media_id", msg.animation.file_id)
            set_setting("start_media_type", "animation")
        return await msg.reply_text("✅ Start Banner saved! Run /start to preview.", reply_markup=owner_panel_kb())

    if mode == "owner_broadcast":
        sess["awaiting"] = None
        ids = get_all_bot_user_ids()
        sent = 0
        failed = 0
        status = await msg.reply_text(f"⏳ Broadcasting media to {len(ids)} users...")
        for target_id in ids:
            try:
                await msg.copy(chat_id=target_id)
                sent += 1
            except Exception:
                failed += 1
        return await status.edit_text(
            f"📢 <b>Broadcast Complete!</b>\n✅ Sent: <code>{sent}</code>\n❌ Failed: <code>{failed}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=owner_panel_kb(),
        )


async def on_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    touch_bot_user(update.effective_user)
    uid = update.effective_user.id
    rec = get_user_record(uid)
    sess = get_sess(uid)
    if not rec:
        return await update.effective_message.reply_text("🔑 Connect your GitHub token first using /login.")
    if not sess.get("repo") and not sess["temp"].get("create_repo_after"):
        return await update.effective_message.reply_text("📂 Select a repository first using /repos.")

    doc = update.effective_message.document
    if not doc:
        return
    orig_name = doc.file_name or "file.bin"
    cleaned = clean_filename(orig_name)
    prefix = (update.effective_message.caption or sess.get("path") or "").strip().strip("/")

    tg_file = await doc.get_file()
    raw = bytes(await tg_file.download_as_bytearray())

    added = 0
    if cleaned.lower().endswith(".zip") and zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw), "r") as zf:
            for info in zf.infolist():
                if info.is_dir() or info.filename.startswith("__MACOSX/"):
                    continue
                parts = [
                    clean_filename(p) if i == len(info.filename.strip("/").split("/")) - 1 else p
                    for i, p in enumerate(info.filename.strip("/").split("/"))
                ]
                dest = "/".join([p for p in [prefix] + parts if p])
                sess["pending_files"].append({"path": dest, "bytes": zf.read(info.filename)})
                added += 1
    else:
        dest = f"{prefix}/{cleaned}" if prefix else cleaned
        sess["pending_files"].append({"path": dest, "bytes": raw})
        added = 1

    sess["awaiting"] = "upload_queue"
    total_p = len(sess["pending_files"])
    is_new_repo = bool(sess["temp"].get("create_repo_after"))
    done_lbl = "✅ Done — create repo" if is_new_repo else f"✅ Done — upload ({total_p})"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(done_lbl, callback_data="upload_done")],
        [InlineKeyboardButton("🚫 Cancel", callback_data="upload_cancel")],
    ])
    await update.effective_message.reply_text(
        f"✅ <b>+{added} file(s) • {total_p} pending</b>\nSend more files or tap <b>Done</b>.",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


# ---------------------------------------------------------------------------
# Health Check Server & Main
# ---------------------------------------------------------------------------
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"EGO-GITBOT v2.1 Online")

    def log_message(self, format, *args):
        return


def main():
    init_db()
    threading.Thread(
        target=lambda: HTTPServer(("0.0.0.0", PORT), HealthHandler).serve_forever(),
        daemon=True,
    ).start()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("owner", cmd_owner))
    app.add_handler(CommandHandler("login", cmd_login))
    app.add_handler(CommandHandler("logout", cmd_logout))
    app.add_handler(CommandHandler("repos", cmd_repos))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO | filters.VIDEO | filters.ANIMATION, on_media))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("EGO-GITBOT v2.1 (Multi-User + Owner Panel) started! OWNER_ID=%s PORT=%s", OWNER_ID, PORT)
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
