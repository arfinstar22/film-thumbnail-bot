import asyncio
import datetime
import hashlib
import html
import json
import logging
import os
import random
import re
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Union, Optional, Dict, Any, List, Tuple

from pyrogram import Client, filters
from pyrogram.types import (
    Message, InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery, BotCommand,
    InlineQuery, InlineQueryResultArticle, InputTextMessageContent, ChatJoinRequest,
    InputMediaPhoto
)
from pyrogram.enums import ParseMode, ChatType, ChatMemberStatus
from pyrogram.errors import FloodWait, UserIsBlocked, InputUserDeactivated

from .config import (
    BOT_TOKEN, API_ID, API_HASH, SESSION_STRING, CHANNEL_WATERMARK,
    DEFAULT_REQUEST_LINK, ADMIN_USER_IDS, ABSOLUTE_ADMIN_USER_IDS,
    ABSOLUTE_ADMIN_USERNAMES, VAULT_CHANNEL
)
from .services.video import (
    photo_thumbnail,
    inspect_media_streams
)
from .services.metadata.engine import MetadataEngine, rescue_poster_metadata
from .services.metadata.banner import _download_image_bytes
from .services.metadata.catalog import format_pinned_catalog, publish_or_update_telegraph_catalog, publish_movie_instant_view
from .services.metadata.homepage import (
    HomepageRenderer, build_homepage_caption, build_homepage_keyboard,
    homepage_signature, resolve_homepage_assets
)
from .services.metadata.rich_post import (
    async_send_rich_article_post, build_rich_article_payload, async_delete_channel_post,
    _quality_rank, get_last_rich_post_error
)
from .services.metadata.cache import (
    WIB, get_next_prime_time_slots, normalize_movie_title_and_year, is_invalid_movie_title
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

_engine = MetadataEngine()

# Check for cached session string to bypass Telegram ImportBotAuthorization rate limits
saved_session = SESSION_STRING.strip() if SESSION_STRING else ""
if not saved_session:
    try:
        saved_session = _engine.cache.get_setting("pyrogram_bot_session", "").strip()
    except Exception:
        saved_session = ""

if saved_session:
    logger.info("🔑 Inisialisasi Client dengan SESSION_STRING tersimpan (panjang %s)", len(saved_session))
    app = Client("thumb_bot", api_id=API_ID, api_hash=API_HASH, session_string=saved_session, in_memory=True)
elif BOT_TOKEN:
    masked_tok = BOT_TOKEN[:10] + "..." + BOT_TOKEN[-4:] if len(BOT_TOKEN) > 14 else "NONE"
    logger.info("🔑 Inisialisasi Client dengan BOT_TOKEN: %s", masked_tok)
    app = Client("thumb_bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
else:
    raise RuntimeError("BOT_TOKEN atau SESSION_STRING harus diisi.")


# Defense-in-depth: Safely handle expired callback query answers across all handlers
_orig_cb_answer = CallbackQuery.answer


async def _safe_callback_answer(self, *args, **kwargs):
    try:
        return await _orig_cb_answer(self, *args, **kwargs)
    except Exception as e:
        err_msg = str(e)
        if "QUERY_ID_INVALID" in err_msg or "query id is invalid" in err_msg.lower():
            logger.debug(f"CallbackQuery.answer expired safely ignored: {err_msg}")
            return False
        logger.debug(f"CallbackQuery.answer suppressed: {err_msg}")
        return False


CallbackQuery.answer = _safe_callback_answer

_jobs = {}
_jobs_by_msg: Dict[int, Dict[str, Any]] = {}
_banner_sessions: Dict[int, Dict[str, Any]] = {}
_posting_inflight: set = set()
_homepage_locks: Dict[str, asyncio.Lock] = {}
_homepage_renderer = HomepageRenderer()
_user_states: Dict[int, str] = {}
_pending_smart_requests: Dict[str, Dict[str, Any]] = {}
_video_queue: asyncio.Queue = asyncio.Queue()
_is_processing: bool = False
_queue_worker_task: Optional[asyncio.Task] = None
_scheduler_worker_task: Optional[asyncio.Task] = None
_ABSOLUTE_ADMIN_IDS: set = set(ABSOLUTE_ADMIN_USER_IDS)
_user_message_timestamps: Dict[int, List[float]] = {}
_user_last_ban_notice: Dict[int, float] = {}


def is_owner(user_id: int, username: str = "") -> bool:
    """Checks whether the user is Tuan Darfin (Absolute Creator/Owner)."""
    # 1. Direct immutable Telegram User ID check (always permanent)
    if user_id and (user_id in ABSOLUTE_ADMIN_USER_IDS or user_id in _ABSOLUTE_ADMIN_IDS or user_id == 1166479771):
        _ABSOLUTE_ADMIN_IDS.add(user_id)
        return True

    clean_uname = (username or "").lstrip("@").strip().lower()
    if clean_uname and clean_uname in ABSOLUTE_ADMIN_USERNAMES:
        if user_id:
            _ABSOLUTE_ADMIN_IDS.add(user_id)
            try:
                _engine.cache.set_setting("owner_user_id", str(user_id))
            except Exception:
                pass
        return True
    if user_id and user_id in _ABSOLUTE_ADMIN_IDS:
        return True
    if user_id:
        try:
            owner_saved = _engine.cache.get_setting("owner_user_id", "")
            if owner_saved and str(user_id) == str(owner_saved):
                _ABSOLUTE_ADMIN_IDS.add(user_id)
                return True
        except Exception:
            pass
        db_uname = _engine.cache.get_username_by_user_id(user_id) if hasattr(_engine.cache, "get_username_by_user_id") else ""
        if db_uname and db_uname.lower() in ABSOLUTE_ADMIN_USERNAMES:
            _ABSOLUTE_ADMIN_IDS.add(user_id)
            try:
                _engine.cache.set_setting("owner_user_id", str(user_id))
            except Exception:
                pass
            return True
    return False


def is_admin(user_id: int, username: str = "") -> bool:
    """Checks whether the given user_id or username has administrative privileges."""
    # 0. Bot itself is always authorized for internal operations
    bot_token_id = int(BOT_TOKEN.split(":")[0]) if (BOT_TOKEN and ":" in BOT_TOKEN) else None
    if bot_token_id and user_id == bot_token_id:
        return True

    # 1. Absolute Creator / Owner check (@dxstar22)
    if is_owner(user_id, username):
        if user_id:
            _ABSOLUTE_ADMIN_IDS.add(user_id)
            if user_id not in ADMIN_USER_IDS:
                ADMIN_USER_IDS.append(user_id)
            _engine.cache.add_admin_id(user_id)
            _engine.cache.set_setting("primary_admin_id", str(user_id))
            _engine.cache.set_setting("owner_user_id", str(user_id))
        return True

    if not user_id:
        clean_uname = (username or "").lstrip("@").strip().lower()
        if clean_uname and clean_uname in ABSOLUTE_ADMIN_USERNAMES:
            return True
        return False

    # 2. In-memory cached absolute admin ID
    if user_id in _ABSOLUTE_ADMIN_IDS:
        return True

    # 3. Check database registered bot_users for absolute username
    db_uname = _engine.cache.get_username_by_user_id(user_id) if hasattr(_engine.cache, "get_username_by_user_id") else ""
    if db_uname and db_uname.lower() in ABSOLUTE_ADMIN_USERNAMES:
        _ABSOLUTE_ADMIN_IDS.add(user_id)
        return True

    # 4. Config env list
    if user_id in ADMIN_USER_IDS:
        return True

    # 5. Database dynamic admin list
    db_admins = _engine.cache.get_admin_ids()
    if user_id in db_admins:
        return True

    # 6. Primary admin setup: if no admins exist anywhere, auto-register first user
    primary = _engine.cache.get_setting("primary_admin_id", "")
    if not primary and not ADMIN_USER_IDS and not db_admins:
        _engine.cache.set_setting("primary_admin_id", str(user_id))
        _engine.cache.add_admin_id(user_id)
        logger.info(f"Registered initial primary admin: {user_id}")
        return True
    if primary and str(user_id) == primary:
        return True
    return False


def check_admin(msg: Union[Message, CallbackQuery, Any]) -> bool:
    """Extracts user information and verifies administrative privileges."""
    from_user = getattr(msg, "from_user", None)
    if from_user:
        return is_admin(from_user.id, getattr(from_user, "username", "") or "")
    chat = getattr(msg, "chat", None)
    chat_id = chat.id if chat else 0
    return is_admin(chat_id)


def _check_antispam_and_banned(user_id: int, username: str = "", first_name: str = "") -> Tuple[bool, str]:
    """Checks user ban status and applies 1-day ban if spamming is detected.
    Absolute admin (Tuan Darfin) is 100% immune to bans and anti-spam.
    Returns: (is_blocked: bool, alert_message: str)
    """
    if not user_id or user_id <= 0:
        return False, ""

    # Always register user interaction
    try:
        _engine.cache.register_bot_user(user_id, username, first_name)
    except Exception:
        pass

    # 1. Absolute Admin Immunity: Never blocked, never banned, never rate-limited
    if is_owner(user_id, username):
        return False, ""

    # 2. Existing Ban Check
    is_banned, ban_reason, banned_until = _engine.cache.is_user_banned(user_id)
    if is_banned:
        if banned_until:
            alert = (
                f"⛔ <b>Akses Bot Dibatasi Sementara!</b>\n\n"
                f"Akun Anda diblokir sementara karena: <b>{ban_reason}</b>\n"
                f"📅 <i>Berlaku hingga:</i> <code>{banned_until} UTC</code>\n\n"
                f"<i>Silakan tunggu hingga masa blokir berakhir.</i>"
            )
        else:
            alert = (
                f"⛔ <b>Akses Bot Ditutup!</b>\n\n"
                f"Akun Anda telah diblokir dari bot ini.\n"
                f"Alasan: <i>{ban_reason or 'Pelanggaran aturan bot'}</i>"
            )
        return True, alert

    # 3. Anti-Spam Detection (Sliding Window)
    now = time.time()
    timestamps = _user_message_timestamps.setdefault(user_id, [])
    timestamps = [t for t in timestamps if now - t < 3.0]
    timestamps.append(now)
    _user_message_timestamps[user_id] = timestamps

    # Threshold: More than 5 messages in 3 seconds -> 24-hour (1 day) ban
    if len(timestamps) > 5:
        _engine.cache.ban_user(user_id, duration_seconds=86400, reason="Spam chat terus-menerus")
        _user_message_timestamps.pop(user_id, None)
        alert = (
            "⚠️ <b>Peringatan Anti-Spam!</b>\n\n"
            "Anda terdeteksi mengirim pesan secara terus-menerus (spamming).\n"
            "Akun Anda otomatis <b>diblokir selama 1 hari (24 jam)</b>.\n\n"
            "<i>Silakan kembali berinteraksi setelah masa hukuman berakhir.</i>"
        )
        return True, alert

    return False, ""


async def check_fsub_member(client: Client, user_id: int, chat_id_or_wm: Union[int, str, None] = None, username: str = "") -> bool:
    """Checks whether the user has joined the required channel."""
    if is_admin(user_id, username):
        return True
    if not _engine.cache.get_fsub_status():
        return True

    if isinstance(chat_id_or_wm, int) or (isinstance(chat_id_or_wm, str) and str(chat_id_or_wm).lstrip("-").isdigit()):
        chan = _get_user_watermark(int(chat_id_or_wm))
    elif isinstance(chat_id_or_wm, str) and chat_id_or_wm:
        chan = chat_id_or_wm
    else:
        chan = _get_user_watermark(user_id)

    if not chan or not chan.startswith("@") or len(chan) <= 1:
        return True

    clean_chan = ("@" + chan.lstrip("@")).strip()
    try:
        member = await client.get_chat_member(clean_chan, user_id)
        if member and member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED):
            return True
    except Exception as e:
        err_str = str(e).lower()
        if "user_not_participant" in err_str or "participant" in err_str:
            return False
        logger.warning(f"FSUB check error for {user_id} in {clean_chan}: {e}")
        return True
    return False


def get_fsub_lock_content(chat_id_or_wm: Union[int, str, None], first_name: str) -> tuple:
    if isinstance(chat_id_or_wm, int) or (isinstance(chat_id_or_wm, str) and str(chat_id_or_wm).lstrip("-").isdigit()):
        wm = _get_user_watermark(int(chat_id_or_wm))
    elif isinstance(chat_id_or_wm, str) and chat_id_or_wm:
        wm = chat_id_or_wm
    else:
        wm = "@film_indonesia1"
    clean_wm = wm.lstrip("@").strip() or "film_indonesia1"
    channel_url = f"https://t.me/{clean_wm}"
    text = (
        f"🔒 <b>AKSES TERKUNCI!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Halo <b>{first_name}</b>, untuk dapat request film, mencari judul, atau menonton serial di bot ini, kamu <b>wajib bergabung</b> ke channel resmi kami terlebih dahulu:\n\n"
        f"📢 <b>@{clean_wm}</b>\n\n"
        f"<i>Silakan klik tombol di bawah untuk bergabung, lalu tekan tombol <b>🔄 Saya Sudah Gabung</b>:</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📢 Gabung @{clean_wm}", url=channel_url)],
        [InlineKeyboardButton("🔄 Saya Sudah Gabung", callback_data="fsub_retry")]
    ])
    return text, kb


def format_queue_dashboard(pending_posts: list, watermark: str) -> Tuple[str, InlineKeyboardMarkup]:
    now = datetime.datetime.now(WIB)
    now_str = now.strftime("%H:%M WIB")
    wm = watermark or "@film_indonesia1"

    if not pending_posts:
        text = (
            "⏰ <b>ANTREAN JADWAL TAYANG (PRIME-TIME QUEUE)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🕒 <i>Waktu Server:</i> <b>{now_str}</b>\n"
            f"📢 <i>Channel Tujuan:</i> <b>{wm}</b>\n\n"
            "📭 <b>Antrean Kosong!</b> Tidak ada film yang sedang dijadwalkan.\n\n"
            "💡 <b>Cara Menjadwalkan Film:</b>\n"
            "1. Kirim/forward file video film ke bot ini.\n"
            "2. Pada pratinjau film, klik tombol <b>[ ⏰ Jadwal Prime-Time ]</b>.\n"
            "3. Atau aktifkan mode otomatis lewat <code>/autopost schedule</code>.\n\n"
            "<i>Jam tayang otomatis diatur pada jam sibuk: 16:00, 17:00, 18:00 sore & 20:00, 21:00, 22:00 malam WIB!</i>\n\n"
            "🛡️ <i>Jika antrean kosong setelah deploy/update server, Anda dapat memulihkannya langsung dengan tombol di bawah!</i>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🔄 Refresh Antrean", callback_data="sched_refresh"),
                InlineKeyboardButton("🛡️ Pulihkan Antrean", callback_data="sched_recover")
            ]
        ])
        return text, kb

    count = len(pending_posts)
    step_info = "Tiap 30 Menit" if count > 6 else "Tiap 1 Jam"
    lines = [
        "⏰ <b>ANTREAN JADWAL TAYANG (PRIME-TIME QUEUE)</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📊 <i>Total Film dalam Antrean:</i> <b>{count} Film</b> ({step_info})",
        f"🕒 <i>Waktu Server Saat Ini:</i> <b>{now_str}</b>",
        f"📢 <i>Channel Target:</i> <b>{wm}</b>\n",
        "📋 <b>Daftar Lengkap Antrean Tayang:</b>"
    ]

    display_posts = pending_posts[:25]
    for idx, item in enumerate(display_posts, 1):
        sched_dt = datetime.datetime.fromtimestamp(item["scheduled_timestamp"], WIB)
        if sched_dt.date() == now.date():
            time_label = sched_dt.strftime("Hari ini, %H:%M WIB")
        elif sched_dt.date() == (now + datetime.timedelta(days=1)).date():
            time_label = sched_dt.strftime("Besok, %H:%M WIB")
        else:
            time_label = sched_dt.strftime("%d %b, %H:%M WIB")

        title = html.escape(item.get("title") or "Film")
        lines.append(f"<b>#{idx}.</b> 🕒 <code>[{time_label}]</code> 🎬 <b>{title}</b>")

    if len(pending_posts) > 25:
        lines.append(f"\n<i>...dan {len(pending_posts) - 25} film lainnya dalam antrean.</i>")

    lines.append("\n<i>✨ Setiap film yang selesai diterbitkan otomatis akan langsung hilang dari antrean ini secara real-time!</i>")

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📢 Posting Jadwal ke Channel", callback_data="sched_post_schedule"),
            InlineKeyboardButton("🔄 Refresh Antrean", callback_data="sched_refresh")
        ],
        [
            InlineKeyboardButton("⚡ Terbitkan Semua Sekarang", callback_data="sched_flush_all"),
            InlineKeyboardButton("🗑 Kosongkan Antrean", callback_data="sched_clear_all")
        ],
        [
            InlineKeyboardButton("🛡️ Pulihkan / Sinkron Antrean", callback_data="sched_recover")
        ]
    ])
    return "\n".join(lines), kb


def format_schedule_announcement(pending_posts: list, watermark: str, bot_username: str = "") -> Tuple[str, InlineKeyboardMarkup]:
    now = datetime.datetime.now(WIB)
    clean_wm = (watermark or "@film_indonesia1").lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}"

    lines = [
        "🗓️ <b>JADWAL TAYANG FILM HARI INI</b> 🍿",
        f"📢 Channel: <b>@{clean_wm}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "Halo Sobat Film! Berikut adalah daftar film yang akan tayang di channel kami sesuai jadwal prime-time:\n"
    ]

    display_posts = pending_posts[:15]
    for idx, item in enumerate(display_posts, 1):
        sched_dt = datetime.datetime.fromtimestamp(item["scheduled_timestamp"], WIB)
        if sched_dt.date() == now.date():
            day_tag = "Hari ini"
        elif sched_dt.date() == (now + datetime.timedelta(days=1)).date():
            day_tag = "Besok"
        else:
            day_tag = sched_dt.strftime("%d %b")

        time_str = sched_dt.strftime("%H:%M WIB")
        meta = item.get("metadata") or {}
        raw_title = item.get("title") or meta.get("title") or "Film"
        title = html.escape(raw_title)
        year = meta.get("year")
        year_str = f" ({year})" if year else ""
        genre = meta.get("genre")
        genre_str = f" | 🎭 <i>{html.escape(str(genre))}</i>" if genre and str(genre).strip() not in ("-", "None", "") else ""
        rating = meta.get("rating")
        rating_str = f" | ⭐ <b>{html.escape(str(rating))}</b>" if rating and str(rating).strip() not in ("-", "None", "") else ""

        lines.append(f"⏰ <b>{time_str}</b> ({day_tag})")
        lines.append(f"🎬 <b>{title}{year_str}</b>{genre_str}{rating_str}")
        lines.append("")

    if len(pending_posts) > 15:
        lines.append(f"<i>...dan {len(pending_posts) - 15} film seru lainnya yang siap tayang!</i>\n")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("🔔 <i>Nyalakan notifikasi channel agar langsung dapat menonton saat film rilis!</i>")

    btn_req_url = f"https://t.me/{bot_username}?start=request" if bot_username else channel_url
    btn_req = InlineKeyboardButton("💬 Request Judul Lain", url=btn_req_url)
    btn_req.style = "danger"
    btn_pin = InlineKeyboardButton("📌 Pinned Katalog A-Z", url=channel_url)
    btn_pin.style = "primary"
    kb = InlineKeyboardMarkup([[btn_req, btn_pin]])
    return "\n".join(lines), kb


async def sync_queue_backup_to_owner(client: Client):
    """Backs up the pending scheduled queue to Tuan Darfin's private chat so it survives Render redeploys."""
    owner_id = 1166479771
    try:
        pending = _engine.cache.get_pending_scheduled_posts()
        old_msg_id = _engine.cache.get_setting("last_queue_backup_msg_id", "")

        if not pending:
            if old_msg_id and old_msg_id.isdigit():
                try:
                    await client.delete_messages(owner_id, int(old_msg_id))
                except Exception:
                    pass
                _engine.cache.set_setting("last_queue_backup_msg_id", "")
            return

        json_data = _engine.cache.export_scheduled_posts_json()
        with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tf:
            tf.write(json_data)
            temp_path = tf.name

        if old_msg_id and old_msg_id.isdigit():
            try:
                await client.delete_messages(owner_id, int(old_msg_id))
            except Exception:
                pass

        sent = await client.send_document(
            chat_id=owner_id,
            document=temp_path,
            file_name="antrean_backup.json",
            caption=(
                f"🛡️ <b>[CLOUD BACKUP ANTREAN TAYANG]</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📊 <b>Total Antrean:</b> {len(pending)} film dijadwalkan\n"
                f"💡 <i>File ini otomatis diperbarui agar antrean TIDAK PERNAH HILANG meski Render deploy ulang atau restart.</i>"
            ),
            parse_mode=ParseMode.HTML,
            disable_notification=True
        )
        if sent:
            _engine.cache.set_setting("last_queue_backup_msg_id", str(sent.id))
        try:
            os.remove(temp_path)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"Error syncing queue backup to owner: {e}")


async def recover_queue_from_chat(client: Client, chat_id: int) -> int:
    """Scans recent messages in chat to reconstruct queue if both database and backup file were missing."""
    try:
        pending = _engine.cache.get_pending_scheduled_posts()
        existing_titles = {p["title"].lower().strip() for p in pending if p.get("title")}
        existing_vids = {p["video_file_id"] for p in pending if p.get("video_file_id")}

        wm = _get_user_watermark(chat_id)
        clean_wm = (wm or "").lstrip("@").strip().lower()

        candidates = []
        seen_vids = set(existing_vids)
        seen_titles = set(existing_titles)

        async for m in client.get_chat_history(chat_id, limit=100):
            if m.video and m.caption:
                has_sched_btn = False
                if m.reply_markup and getattr(m.reply_markup, "inline_keyboard", None):
                    for row in m.reply_markup.inline_keyboard:
                        for btn in row:
                            if btn.callback_data and ("sched:" in btn.callback_data or "post:" in btn.callback_data):
                                has_sched_btn = True
                                break

                # Check if this message is a film preview
                if has_sched_btn or "<b>" in m.caption or "Sinopsis" in m.caption or "Rating" in m.caption:
                    vid_id = m.video.file_id
                    if vid_id in seen_vids:
                        continue

                    parsed_meta = _engine.extract_metadata(m.caption, "")
                    title = parsed_meta.get("title")
                    if not title:
                        clean_cap = re.sub(r"<[^>]+>", "", m.caption).strip()
                        title = clean_cap.splitlines()[0].strip() if clean_cap else (m.video.file_name or "Film")

                    title_clean = title.lower().strip()
                    if title_clean in seen_titles:
                        continue

                    # If already live in channel catalog, skip re-queue
                    if clean_wm and _engine.cache.check_duplicate_movie(clean_wm, title):
                        continue

                    seen_vids.add(vid_id)
                    seen_titles.add(title_clean)
                    candidates.append((m, vid_id, title, parsed_meta))

        if not candidates:
            return 0

        # Reverse so older messages are scheduled earlier
        candidates.reverse()
        recovered_count = 0
        for m, vid_id, title, parsed_meta in candidates:
            _engine.cache.add_scheduled_post(
                chat_id=chat_id,
                video_file_id=vid_id,
                caption_text=m.caption,
                metadata=parsed_meta,
                watermark=wm,
                title=title
            )
            recovered_count += 1

        if recovered_count > 0:
            await sync_queue_backup_to_owner(client)
            ensure_scheduler_worker(client)

        return recovered_count
    except Exception as e:
        logger.debug(f"recover_queue_from_chat skipped: {e}")
        return 0


async def restore_queue_from_telegram_if_needed(client: Client, force: bool = False):
    """Restores pending scheduled posts from Telegram cloud backup or chat history if local database is empty after restart."""
    try:
        # If Supabase cloud sync is active, queue is already hydrated cleanly on startup
        if hasattr(_engine.cache, "cloud") and _engine.cache.cloud.is_enabled:
            return 0

        pending = _engine.cache.get_pending_scheduled_posts()
        if pending and not force:
            return 0

        owner_id = 1166479771
        imported = 0
        try:
            async for m in client.get_chat_history(owner_id, limit=60):
                if m.document and m.document.file_name == "antrean_backup.json":
                    temp_file = await m.download()
                    try:
                        with open(temp_file, "r", encoding="utf-8") as f:
                            content = f.read()
                        imported = _engine.cache.import_scheduled_posts_json(content)
                        if imported > 0:
                            logger.info(f"Successfully restored {imported} scheduled posts from Telegram cloud backup JSON!")
                            break
                    finally:
                        try:
                            os.remove(temp_file)
                        except Exception:
                            pass
        except Exception as che:
            logger.debug(f"Chat history backup lookup skipped (bots cannot read private chats): {che}")

        # If backup file didn't exist yet, fall back to scanning chat history for unposted video previews
        if imported == 0:
            try:
                imported = await recover_queue_from_chat(client, owner_id)
                if imported > 0:
                    logger.info(f"Successfully recovered {imported} scheduled posts from owner chat history scan!")
            except Exception as rce:
                logger.debug(f"Recover queue from chat skipped: {rce}")

        if imported > 0:
            try:
                await client.send_message(
                    chat_id=owner_id,
                    text=(
                        f"🔄 <b>[PEMULIHAN ANTREAN OTOMATIS]</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━\n"
                        f"Bot baru saja menyala / deploy ulang di Render.\n"
                        f"✅ Sebanyak <b>{imported} film</b> dalam antrean jadwal tayang berhasil dipulihkan otomatis dari riwayat Telegram!\n\n"
                        f"<i>Ketik /queue untuk melihat daftar antrean aktif.</i>"
                    ),
                    parse_mode=ParseMode.HTML
                )
            except Exception:
                pass
            return imported
    except Exception as e:
        logger.warning(f"Error restoring queue from telegram: {e}")
    return 0


async def scheduler_worker(client: Client):
    """Background worker that periodically checks and publishes scheduled prime-time posts."""
    logger.info("Prime-time scheduler background worker started.")
    try:
        await restore_queue_from_telegram_if_needed(client)
    except Exception as re:
        logger.warning(f"Could not restore queue on startup: {re}")

    while True:
        try:
            # P1 FIX: bersihkan file temp >24 jam tiap putaran (cegah /tmp penuh di Render free).
            # Tidak menyentuh banner/poster aktif — hanya file yatim.
            try:
                _now = time.time()
                _tmp_root = tempfile.gettempdir()
                for _name in os.listdir(_tmp_root):
                    if not _name.startswith("tmp"):
                        continue
                    _p = os.path.join(_tmp_root, _name)
                    try:
                        if os.path.isfile(_p) and (_now - os.path.getmtime(_p)) > 86400:
                            os.remove(_p)
                    except Exception:
                        pass
            except Exception:
                pass
            now_ts = int(time.time())
            # DIGEST MINGGUAN: Senin 19:00-19:59 WIB, sekali per minggu per channel.
            try:
                now_wib = datetime.datetime.now(WIB)
                if now_wib.weekday() == 0 and now_wib.hour == 19:
                    owner_chat = _engine.cache.get_setting("owner_user_id", "")
                    wm_set = _engine.cache.get_setting(f"watermark_{owner_chat}", CHANNEL_WATERMARK) if owner_chat else CHANNEL_WATERMARK
                    digest_wm = (wm_set or "").lstrip("@").strip().lower()
                    if digest_wm and _engine.cache.get_setting(f"digest_enabled_{digest_wm}", "on") == "on":
                        this_week = now_wib.strftime("%G-W%V")
                        last_key = f"digest_last_{digest_wm}"
                        if _engine.cache.get_setting(last_key, "") != this_week:
                            if await publish_weekly_digest(client, int(owner_chat or 0), digest_wm):
                                _engine.cache.set_setting(last_key, this_week)
                                logger.info(f"Digest mingguan terkirim ke @{digest_wm} ({this_week})")
            except Exception as dge:
                logger.debug(f"Weekly digest check skipped: {dge}")
            due_posts = _engine.cache.get_due_scheduled_posts(now_ts)
            for item in due_posts:
                try:
                    logger.info(f"Publishing scheduled post: {item['title']} to {item['watermark']}")
                    await publish_video_to_channel(
                        client=client,
                        chat_id=item["chat_id"],
                        video_file_id=item["video_file_id"],
                        caption_text=item["caption_text"],
                        metadata=item["metadata"],
                        watermark=item["watermark"],
                        update_pin=True
                    )
                    _engine.cache.mark_scheduled_post_done(item["id"])
                    asyncio.create_task(sync_queue_backup_to_owner(client))
                    try:
                        clean_t = datetime.datetime.fromtimestamp(item["scheduled_timestamp"], WIB).strftime("%H:%M")
                        await client.send_message(
                            chat_id=item["chat_id"],
                            text=(
                                f"⏰ <b>[JADWAL TAYANG TEPAT WAKTU]</b>\n"
                                f"━━━━━━━━━━━━━━━━━━━━\n"
                                f"🎬 <b>{item['title']}</b> telah berhasil diterbitkan otomatis ke channel {item['watermark']} pada pukul <b>{clean_t} WIB</b>!\n\n"
                                f"<i>Sisa antrean dapat dicek lewat /queue</i>"
                            ),
                            parse_mode=ParseMode.HTML
                        )
                    except Exception:
                        pass
                except Exception as pe:
                    logger.error(f"Error publishing scheduled post {item['id']}: {pe}")
                await asyncio.sleep(2.0)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in scheduler_worker: {e}")
        await asyncio.sleep(25)


def ensure_scheduler_worker(client: Client):
    global _scheduler_worker_task
    if _scheduler_worker_task is None or _scheduler_worker_task.done():
        _scheduler_worker_task = asyncio.create_task(scheduler_worker(client))



def _build_bot_api_reply_markup(reply_markup, is_channel: bool = False):
    """Formats Pyrogram InlineKeyboardMarkup into Bot API JSON payload with native button styles (primary, success, danger)."""
    # --- P0 FIX BLOCK (tidak mengubah tampilan, hanya ketahanan) ---
    # _CHANNEL_POST_LOCK: throttle min 3.0s per channel cegah FloodWait burst.
    # _safe_channel_caption: cegah MESSAGE_TOO_LONG (1024 char) hanya saat overflow.
    # _record_rich_outcome: counter rich vs fallback agar tahu jalur mana yang jalan.
    # --- END P0 FIX BLOCK ---
    if not reply_markup or not hasattr(reply_markup, "inline_keyboard"):
        return None
    kb = []
    for row in reply_markup.inline_keyboard:
        r = []
        for btn in row:
            b = {"text": btn.text}
            if getattr(btn, "url", None):
                b["url"] = btn.url
            elif getattr(btn, "callback_data", None):
                b["callback_data"] = btn.callback_data
            elif getattr(btn, "switch_inline_query_current_chat", None) is not None:
                if is_channel:
                    bot_uname = _engine.cache.get_setting("bot_username", "filmindbot")
                    b["url"] = f"https://t.me/{bot_uname}?start=cari"
                else:
                    b["switch_inline_query_current_chat"] = btn.switch_inline_query_current_chat
            elif getattr(btn, "switch_inline_query", None) is not None:
                b["switch_inline_query"] = btn.switch_inline_query
            elif getattr(btn, "web_app", None):
                b["web_app"] = {"url": btn.web_app.url}

            # Check explicit style or auto-detect based on text
            style = getattr(btn, "style", None)
            if not style:
                text_lower = (btn.text or "").lower()
                if "brosur" in text_lower or "sinopsis" in text_lower or "katalog" in text_lower or "eps" in text_lower or "memory" in text_lower or "cache" in text_lower or "bersihkan" in text_lower:
                    style = "primary"
                elif "trailer" in text_lower or "gabung" in text_lower or "join" in text_lower or "bagikan" in text_lower or "share" in text_lower or "cari" in text_lower or "list" in text_lower:
                    style = "success"
                elif "request" in text_lower or "tonton" in text_lower:
                    style = "danger"

            if style in ("primary", "success", "danger"):
                b["style"] = style

            r.append(b)
        kb.append(r)
    return {"inline_keyboard": kb}


async def _apply_channel_post_styling(chat_id: Union[int, str], message_id: int, reply_markup=None):
    """Applies Telegram Bot API native button colors (primary blue, success green, danger red)."""
    if not BOT_TOKEN or not reply_markup:
        return

    is_channel = str(chat_id).startswith("@") or (isinstance(chat_id, int) and chat_id < -1000000000000) or (isinstance(chat_id, str) and chat_id.startswith("-100"))
    formatted_kb = _build_bot_api_reply_markup(reply_markup, is_channel=is_channel)
    if not formatted_kb:
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageReplyMarkup"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "reply_markup": formatted_kb
    }

    def _sync_call():
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        await asyncio.to_thread(_sync_call)
    except Exception as e:
        logger.debug(f"Bot API styled reply markup error: {e}")


async def _apply_expandable_caption(chat_id: Union[int, str], message_id: int, caption: str, reply_markup=None):
    """Enforce native Telegram expandable blockquote via Bot API HTTP endpoint with button styling."""
    if not BOT_TOKEN or not caption or "<blockquote expandable>" not in caption:
        return

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption"
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "caption": caption,
        "parse_mode": "HTML"
    }

    if reply_markup:
        is_channel = str(chat_id).startswith("@") or (isinstance(chat_id, int) and chat_id < -1000000000000) or (isinstance(chat_id, str) and chat_id.startswith("-100"))
        formatted_kb = _build_bot_api_reply_markup(reply_markup, is_channel=is_channel)
        if formatted_kb:
            payload["reply_markup"] = formatted_kb

    def _sync_call():
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=3.5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        await asyncio.to_thread(_sync_call)
    except Exception as e:
        logger.debug(f"Bot API expandable caption sync error: {e}")


# ==========================================================================
# P0 STABILITY HELPERS (tidak mengubah tampilan artikel sama sekali)
# - Throttle per-channel cegah FloodWait burst
# - Caption guard cegah MESSAGE_TOO_LONG hanya saat overflow >1024
# - Counter rich vs fallback agar ketahuan jalur mana yang jalan
# ==========================================================================
_CHANNEL_POST_LOCK: asyncio.Lock = None  # lazy init agar aman di import-time
_LAST_CHANNEL_POST_TS: dict = {}


def _get_channel_lock() -> asyncio.Lock:
    global _CHANNEL_POST_LOCK
    if _CHANNEL_POST_LOCK is None:
        try:
            _CHANNEL_POST_LOCK = asyncio.Lock()
        except RuntimeError:
            # Dipanggil di luar event loop (import) — buat dummy object
            return None
    return _CHANNEL_POST_LOCK


async def _throttle_channel_post(channel: str, min_interval: float = 3.0):
    """P0-4 FIX: pastikan max ~1 post / 3 detik per channel (anti FloodWait).

    Tidak mengubah isi/tampilan — hanya jeda.
    """
    global _LAST_CHANNEL_POST_TS
    key = (channel or "").strip().lower()
    if not key:
        return
    lock = _get_channel_lock()
    try:
        if lock is not None:
            async with lock:
                now = time.monotonic()
                last = _LAST_CHANNEL_POST_TS.get(key, 0.0)
                wait_s = min_interval - (now - last)
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                _LAST_CHANNEL_POST_TS[key] = time.monotonic()
        else:
            now = time.monotonic()
            last = _LAST_CHANNEL_POST_TS.get(key, 0.0)
            if now - last < min_interval:
                await asyncio.sleep(min_interval - (now - last))
            _LAST_CHANNEL_POST_TS[key] = time.monotonic()
    except Exception:
        pass


def _safe_channel_caption(caption_text: str, meta: dict, watermark: str) -> str:
    """P1 FIX: cegah gagal publish saat caption >1024 char (limit sendVideo).

    Perilaku normal (<1024) dikembalikan 100% utuh — tampilan tidak berubah.
    Hanya saat overflow, pakai caption ringkas yang aman (judul+genre+channel).
    """
    try:
        if caption_text and len(caption_text) <= 1024:
            return caption_text
    except Exception:
        return caption_text or ""
    try:
        t = html.escape(str((meta or {}).get("title") or "Film"))
        y = f" ({(meta or {}).get('year')})" if (meta or {}).get("year") else ""
        g = f"\n🎭 <i>{html.escape(str((meta or {}).get('genre')))}</i>" if (meta or {}).get("genre") else ""
        return f"🎬 <b>{t.upper()}{y}</b>{g}\n🍿 <b>Channel:</b> {html.escape(watermark or '')}"
    except Exception:
        return (caption_text or "")[:1000]


def _record_rich_outcome(success: bool):
    """P0-1 FIX: catat rasio rich vs fallback ke settings (monitoring).

    Tidak mengubah payload/tampilan — hanya counter agar di /status
    ketahuan apakah sendRichMessage benar jalan atau selalu fallback.
    """
    try:
        key = "rich_post_ok_count" if success else "rich_post_fallback_count"
        cur = _engine.cache.get_setting(key, "0")
        _engine.cache.set_setting(key, str(int(cur or 0) + 1))
    except Exception:
        pass


CHANNEL_REACTION_EMOJIS: List[str] = [
    "🔥", "👍", "❤️", "🎉", "👏", "⚡", "😍", "🤩", "💯", "🥰", "👌", "😎"
]


async def _send_random_channel_reaction(
    client: Optional[Client],
    chat_id: Union[int, str],
    message_id: int,
    emoji: Optional[str] = None
) -> bool:
    """Sends a random reaction emoji to a newly published channel post."""
    clean_chat_id = (
        chat_id
        if (isinstance(chat_id, int) or str(chat_id).startswith("-100"))
        else ("@" + str(chat_id).lstrip("@"))
    )

    # Allow brief propagation buffer for newly sent message to settle on Telegram DCs
    await asyncio.sleep(0.8)

    # Prioritize requested emoji if specified, otherwise shuffle candidates
    if emoji:
        candidates = [emoji] + [e for e in CHANNEL_REACTION_EMOJIS if e != emoji]
    else:
        candidates = random.sample(CHANNEL_REACTION_EMOJIS, len(CHANNEL_REACTION_EMOJIS))

    # 1. Try native Telegram Bot API setMessageReaction
    if BOT_TOKEN:
        url = f"https://api.telegram.org/bot{BOT_TOKEN}/setMessageReaction"

        for cand_emoji in candidates:
            payload = {
                "chat_id": clean_chat_id,
                "message_id": int(message_id),
                "reaction": [{"type": "emoji", "emoji": cand_emoji}]
            }

            def _sync_react(curr_payload=payload):
                req = urllib.request.Request(
                    url,
                    data=json.dumps(curr_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"}
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                    return bool(data.get("ok"))

            try:
                ok = await asyncio.to_thread(_sync_react)
                if ok:
                    logger.info(f"Bot API reaction {cand_emoji} set on {clean_chat_id}:{message_id}")
                    return True
            except urllib.error.HTTPError as he:
                body = he.read().decode("utf-8", errors="ignore")
                if "REACTION_INVALID" in body:
                    logger.warning(f"Bot API reaction {cand_emoji} invalid for {clean_chat_id}, trying next...")
                    continue
                logger.warning(f"Bot API setMessageReaction HTTP {he.code} on {clean_chat_id}:{message_id}: {body}")
                break
            except Exception as e:
                logger.warning(f"Bot API reaction error ({e}), trying Pyrogram fallback...")
                break

    # 2. Fallback to Pyrogram client.send_reaction
    if client and hasattr(client, "send_reaction"):
        for cand_emoji in candidates:
            try:
                await client.send_reaction(
                    chat_id=clean_chat_id,
                    message_id=int(message_id),
                    emoji=cand_emoji
                )
                logger.info(f"Pyrogram reaction {cand_emoji} set on {clean_chat_id}:{message_id}")
                return True
            except Exception as pe:
                err_text = str(pe)
                if "REACTION_INVALID" in err_text or "ReactionInvalid" in err_text:
                    logger.warning(f"Pyrogram reaction {cand_emoji} invalid for {clean_chat_id}, trying next...")
                    continue
                logger.warning(f"Pyrogram send_reaction failed: {pe}")
                break

    return False


def _get_user_watermark(chat_id: int) -> str:
    return _engine.cache.get_setting(f"watermark_{chat_id}", CHANNEL_WATERMARK)


def _get_user_divider(chat_id: int) -> str:
    return _engine.cache.get_setting(f"divider_{chat_id}", "default")


def normalize_telegram_link(val: str) -> str:
    val = val.strip()
    if val.lower() == "off":
        return "off"
    if val.lower() == "default":
        return DEFAULT_REQUEST_LINK

    m = re.match(r"^(?:https?://)?([a-zA-Z0-9_]+)\.t\.me(?:\?(.*))?$", val, re.I)
    if m:
        bot_name = m.group(1)
        query = f"?{m.group(2)}" if m.group(2) else ""
        return f"https://t.me/{bot_name}{query}"

    m2 = re.match(r"^(?:https?://)?t\.me/(.+)$", val, re.I)
    if m2:
        return f"https://t.me/{m2.group(1)}"

    if val.startswith("@"):
        return f"https://t.me/{val.lstrip('@')}"

    if not (val.startswith("http://") or val.startswith("https://")):
        return f"https://{val}"

    return val


def _get_user_request_link(chat_id: int, bot_username: Optional[str] = None) -> str:
    link = _engine.cache.get_setting(f"request_link_{chat_id}", "")
    if link and link.lower() not in ("default", "bot", "auto"):
        return link
    link = _engine.cache.get_setting("global_request_link", "")
    if link and link.lower() not in ("default", "bot", "auto"):
        return link
    b_uname = bot_username or (app.me.username if getattr(app, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
    if b_uname:
        return f"https://t.me/{b_uname}?start=request"
    if DEFAULT_REQUEST_LINK and "AnoMessBot" not in DEFAULT_REQUEST_LINK:
        return DEFAULT_REQUEST_LINK
    return "https://t.me"


async def _send_channel_divider(client: Client, chat_id: int, channel_id: str):
    divider = _get_user_divider(chat_id)
    if not divider or divider.lower() == "off":
        return

    try:
        sticker_target = divider
        if divider == "default":
            cached_fid = _engine.cache.get_setting("custom_divider_fid", "")
            if cached_fid:
                sticker_target = cached_fid
            else:
                asset_path = os.path.join(os.path.dirname(__file__), "assets", "divider_sticker.webp")
                if os.path.exists(asset_path):
                    sticker_target = asset_path
                else:
                    sticker_target = "CAACAgQAAxUAAWrFHuZw3PQKz0c--t8Vyxk1eNziAAKeOAACMY1GAAE6x0wralVnuR4E"

        sent_stk = await client.send_sticker(chat_id=channel_id, sticker=sticker_target)
        if divider == "default" and getattr(sent_stk, "sticker", None):
            _engine.cache.set_setting("custom_divider_fid", sent_stk.sticker.file_id)
    except Exception as e:
        logger.warning(f"Gagal mengirim stiker pemisah: {e}")


def format_size(bytes_val: int) -> str:
    if not bytes_val or bytes_val <= 0:
        return ""
    if bytes_val >= 1024**3:
        return f"{bytes_val / (1024**3):.2f} GB"
    return f"{bytes_val / (1024**2):.1f} MB"


def format_duration(seconds: int) -> str:
    if not seconds or seconds <= 0:
        return ""
    h = seconds // 3600
    m = (seconds % 3600) // 60
    if h > 0:
        return f"{h}j {m}m" if m > 0 else f"{h}j"
    return f"{m}m"


def extract_filename(media, msg: Message) -> str:
    name = getattr(media, "file_name", "") or ""
    if not name or name == "film.mp4":
        if msg.caption:
            lines = [l.strip() for l in msg.caption.split("\n") if l.strip()]
            for line in lines:
                if re.search(r"\.(mp4|mkv|avi|webm)\b", line, re.I) or re.search(r"\b(19\d\d|20\d\d)\b", line):
                    name = line
                    break
            if not name and lines:
                name = lines[0]
    return name or "Film"


def build_channel_post_keyboard(
    watermark: str,
    title: str,
    year: Optional[int] = None,
    trailer_url: Optional[str] = None,
    instant_view_url: Optional[str] = None,
    request_link: Optional[str] = None,
    series_nav_row: Optional[List[InlineKeyboardButton]] = None
) -> InlineKeyboardMarkup:
    """Builds the 4 distinct colored channel buttons matching the post layout:
    Row 1:
      - 📢 Gabung @channel (Success Green)
      - 🎬 Tonton Trailer (Danger Red)
    Row 2:
      - 💬 Request Film (Danger Red)
      - 🔄 Bagikan Film (Success Green)
    """
    clean_wm = (watermark or "").lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}" if clean_wm else "https://t.me"

    title_display = f"{title} ({year})" if year else title
    share_text = f"Nonton film {title_display} di {watermark}!"
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(channel_url)}&text={urllib.parse.quote(share_text)}"

    if not trailer_url:
        trailer_query = f"Trailer {title}" + (f" {year}" if year else "")
        trailer_url = f"https://www.youtube.com/results?search_query={urllib.parse.quote(trailer_query)}"

    req_url = request_link if (request_link and request_link.lower() != "off") else channel_url

    # Row 1: 📢 Gabung @channel (Green / Success) + 🎬 Tonton Trailer (Red / Danger)
    btn_join = InlineKeyboardButton(f"📢 Gabung {watermark}", url=channel_url)
    btn_join.style = "success"

    btn_trailer = InlineKeyboardButton("🎬 Tonton Trailer", url=trailer_url)
    btn_trailer.style = "danger"

    # Row 2: 💬 Request Film (Red / Danger) + 🔄 Bagikan Film (Green / Success)
    btn_req = InlineKeyboardButton("💬 Request Film", url=req_url)
    btn_req.style = "danger"

    btn_share = InlineKeyboardButton("🔄 Bagikan Film", url=share_url)
    btn_share.style = "success"

    # Row 3: 🧹 Bersihkan Memory Setelah Nonton (Blue / Primary)
    btn_clear_cache = InlineKeyboardButton("🧹 Bersihkan Memory Setelah Nonton", url="tg://settings/data/storage/clear-cache")
    btn_clear_cache.style = "primary"

    rows = []
    if series_nav_row:
        rows.append(series_nav_row)
    rows.append([btn_join, btn_trailer])
    rows.append([btn_req, btn_share])
    rows.append([btn_clear_cache])

    return InlineKeyboardMarkup(rows)


def _video_variants_cache_key(title: str, year: Optional[Any]) -> str:
    clean_t = re.sub(r"[^\w\s]", "", str(title or "")).strip().lower()
    return f"video_variants_{clean_t}_{year}" if year else f"video_variants_{clean_t}"


def _load_video_variants(title: str, year: Optional[Any]) -> List[Dict[str, str]]:
    raw = _engine.cache.get_setting(_video_variants_cache_key(title, year), "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except Exception:
        return []
    out: List[Dict[str, str]] = []
    if not isinstance(data, list):
        return out
    for item in data:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("file_id") or "").strip()
        quality = str(item.get("quality") or "Original").strip()
        if fid:
            out.append({"quality": quality, "file_id": fid})
    return out


def _save_video_variants(title: str, year: Optional[Any], variants: List[Dict[str, str]]) -> None:
    if not variants:
        _engine.cache.set_setting(_video_variants_cache_key(title, year), "")
        return
    _engine.cache.set_setting(
        _video_variants_cache_key(title, year),
        json.dumps(variants, ensure_ascii=False)
    )


def _upsert_video_variant(
    variants: List[Dict[str, str]],
    file_id: str,
    quality: str
) -> List[Dict[str, str]]:
    fid = str(file_id or "").strip()
    out = [
        v for v in variants
        if str(v.get("file_id") or "").strip() != fid
    ]
    out.append({"quality": str(quality or "Original").strip(), "file_id": fid})
    out.sort(key=lambda v: _quality_rank(v.get("quality")), reverse=True)
    return out


def _detect_quality(text: str, fallback: str = "") -> str:
    low = str(text or "").lower()
    if not low.strip():
        return fallback
    m = re.search(r"\b(2160p|1440p|1080p|720p|576p|480p|360p|4k|uhd|fullhd|full hd|fhd|hd|sd)\b", low)
    if not m:
        return fallback
    token = m.group(1)
    if token in ("4k", "uhd"):
        return "2160p"
    if token in ("fullhd", "full hd", "fhd"):
        return "1080p"
    if token == "hd":
        return "720p"
    if token == "sd":
        return "480p"
    return token


def _is_matching_banner_session(session: Optional[Dict[str, Any]], job: Optional[Dict[str, Any]]) -> bool:
    """Check if an active banner session belongs to the current film job."""
    if not session or not job:
        return False
    s_meta = session.get("metadata") or {}
    j_meta = job.get("metadata") or {}
    s_title = str(s_meta.get("title") or session.get("query") or "").strip().lower()
    j_title = str(j_meta.get("title") or job.get("filename") or "").strip().lower()
    if not s_title or not j_title:
        return False
    clean_s = re.sub(r"[^\w\s]", "", s_title).strip()
    clean_j = re.sub(r"[^\w\s]", "", j_title).strip()
    if not clean_s or not clean_j:
        return False
    if clean_s != clean_j:
        return False
    s_year = str(s_meta.get("year") or "").strip()
    j_year = str(j_meta.get("year") or "").strip()
    if s_year and j_year and s_year != j_year:
        return False
    return True


def get_caption_kb(message_id: int, watermark: str):
    btn_post = InlineKeyboardButton("🚀 Posting ke Channel", callback_data=f"post_banner:{message_id}")
    btn_post.style = "primary"

    btn_prev = InlineKeyboardButton("👁️ Preview", callback_data=f"banner:{message_id}")
    btn_fix = InlineKeyboardButton("🖼️ Perbaiki Poster", callback_data=f"fixbanner:{message_id}")
    btn_quality = InlineKeyboardButton("➕ Tambah Kualitas Video", callback_data=f"addquality:{message_id}")

    return InlineKeyboardMarkup([
        [btn_post],
        [btn_prev, btn_fix],
        [btn_quality]
    ])


def get_banner_action_kb(chat_id_or_msg_id: int):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Perbaiki / Ganti Poster", callback_data=f"fixbanner:{chat_id_or_msg_id}"),
            InlineKeyboardButton("🗑️ Tutup", callback_data=f"closebanner:{chat_id_or_msg_id}")
        ]
    ])


def get_banner_fix_menu_kb(chat_id_or_msg_id: int):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔍 Cari Ulang Judul / Tahun", callback_data=f"fixb_search:{chat_id_or_msg_id}")
        ],
        [
            InlineKeyboardButton("🖼️ Upload Foto Sendiri", callback_data=f"fixb_photo:{chat_id_or_msg_id}")
        ],
        [
            InlineKeyboardButton("🔙 Batal", callback_data=f"fixb_cancel:{chat_id_or_msg_id}")
        ]
    ])



BOT_COMMANDS_LIST = [
    BotCommand("start", "Panduan lengkap & status bot"),
    BotCommand("status", "Buka dashboard status bot"),
    BotCommand("request", "Kirim permintaan judul film"),
    BotCommand("mood", "Rekomendasi film sesuai mood / genre"),
    BotCommand("acak", "Pilih film acak (bingung mau nonton apa)"),
    BotCommand("top10", "Posting Top 10 film rating tertinggi"),
    BotCommand("digest", "Atur digest Top 10 mingguan otomatis"),
    BotCommand("cari", "Cari film di database channel"),
    BotCommand("queue", "Antrean & jadwal tayang prime-time"),
    BotCommand("postjadwal", "Posting jadwal film hari ini ke channel"),
    BotCommand("recoverqueue", "Pulihkan antrean jika restart/terhapus"),
    BotCommand("fsub", "Atur force-subscribe (wajib join)"),
    BotCommand("channels", "Kelola & ganti channel aktif"),
    BotCommand("usechannel", "Pilih channel aktif cepat"),
    BotCommand("requests", "Daftar permintaan film member"),
    BotCommand("editpost", "Edit caption & tombol post channel"),
    BotCommand("setvault", "Atur brankas channel backup"),
    BotCommand("autopost", "Atur mode posting (Otomatis/Manual/Jadwal)"),
    BotCommand("stats", "Statistik & analitik koleksi film"),
    BotCommand("healthcheck", "Audit link mati & post terhapus"),
    BotCommand("rekomendasi", "Posting rekomendasi film ke channel"),
    BotCommand("sethighlight", "Atur rekomendasi harian otomatis"),
    BotCommand("retarget", "Update tombol post lama massal"),
    BotCommand("synckatalog", "Scan channel & update Pinned Catalog"),
    BotCommand("homepage", "Kelola pinned visual homepage channel"),
    BotCommand("bersihkatalog", "Bersihkan link mati & update katalog aktif"),
    BotCommand("hapusfilm", "Hapus film dari katalog channel"),
    BotCommand("backup", "Ekspor backup database JSON"),
    BotCommand("restorechannel", "Restore/migrasi film ke channel baru"),
    BotCommand("setwatermark", "Atur channel tujuan (@namachannel)"),
    BotCommand("setrequest", "Atur link tombol Request Film"),
    BotCommand("setdivider", "Atur stiker pemisah film"),
    BotCommand("setsynopsis", "Aktif/matikan sinopsis otomatis"),
    BotCommand("settmdb", "Hubungkan TMDb API (Poster HD & Sinopsis)"),
    BotCommand("autojoin", "Aktif/matikan auto approve join"),
    BotCommand("addadmin", "Tambah admin baru ke bot"),
    BotCommand("deladmin", "Hapus admin dari bot"),
    BotCommand("admins", "Daftar admin bot yang aktif"),
    BotCommand("protect", "Aktif/matikan proteksi konten (Anti-Forward/Save)"),
    BotCommand("banner", "Buat gambar banner promosi sinematik film"),
    BotCommand("setbanner", "Atur banner otomatis terbit (on/off)"),
    BotCommand("broadcast", "Kirim pengumuman ke seluruh member bot"),
    BotCommand("pingsupabase", "Cek koneksi & keepalive anti-jeda Supabase")
]


def get_admin_request_panel(chat_id_or_user_id: int, user_id: int, first_name: str, username: str):
    owner = is_owner(user_id, username)
    title = "👑 <b>SALAM HORMAT, TUAN DARFIN! (Creator & Absolute Owner Bot)</b>" if owner else f"👑 <b>SALAM HORMAT, ADMINISTRATOR ({first_name})!</b>"
    uname_label = f"@{username}" if username else f"ID: {user_id}"
    role = f"Pemilik & Penguasa Absolut Bot ({uname_label})" if owner else "Administrator Resmi Channel"
    wm = _get_user_watermark(chat_id_or_user_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
    prompt_text = (
        f"{title}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Sistem mengenali Anda sebagai <b>{role}</b>.\n\n"
        f"Anda sedang membuka akses dari tombol <b>[ 💬 Request Film ]</b> channel @{clean_wm}.\n\n"
        f"👇 <b>Silakan pilih tindakan yang ingin Anda lakukan:</b>\n"
        f"• <b>📋 Kelola Permintaan Member:</b> Cek film apa saja yang di-request member (/requests)\n"
        f"• <b>⏰ Antrean Tayang Prime-Time:</b> Cek antrean jadwal tayang sore & malam (/queue)\n"
        f"• <b>🎬 Input Film Sendiri:</b> Ketik judul film untuk langsung diproses / dijadwalkan\n"
        f"• <b>⚙️ Buka Dashboard Lengkap:</b> Buka seluruh panel pengaturan bot"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📋 Cek Request Member", callback_data="adm_view_requests"),
            InlineKeyboardButton("⏰ Cek Antrean Tayang", callback_data="sched_refresh")
        ],
        [
            InlineKeyboardButton("🎬 Input Judul Film", callback_data="adm_input_movie"),
            InlineKeyboardButton("⚙️ Dashboard Penuh", callback_data="adm_dashboard")
        ]
    ])
    return prompt_text, kb


def build_admin_dashboard_parts(chat_id: int, user_id: int, first_name: str, username: str) -> List[str]:
    wm = _get_user_watermark(chat_id)
    divider = _get_user_divider(chat_id)
    req_link = _get_user_request_link(chat_id)
    syn_val = _engine.cache.get_setting(f"synopsis_{chat_id}", "on")
    autojoin_val = _engine.cache.get_setting("global_autojoin", "on")
    autopost_val = _engine.cache.get_setting(f"autopost_{chat_id}", "off")
    protect_val = _engine.cache.get_protect_content(chat_id)
    user_count = _engine.cache.get_bot_users_count()

    clean_wm = (wm or "").lstrip("@").strip().lower()
    hl_val = _engine.cache.get_setting(f"highlight_{clean_wm}", "off") if clean_wm else "off"
    curr_vault = _engine.cache.get_vault_channel(chat_id, VAULT_CHANNEL)

    div_status = "Logo Custom Film Indonesia" if divider == "default" else ("Mati (Off)" if divider == "off" else "Stiker Pilihan Anda")
    req_status = f"<code>{html.escape(req_link)}</code>" if req_link and req_link != "off" else ("Mati (Off)" if req_link == "off" else "<i>Belum diatur</i>")
    syn_status = "Aktif (On)" if syn_val != "off" else "Mati (Off)"
    tmdb_key = _engine.tmdb_service.get_api_key()
    tmdb_status = "🟢 Terhubung (TMDb)" if tmdb_key else "⚪ Belum Terhubung (OMDB/IMDb)"
    autojoin_status = "Aktif (On)" if autojoin_val != "off" else "Mati (Off)"
    if autopost_val == "schedule":
        autopost_status = "⏰ Jadwal Prime-Time (16-18 & 20-22 WIB)"
    elif autopost_val == "on":
        autopost_status = "⚡ Otomatis Instan (Langsung Terbit)"
    else:
        autopost_status = "✋ Manual (Pratinjau Dulu)"
    protect_status = "🛡️ Aktif (On)" if protect_val else "🔓 Mati (Off)"
    hl_status = "Aktif (On)" if hl_val == "on" else "Mati (Off)"
    vault_status = f"<code>{html.escape(curr_vault)}</code>" if curr_vault else "<i>Belum diatur (Off)</i>"
    fsub_val = _engine.cache.get_fsub_status()
    fsub_status = "🔒 Wajib Join Channel" if fsub_val else "🔓 Bebas Akses"
    sched_posts = _engine.cache.get_pending_scheduled_posts()
    sched_status = f"{len(sched_posts)} Film Dijadwalkan" if sched_posts else "Kosong"

    safe_first = html.escape(first_name or "Sobat Film")
    safe_user = html.escape(username or "")

    if is_owner(user_id, username):
        uname_label = f"@{safe_user}" if safe_user else f"ID: {user_id}"
        header_text = (
            "👑 <b>DASHBOARD TUAN DARFIN (CREATOR & ABSOLUTE OWNER)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"Salam hormat, <b>Tuan Darfin</b> ({uname_label})! Anda adalah <b>Pemilik Absolut</b> bot ini. Seluruh sistem bot dan channel berada di bawah kendali penuh Anda.\n\n"
        )
    else:
        header_text = (
            "🎬 <b>FILM CLEANER & PUBLISHER BOT (ADMIN DASHBOARD)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"Selamat datang, <b>{safe_first}</b>! Bot ini otomatis membersihkan watermark lama, mengekstrak rating & genre resmi, merapikan sinopsis lipat, mendeteksi duplikat, dan menerbitkan film langsung ke channel Telegram Anda.\n\n"
        )

    part1 = header_text + (
        "📌 <b>DAFTAR PERINTAH (COMMANDS):</b>\n\n"
        "🚀 <b>PENGATURAN & UPLOAD CHANNEL:</b>\n"
        "• <code>/autopost</code>\n"
        "  Atur mode terbit: Jadwal Prime-Time / Otomatis Instan / Manual.\n"
        f"  <i>Status saat ini:</i> <b>{autopost_status}</b>\n\n"
        "• <code>/queue</code> atau <code>/jadwal</code>\n"
        "  Live dashboard antrean jadwal tayang prime-time.\n"
        f"  <i>Status antrean:</i> <b>{sched_status}</b>\n\n"
        "• <code>/postjadwal</code>\n"
        "  Posting pengumuman jadwal film hari ini langsung ke channel.\n\n"
        "• <code>/recoverqueue</code> atau <code>/pulihkanantrean</code>\n"
        "  Pulihkan antrean film otomatis dari cloud backup atau riwayat video chat.\n\n"
        "• <code>/fsub on / off</code>\n"
        "  Kunci bot wajib join channel sebelum request/cari film.\n"
        f"  <i>Status FSUB:</i> <b>{fsub_status}</b>\n\n"
        "• <code>/protect on / off</code>\n"
        "  Proteksi konten video channel (Telegram Anti-Forward & Anti-Download).\n"
        f"  <i>Status proteksi:</i> <b>{protect_status}</b>\n\n"
        f"• <code>/channels</code> & <code>/usechannel @channel</code>\n"
        f"  Kelola & ganti target channel aktif dengan cepat.\n"
        f"  <i>Channel aktif saat ini:</i> <b>{wm}</b>\n\n"
        f"• <code>/setvault @channel_vault</code>\n"
        f"  Atur channel private cadangan (Secret Vault) untuk auto-mirror arsip video.\n"
        f"  <i>Vault aktif:</i> {vault_status}\n\n"
        "• <code>/setwatermark @namachannel</code>\n"
        "  Mengatur channel tujuan posting dan promosi watermark.\n\n"
        "• <code>/setrequest https://t.me/linkanda</code>\n"
        "  Mengatur link tujuan tombol <b>[ 💬 Request Film ]</b> di channel (ketik <code>/setrequest off</code> untuk mematikan).\n"
        f"  <i>Link request:</i> {req_status}\n\n"
        "• <code>/setdivider</code>\n"
        "  Mengatur stiker pemisah antar film di channel (reply stiker apa saja dengan /setdivider, atau <code>default</code> / <code>off</code>).\n"
        f"  <i>Stiker aktif:</i> <b>{div_status}</b>\n\n"
        "• <code>/setsynopsis on / off</code>\n"
        "  Mengatur sinopsis lipat otomatis dari Wikipedia Indonesia.\n"
        f"  <i>Status sinopsis:</i> <b>{syn_status}</b>\n\n"
        "• <code>/settmdb &lt;api_key&gt;</code>\n"
        "  Hubungkan The Movie Database (TMDb) untuk poster HD, backdrop, sinopsis resmi & trailer.\n"
        f"  <i>Status TMDb:</i> <b>{tmdb_status}</b>"
    )

    part2 = (
        "📌 <b>BUKU PANDUAN PERINTAH LENGKAP:</b>\n\n"
        "📚 <b>PENCARIAN & KATALOG PINNED:</b>\n"
        "• <code>/cari &lt;judul film&gt;</code>\n"
        "  Cari film di katalog channel dengan link tonton langsung.\n"
        "  ▫️ <i>Mode Inline:</i> Ketik <code>@bot &lt;judul&gt;</code> di chat mana pun!\n\n"
        "• <code>/synckatalog</code>\n"
        "  Scan channel, bersihkan duplikat, dan update Pinned Catalog A-Z + Telegra.ph.\n\n"
        "• <code>/bersihkatalog</code>\n"
        "  Verifikasi postingan aktif & hapus seluruh film yang telah dihapus dari channel.\n\n"
        "🛡️ <b>PEMELIHARAAN & DISASTER RECOVERY:</b>\n"
        "• <code>/editpost &lt;link_post&gt; [judul baru]</code>\n"
        "  Edit caption, rating, sinopsis, atau tombol postingan lama di channel tanpa upload ulang.\n\n"
        "• <code>/stats</code>\n"
        "  Statistik analitik: Total film, sebaran genre, era tahun, dan resolusi.\n\n"
        "• <code>/healthcheck</code>\n"
        "  Audit link mati: Bersihkan postingan yang terhapus/takedown dari katalog.\n\n"
        "• <code>/pingsupabase</code>\n"
        "  Keepalive Supabase Cloud anti-jeda 7 hari (auto-ping tiap 24 jam).\n\n"
        "• <code>/retarget</code>\n"
        "  Update tombol massal pada semua postingan lama channel tanpa re-upload.\n\n"
        "• <code>/backup</code>\n"
        "  Ekspor file JSON cadangan lengkap dengan file_id (bot juga auto-update tiap ada film baru & auto-hapus file lama).\n\n"
        "• <code>/restorechannel @channel_baru</code>\n"
        "  Restore / migrasi semua film ke channel baru dengan jeda anti-spam 3.5s (reply file <code>katalog_backup.json</code>).\n\n"
        "✨ <b>ENGAGEMENT & REQUEST MEMBER:</b>\n"
        f"• <code>/broadcast &lt;pesan&gt;</code> (atau reply media)\n"
        f"  Kirim pesan siaran pengumuman ke seluruh member bot ({user_count} member terdaftar).\n\n"
        "• <code>/request &lt;judul&gt;</code>\n"
        "  Kirim permintaan film. Bot otomatis kasih link jika sudah ada, atau catat dan kirim notifikasi DM saat film tayang!\n\n"
        "• <code>/requests</code>\n"
        "  Lihat daftar film yang paling banyak diminta oleh member.\n\n"
        "• <code>/rekomendasi</code>\n"
        "  Posting rekomendasi 1 film pilihan acak berating tinggi ke channel.\n\n"
        "• <code>/sethighlight on / off</code>\n"
        "  Aktifkan / matikan posting rekomendasi film harian otomatis.\n"
        f"  <i>Status rekomendasi harian:</i> <b>{hl_status}</b>\n\n"
        "• <code>/autojoin on / off</code>\n"
        "  Otomatis setujui member yang minta join ke channel private.\n"
        f"  <i>Status auto-join:</i> <b>{autojoin_status}</b>\n\n"
        "👑 <b>MANAJEMEN ADMINISTRATOR & PENGGUNA:</b>\n"
        "• <code>/users</code>\n"
        "  Lihat daftar seluruh orang yang pernah interaksi/start bot berpaginasi.\n\n"
        "• <code>/block &lt;user_id&gt; [alasan]</code> & <code>/unblock &lt;user_id&gt;</code>\n"
        "  Blokir atau buka blokir akses pengguna ke bot.\n\n"
        "• <code>/addadmin</code> & <code>/deladmin</code> & <code>/admins</code>\n"
        "  Kelola hak akses administrator bot.\n\n"
        "⚡ <b>FITUR UTAMA:</b>\n"
        "• 📺 <b>Auto-Navigation Serial / Drakor</b>: Tombol [◀️ Eps N-1] [📑 List] [Eps N+1 ▶️] dua arah otomatis.\n"
        "• 🛡️ <b>Content Protection</b>: Kunci video dari forward & download dengan proteksi resmi Telegram.\n"
        "• 📢 <b>Member Broadcast</b>: Kirim pengumuman / promosi ke seluruh member bot dengan proteksi anti-flood.\n"
        "• 🛡️ <b>Queue Worker Antrean</b>: Forward 10-20 film diproses berurutan, aman dari Render OOM RAM 512MB.\n"
        "• 🔒 <b>Admin Security Lock</b>: Akses posting & pengaturan terkunci aman hanya untuk admin.\n"
        "• 🛡️ <b>Secret Vault</b>: Arsip otomatis video ke channel private cadangan (anti-banned Telegram).\n"
        "• 💌 <b>Auto-DM Request</b>: Otomatis kirim pesan pribadi ke pemesan saat film sudah tayang.\n"
        "• ✏️ <b>In-Place Post Editor</b>: Koreksi metadata postingan channel seketika tanpa re-upload.\n"
        "• 🔀 <b>Multi-Channel Switcher</b>: Beralih target channel dalam 1 klik tombol.\n"
        "• ⚠️ <b>Deteksi Duplikat</b>: Mencegah upload ganda & menahan auto-post jika film sudah ada.\n"
        "• 💾 <b>Disaster Recovery</b>: Auto-backup cloud file_id untuk pemulihan instan ke channel baru.\n\n"
        "💡 <b>CARA PENGGUNAAN:</b>\n"
        "1. Kirim atau forward file video film ke bot ini.\n"
        "2. Bot otomatis memproses antrean dan merapikan caption.\n"
        "3. Tekan tombol <b>🚀 Posting ke Channel</b> (atau gunakan /autopost on untuk otomatis terbit)!"
    )

    final_parts = []
    for p in [part1, part2]:
        if len(p) <= 3900:
            final_parts.append(p)
        else:
            sub_parts = []
            curr = []
            curr_len = 0
            for block in p.split("\n\n"):
                if curr_len + len(block) + 2 > 3900:
                    sub_parts.append("\n\n".join(curr))
                    curr = [block]
                    curr_len = len(block)
                else:
                    curr.append(block)
                    curr_len += len(block) + 2
            if curr:
                sub_parts.append("\n\n".join(curr))
            final_parts.extend(sub_parts)
    return final_parts


def build_admin_dashboard_text(chat_id: int, user_id: int, first_name: str, username: str) -> str:
    """Returns the full dashboard text joined by double newlines."""
    parts = build_admin_dashboard_parts(chat_id, user_id, first_name, username)
    return "\n\n".join(parts)


async def send_admin_dashboard(client: Client, target, chat_id: int, user_id: int, first_name: str, username: str):
    """Safely sends the full administrative dashboard split into parts under 4000 characters
    so Telegram never rejects it with MESSAGE_TOO_LONG.
    """
    parts = build_admin_dashboard_parts(chat_id, user_id, first_name, username)
    clean_wm = (_get_user_watermark(chat_id) or "@film_indonesia1").lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}"

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⏰ Cek Antrean Tayang", callback_data="sched_refresh"),
            InlineKeyboardButton("📋 Kelola Request Member", callback_data="adm_view_requests")
        ],
        [
            InlineKeyboardButton("🎬 Input Judul Film", callback_data="adm_input_movie"),
            InlineKeyboardButton("👥 Kelola Pengguna", callback_data="adm_users:1")
        ],
        [
            InlineKeyboardButton("🔄 Refresh Dashboard", callback_data="adm_dashboard"),
            InlineKeyboardButton(f"📢 Buka @{clean_wm}", url=channel_url)
        ],
        [
            InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat="")
        ]
    ])

    for i, part in enumerate(parts):
        reply_markup = kb if i == len(parts) - 1 else None
        if hasattr(target, "reply_text"):
            await target.reply_text(part, parse_mode=ParseMode.HTML, reply_markup=reply_markup, disable_web_page_preview=True)
        else:
            await client.send_message(chat_id, part, parse_mode=ParseMode.HTML, reply_markup=reply_markup, disable_web_page_preview=True)


@app.on_message(group=-1)
async def _global_user_activity_and_antispam_guard(client: Client, message: Message):
    """Global message middleware: records user activity, enforces anti-spam and bans."""
    if not message.from_user:
        return
    if message.outgoing or message.from_user.is_bot or message.from_user.is_self:
        return
    bot_token_id = int(BOT_TOKEN.split(":")[0]) if (BOT_TOKEN and ":" in BOT_TOKEN) else None
    if bot_token_id and message.from_user.id == bot_token_id:
        return

    user_id = message.from_user.id
    username = message.from_user.username or ""
    first_name = message.from_user.first_name or ""

    is_blocked, alert = _check_antispam_and_banned(user_id, username, first_name)
    if is_blocked:
        # Cooldown for sending ban alert so bot doesn't spam back
        now = time.time()
        last_sent = _user_last_ban_notice.get(user_id, 0)
        if now - last_sent > 10.0 and alert:
            _user_last_ban_notice[user_id] = now
            try:
                await message.reply_text(alert, parse_mode=ParseMode.HTML)
            except Exception:
                pass
        message.stop_propagation()


@app.on_callback_query(group=-1)
async def _global_callback_user_guard(client: Client, query: CallbackQuery):
    """Global callback middleware: blocks banned users from clicking bot buttons."""
    if not query.from_user:
        return

    user_id = query.from_user.id
    username = query.from_user.username or ""

    if is_owner(user_id, username):
        return

    is_banned, ban_reason, _ = _engine.cache.is_user_banned(user_id)
    if is_banned:
        try:
            await query.answer("⛔ Akses Anda ke bot ini telah diblokir.", show_alert=True)
        except Exception:
            pass
        query.stop_propagation()


@app.on_message(filters.command("start"))
async def start_cmd(client: Client, msg: Message):
    ensure_scheduler_worker(client)
    try:
        await client.set_bot_commands(BOT_COMMANDS_LIST)
    except Exception:
        pass

    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    first_name = msg.from_user.first_name if msg.from_user else "Sobat Film"
    username = msg.from_user.username if msg.from_user else ""

    # Register bot user for broadcast/member list
    _engine.cache.register_bot_user(user_id, username, first_name)

    # Cache bot username if available
    if getattr(client, "me", None) and client.me.username:
        _engine.cache.set_setting("bot_username", client.me.username)

    # Force-Subscribe check for non-admin members
    if not is_admin(user_id, username):
        is_sub = await check_fsub_member(client, user_id, msg.chat.id, username)
        if not is_sub:
            text, kb = get_fsub_lock_content(msg.chat.id, first_name)
            await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

    # 1. Deep link: /start request (redirected from channel [ 💬 Request Film ] button)
    if len(msg.command) > 1 and msg.command[1].strip().lower() in ("request", "req"):
        wm = _get_user_watermark(msg.chat.id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()

        if is_admin(user_id, username):
            prompt_text, kb = get_admin_request_panel(msg.chat.id, user_id, first_name, username)
            await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        _user_states[user_id] = "waiting_movie_request"
        prompt_text = (
            f"🎬 <b>Mau Nonton Film Apa, {first_name}?</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Silakan <b>ketik langsung judul film</b> yang ingin kamu request, lalu kirim ke chat ini.\n\n"
            f"<i>Contoh:</i>\n"
            f"• <code>Mencuri Raden Saleh</code>\n"
            f"• <code>Agak Laen</code>\n"
            f"• <code>Pengabdi Setan 2</code>\n\n"
            f"💡 <i>Judul film yang kamu kirim akan langsung dicatat ke antrean admin dan kamu akan mendapat notifikasi lewat DM saat film sudah tayang!</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Batal", callback_data="cancel_movie_request")]
        ])
        await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    # 2. Deep link: /start series_<slug> (redirected from channel [ 📑 List Episode ] button)
    if len(msg.command) > 1 and msg.command[1].startswith("series_"):
        slug = msg.command[1][7:].strip()
        search_query = slug.replace("_", " ").strip()
        wm = _get_user_watermark(msg.chat.id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
        channel_url = f"https://t.me/{clean_wm}"

        episodes_map = _engine.cache.get_series_episodes(clean_wm, search_query)
        if not episodes_map:
            results = _engine.cache.search_catalog(search_query, limit=15)
            if results:
                lines = [
                    f"📺 <b>Daftar Tayangan: {search_query.title()}</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"Berikut postingan terkait di channel @{clean_wm}:\n"
                ]
                btns = []
                for item in results:
                    t = item.get("title") or search_query
                    mid = item.get("message_id")
                    if mid:
                        lines.append(f"• 🎬 <b>{t}</b> 👉 <a href=\"https://t.me/{clean_wm}/{mid}\">Tonton Sekarang</a>")
                        btns.append([InlineKeyboardButton(f"🎬 {t[:30]}", url=f"https://t.me/{clean_wm}/{mid}")])
                btns.append([InlineKeyboardButton(f"📢 Buka Channel @{clean_wm}", url=channel_url)])
                await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup(btns[:8]))
                return
            else:
                await msg.reply_text(
                    f"⚠️ <b>Belum ada episode tersimpan untuk:</b> {search_query.title()}\n\n"
                    f"Silakan cek langsung di channel kami @{clean_wm}.",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(f"📢 Buka Channel", url=channel_url)]])
                )
                return

        sorted_eps = sorted(episodes_map.keys())
        lines = [
            f"📺 <b>Daftar Episode: {search_query.title()}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Total tersedia: <b>{len(sorted_eps)} episode</b> di @{clean_wm}\n"
            f"Pilih episode untuk langsung menonton:\n"
        ]
        grid_btns = []
        row = []
        for ep in sorted_eps:
            mid = episodes_map[ep]
            lines.append(f"• <b>Episode {ep:02d}:</b> 👉 <a href=\"https://t.me/{clean_wm}/{mid}\">Tonton di Channel</a>")
            row.append(InlineKeyboardButton(f"🎬 Eps {ep}", url=f"https://t.me/{clean_wm}/{mid}"))
            if len(row) == 3:
                grid_btns.append(row)
                row = []
        if row:
            grid_btns.append(row)

        grid_btns.append([InlineKeyboardButton(f"📢 Buka Channel @{clean_wm}", url=channel_url)])
        await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=InlineKeyboardMarkup(grid_btns))
        return

    # ================= 1. OWNER / TUAN DARFIN VIEW =================
    if is_owner(user_id, username):
        wm = _get_user_watermark(msg.chat.id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
        channel_url = f"https://t.me/{clean_wm}"
        user_count = _engine.cache.get_bot_users_count()
        sched_posts = _engine.cache.get_pending_scheduled_posts()
        sched_count = len(sched_posts) if sched_posts else 0
        pending_reqs = _engine.cache.get_pending_requests(clean_wm.lower(), limit=100)
        req_count = len(pending_reqs) if pending_reqs else 0
        protect_val = _engine.cache.get_protect_content(msg.chat.id)
        protect_status = "🛡️ Aktif (On)" if protect_val else "🔓 Mati (Off)"
        autopost_val = _engine.cache.get_setting(f"autopost_{msg.chat.id}", "off")
        if autopost_val == "schedule":
            autopost_disp = "⏰ Prime-Time (16-18 & 20-22 WIB)"
        elif autopost_val == "on":
            autopost_disp = "⚡ Instan (Langsung Terbit)"
        else:
            autopost_disp = "✋ Manual (Pratinjau)"

        uname_label = f"@{username}" if username else f"ID: {user_id}"

        owner_text = (
            f"👑 <b>SALAM HORMAT & TAAT, TUAN DARFIN!</b> 🙇‍♂️\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Hamba (Bot Pengelola & Pembersih Film) siap melayani dan menjalankan segala titah Anda, <b>Sang Pencipta & Pemilik Absolut</b> ({uname_label})!\n\n"
            f"📊 <b>Laporan Operasional Bot & Channel:</b>\n"
            f"• 📢 <b>Channel Aktif:</b> @{clean_wm}\n"
            f"• 👥 <b>Total Pengguna Bot:</b> <code>{user_count}</code> member\n"
            f"• ⏰ <b>Antrean Tayang:</b> <code>{sched_count}</code> film siap rilis\n"
            f"• 📋 <b>Permintaan Member:</b> <code>{req_count}</code> request menanti\n"
            f"• 🛡️ <b>Proteksi Konten:</b> {protect_status}\n"
            f"• ⚡ <b>Mode Posting:</b> {autopost_disp}\n\n"
            f"👇 <i>Silakan pilih menu kendali di bawah ini:</i>"
        )
        owner_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⚙️ Dashboard Penuh", callback_data="adm_dashboard"),
                InlineKeyboardButton("⏰ Antrean Tayang", callback_data="sched_refresh")
            ],
            [
                InlineKeyboardButton("📋 Kelola Request Member", callback_data="adm_view_requests"),
                InlineKeyboardButton("🎬 Input Judul Film", callback_data="adm_input_movie")
            ],
            [
                InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat=""),
                InlineKeyboardButton(f"📢 Buka @{clean_wm}", url=channel_url)
            ]
        ])
        await msg.reply_text(owner_text, parse_mode=ParseMode.HTML, reply_markup=owner_kb)
        return

    # ================= 2. ADMIN VIEW =================
    if is_admin(user_id, username):
        wm = _get_user_watermark(msg.chat.id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
        channel_url = f"https://t.me/{clean_wm}"
        sched_posts = _engine.cache.get_pending_scheduled_posts()
        sched_count = len(sched_posts) if sched_posts else 0
        pending_reqs = _engine.cache.get_pending_requests(clean_wm.lower(), limit=100)
        req_count = len(pending_reqs) if pending_reqs else 0
        protect_val = _engine.cache.get_protect_content(msg.chat.id)
        protect_status = "🛡️ Aktif (On)" if protect_val else "🔓 Mati (Off)"

        admin_text = (
            f"👑 <b>SELAMAT BERTUGAS, ADMINISTRATOR ({first_name})!</b> 🫡\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Sistem mengenali Anda sebagai <b>Administrator Resmi Channel</b> @{clean_wm}.\n\n"
            f"📊 <b>Status Operasional Channel:</b>\n"
            f"• 📢 <b>Channel:</b> @{clean_wm}\n"
            f"• ⏰ <b>Antrean Tayang:</b> <code>{sched_count}</code> film dijadwalkan\n"
            f"• 📋 <b>Request Member:</b> <code>{req_count}</code> request masuk\n"
            f"• 🛡️ <b>Proteksi Konten:</b> {protect_status}\n\n"
            f"👇 <i>Silakan pilih menu navigasi di bawah ini untuk mengelola bot & channel:</i>"
        )
        admin_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("⚙️ Dashboard Admin", callback_data="adm_dashboard"),
                InlineKeyboardButton("⏰ Cek Antrean", callback_data="sched_refresh")
            ],
            [
                InlineKeyboardButton("📋 Cek Request Member", callback_data="adm_view_requests"),
                InlineKeyboardButton("🎬 Input Judul Film", callback_data="adm_input_movie")
            ],
            [
                InlineKeyboardButton(f"📢 Buka Channel @{clean_wm}", url=channel_url)
            ]
        ])
        await msg.reply_text(admin_text, parse_mode=ParseMode.HTML, reply_markup=admin_kb)
        return

    # ================= 3. REGULAR MEMBER VIEW =================
    wm = _get_user_watermark(msg.chat.id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}"
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "") or "bot"

    member_text = (
        f"👋 <b>Halo, {first_name}!</b>\n\n"
        f"Selamat datang di Bot Resmi <b>@{clean_wm}</b> 🎬🍿\n\n"
        f"🔍 <b>Mau nonton film apa hari ini?</b>\n"
        f"• <b>Request Film:</b> Cukup tekan tombol <b>💬 Request Film</b> di bawah lalu ketik judul film.\n"
        f"• <b>Pencarian Cepat:</b> Ketik <code>@{bot_uname} [judul film]</code> di chat mana pun!\n"
        f"• <b>Pencarian Teks:</b> Ketik <code>/cari [judul film]</code> untuk mendapatkan link tonton.\n"
        f"• <b>Katalog Lengkap:</b> Buka pinned message di channel kami.\n\n"
        f"<i>Tekan tombol di bawah untuk mencari atau request film:</i>"
    )
    member_kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💬 Request Film", callback_data="btn_start_request"),
            InlineKeyboardButton("🎲 Rekomendasi Mood", callback_data="btn_mood_menu")
        ],
        [InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat="")],
        [InlineKeyboardButton("📌 Buka Katalog Film A-Z", url=channel_url)]
    ])
    await msg.reply_text(member_text, parse_mode=ParseMode.HTML, reply_markup=member_kb)


@app.on_message(filters.command(["help", "dashboard", "status"]))
async def help_dashboard_cmd(client: Client, msg: Message):
    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    first_name = msg.from_user.first_name if msg.from_user else "Sobat Film"
    username = msg.from_user.username if msg.from_user else ""

    if is_admin(user_id, username):
        await send_admin_dashboard(client, msg, msg.chat.id, user_id, first_name, username)
    else:
        wm = _get_user_watermark(msg.chat.id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
        help_text = (
            f"ℹ️ <b>Bantuan & Panduan Bot @{clean_wm}</b>\n\n"
            f"• <b>Request Film:</b> Ketik <code>/request [judul film]</code>\n"
            f"• <b>Cari Link Tonton:</b> Ketik <code>/cari [judul film]</code>\n"
            f"• <b>Katalog Lengkap:</b> Buka pinned message di channel @{clean_wm}."
        )
        await msg.reply_text(help_text, parse_mode=ParseMode.HTML)


@app.on_message(filters.command("setwatermark"))
async def set_watermark_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        curr = _get_user_watermark(msg.chat.id)
        await msg.reply_text(
            f"📌 <b>Watermark Channel Anda:</b> <code>{curr}</code>\n\n"
            "Untuk mengganti ke channel lain, kirim perintah:\n"
            "<code>/setwatermark @namachannelanda</code>",
            parse_mode=ParseMode.HTML
        )
        return

    new_wm = args[1].strip()
    if not new_wm.startswith("@"):
        new_wm = f"@{new_wm}"

    _engine.cache.set_setting(f"watermark_{msg.chat.id}", new_wm)
    _engine.cache.add_user_channel(msg.chat.id, new_wm)
    await msg.reply_text(
        f"✅ <b>Watermark Channel Diperbarui!</b>\n\n"
        f"• Watermark baru: <b>{new_wm}</b>\n"
        f"• Tombol promosi otomatis: <b>https://t.me/{new_wm.lstrip('@')}</b>\n\n"
        f"Semua film berikutnya akan otomatis memakai watermark ini!",
        parse_mode=ParseMode.HTML
    )


async def _homepage_missing_permissions(client: Client, channel_username: str) -> List[str]:
    """Return missing channel permissions for the bot, empty when it can manage the pin."""
    try:
        me = getattr(client, "me", None) or await client.get_me()
        member = await client.get_chat_member(channel_username, me.id)
    except Exception as exc:
        logger.debug(f"Could not check homepage permissions: {exc}")
        return []

    status = getattr(getattr(member, "status", None), "name", str(getattr(member, "status", ""))).lower()
    if "owner" in status or "creator" in status:
        return []
    if "administrator" not in status:
        return ["bot bukan administrator channel"]

    privileges = getattr(member, "privileges", None)
    if not privileges:
        return []
    missing = []
    if not getattr(privileges, "can_post_messages", False):
        missing.append("kirim pesan")
    if not getattr(privileges, "can_edit_messages", False):
        missing.append("edit pesan")
    # In Telegram broadcast channels, pinning is granted via can_edit_messages.
    # The can_pin_messages field in Telegram API is strictly for groups/supergroups and always False in channels.
    can_pin = getattr(privileges, "can_pin_messages", False) or getattr(privileges, "can_edit_messages", False)
    if not can_pin:
        missing.append("pin pesan")
    return missing


def _homepage_status_text(clean_channel: str) -> Tuple[str, InlineKeyboardMarkup]:
    enabled = _engine.cache.get_setting(f"homepage_visual_{clean_channel}", "off").lower() == "on"
    message_id = _engine.cache.get_setting(_homepage_setting_key(clean_channel, "msg"), "") or "-"
    last_error = _engine.cache.get_setting(_homepage_setting_key(clean_channel, "last_error"), "")
    status = "✅ <b>AKTIF</b>" if enabled else "⛔ <b>MATI</b>"
    text = (
        f"🖼️ <b>VISUAL HOMEPAGE</b>\n"
        f"📢 Channel: <code>@{clean_channel}</code>\n"
        f"Status: {status}\n"
        f"Pinned message: <code>{html.escape(message_id)}</code>\n\n"
        f"Preview dulu sebelum aktif. Preview tidak menyentuh channel.\n"
        f"Setelah aktif, setiap publish film akan memperbarui pinned post otomatis."
    )
    if last_error:
        text += f"\n\n⚠️ <b>Error terakhir:</b>\n<code>{html.escape(last_error[:300])}</code>"

    if enabled:
        switch_button = InlineKeyboardButton("⛔ Matikan", callback_data="homepage:off")
    else:
        switch_button = InlineKeyboardButton("✅ Aktifkan", callback_data="homepage:on")
    switch_button.style = "danger" if enabled else "success"
    preview_button = InlineKeyboardButton("👁️ Preview", callback_data="homepage:preview")
    preview_button.style = "primary"
    refresh_button = InlineKeyboardButton("🔄 Refresh", callback_data="homepage:refresh")
    refresh_button.style = "primary"
    return text, InlineKeyboardMarkup([[preview_button, refresh_button], [switch_button]])


@app.on_message(filters.command("homepage"))
async def homepage_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    channel = _get_user_watermark(msg.chat.id)
    clean_channel = (channel or "").lstrip("@").strip().lower()
    if not clean_channel:
        await msg.reply_text("❌ Channel belum diatur. Gunakan /setwatermark dulu.", parse_mode=ParseMode.HTML)
        return

    args = msg.command[1:] if len(msg.command) > 1 else []
    action = args[0].strip().lower() if args else "status"
    bot_username = (
        (getattr(client, "me", None).username if getattr(client, "me", None) else "")
        or _engine.cache.get_setting("bot_username", "")
    )

    if action == "preview":
        await send_homepage_preview(client, msg.chat.id, clean_channel, bot_username)
        return

    if action == "on":
        missing = await _homepage_missing_permissions(client, channel)
        if missing:
            await msg.reply_text(
                "❌ <b>Bot belum punya izin:</b> " + html.escape(", ".join(missing)) +
                "\n\nJadikan bot admin channel dengan izin kirim, edit, dan pin pesan.",
                parse_mode=ParseMode.HTML
            )
            return
        _engine.cache.set_setting(f"homepage_visual_{clean_channel}", "on")
        await update_pinned_catalog(client, channel, chat_id=msg.chat.id)
    elif action == "off":
        _engine.cache.set_setting(f"homepage_visual_{clean_channel}", "off")
        await update_pinned_catalog(client, channel, chat_id=msg.chat.id)
    elif action == "refresh":
        await update_pinned_catalog(client, channel, chat_id=msg.chat.id)

    status_text, status_kb = _homepage_status_text(clean_channel)
    await msg.reply_text(status_text, parse_mode=ParseMode.HTML, reply_markup=status_kb)


@app.on_callback_query(filters.regex(r"^homepage:"))
async def homepage_callback(client: Client, cb: CallbackQuery):
    if not check_admin(cb):
        await cb.answer("Akses ditolak.", show_alert=True)
        return

    action = cb.data.split(":", 1)[1]
    channel = _get_user_watermark(cb.message.chat.id)
    clean_channel = (channel or "").lstrip("@").strip().lower()
    if not clean_channel:
        await cb.answer("Channel belum diatur.", show_alert=True)
        return

    bot_username = (
        (getattr(client, "me", None).username if getattr(client, "me", None) else "")
        or _engine.cache.get_setting("bot_username", "")
    )
    await cb.answer()

    if action == "preview":
        await send_homepage_preview(client, cb.message.chat.id, clean_channel, bot_username)
    elif action == "on":
        missing = await _homepage_missing_permissions(client, channel)
        if missing:
            await cb.message.reply_text(
                "❌ <b>Bot belum punya izin:</b> " + html.escape(", ".join(missing)) +
                "\n\nJadikan bot admin channel dengan izin kirim, edit, dan pin pesan.",
                parse_mode=ParseMode.HTML
            )
        else:
            _engine.cache.set_setting(f"homepage_visual_{clean_channel}", "on")
            await update_pinned_catalog(client, channel, chat_id=cb.message.chat.id)
    elif action == "off":
        _engine.cache.set_setting(f"homepage_visual_{clean_channel}", "off")
        await update_pinned_catalog(client, channel, chat_id=cb.message.chat.id)
    elif action == "refresh":
        await update_pinned_catalog(client, channel, chat_id=cb.message.chat.id)

    status_text, status_kb = _homepage_status_text(clean_channel)
    try:
        await cb.message.edit_text(status_text, parse_mode=ParseMode.HTML, reply_markup=status_kb)
    except Exception:
        await cb.message.reply_text(status_text, parse_mode=ParseMode.HTML, reply_markup=status_kb)


@app.on_message(filters.command("setdivider"))
async def set_divider_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    reply = msg.reply_to_message
    if reply and reply.sticker:
        new_fid = reply.sticker.file_id
        _engine.cache.set_setting(f"divider_{msg.chat.id}", new_fid)
        await msg.reply_text(
            "✅ <b>Stiker Pemisah Berhasil Diubah!</b>\n\n"
            "Stiker yang Anda reply sekarang akan otomatis dikirim sebagai pembatas setiap kali posting ke channel.",
            parse_mode=ParseMode.HTML
        )
        return

    args = msg.text.split(maxsplit=1)
    subcmd = args[1].strip().lower() if len(args) > 1 else ""

    if subcmd == "off":
        _engine.cache.set_setting(f"divider_{msg.chat.id}", "off")
        await msg.reply_text(
            "⏹️ <b>Stiker Pemisah Dimatikan!</b>\n\n"
            "Bot tidak akan mengirim stiker setelah film. Untuk mengaktifkan kembali, ketik <code>/setdivider default</code>.",
            parse_mode=ParseMode.HTML
        )
    elif subcmd == "default":
        _engine.cache.set_setting(f"divider_{msg.chat.id}", "default")
        await msg.reply_text(
            "✅ <b>Stiker Pemisah Di-reset ke Bawaan!</b>\n\n"
            "Menggunakan stiker logo sinema custom Film Indonesia.",
            parse_mode=ParseMode.HTML
        )
    else:
        curr = _get_user_divider(msg.chat.id)
        status_text = "Logo Custom Film Indonesia (Default)" if curr == "default" else ("Mati (Off)" if curr == "off" else "Stiker Kustom Pilihan Anda")
        await msg.reply_text(
            f"🎞️ <b>Pengaturan Stiker Pemisah Channel:</b>\n"
            f"• Status saat ini: <b>{status_text}</b>\n\n"
            f"<b>Cara Ganti Stiker:</b>\n"
            f"1. Kirim stiker apa saja ke chat ini.\n"
            f"2. <b>Reply (balas)</b> stiker tersebut dengan perintah <code>/setdivider</code>.\n\n"
            f"<b>Pilihan Lain:</b>\n"
            f"• <code>/setdivider default</code> (Kembalikan ke logo custom Film Indonesia)\n"
            f"• <code>/setdivider off</code> (Matikan stiker pemisah)",
            parse_mode=ParseMode.HTML
        )


@app.on_message(filters.command("setrequest"))
async def set_request_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        curr = _get_user_request_link(msg.chat.id)
        status_text = f"<code>{curr}</code>" if curr and curr != "off" else ("<i>Mati (Off)</i>" if curr == "off" else "<i>Default (Arahkan ke Bot Langsung)</i>")
        await msg.reply_text(
            f"💬 <b>Pengaturan Link Tombol Request Film:</b>\n"
            f"• Link saat ini: {status_text}\n\n"
            f"<b>Pilihan Pengaturan:</b>\n"
            f"• <code>/setrequest default</code> (Gunakan bot ini: member klik langsung diminta ketik judul film)\n"
            f"• <code>/setrequest https://t.me/linkanda</code> (Gunakan link kustom)\n"
            f"• <code>/setrequest off</code> (Sembunyikan tombol request dari channel)",
            parse_mode=ParseMode.HTML
        )
        return

    raw_val = args[1].strip()
    val = normalize_telegram_link(raw_val)

    if val == "off":
        _engine.cache.set_setting(f"request_link_{msg.chat.id}", "off")
        _engine.cache.set_setting("global_request_link", "off")
        await msg.reply_text("⏹️ <b>Tombol Request Film dinonaktifkan dari channel.</b>", parse_mode=ParseMode.HTML)
        return

    if raw_val.lower() in ("default", "bot", "reset", "auto"):
        _engine.cache.set_setting(f"request_link_{msg.chat.id}", "")
        _engine.cache.set_setting("global_request_link", "")
        b_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
        target = f"https://t.me/{b_uname}?start=request" if b_uname else "Bot Telegram ini"
        await msg.reply_text(
            f"✅ <b>Tombol Request Film Dialihkan ke Bot Ini!</b>\n\n"
            f"Setiap kali tombol <b>[ 💬 Request Film ]</b> ditekan di channel, member akan diarahkan langsung ke bot ({target}) dan diminta mengetik judul film tanpa ribet perintah slash!",
            parse_mode=ParseMode.HTML
        )
        return

    _engine.cache.set_setting(f"request_link_{msg.chat.id}", val)
    _engine.cache.set_setting("global_request_link", val)
    await msg.reply_text(
        f"✅ <b>Link Request Film Berhasil Disimpan!</b>\n\n"
        f"• Link tujuan: <b>{val}</b>\n\n"
        f"Setiap kali Anda menekan <b>🚀 Posting ke Channel</b>, tombol <b>[ 💬 Request Film ]</b> akan otomatis tampil di baris ke-2 dan mengarah ke link ini!",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command("setsynopsis"))
async def set_synopsis_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        curr = _engine.cache.get_setting(f"synopsis_{msg.chat.id}", "on")
        status_text = "Aktif (On)" if curr != "off" else "Mati (Off)"
        await msg.reply_text(
            f"📖 <b>Pengaturan Sinopsis Otomatis:</b>\n"
            f"• Status saat ini: <b>{status_text}</b>\n\n"
            f"<b>Perintah:</b>\n"
            f"• <code>/setsynopsis on</code> (Aktifkan sinopsis lipat Wikipedia Indonesia)\n"
            f"• <code>/setsynopsis off</code> (Matikan fitur sinopsis)",
            parse_mode=ParseMode.HTML
        )
        return

    subcmd = args[1].strip().lower()
    if subcmd == "off":
        _engine.cache.set_setting(f"synopsis_{msg.chat.id}", "off")
        await msg.reply_text("⏹️ <b>Sinopsis lipat otomatis dinonaktifkan.</b>", parse_mode=ParseMode.HTML)
    else:
        _engine.cache.set_setting(f"synopsis_{msg.chat.id}", "on")
        await msg.reply_text("✅ <b>Sinopsis lipat otomatis diaktifkan!</b>", parse_mode=ParseMode.HTML)


# ================= MOVIE REQUEST SYSTEM =================
@app.on_callback_query(filters.regex(r"^(btn_start_request|member_req_info)$"))
async def cb_btn_start_request(client: Client, query: CallbackQuery):
    await query.answer()
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    first_name = query.from_user.first_name if query.from_user else "Sobat Film"
    username = query.from_user.username if query.from_user else ""

    if is_admin(user_id, username):
        prompt_text, kb = get_admin_request_panel(user_id, user_id, first_name, username)
        await query.message.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    is_sub = await check_fsub_member(client, user_id, user_id, username)
    if not is_sub:
        text, kb = get_fsub_lock_content(user_id, first_name)
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    _user_states[user_id] = "waiting_movie_request"
    wm = _get_user_watermark(user_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()

    prompt_text = (
        f"🎬 <b>Mau Nonton Film Apa, {first_name}?</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Silakan <b>ketik langsung judul film</b> yang ingin kamu request, lalu kirimkan ke chat ini.\n\n"
        f"<i>Contoh:</i>\n"
        f"• <code>Mencuri Raden Saleh</code>\n"
        f"• <code>Agak Laen</code>\n"
        f"• <code>Pengabdi Setan 2</code>\n\n"
        f"💡 <i>Judul film yang kamu kirim akan langsung dicatat ke antrean admin dan kamu akan mendapat notifikasi lewat DM saat film sudah tayang!</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("❌ Batal", callback_data="cancel_movie_request")]
    ])
    await query.message.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)


def build_admin_requests_panel(chat_id: int, clean_wm: str):
    clean_chan = (clean_wm or "@film_indonesia1").lstrip("@").strip().lower()
    reqs = _engine.cache.get_pending_requests(clean_chan, limit=25)
    if not reqs:
        text = (
            f"📋 <b>DAFTAR PERMINTAAN FILM MEMBER</b>\n"
            f"📢 Channel: @{clean_chan}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n\n"
            f"<i>Saat ini belum ada permintaan film yang tertunda dari member. Semua beres! 🎉</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🗑️ Bersihkan Riwayat Selesai", callback_data="clear_requests")],
            [InlineKeyboardButton("🔄 Segarkan (Refresh)", callback_data="refresh_requests")],
            [InlineKeyboardButton("🔙 Menu Utama", callback_data="adm_dashboard")]
        ])
        return text, kb

    lines = [
        f"📋 <b>DAFTAR PERMINTAAN FILM MEMBER ({len(reqs)})</b>",
        f"📢 Channel: @{clean_chan}",
        f"━━━━━━━━━━━━━━━━━━━━"
    ]

    kb_rows = []
    for idx, r in enumerate(reqs[:8], 1):
        t = r["title"]
        c = r["count"]
        cnt_str = f"({c}x diminta)" if c > 1 else ""
        req_id = r["ids"][0] if r.get("ids") else 0
        u_list = ", ".join(f"@{u}" for u in r.get("requesters", [])[:2])
        user_info = f" — <i>{u_list}</i>" if u_list else ""
        lines.append(f"{idx}. <b>{html.escape(t)}</b> {cnt_str}{user_info}")

        if req_id:
            short_t = (t[:10] + "..") if len(t) > 10 else t
            kb_rows.append([
                InlineKeyboardButton(f"💬 Jawab #{idx} ({short_t})", callback_data=f"ans_req_menu:{req_id}"),
                InlineKeyboardButton(f"🗑️ Hapus #{idx}", callback_data=f"del_req:{req_id}")
            ])

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("<i>💡 Tekan 'Jawab' untuk mengirim pesan resmi dari Darfin langsung ke pemohon, atau 'Hapus' untuk menghapus permintaan dari antrean.</i>")

    kb_rows.append([
        InlineKeyboardButton("🗑️ Hapus Semua Request", callback_data="clear_req_all_ask"),
        InlineKeyboardButton("🔄 Segarkan", callback_data="refresh_requests")
    ])
    kb_rows.append([
        InlineKeyboardButton("🗑️ Bersihkan Riwayat Selesai", callback_data="clear_requests"),
        InlineKeyboardButton("🔙 Dashboard", callback_data="adm_dashboard")
    ])

    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


@app.on_callback_query(filters.regex(r"^(adm_view_requests|refresh_requests)$"))
async def cb_adm_view_requests(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    username = query.from_user.username if query.from_user else ""
    if not is_admin(user_id, username):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = query.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    text, kb = build_admin_requests_panel(chat_id, clean_wm)
    await query.answer("Memperbarui daftar request...")
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        await query.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^adm_dashboard$"))
async def cb_adm_dashboard(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    username = query.from_user.username if query.from_user else ""
    first_name = query.from_user.first_name if query.from_user else "Sobat Film"
    if not is_admin(user_id, username):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    await query.answer("Membuka Dashboard...")
    chat_id = query.message.chat.id
    try:
        await send_admin_dashboard(client, query.message, chat_id, user_id, first_name, username)
    except Exception as e:
        logger.error(f"Error opening dashboard: {e}")
        await query.message.reply_text(f"❌ <b>Gagal membuka dashboard:</b> <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


@app.on_callback_query(filters.regex(r"^adm_input_movie$"))
async def cb_adm_input_movie(client: Client, query: CallbackQuery):
    await query.answer()
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    username = query.from_user.username if query.from_user else ""
    if not is_admin(user_id, username):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return
    _user_states[user_id] = "waiting_admin_movie_input"
    owner = is_owner(user_id, username)
    greet = "Tuan Darfin" if owner else "Admin"
    await query.message.reply_text(
        f"🎬 <b>Input Film — {greet}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Silakan <b>ketik judul film</b> yang ingin dicek katalognya atau dicari metadatanya:\n\n"
        f"<i>Ketik 'batal' untuk membatalkan.</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="cancel_admin_input")]])
    )


@app.on_callback_query(filters.regex(r"^cancel_admin_input$"))
async def cb_cancel_admin_input(client: Client, query: CallbackQuery):
    await query.answer("Input dibatalkan.")
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    _user_states.pop(user_id, None)
    try:
        await query.message.edit_text("❌ <b>Input judul film dibatalkan.</b>", parse_mode=ParseMode.HTML)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^cancel_movie_request$"))
async def cb_cancel_movie_request(client: Client, query: CallbackQuery):
    await query.answer("Permintaan dibatalkan.")
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    _user_states.pop(user_id, None)
    try:
        await query.message.edit_text(
            "❌ <b>Permintaan film dibatalkan.</b>\n\n"
            "Kamu bisa me-request film kapan saja dengan menekan tombol di bawah:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💬 Request Film", callback_data="btn_start_request")],
                [InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat="")]
            ])
        )
    except Exception:
        pass


async def notify_admins_new_request(
    client: Client,
    req_id: int,
    requester_user_id: int,
    requester_username: str,
    requester_name: str,
    movie_title: str,
    channel_wm: str
):
    """Sends an instant high-priority notification to Tuan Darfin and all admins when a member submits a movie request."""
    try:
        now_str = datetime.datetime.now(WIB).strftime("%d/%m/%Y %H:%M WIB")
        u_display = f"@{requester_username}" if requester_username else f"ID: <code>{requester_user_id}</code>"
        clean_chan = (channel_wm or "@film_indonesia1").lstrip("@").strip().lower()

        text = (
            f"🔔 <b>[PERMINTAAN FILM BARU MASUK]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Salam Tuan Darfin! Ada member yang baru saja me-request judul film:\n\n"
            f"👤 <b>Pemohon:</b> {html.escape(requester_name)} ({u_display})\n"
            f"🎬 <b>Judul Film:</b> <b>{html.escape(movie_title)}</b>\n"
            f"📢 <b>Target Channel:</b> @{clean_chan}\n"
            f"⏰ <b>Waktu:</b> <code>{now_str}</code>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Tekan tombol di bawah untuk langsung memberikan respon resmi ke pemohon atau mengelola request:</i>"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("💬 Jawab Permintaan", callback_data=f"ans_req_menu:{req_id}"),
                InlineKeyboardButton("🗑️ Hapus", callback_data=f"del_req:{req_id}")
            ],
            [
                InlineKeyboardButton("📋 Kelola Semua Request", callback_data="adm_view_requests")
            ]
        ])

        target_ids = set(ADMIN_USER_IDS) | {1166479771} | set(_ABSOLUTE_ADMIN_IDS)
        for admin_id in target_ids:
            try:
                await client.send_message(
                    chat_id=admin_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    disable_web_page_preview=True
                )
            except Exception as se:
                logger.debug(f"Failed to notify admin {admin_id} about new request: {se}")
    except Exception as e:
        logger.error(f"Error in notify_admins_new_request: {e}")


async def send_official_answer_to_requesters(
    client: Client,
    query_or_msg,
    req_id: int,
    movie_title: str,
    channel_wm: str,
    body_text: str,
    label_action: str
):
    """Sends the official response from Darfin directly to all matching requesters and resolves the request."""
    requesters = _engine.cache.answer_movie_requests(req_id, label_action)
    if not requesters:
        req = _engine.cache.get_request_by_id(req_id)
        if req:
            requesters = [req]

    clean_chan = (channel_wm or "film_indonesia1").lstrip("@").strip().lower()
    bot_username = ""
    try:
        bot_me = await client.get_me()
        bot_username = bot_me.username or ""
    except Exception:
        pass

    user_dm_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🍿 Kunjungi Channel @{clean_chan}", url=f"https://t.me/{clean_chan}")],
        [InlineKeyboardButton("💬 Request Judul Lain", url=f"https://t.me/{bot_username}?start=request" if bot_username else f"https://t.me/{clean_chan}")]
    ])

    sent_count = 0
    fail_count = 0
    seen_users = set()

    for r in requesters:
        target_uid = r.get("user_id")
        if not target_uid or target_uid in seen_users:
            continue
        seen_users.add(target_uid)

        dm_text = (
            f"👑 <b>TANGGAPAN RESMI DARI DARFIN</b>\n"
            f"<i>(Absolute Owner & Pencipta @{clean_chan})</i>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Halo Sobat Film! 👋\n\n"
            f"Permintaan film Anda telah ditinjau dan dijawab langsung oleh <b>Darfin</b>, Sang Absolute Owner & Pencipta Bot:\n\n"
            f"🎬 <b>Judul Film:</b> <b>{html.escape(movie_title)}</b>\n"
            f"📢 <b>Target Channel:</b> @{clean_chan}\n\n"
            f"💬 <b>Tanggapan Resmi:</b>\n"
            f"{body_text}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Terima kasih telah setia me-request film! Tetap pantau channel @{clean_chan} untuk update rilis film terbaru setiap hari. 🍿✨</i>"
        )

        try:
            await client.send_message(
                chat_id=target_uid,
                text=dm_text,
                parse_mode=ParseMode.HTML,
                reply_markup=user_dm_kb,
                disable_web_page_preview=True
            )
            sent_count += 1
        except Exception as e:
            logger.debug(f"Failed to DM user {target_uid}: {e}")
            fail_count += 1

    fail_info = f" (gagal DM ke {fail_count} user karena diblokir/privasi)" if fail_count > 0 else ""
    success_msg = (
        f"✅ <b>TANGGAPAN RESMI BERHASIL DIKIRIM!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 <b>Film:</b> <b>{html.escape(movie_title)}</b>\n"
        f"🏷️ <b>Status:</b> {label_action}\n"
        f"📬 <b>Terkirim ke:</b> <b>{sent_count} pemohon</b>{fail_info}\n"
        f"📌 <b>Status Request:</b> Ditandai Selesai & Dihapus dari Antrean Aktif\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Pesan resmi atas nama Tuan Darfin telah berhasil diteruskan ke member.</i>"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📋 Kelola Request Lain", callback_data="adm_view_requests")],
        [InlineKeyboardButton("🔙 Dashboard", callback_data="adm_dashboard")]
    ])

    if hasattr(query_or_msg, "message") and hasattr(query_or_msg.message, "edit_text"):
        try:
            await query_or_msg.message.edit_text(success_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception:
            pass
    if hasattr(query_or_msg, "edit_text"):
        try:
            await query_or_msg.edit_text(success_msg, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception:
            pass
    await query_or_msg.reply_text(success_msg, parse_mode=ParseMode.HTML, reply_markup=kb)


async def execute_movie_request_flow(
    client: Client,
    user_id: int,
    username: str,
    raw_username: str,
    first_name: str,
    query: str,
    clean_wm: str,
    reply_msg: Optional[Message] = None,
    edit_msg: Optional[Message] = None,
    force_submit: bool = False
):
    """Unified handler for movie requests with daily quota enforcement and typo/year correction."""
    is_adm = is_admin(user_id, raw_username)

    # 1. Enforce Daily Quota (10 requests/day/user) - Admins bypass
    if not is_adm:
        allowed, count_today, remaining = _engine.cache.check_user_request_quota(user_id, max_limit=10)
        if not allowed:
            quota_text = (
                f"⚠️ <b>Batas Request Harian Tercapai (10/10)</b>\n\n"
                f"Halo <b>{html.escape(first_name)}</b>, kamu sudah mencapai batas maksimal <b>10 request film</b> untuk hari ini.\n\n"
                f"🔄 <i>Kuota request akan di-reset otomatis setiap pukul <b>00:00 WIB</b>. Terima kasih atas pengertiannya! 🙏🍿</i>"
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🔍 Cari Film yang Sudah Ada", switch_inline_query_current_chat="")],
                [InlineKeyboardButton("💬 Menu Request", callback_data="btn_start_request")]
            ])
            if edit_msg:
                try:
                    await edit_msg.edit_text(quota_text, parse_mode=ParseMode.HTML, reply_markup=kb)
                    return
                except Exception:
                    pass
            if reply_msg:
                await reply_msg.reply_text(quota_text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

    # 2. Smart Catalog Check — redirect user to existing film if found (typo-tolerant)
    clean_query = query.strip()
    if not force_submit:
        existing = _engine.cache.find_existing_movie(clean_query, channel_username=clean_wm)
        if existing:
            ex_title = existing.get("title", clean_query)
            ex_year = f" ({existing['year']})" if existing.get("year") else ""
            ex_mid = existing.get("message_id")
            ex_chan = (existing.get("channel_username") or clean_wm).lstrip("@").strip()
            post_url = f"https://t.me/{ex_chan}/{ex_mid}" if ex_mid else f"https://t.me/{ex_chan}"

            # Determine if match was fuzzy (typo) vs exact
            _, _, req_key = normalize_movie_title_and_year(clean_query)
            _, _, ex_key = normalize_movie_title_and_year(ex_title, existing.get("year"))
            is_typo = req_key != ex_key

            typo_note = f"\n💡 <i>Mungkin maksud kamu: <b>{html.escape(ex_title)}{ex_year}</b></i>\n" if is_typo else ""

            found_text = (
                f"🎬 <b>Film Sudah Ada di Channel!</b>\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"{typo_note}"
                f"Film <b>{html.escape(ex_title)}{ex_year}</b> sudah tersedia di channel @{ex_chan}.\n\n"
                f"👉 <b>Klik tombol di bawah</b> untuk langsung menonton filmnya!\n\n"
                f"<i>Kalau bukan film ini yang kamu cari, tekan 'Tetap Request' untuk mengirim permintaan ke admin.</i>"
            )

            # Store pending data for force-submit
            token = hashlib.md5(f"{user_id}:{clean_query}:{time.time()}".encode()).hexdigest()[:12]
            _pending_smart_requests[token] = {
                "user_id": user_id,
                "username": username,
                "raw_username": raw_username,
                "first_name": first_name,
                "original_query": clean_query,
                "suggested_title": clean_query,
                "clean_wm": clean_wm,
            }

            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"🍿 Tonton {ex_title[:25]}", url=post_url)],
                [InlineKeyboardButton("📝 Tetap Request ke Admin", callback_data=f"force_req:{token}")],
                [InlineKeyboardButton("💬 Request Film Lain", callback_data="btn_start_request")]
            ])

            if edit_msg:
                try:
                    await edit_msg.edit_text(found_text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
                    return
                except Exception:
                    pass
            if reply_msg:
                await reply_msg.reply_text(found_text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
            return

    # 3. Save Request to Database & Enforce Quota
    res = _engine.cache.add_movie_request(user_id, username, clean_query, clean_wm)
    remaining_quota = res.get("remaining", 0)
    count_today = res.get("count_today", 1)

    quota_badge = f"\n📊 <b>Sisa Kuota Hari Ini:</b> <code>{remaining_quota} dari 10 film</code>" if not is_adm else ""

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Request Film Lain", callback_data="btn_start_request")],
        [InlineKeyboardButton("🔍 Cari Film Lain", switch_inline_query_current_chat="")]
    ])

    if res.get("is_new"):
        asyncio.create_task(notify_admins_new_request(
            client=client,
            req_id=res.get("id", 0),
            requester_user_id=user_id,
            requester_username=raw_username,
            requester_name=first_name,
            movie_title=clean_query,
            channel_wm=clean_wm
        ))
        success_text = (
            f"✅ <b>Permintaan Film Berhasil Dicatat!</b>\n\n"
            f"🎬 <b>Judul:</b> {html.escape(clean_query)}\n"
            f"📢 <b>Target Channel:</b> @{clean_wm}{quota_badge}\n\n"
            f"<i>Permintaanmu sudah masuk antrean admin. Begitu film ini diunggah atau ditinjau, bot akan otomatis mengirimkan notifikasi kepadamu lewat DM! 🔔🍿</i>"
        )
    else:
        success_text = (
            f"ℹ️ <b>Permintaan Sudah Terdaftar Sebelumnya:</b>\n\n"
            f"Kamu sudah pernah me-request film <b>{html.escape(clean_query)}</b>.\n"
            f"Permintaanmu masih aktif dan bot akan tetap mengirimkan notifikasi saat film sudah diunggah. Mohon ditunggu ya! 🙏{quota_badge}"
        )

    if edit_msg:
        try:
            await edit_msg.edit_text(success_text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return
        except Exception:
            pass
    if reply_msg:
        await reply_msg.reply_text(success_text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^smart_req:(\w+)$"))
async def cb_smart_req_confirm(client: Client, query: CallbackQuery):
    await query.answer()
    token = query.matches[0].group(1)
    req_data = _pending_smart_requests.pop(token, None)
    if not req_data:
        await query.message.edit_text("⚠️ <i>Sesi request sudah kedaluwarsa. Silakan ketik judul film kembali.</i>", parse_mode=ParseMode.HTML)
        return
    await execute_movie_request_flow(
        client=client,
        user_id=req_data["user_id"],
        username=req_data["username"],
        raw_username=req_data["raw_username"],
        first_name=req_data["first_name"],
        query=req_data["suggested_title"],
        clean_wm=req_data["clean_wm"],
        edit_msg=query.message,
        force_submit=True
    )


@app.on_callback_query(filters.regex(r"^force_req:(\w+)$"))
async def cb_force_req_submit(client: Client, query: CallbackQuery):
    await query.answer()
    token = query.matches[0].group(1)
    req_data = _pending_smart_requests.pop(token, None)
    if not req_data:
        await query.message.edit_text("⚠️ <i>Sesi request sudah kedaluwarsa. Silakan ketik judul film kembali.</i>", parse_mode=ParseMode.HTML)
        return
    await execute_movie_request_flow(
        client=client,
        user_id=req_data["user_id"],
        username=req_data["username"],
        raw_username=req_data["raw_username"],
        first_name=req_data["first_name"],
        query=req_data["original_query"],
        clean_wm=req_data["clean_wm"],
        edit_msg=query.message,
        force_submit=True
    )


@app.on_callback_query(filters.regex(r"^auto_req:(.+)$"))
async def cb_auto_req(client: Client, query: CallbackQuery):
    await query.answer()
    title = query.matches[0].group(1).strip()
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    raw_username = query.from_user.username if query.from_user else ""
    username = raw_username or (query.from_user.first_name if query.from_user else "Member")
    first_name = query.from_user.first_name if query.from_user else "Member"
    wm = _get_user_watermark(user_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    await execute_movie_request_flow(
        client=client,
        user_id=user_id,
        username=username,
        raw_username=raw_username,
        first_name=first_name,
        query=title,
        clean_wm=clean_wm,
        edit_msg=query.message
    )


@app.on_message(filters.command(["request", "req"]))
async def request_movie_cmd(client: Client, msg: Message):
    chat_id = msg.chat.id
    user_id = msg.from_user.id if msg.from_user else chat_id
    raw_username = msg.from_user.username if msg.from_user else ""
    username = raw_username or (msg.from_user.first_name if msg.from_user else "Member")
    first_name = msg.from_user.first_name if msg.from_user else "Sobat Film"
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    if not is_admin(user_id, raw_username):
        is_sub = await check_fsub_member(client, user_id, chat_id, raw_username)
        if not is_sub:
            text, kb = get_fsub_lock_content(chat_id, first_name)
            await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

    args = msg.text.split(None, 1)
    if len(args) < 2 or not args[1].strip():
        if is_admin(user_id, raw_username):
            prompt_text, kb = get_admin_request_panel(chat_id, user_id, first_name, raw_username)
            await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

        _user_states[user_id] = "waiting_movie_request"
        prompt_text = (
            f"🎬 <b>Mau Nonton Film Apa, {first_name}?</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Silakan <b>ketik langsung judul film</b> yang ingin kamu request, lalu kirim ke chat ini.\n\n"
            f"<i>Contoh:</i>\n"
            f"• <code>Mencuri Raden Saleh</code>\n"
            f"• <code>Agak Laen</code>\n"
            f"• <code>Pengabdi Setan 2</code>\n\n"
            f"💡 <i>Judul film yang kamu kirim akan langsung dicatat ke antrean admin dan kamu akan mendapat notifikasi lewat DM saat film sudah tayang!</i>"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Batal", callback_data="cancel_movie_request")]
        ])
        await msg.reply_text(prompt_text, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    query = args[1].strip()
    await execute_movie_request_flow(
        client=client,
        user_id=user_id,
        username=username,
        raw_username=raw_username,
        first_name=first_name,
        query=query,
        clean_wm=clean_wm,
        reply_msg=msg
    )


@app.on_message(filters.command(["requests", "listrequest", "requestlist"]))
async def list_requests_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    text, kb = build_admin_requests_panel(chat_id, clean_wm)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^clear_requests$"))
async def cb_clear_requests(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    cnt = _engine.cache.clear_old_requests()
    await query.answer(f"✅ {cnt} riwayat request selesai/terjawab dibersihkan!", show_alert=True)

    chat_id = query.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()
    text, kb = build_admin_requests_panel(chat_id, clean_wm)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^clear_req_all_ask$"))
async def cb_clear_req_all_ask(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⚠️ Ya, Hapus Semua", callback_data="clear_req_all_yes"),
            InlineKeyboardButton("❌ Batal", callback_data="adm_view_requests")
        ]
    ])
    await query.message.edit_text(
        "⚠️ <b>KONFIRMASI HAPUS SEMUA REQUEST</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Apakah Anda yakin ingin <b>menghapus seluruh antrean permintaan film member</b> saat ini?\n\n"
        "<i>Semua daftar permintaan pending akan dibersihkan dari database.</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb
    )


@app.on_callback_query(filters.regex(r"^clear_req_all_yes$"))
async def cb_clear_req_all_yes(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = query.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    cnt = _engine.cache.clear_all_pending_requests(clean_wm)
    await query.answer(f"✅ {cnt} permintaan member berhasil dihapus bersih!", show_alert=True)
    text, kb = build_admin_requests_panel(chat_id, clean_wm)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^del_req:(\d+)$"))
async def cb_del_req(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    req_id = int(query.matches[0].group(1))
    req = _engine.cache.get_request_by_id(req_id)
    title = req.get("movie_title", "Film") if req else "Film"

    _engine.cache.delete_request_by_id(req_id, delete_all_for_title=True)
    await query.answer(f"🗑️ Permintaan '{title}' berhasil dihapus!", show_alert=True)

    chat_id = query.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    msg_text = query.message.text or ""
    if "PERMINTAAN FILM BARU" in msg_text or "PANEL TANGGAPAN" in msg_text:
        await query.message.edit_text(
            f"🗑️ <b>PERMINTAAN TELAH DIHAPUS</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 <b>Judul:</b> {html.escape(title)}\n"
            f"<i>Permintaan telah dibersihkan dari antrean bot.</i>\n\n"
            f"👇 <i>Kelola permintaan lainnya:</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 Kelola Semua Request", callback_data="adm_view_requests")]
            ])
        )
    else:
        text, kb = build_admin_requests_panel(chat_id, clean_wm)
        try:
            await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
        except Exception:
            pass


@app.on_callback_query(filters.regex(r"^ans_req_menu:(\d+)$"))
async def cb_ans_req_menu(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    req_id = int(query.matches[0].group(1))
    req = _engine.cache.get_request_by_id(req_id)
    if not req:
        await query.answer("❌ Permintaan tidak ditemukan atau sudah diselesaikan.", show_alert=True)
        return

    title = req.get("movie_title", "Film")
    u_name = req.get("username") or "Member"
    clean_chan = (req.get("channel_username") or "film_indonesia1").lstrip("@").strip().lower()

    text = (
        f"👑 <b>PANEL TANGGAPAN OWNER (DARFIN)</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 <b>Film:</b> <b>{html.escape(title)}</b>\n"
        f"👤 <b>Pemohon:</b> @{html.escape(u_name)} (<code>{req['user_id']}</code>)\n"
        f"📢 <b>Channel:</b> @{clean_chan}\n\n"
        f"Pilih tanggapan resmi yang ingin dikirimkan langsung dari bot ke pemohon:\n"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🎬 Masih Tayang di Bioskop", callback_data=f"ans_act:{req_id}:bioskop")],
        [InlineKeyboardButton("⏳ Belum Tersedia / Rilis Digital", callback_data=f"ans_act:{req_id}:belum_ada")],
        [InlineKeyboardButton("🍿 Sudah Ada di Channel", callback_data=f"ans_act:{req_id}:sudah_ada")],
        [InlineKeyboardButton("📺 Format Series / Bukan Film", callback_data=f"ans_act:{req_id}:series")],
        [InlineKeyboardButton("🇮🇩 Bukan Film Indonesia", callback_data=f"ans_act:{req_id}:bukan_indo")],
        [InlineKeyboardButton("🔍 Judul Kurang Jelas / Butuh Info", callback_data=f"ans_act:{req_id}:info_kurang")],
        [InlineKeyboardButton("✍️ Tulis Pesan Kustom Sendiri", callback_data=f"ans_act:{req_id}:custom")],
        [
            InlineKeyboardButton("🗑️ Hapus Request", callback_data=f"del_req:{req_id}"),
            InlineKeyboardButton("🔙 Batal", callback_data=f"ans_cancel:{req_id}")
        ]
    ])
    await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^ans_cancel:(\d+)$"))
async def cb_ans_cancel(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    _user_states.pop(user_id, None)

    chat_id = query.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    await query.answer("Dibatalkan.")
    text, kb = build_admin_requests_panel(chat_id, clean_wm)
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^ans_act:(\d+):([a-z_]+)$"))
async def cb_ans_act(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    req_id = int(query.matches[0].group(1))
    action = query.matches[0].group(2)
    admin_user_id = query.from_user.id if query.from_user else query.message.chat.id

    req = _engine.cache.get_request_by_id(req_id)
    if not req:
        await query.answer("❌ Permintaan tidak ditemukan atau sudah diselesaikan.", show_alert=True)
        return

    title = req.get("movie_title", "Film")
    clean_chan = (req.get("channel_username") or "film_indonesia1").lstrip("@").strip().lower()

    if action == "custom":
        _user_states[admin_user_id] = f"waiting_custom_req_reply:{req_id}"
        await query.message.edit_text(
            f"✍️ <b>TULIS PESAN KUSTOM UNTUK PEMOHON</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 <b>Film:</b> <b>{html.escape(title)}</b>\n"
            f"👤 <b>Pemohon:</b> {html.escape(req.get('username') or 'Member')} (<code>{req['user_id']}</code>)\n\n"
            f"Silakan <b>ketik pesan Anda langsung di chat ini</b>.\n"
            f"Bot akan menyampaikannya secara resmi & elegan atas nama <b>Darfin</b> (Sang Absolut Owner & Pencipta).\n\n"
            f"<i>Ketik <code>/cancel</code> atau tekan tombol di bawah untuk membatalkan.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("❌ Batal", callback_data=f"ans_cancel:{req_id}")]
            ])
        )
        await query.answer()
        return

    if action == "bioskop":
        body_text = (
            f"🎬 <i>Saat ini film <b>{html.escape(title)}</b> masih dalam masa penayangan resmi di bioskop. "
            f"Versi digital resmi (WEB-DL / HD) dengan kualitas audio & visual jernih belum dirilis.\n\n"
            f"Mohon bersabar ya! Tim kami akan segera mengunggahnya ke channel @{clean_chan} begitu rilis digital resmi tersedia! 🍿</i>"
        )
        label_action = "Masih Tayang di Bioskop"
    elif action == "belum_ada":
        body_text = (
            f"⏳ <i>Saat ini film <b>{html.escape(title)}</b> belum tersedia di platform digital resmi "
            f"atau belum memiliki rilisan dengan kualitas audio-visual yang layak tonton.\n\n"
            f"Tim kami terus memantau perkembangannya dan akan segera menghadirkannya saat sudah siap tayang! 🙏</i>"
        )
        label_action = "Belum Tersedia / Rilis"
    elif action == "sudah_ada":
        body_text = (
            f"🍿 <b>Kabar Gembira!</b> <i>Film <b>{html.escape(title)}</b> sebenarnya sudah tersedia di channel kami!\n\n"
            f"Silakan langsung gunakan fitur pencarian bot atau cari judulnya di channel @{clean_chan} untuk langsung menonton sekarang. Selamat menonton! 🎉</i>"
        )
        label_action = "Sudah Tersedia di Channel"
    elif action == "series":
        body_text = (
            f"📺 <i>Mohon maaf, judul <b>{html.escape(title)}</b> yang kamu ajukan berformat <b>Series / Serial Drama</b>, bukan film layar lebar.\n\n"
            f"Channel @{clean_chan} khusus hanya menyediakan <b>Film Bioskop / Movie (Single Link)</b> dan tidak mengunggah format Series / Serial berkelanjutan.\n\n"
            f"Silakan ajukan request kembali untuk judul-judul berformat film ya! Terima kasih banyak atas pengertiannya. 🙏🎬</i>"
        )
        label_action = "Format Series / Bukan Film"
    elif action == "bukan_indo":
        body_text = (
            f"🇮🇩 <i>Mohon maaf, judul <b>{html.escape(title)}</b> yang kamu ajukan merupakan <b>Film Luar / Internasional</b>.\n\n"
            f"Channel @{clean_chan} khusus hanya menyajikan dan mengoleksi karya-karya <b>Film Indonesia</b>.\n\n"
            f"Yuk dukung terus perfilman karya anak bangsa dengan me-request film-film Indonesia favoritmu! Terima kasih banyak atas pengertiannya. 🇮🇩✨</i>"
        )
        label_action = "Bukan Film Indonesia"
    elif action == "info_kurang":
        body_text = (
            f"🔍 <i>Judul film <b>{html.escape(title)}</b> yang kamu ajukan kurang spesifik atau memiliki beberapa versi berbeda.\n\n"
            f"Mohon ajukan request ulang dengan menyertakan tahun rilis, link referensi (IMDb/Google), atau nama pemeran utamanya agar kami dapat mencarikannya dengan tepat! 🎬</i>"
        )
        label_action = "Info Kurang Lengkap"
    else:
        await query.answer("Aksi tidak valid.", show_alert=True)
        return

    await send_official_answer_to_requesters(client, query, req_id, title, clean_chan, body_text, label_action)


# ================= SECRET VAULT (MIRROR ARSIP) =================
@app.on_message(filters.command(["setvault", "vault"]))
async def set_vault_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split(None, 1)

    curr_vault = _engine.cache.get_vault_channel(chat_id, VAULT_CHANNEL)

    if len(args) < 2 or not args[1].strip():
        status_v = f"<code>{curr_vault}</code>" if curr_vault else "<i>Belum diatur (Off)</i>"
        await msg.reply_text(
            f"🛡️ <b>PENGATURAN SECRET VAULT (BRANKAS CADANGAN)</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Status saat ini: {status_v}\n\n"
            f"Secret Vault adalah channel Telegram private cadangan tempat bot otomatis menyalin diam-diam (*silent mirror*) setiap film yang Anda upload.\n\n"
            f"<b>Keuntungan:</b>\n"
            f"Jika channel publik Anda sewaktu-waktu terkena banned/takedown, seluruh koleksi film di Vault 100% aman dan tidak tersentuh report publik. Anda tinggal /restorechannel dari Vault ke channel baru!\n\n"
            f"<b>Cara Mengatur:</b>\n"
            f"1. Buat channel private baru.\n"
            f"2. Masukkan bot ini sebagai <b>Administrator</b> di channel tersebut.\n"
            f"3. Ketik: <code>/setvault @username_channel</code> (atau ID <code>-100xxxxxxx</code>)\n"
            f"4. Ketik <code>/setvault off</code> untuk menonaktifkan.",
            parse_mode=ParseMode.HTML
        )
        return

    target = args[1].strip()
    if target.lower() == "off":
        _engine.cache.set_vault_channel(chat_id, "")
        await msg.reply_text("✅ <b>Secret Vault Berhasil Dinonaktifkan.</b>", parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text(f"⏳ <i>Memverifikasi akses bot ke channel brankas {target}...</i>", parse_mode=ParseMode.HTML)
    try:
        chat_info = await client.get_chat(target)
        _engine.cache.set_vault_channel(chat_id, target)
        await status_msg.edit_text(
            f"🎉 <b>SECRET VAULT BERHASIL DIHUBUNGKAN!</b>\n\n"
            f"🛡️ <b>Channel Brankas:</b> {chat_info.title} (<code>{target}</code>)\n"
            f"✅ <b>Status:</b> Aktif\n\n"
            f"<i>Setiap kali Anda memposting film ke channel utama, bot akan otomatis mengirimkan salinan arsip ke channel brankas ini!</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.warning(f"Error connecting vault {target}: {e}")
        await status_msg.edit_text(
            f"❌ <b>Gagal Menghubungkan Channel Brankas:</b>\n\n<code>{e}</code>\n\n"
            f"<i>Pastikan bot sudah ditambahkan ke channel tersebut dan dijadikan <b>Administrator</b>!</i>",
            parse_mode=ParseMode.HTML
        )


# ================= ADMIN ACCESS MANAGEMENT =================
@app.on_message(filters.command(["addadmin", "tambahadmin"]))
async def add_admin_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    target_id = None
    target_name = "Pengguna"

    # 1. Reply to user or forward
    if msg.reply_to_message:
        target_user = msg.reply_to_message.from_user or msg.reply_to_message.forward_from
        if target_user:
            target_id = target_user.id
            target_name = target_user.first_name or f"@{target_user.username}"

    # 2. Argument: ID or @username
    if not target_id:
        args = msg.text.split(maxsplit=1)
        if len(args) > 1:
            raw_arg = args[1].strip()
            if raw_arg.lstrip("-").isdigit():
                target_id = int(raw_arg)
            elif raw_arg.startswith("@"):
                try:
                    u = await client.get_users(raw_arg)
                    if u:
                        target_id = u.id
                        target_name = u.first_name or raw_arg
                except Exception as e:
                    await msg.reply_text(f"❌ Tidak dapat menemukan user dengan username <b>{raw_arg}</b>: {e}", parse_mode=ParseMode.HTML)
                    return

    if not target_id:
        await msg.reply_text(
            "👑 <b>Cara Menambah Admin Bot:</b>\n\n"
            "1. <b>Ketik ID:</b> <code>/addadmin 123456789</code>\n"
            "2. <b>Ketik Username:</b> <code>/addadmin @username</code>\n"
            "3. <b>Reply Pesan:</b> Reply pesan orang yang ingin dijadikan admin lalu ketik <code>/addadmin</code>\n\n"
            "💡 <i>User ID Telegram bisa dicek lewat bot @userinfobot.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    _engine.cache.add_admin_id(target_id)
    await msg.reply_text(
        f"✅ <b>Admin Berhasil Ditambahkan!</b>\n\n"
        f"• Nama: <b>{target_name}</b>\n"
        f"• User ID: <code>{target_id}</code>\n\n"
        f"Pengguna ini sekarang memiliki akses penuh untuk upload film, mengatur channel, dan menggunakan semua fitur admin bot.",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["deladmin", "hapusadmin"]))
async def del_admin_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    target_id = None
    target_user = None
    if msg.reply_to_message:
        target_user = msg.reply_to_message.from_user or msg.reply_to_message.forward_from
        if target_user:
            target_id = target_user.id

    if not target_id:
        args = msg.text.split(maxsplit=1)
        if len(args) > 1:
            raw_arg = args[1].strip()
            if raw_arg.lstrip("-").isdigit():
                target_id = int(raw_arg)
            elif raw_arg.startswith("@"):
                try:
                    u = await client.get_users(raw_arg)
                    if u:
                        target_id = u.id
                except Exception as e:
                    await msg.reply_text(f"❌ User <b>{raw_arg}</b> tidak ditemukan: {e}", parse_mode=ParseMode.HTML)
                    return

    if not target_id:
        await msg.reply_text(
            "👑 <b>Cara Menghapus Admin:</b>\n\n"
            "• Ketik: <code>/deladmin 123456789</code> atau <code>/deladmin @username</code>\n"
            "• Atau reply pesan orangnya dengan <code>/deladmin</code>",
            parse_mode=ParseMode.HTML
        )
        return

    if is_owner(target_id) or (target_user and is_owner(target_user.id, target_user.username or "")):
        await msg.reply_text("⛔ <b>AKSES DITOLAK:</b> Tuan Darfin (ID: <code>1166479771</code> | @dxstar22) adalah Pencipta & Pemilik Absolut bot ini. Hak akses beliau abadi dan tidak dapat dihapus oleh siapa pun!", parse_mode=ParseMode.HTML)
        return

    my_id = msg.from_user.id if msg.from_user else msg.chat.id
    if target_id == my_id:
        await msg.reply_text("⚠️ Anda tidak dapat menghapus ID Anda sendiri dari daftar admin.", parse_mode=ParseMode.HTML)
        return

    _engine.cache.remove_admin_id(target_id)
    env_note = ""
    if target_id in ADMIN_USER_IDS:
        env_note = "\n\n⚠️ <i>Catatan: User ID ini juga terdaftar di environment variable (Render). Untuk menghapus permanen, hapus juga dari ADMIN_USER_IDS di dashboard Render.</i>"

    await msg.reply_text(
        f"🗑️ <b>Admin Berhasil Dihapus:</b>\n\n"
        f"• User ID: <code>{target_id}</code> sudah dicabut dari akses admin bot.{env_note}",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["admins", "listadmin"]))
async def list_admins_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    env_admins = ADMIN_USER_IDS
    db_admins = _engine.cache.get_admin_ids()
    primary = _engine.cache.get_setting("primary_admin_id", "")

    all_ids = set(env_admins + db_admins)
    if primary and primary.isdigit():
        all_ids.add(int(primary))

    lines = [
        "👑 <b>DAFTAR ADMINISTRATOR BOT</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        "👑 <b>Pemilik Absolut (Creator):</b> Tuan Darfin (ID: <code>1166479771</code> | @dxstar22)",
        "━━━━━━━━━━━━━━━━━━━━"
    ]
    if not all_ids:
        lines.append("<i>Belum ada admin terdaftar.</i>")
    else:
        for idx, aid in enumerate(sorted(all_ids), 1):
            tags = []
            if aid in env_admins:
                tags.append("ENV")
            if str(aid) == primary:
                tags.append("Primary")
            if aid in db_admins:
                tags.append("Dynamic")
            tag_str = f" <i>({', '.join(tags)})</i>" if tags else ""
            lines.append(f"{idx}. <code>{aid}</code>{tag_str}")

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("<i>• Tambah: <code>/addadmin &lt;user_id atau @username&gt;</code></i>")
    lines.append("<i>• Hapus: <code>/deladmin &lt;user_id&gt;</code></i>")

    await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


# ================= USER MANAGEMENT & BLOCK/UNBLOCK =================
def execute_admin_block_user(target_id: int, reason: str = "") -> Tuple[bool, str]:
    """Admin action to block a user from using the bot."""
    if not target_id or target_id <= 0:
        return False, "User ID tidak valid."

    if is_owner(target_id):
        return False, "❌ Operasi Ditolak: Tuan Darfin adalah Admin Absolut & Pemilik Bot, tidak dapat diblokir!"

    clean_reason = (reason or "Diblokir oleh Administrator").strip()
    success = _engine.cache.block_user(target_id, clean_reason)
    if success:
        return True, f"✅ User <code>{target_id}</code> berhasil diblokir!\nAlasan: <i>{clean_reason}</i>"
    return False, "Gagal memblokir user di database."


def execute_admin_unblock_user(target_id: int) -> Tuple[bool, str]:
    """Admin action to unblock a user."""
    if not target_id or target_id <= 0:
        return False, "User ID tidak valid."

    success = _engine.cache.unblock_user(target_id)
    if success:
        return True, f"✅ Blokir untuk user <code>{target_id}</code> berhasil dibuka! Pengguna dapat menggunakan bot kembali."
    return False, "Gagal membuka blokir user di database."


def build_users_page(page: int = 1) -> Tuple[str, InlineKeyboardMarkup]:
    """Builds interactive paginated view of users who have interacted with the bot."""
    users, total_pages = _engine.cache.get_bot_users(page=page, page_size=6)
    total_count = _engine.cache.get_bot_users_count()

    lines = [
        "👥 <b>DAFTAR PENGGUNA TERDAFTAR</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📊 Total Pengguna yang Berinteraksi: <b>{total_count} orang</b>",
        f"📄 Halaman: <b>{page} dari {total_pages}</b>",
        "━━━━━━━━━━━━━━━━━━━━"
    ]

    kb_rows = []

    if not users:
        lines.append("<i>Belum ada pengguna yang berinteraksi dengan bot.</i>")
    else:
        for u in users:
            uid = u["user_id"]
            uname = f"@{u['username']}" if u["username"] else "<i>(tanpa username)</i>"
            fname = html.escape(u["first_name"] or "Sobat Film")
            last_act = u.get("last_active", "-")

            if is_owner(uid, u.get("username", "")):
                status_str = "👑 <b>Admin Absolut (Creator)</b>"
            elif u.get("is_blocked"):
                status_str = "🔴 <b>DIBLOKIR ADMIN</b>"
            elif u.get("banned_until"):
                status_str = f"⏳ <b>Banned Anti-Spam</b> (s/d {u['banned_until']})"
            else:
                status_str = "🟢 <b>Aktif</b>"

            lines.append(
                f"• <b>{fname}</b> ({uname})\n"
                f"  🆔 <code>{uid}</code> | Status: {status_str}\n"
                f"  🕒 <i>Aktif: {last_act}</i>"
            )

            if not is_owner(uid, u.get("username", "")):
                if u.get("is_blocked") or u.get("banned_until"):
                    btn_toggle = InlineKeyboardButton(f"✅ Buka Blokir ({uid})", callback_data=f"user_unblock:{uid}:{page}")
                else:
                    btn_toggle = InlineKeyboardButton(f"🚫 Blokir ({uid})", callback_data=f"user_block:{uid}:{page}")
                kb_rows.append([btn_toggle])

    lines.append("━━━━━━━━━━━━━━━━━━━━")
    lines.append("<i>• Ketik <code>/block &lt;user_id&gt; [alasan]</code> untuk blokir</i>")
    lines.append("<i>• Ketik <code>/unblock &lt;user_id&gt;</code> untuk buka blokir</i>")

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("◀️ Prev", callback_data=f"adm_users:{page - 1}"))
    nav_row.append(InlineKeyboardButton(f"🔄 Hal {page}/{total_pages}", callback_data=f"adm_users:{page}"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("Next ▶️", callback_data=f"adm_users:{page + 1}"))

    if nav_row:
        kb_rows.append(nav_row)

    kb_rows.append([InlineKeyboardButton("🔙 Tutup / Refresh", callback_data="adm_dashboard")])

    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


@app.on_message(filters.command(["users", "pengguna", "members", "userlist"]))
async def list_users_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    text, kb = build_users_page(page=1)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_message(filters.command(["block", "blokir", "ban"]))
async def block_user_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(None, 2)
    if len(args) < 2:
        await msg.reply_text(
            "📌 <b>CARA MEMBLOKIR PENGGUNA:</b>\n\n"
            "Ketik: <code>/block &lt;user_id&gt; [alasan]</code>\n"
            "<i>Contoh:</i> <code>/block 123456789 Spam promosi</code>",
            parse_mode=ParseMode.HTML
        )
        return

    target_raw = args[1].strip()
    if not target_raw.isdigit():
        await msg.reply_text("❌ User ID harus berupa angka.", parse_mode=ParseMode.HTML)
        return

    target_id = int(target_raw)
    reason = args[2].strip() if len(args) > 2 else "Diblokir oleh Administrator"

    ok, reply_str = execute_admin_block_user(target_id, reason)
    await msg.reply_text(reply_str, parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["unblock", "bukablokir", "unban"]))
async def unblock_user_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(None, 1)
    if len(args) < 2:
        await msg.reply_text(
            "📌 <b>CARA MEMBUKA BLOKIR PENGGUNA:</b>\n\n"
            "Ketik: <code>/unblock &lt;user_id&gt;</code>\n"
            "<i>Contoh:</i> <code>/unblock 123456789</code>",
            parse_mode=ParseMode.HTML
        )
        return

    target_raw = args[1].strip()
    if not target_raw.isdigit():
        await msg.reply_text("❌ User ID harus berupa angka.", parse_mode=ParseMode.HTML)
        return

    target_id = int(target_raw)
    ok, reply_str = execute_admin_unblock_user(target_id)
    await msg.reply_text(reply_str, parse_mode=ParseMode.HTML)


@app.on_callback_query(filters.regex(r"^adm_users:(\d+)$"))
async def cb_adm_users_page(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator.", show_alert=True)
        return

    m = re.match(r"^adm_users:(\d+)$", query.data)
    page = int(m.group(1)) if m else 1
    text, kb = build_users_page(page=page)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass
    await query.answer()


@app.on_callback_query(filters.regex(r"^user_(block|unblock):(\d+):(\d+)$"))
async def cb_user_block_toggle(client: Client, query: CallbackQuery):
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator.", show_alert=True)
        return

    m = re.match(r"^user_(block|unblock):(\d+):(\d+)$", query.data)
    if not m:
        await query.answer()
        return

    action, uid_str, page_str = m.group(1), m.group(2), m.group(3)
    target_id = int(uid_str)
    page = int(page_str)

    if action == "block":
        ok, res_msg = execute_admin_block_user(target_id, "Diblokir via menu pengguna")
    else:
        ok, res_msg = execute_admin_unblock_user(target_id)

    await query.answer("Berhasil diperbarui!" if ok else res_msg, show_alert=not ok)
    text, kb = build_users_page(page=page)
    try:
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


# ================= MULTI-CHANNEL SWITCHER =================
@app.on_message(filters.command(["channels", "channellist"]))
async def channels_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    current_active = _get_user_watermark(chat_id)
    clean_active = (current_active or "@film_indonesia1").lstrip("@").strip().lower()
    chans = _engine.cache.get_user_channels(chat_id, default_channel=current_active)

    buttons = []
    for c in chans:
        c_clean = c.lstrip("@").strip().lower()
        is_curr = (c_clean == clean_active)
        mark = "🟢" if is_curr else "⚪"
        tag = f"{mark} @{c_clean}" + (" (Aktif)" if is_curr else "")
        buttons.append([InlineKeyboardButton(tag, callback_data=f"switch_chan:{c_clean}")])

    buttons.append([
        InlineKeyboardButton("➕ Tambah Channel Baru", callback_data="add_chan_guide")
    ])

    text = (
        "🔀 <b>MULTI-CHANNEL SWITCHER</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Channel yang saat ini aktif: <b>@{clean_active}</b>\n\n"
        "Pilih salah satu tombol di bawah untuk berganti target channel secara instan. "
        "Semua upload, auto-post, dupe check, dan katalog akan otomatis mengarah ke channel yang Anda pilih.\n"
    )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))


@app.on_message(filters.command(["usechannel", "switchchannel"]))
async def usechannel_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split(None, 1)
    if len(args) < 2 or not args[1].strip():
        await msg.reply_text(
            "ℹ️ <b>Cara Mengganti Channel Cepat:</b>\n\n"
            "Ketik: <code>/usechannel @namachannel</code>\n"
            "Contoh: <code>/usechannel @film_barat_subindo</code>\n\n"
            "<i>Ketik <code>/channels</code> untuk melihat menu daftar semua channel yang Anda kelola.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    target = ("@" + args[1].lstrip("@")).strip()

    try:
        chat_info = await client.get_chat(target)
        _engine.cache.set_setting(f"watermark_{chat_id}", target)
        _engine.cache.add_user_channel(chat_id, target)
        await msg.reply_text(
            f"✅ <b>Channel Aktif Berhasil Diganti!</b>\n\n"
            f"📢 <b>Channel Sekarang:</b> {chat_info.title} (<code>{target}</code>)\n"
            f"Semua upload, auto-post, backup, dan pencarian sekarang diarahkan ke channel ini.",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.warning(f"Error checking channel {target}: {e}")
        await msg.reply_text(
            f"❌ <b>Bot Tidak Bisa Mengakses Channel {target}:</b>\n\n<code>{e}</code>\n\n"
            f"<i>Pastikan bot sudah dijadikan Administrator di channel {target} terlebih dahulu!</i>",
            parse_mode=ParseMode.HTML
        )


@app.on_callback_query(filters.regex(r"^switch_chan:(.+)$"))
async def cb_switch_channel(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = query.message.chat.id
    clean_target = query.matches[0].group(1).strip().lower()
    target_wm = f"@{clean_target}"

    _engine.cache.set_setting(f"watermark_{chat_id}", target_wm)
    _engine.cache.add_user_channel(chat_id, target_wm)

    await query.answer(f"Aktif: @{clean_target}", show_alert=False)

    chans = _engine.cache.get_user_channels(chat_id, default_channel=target_wm)
    buttons = []
    for c in chans:
        c_clean = c.lstrip("@").strip().lower()
        is_curr = (c_clean == clean_target)
        mark = "🟢" if is_curr else "⚪"
        tag = f"{mark} @{c_clean}" + (" (Aktif)" if is_curr else "")
        buttons.append([InlineKeyboardButton(tag, callback_data=f"switch_chan:{c_clean}")])

    buttons.append([
        InlineKeyboardButton("➕ Tambah Channel Baru", callback_data="add_chan_guide")
    ])

    text = (
        "🔀 <b>MULTI-CHANNEL SWITCHER</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"Channel yang saat ini aktif: <b>@{clean_target}</b>\n\n"
        "Pilih salah satu tombol di bawah untuk berganti target channel secara instan. "
        "Semua upload, auto-post, dupe check, dan katalog akan otomatis mengarah ke channel yang Anda pilih.\n"
    )
    try:
        await query.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(buttons))
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^add_chan_guide$"))
async def cb_add_chan_guide(client: Client, query: CallbackQuery):
    user_id = query.from_user.id if query.from_user else query.message.chat.id
    if not check_admin(query):
        await query.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    await query.answer()
    await query.message.reply_text(
        "➕ <b>Cara Menambah Channel Baru:</b>\n\n"
        "1. Tambahkan bot ini ke channel baru Anda sebagai <b>Administrator</b>.\n"
        "2. Ketik perintah: <code>/usechannel @namachannelbaru</code>\n"
        "3. Channel baru akan otomatis tersimpan di daftar tombol <code>/channels</code>!",
        parse_mode=ParseMode.HTML
    )


# ================= IN-PLACE POST EDITOR =================
@app.on_message(filters.command(["editpost", "fixpost", "editcaption"]))
async def editpost_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    args = msg.text.split(None, 2)
    target_msg_id = None
    target_channel = clean_wm
    custom_title = None

    if msg.reply_to_message and getattr(msg.reply_to_message, "forward_from_chat", None):
        target_msg_id = msg.reply_to_message.forward_from_message_id
        if msg.reply_to_message.forward_from_chat.username:
            target_channel = msg.reply_to_message.forward_from_chat.username.lower()
        if len(args) > 1:
            custom_title = msg.text.split(None, 1)[1].strip()
    elif len(args) > 1:
        first_arg = args[1].strip()
        link_m = re.match(r"(?:https?://)?t\.me/([^/]+)/(\d+)", first_arg)
        if link_m:
            target_channel = link_m.group(1).lower()
            target_msg_id = int(link_m.group(2))
            if len(args) > 2:
                custom_title = args[2].strip()
        elif first_arg.isdigit():
            target_msg_id = int(first_arg)
            if len(args) > 2:
                custom_title = args[2].strip()

    if not target_msg_id:
        await msg.reply_text(
            "ℹ️ <b>Cara Menggunakan /editpost:</b>\n\n"
            "1. <b>Balas (Reply)</b> postingan channel yang di-forward ke sini dengan:\n"
            "   <code>/editpost [Judul Baru] (Tahun)</code>\n\n"
            "2. <b>Atau ketik langsung link postingannya:</b>\n"
            "   <code>/editpost https://t.me/namachannel/123 [Judul Baru]</code>\n\n"
            "<i>Bot akan mengedit caption & tombol postingan lama di channel tanpa upload ulang!</i>",
            parse_mode=ParseMode.HTML
        )
        return

    status_msg = await msg.reply_text(
        f"⏳ <b>Memproses Edit Postingan #{target_msg_id} di @{target_channel}...</b>",
        parse_mode=ParseMode.HTML
    )

    existing = _engine.cache.find_movie_by_msg_id(target_channel, target_msg_id)
    title_to_fetch = custom_title or (existing.get("title") if existing else f"Post #{target_msg_id}")

    syn_enabled = _engine.cache.get_setting(f"synopsis_{chat_id}", "on") != "off"
    result = await _engine.process(title_to_fetch, watermark=f"@{target_channel}", enable_synopsis=syn_enabled)
    new_caption = result["caption"]
    meta = result.get("metadata", {})
    new_title = meta.get("title") or title_to_fetch
    new_year = meta.get("year")
    new_rating = meta.get("rating")
    new_genre = meta.get("genre")
    new_res = meta.get("quality") or meta.get("resolution")

    title_disp = f"{new_title} ({new_year})" if new_year else new_title
    channel_url = f"https://t.me/{target_channel}"
    share_text = f"Nonton film {title_disp} di @{target_channel}!"
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
    req_link = _get_user_request_link(chat_id, bot_username=bot_uname)
    iv_url = None
    try:
        iv_url = publish_movie_instant_view(meta, f"@{target_channel}", _engine.cache)
    except Exception:
        pass

    new_kb = build_channel_post_keyboard(
        watermark=f"@{target_channel}",
        title=new_title,
        year=new_year,
        trailer_url=meta.get("trailer_url"),
        instant_view_url=iv_url,
        request_link=req_link
    )

    try:
        await client.edit_message_caption(
            chat_id=f"@{target_channel}",
            message_id=target_msg_id,
            caption=new_caption,
            parse_mode=ParseMode.HTML,
            reply_markup=new_kb
        )
        if "<blockquote expandable>" in new_caption:
            await _apply_expandable_caption(f"@{target_channel}", target_msg_id, new_caption, new_kb)
        else:
            await _apply_channel_post_styling(f"@{target_channel}", target_msg_id, new_kb)

        _engine.cache.update_movie_post_metadata(
            channel_username=target_channel,
            message_id=target_msg_id,
            title=new_title,
            year=new_year,
            rating=new_rating,
            genre=new_genre,
            quality=new_res,
            caption=new_caption
        )

        await status_msg.edit_text(
            f"✅ <b>Postingan Berhasil Diperbarui!</b>\n\n"
            f"📢 <b>Channel:</b> @{target_channel}\n"
            f"🎬 <b>Judul:</b> {title_disp}\n"
            f"⭐ <b>Rating:</b> {new_rating or 'N/A'}\n"
            f"🎭 <b>Genre:</b> {new_genre or 'N/A'}\n"
            f"👉 <a href='https://t.me/{target_channel}/{target_msg_id}'>Lihat Postingan di Channel</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )
    except Exception as ee:
        logger.exception("Edit post error")
        await status_msg.edit_text(
            f"❌ <b>Gagal Mengedit Postingan:</b>\n\n<code>{ee}</code>\n\n"
            f"<i>Pastikan bot adalah Admin di @{target_channel} dengan izin Edit Messages!</i>",
            parse_mode=ParseMode.HTML
        )



@app.on_message(filters.command(["cari", "search"]))
async def search_movie_cmd(client: Client, msg: Message):
    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    first_name = msg.from_user.first_name if msg.from_user else "Sobat Film"
    username = msg.from_user.username if msg.from_user else ""
    if not is_admin(user_id, username):
        is_sub = await check_fsub_member(client, user_id, msg.chat.id, username)
        if not is_sub:
            text, kb = get_fsub_lock_content(msg.chat.id, first_name)
            await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
            return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        bot_info = await client.get_me()
        bot_user = bot_info.username or "bot"
        await msg.reply_text(
            "🔍 <b>Pencarian Film</b>\n\n"
            "Ketik judul film yang ingin Anda cari:\n"
            "<code>/cari &lt;judul film&gt;</code>\n\n"
            "<i>Contoh:</i>\n"
            "• <code>/cari Dilan</code>\n"
            "• <code>/cari Gundala</code>\n\n"
            f"💡 <i>Tips: Anda juga bisa ketik langsung di chat grup/PM manapun:</i>\n"
            f"<code>@{bot_user} judul film</code>",
            parse_mode=ParseMode.HTML
        )
        return

    query = args[1].strip()
    results, did_you_mean = _engine.cache.search_catalog_with_suggestion(query, limit=8)

    if not results:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("💬 Request Film Ini", callback_data="btn_start_request")],
            [InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat="")]
        ])
        await msg.reply_text(
            f"🔍 Tidak ditemukan film dengan kata kunci '<b>{html.escape(query)}</b>' di katalog channel.\n\n"
            "💡 <i>Tips: Coba periksa ejaan, cari menggunakan nama pemeran/genre, atau ajukan request di bawah agar admin menambahkannya ke channel!</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb
        )
        return

    safe_query = html.escape(query)
    if did_you_mean:
        text = (
            f"🔍 <i>Tidak ditemukan judul persis '<b>{safe_query}</b>'.</i>\n"
            f"💡 <b>Maksud kamu:</b> <b>{html.escape(did_you_mean)}</b>?\n\n"
            f"🍿 <b>Film serupa yang ditemukan di katalog:</b>\n\n"
        )
    else:
        text = f"🍿 <b>Hasil Pencarian untuk '<code>{safe_query}</code>':</b>\n\n"

    buttons = []
    for idx, item in enumerate(results, 1):
        title = item["title"]
        year = f" ({item['year']})" if item.get("year") else ""
        rating = f"⭐ {item['rating']} | " if item.get("rating") else ""
        genre = f"🎭 {item['genre']}" if item.get("genre") else ""
        info_line = f"{rating}{genre}".strip(" | ")
        channel = item["channel_username"].lstrip("@")
        msg_id = item["message_id"]
        post_url = f"https://t.me/{channel}/{msg_id}"

        text += f"{idx}. 🎬 <b>{html.escape(title)}{year}</b>\n"
        if info_line:
            text += f"   {html.escape(info_line)}\n"
        text += f"   👉 <a href='{post_url}'>Tonton di Channel</a>\n\n"

        buttons.append([InlineKeyboardButton(f"🎬 {idx}. {title}{year}", url=post_url)])

    buttons.append([InlineKeyboardButton("🔍 Cari Koleksi Film Lainnya", switch_inline_query_current_chat="")])

    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons[:6])
    )


@app.on_message(filters.command(["settmdb", "tmdb"]))
async def settmdb_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip() or args[1].strip().lower() == "status":
        curr_key = _engine.tmdb_service.get_api_key()
        if curr_key:
            masked = curr_key[:4] + "*" * (max(len(curr_key) - 8, 4)) + curr_key[-4:] if len(curr_key) > 8 else "****"
            is_valid = _engine.tmdb_service.validate_key(curr_key)
            status_text = "🟢 <b>Terhubung & Aktif</b>" if is_valid else "🔴 <b>API Key Error / Tidak Valid</b>"
            await msg.reply_text(
                f"🎬 <b>Status Integrasi TMDb API:</b>\n\n"
                f"• Status: {status_text}\n"
                f"• API Key: <code>{masked}</code>\n\n"
                f"<b>Perintah Pengaturan:</b>\n"
                f"• <code>/settmdb &lt;api_key&gt;</code> — Ganti API Key TMDb baru\n"
                f"• <code>/settmdb off</code> — Matikan TMDb (kembali ke IMDb/OMDB)\n\n"
                f"💡 <i>TMDb API memberikan poster HD original, backdrop banner, sinopsis resmi Indonesia, rating, sutradara, aktor, dan trailer YouTube resmi.</i>",
                parse_mode=ParseMode.HTML
            )
        else:
            await msg.reply_text(
                "🎬 <b>Integrasi The Movie Database (TMDb) API:</b> ⚪ <i>Belum Terpasang</i>\n\n"
                "TMDb memberikan metadata film yang jauh lebih kaya:\n"
                "• 🖼️ <b>Poster HD Original</b>\n"
                "• 🌄 <b>Backdrop Landscape</b> untuk Banner Film\n"
                "• 📝 <b>Sinopsis Resmi Bahasa Indonesia</b>\n"
                "• ⭐ <b>Rating Resmi TMDb</b>\n"
                "• 👥 <b>Daftar Sutradara & Pemeran Lengkap</b>\n"
                "• 🎥 <b>Link Trailer YouTube Resmi</b>\n\n"
                "<b>Cara Mendapatkan API Key Gratis (1-2 Menit):</b>\n"
                "1. Daftar gratis di <a href='https://www.themoviedb.org/signup'>themoviedb.org</a>\n"
                "2. Masuk ke Akun ➡️ Pengaturan ➡️ <b>API</b>\n"
                "3. Klik Buat API Key (Developer), isi nama aplikasi bebas\n"
                "4. Salin <b>API Key (v3 auth)</b> lalu kirim ke sini:\n\n"
                "<code>/settmdb &lt;API_KEY_ANDA&gt;</code>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
        return

    val = args[1].strip()
    if val.lower() in ("off", "disable", "hapus", "clear"):
        _engine.cache.set_setting("tmdb_api_key", "")
        _engine.tmdb_service.api_key = None
        await msg.reply_text(
            "⚪ <b>Integrasi TMDb Telah Dinonaktifkan.</b>\n"
            "Bot akan kembali menggunakan sumber data bawaan (IMDb & OMDB).",
            parse_mode=ParseMode.HTML
        )
        return

    status_msg = await msg.reply_text("⏳ <i>Menguji koneksi ke TMDb API...</i>", parse_mode=ParseMode.HTML)
    is_valid = _engine.tmdb_service.validate_key(val)
    if is_valid:
        _engine.cache.set_setting("tmdb_api_key", val)
        _engine.tmdb_service.api_key = val
        await status_msg.edit_text(
            "✅ <b>TMDb API Berhasil Dihubungkan!</b>\n\n"
            "🎉 Sekarang bot otomatis mengambil:\n"
            "• 🖼️ Poster HD kualitas tertinggi (Original Quality)\n"
            "• 🌄 Backdrop sinematik untuk Banner Film\n"
            "• 📝 Sinopsis resmi bahasa Indonesia\n"
            "• ⭐ Rating resmi TMDb\n"
            "• 👥 Sutradara dan aktor lengkap\n"
            "• 🎥 Trailer YouTube resmi",
            parse_mode=ParseMode.HTML
        )
    else:
        await status_msg.edit_text(
            "❌ <b>API Key Tidak Valid atau Gagal Terhubung!</b>\n\n"
            "Pastikan API Key TMDb v3 yang Anda masukkan sudah benar dan akun TMDb sudah terverifikasi email.",
            parse_mode=ParseMode.HTML
        )


@app.on_message(filters.command(["captionstyle", "setcaption"]))
async def captionstyle_cmd(client: Client, msg: Message):
    await msg.reply_text(
        "📰 <b>Format Postingan Channel:</b>\n\n"
        "Semua postingan film sekarang otomatis menggunakan <b>Rich Article Post (Bot API 10.1+)</b> "
        "sebagai format permanen. Postingan otomatis dirakit dalam 1 card interaktif dengan video, "
        "slideshow poster swipeable, dan lipatan sinopsis/spesifikasi.\n\n"
        "<i>Preset gaya lama sudah dinonaktifkan.</i>",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command("autojoin"))
async def autojoin_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        curr = _engine.cache.get_setting("global_autojoin", "on")
        status = "Aktif (On)" if curr != "off" else "Mati (Off)"
        await msg.reply_text(
            f"👥 <b>Auto-Approve Join Request:</b> <b>{status}</b>\n\n"
            "Fitur ini otomatis menyetujui member yang mengajukan join request ke channel private Anda dan mengirimkan pesan sambutan + tombol pencarian film ke PM mereka.\n\n"
            "<b>Perintah:</b>\n"
            "• <code>/autojoin on</code> (Aktifkan auto-approve)\n"
            "• <code>/autojoin off</code> (Matikan auto-approve)",
            parse_mode=ParseMode.HTML
        )
        return

    sub = args[1].strip().lower()
    if sub == "off":
        _engine.cache.set_setting("global_autojoin", "off")
        await msg.reply_text("⏹️ <b>Auto-approve join request dinonaktifkan.</b>", parse_mode=ParseMode.HTML)
    else:
        _engine.cache.set_setting("global_autojoin", "on")
        await msg.reply_text("✅ <b>Auto-approve join request diaktifkan!</b>", parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["protect", "proteksi"]))
async def protect_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip():
        is_prot = _engine.cache.get_protect_content(msg.chat.id)
        status_text = "🛡️ <b>AKTIF (Terkunci)</b>" if is_prot else "🔓 <b>NONAKTIF (Bebas Download/Forward)</b>"
        prompt = (
            f"🛡️ <b>Pengaturan Proteksi Konten Channel</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Status saat ini: {status_text}\n\n"
            f"<b>Fitur Proteksi Telegram (Anti-Maling Konten):</b>\n"
            f"• 🚫 <b>Anti-Forward:</b> Member tidak bisa meneruskan video ke chat/channel lain.\n"
            f"• 🚫 <b>Anti-Download:</b> Video hanya bisa ditonton streaming langsung di Telegram, tidak bisa disimpan ke galeri/memori HP.\n"
            f"• 🚫 <b>Anti-Screenshot:</b> Tangkapan layar otomatis diblokir oleh aplikasi Telegram.\n\n"
            f"<i>Gunakan tombol di bawah atau ketik:</i>\n"
            f"• <code>/protect on</code> (Aktifkan proteksi)\n"
            f"• <code>/protect off</code> (Matikan proteksi)"
        )
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("🛡️ Aktifkan (ON)", callback_data="protect:on"),
                InlineKeyboardButton("🔓 Matikan (OFF)", callback_data="protect:off")
            ]
        ])
        await msg.reply_text(prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
        return

    sub = args[1].strip().lower()
    if sub in ("on", "aktif", "enable", "1", "ya"):
        _engine.cache.set_protect_content(msg.chat.id, True)
        await msg.reply_text(
            "🛡️ <b>Proteksi Konten DIKUNCI (ON)!</b>\n\n"
            "Semua postingan video film baru di channel sekarang dilindungi oleh proteksi resmi Telegram (Anti-Forward & Anti-Download).",
            parse_mode=ParseMode.HTML
        )
    else:
        _engine.cache.set_protect_content(msg.chat.id, False)
        await msg.reply_text(
            "🔓 <b>Proteksi Konten DIBUKA (OFF).</b>\n\n"
            "Member bebas mengunduh dan membagikan / forward video film ke tempat lain.",
            parse_mode=ParseMode.HTML
        )


@app.on_callback_query(filters.regex(r"^protect:(on|off)$"))
async def handle_protect_callback(client: Client, call: CallbackQuery):
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    target_mode = call.matches[0].group(1)
    is_prot = (target_mode == "on")
    _engine.cache.set_protect_content(chat_id, is_prot)

    status_text = "🛡️ <b>AKTIF (Terkunci)</b>" if is_prot else "🔓 <b>NONAKTIF (Bebas Download/Forward)</b>"
    await call.answer(f"Proteksi diubah ke: {'ON' if is_prot else 'OFF'}")

    prompt = (
        f"🛡️ <b>Pengaturan Proteksi Konten Channel</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Status saat ini: {status_text}\n\n"
        f"<b>Fitur Proteksi Telegram (Anti-Maling Konten):</b>\n"
        f"• 🚫 <b>Anti-Forward:</b> Member tidak bisa meneruskan video ke chat/channel lain.\n"
        f"• 🚫 <b>Anti-Download:</b> Video hanya bisa ditonton streaming langsung di Telegram, tidak bisa disimpan ke galeri/memori HP.\n"
        f"• 🚫 <b>Anti-Screenshot:</b> Tangkapan layar otomatis diblokir oleh aplikasi Telegram.\n\n"
        f"<i>Gunakan tombol di bawah atau ketik:</i>\n"
        f"• <code>/protect on</code> (Aktifkan proteksi)\n"
        f"• <code>/protect off</code> (Matikan proteksi)"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🛡️ Aktifkan (ON)", callback_data="protect:on"),
            InlineKeyboardButton("🔓 Matikan (OFF)", callback_data="protect:off")
        ]
    ])
    try:
        await call.message.edit_text(prompt, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_message(filters.command(["banner", "poster"]))
async def banner_cmd(client: Client, msg: Message):
    chat_id = msg.chat.id
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    text = (msg.text or "").strip()
    parts = text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await msg.reply_text(
            "🎨 <b>Format Penggunaan Generator Banner:</b>\n"
            "<code>/banner Judul Film (Tahun)</code>\n\n"
            "<i>Contoh:</i>\n"
            "• <code>/banner Sleep No More (2026)</code>\n"
            "• <code>/banner Pengabdi Setan 2 (2022)</code>\n"
            "• <code>/banner Dilan 1990 (2018)</code>\n\n"
            "<i>Bot akan otomatis membuat banner promosi sinematik HD 1280x720 lengkap dengan poster, rating, dan watermark channel!</i>",
            parse_mode=ParseMode.HTML
        )
        return

    query = parts[1].strip()
    status_msg = await msg.reply_text(f"⏳ <i>Meracik banner sinematik untuk: <b>{html.escape(query)}</b>...</i>", parse_mode=ParseMode.HTML)

    wm = _get_user_watermark(chat_id)
    banner_path = None
    try:
        parsed = _engine.parser.parse(query)
        meta = await _engine.enrich_metadata(parsed, query=query)
        poster_src = meta.get("poster_url")

        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            banner_path = tf.name

        _engine.banner_gen.create_banner(
            metadata=meta,
            poster_source=poster_src,
            watermark=wm,
            output_path=banner_path
        )

        title_disp = meta.get("title") or query
        year_disp = f" ({meta['year']})" if meta.get("year") else ""
        caption = (
            f"🎨 <b>Banner Promosi Sinematik HD (1280x720)</b>\n\n"
            f"🎬 <b>{html.escape(title_disp)}{year_disp}</b>\n"
            f"⭐ Rating: {html.escape(str(meta.get('rating') or 'Belum ada'))}\n"
            f"🎭 Genre: {html.escape(str(meta.get('genre') or 'Film'))}\n"
            f"📢 Channel: {html.escape(wm)}\n\n"
            f"<i>Siap dibagikan ke channel atau media sosial untuk promosi!</i>"
        )

        _banner_sessions[chat_id] = {
            "metadata": meta,
            "poster_url": poster_src,
            "watermark": wm,
            "query": query,
            "source_type": "cmd",
            "timestamp": time.time()
        }

        await client.send_photo(
            chat_id=chat_id,
            photo=banner_path,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=get_banner_action_kb(chat_id)
        )
        await status_msg.delete()
    except Exception as e:
        logger.exception("Banner command error")
        await status_msg.edit_text(f"❌ <b>Gagal membuat banner:</b> {html.escape(str(e))}", parse_mode=ParseMode.HTML)
    finally:
        if banner_path and os.path.exists(banner_path):
            try:
                os.remove(banner_path)
            except Exception:
                pass


@app.on_message(filters.command(["setbanner", "bannerpost"]))
async def setbanner_cmd(client: Client, msg: Message):
    chat_id = msg.chat.id
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    text = (msg.text or "").strip().lower()
    parts = text.split()
    curr = _engine.cache.get_setting("banner_post_mode", "on")

    if len(parts) > 1:
        arg = parts[1].strip()
        if arg in ("on", "aktif", "yes", "1"):
            _engine.cache.set_setting("banner_post_mode", "on")
            await msg.reply_text(
                "✅ <b>Mode Banner Promosi: DIAKTIFKAN</b>\n\n"
                "Mulai sekarang, setiap posting film ke channel akan diawali dengan Foto Banner Sinematik HD lalu disusul file video dengan tombol interaktif.",
                parse_mode=ParseMode.HTML
            )
            return
        elif arg in ("off", "mati", "no", "0"):
            _engine.cache.set_setting("banner_post_mode", "off")
            await msg.reply_text(
                "✋ <b>Mode Banner Promosi: DINONAKTIFKAN</b>\n\n"
                "Posting film kembali ke mode 1 pesan video tunggal biasa.",
                parse_mode=ParseMode.HTML
            )
            return

    status_str = "AKTIF (Foto Banner + Video)" if curr != "off" else "NONAKTIF (Video saja)"
    await msg.reply_text(
        f"🎨 <b>Pengaturan Banner Promosi Otomatis:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Status saat ini: <b>{status_str}</b>\n\n"
        f"<b>Format Posting Dua Pesan:</b>\n"
        f"• <b>Pesan 1:</b> Foto Banner Sinematik HD + Caption Sinopsis Lengkap\n"
        f"• <b>Pesan 2:</b> File Video + Tombol [ Gabung ], [ Trailer ], [ Request ], [ Bagikan ]\n\n"
        f"<i>Perintah ganti status:</i>\n"
        f"• <code>/setbanner on</code> (Aktifkan mode banner)\n"
        f"• <code>/setbanner off</code> (Matikan mode banner)",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["broadcast", "siaran"]))
async def broadcast_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    args = msg.text.split(maxsplit=1)
    broadcast_text = args[1].strip() if len(args) > 1 else ""
    is_reply = bool(msg.reply_to_message)

    user_count = _engine.cache.get_bot_users_count()

    if not broadcast_text and not is_reply:
        await msg.reply_text(
            f"📢 <b>Fitur Broadcast Pengumuman</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👥 Total Member Terdaftar: <b>{user_count}</b> user\n\n"
            f"<b>Cara Penggunaan:</b>\n"
            f"1. <b>Kirim Pesan Teks Langsung:</b>\n"
            f"   <code>/broadcast Halo semuanya! Malam ini ada penayangan film terbaru di channel, tonton sekarang!</code>\n\n"
            f"2. <b>Atau Reply Pesan Media:</b>\n"
            f"   Kirim foto / poster / video / teks ke bot ini, lalu <b>Reply</b> pesan tersebut dan ketik <code>/broadcast</code>.",
            parse_mode=ParseMode.HTML
        )
        return

    target_users = _engine.cache.get_all_bot_user_ids()
    if not target_users:
        await msg.reply_text("⚠️ Belum ada member yang terdaftar di database bot.", parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text(
        f"⏳ <b>Memulai broadcast ke {len(target_users)} member...</b>",
        parse_mode=ParseMode.HTML
    )

    start_time = time.time()
    success_count = 0
    blocked_count = 0
    failed_count = 0

    for idx, uid in enumerate(target_users, 1):
        try:
            if is_reply:
                await msg.reply_to_message.copy(chat_id=uid)
            else:
                await client.send_message(
                    chat_id=uid,
                    text=broadcast_text,
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True
                )
            success_count += 1
        except FloodWait as fw:
            await asyncio.sleep(fw.value)
            try:
                if is_reply:
                    await msg.reply_to_message.copy(chat_id=uid)
                else:
                    await client.send_message(chat_id=uid, text=broadcast_text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
                success_count += 1
            except Exception:
                failed_count += 1
        except (UserIsBlocked, InputUserDeactivated):
            blocked_count += 1
        except Exception:
            failed_count += 1

        # Anti-flood small sleep
        await asyncio.sleep(0.15)

        # Update progress every 25 users
        if idx % 25 == 0 or idx == len(target_users):
            try:
                await status_msg.edit_text(
                    f"📡 <b>Proses Broadcast Berjalan...</b>\n"
                    f"Progress: <code>{idx}/{len(target_users)}</code> ({int(idx / len(target_users) * 100)}%)\n"
                    f"✅ Terkirim: <b>{success_count}</b>\n"
                    f"🚫 Diblokir: <b>{blocked_count}</b>\n"
                    f"⚠️ Gagal: <b>{failed_count}</b>",
                    parse_mode=ParseMode.HTML
                )
            except Exception:
                pass

    elapsed = round(time.time() - start_time, 1)
    await status_msg.edit_text(
        f"📢 <b>Broadcast Selesai!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👥 Total Target: <b>{len(target_users)}</b> member\n"
        f"✅ Berhasil Terkirim: <b>{success_count}</b>\n"
        f"🚫 Diblokir / Akun Hapus: <b>{blocked_count}</b>\n"
        f"⚠️ Gagal Lainnya: <b>{failed_count}</b>\n"
        f"⏱️ Waktu Eksekusi: <b>{elapsed} detik</b>",
        parse_mode=ParseMode.HTML
    )


def get_autopost_kb(current_mode: str) -> InlineKeyboardMarkup:
    is_sched = (current_mode == "schedule")
    is_auto = (current_mode in ("on", "auto"))
    is_manual = not (is_sched or is_auto)

    btn_sched_text = "✅ ⏰ Jadwal Prime-Time" if is_sched else "⏰ Jadwal Prime-Time"
    btn_auto_text = "✅ ⚡ Otomatis Instan" if is_auto else "⚡ Otomatis Instan"
    btn_manual_text = "✅ ✋ Manual (Pratinjau Dulu)" if is_manual else "✋ Manual (Pratinjau Dulu)"

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(btn_sched_text, callback_data="autopost:schedule")
        ],
        [
            InlineKeyboardButton(btn_auto_text, callback_data="autopost:on"),
            InlineKeyboardButton(btn_manual_text, callback_data="autopost:off")
        ]
    ])


@app.on_message(filters.command(["autopost", "setautopost", "mode"]))
async def set_autopost_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split(maxsplit=1)

    if len(args) > 1:
        subcmd = args[1].strip().lower()
        if subcmd in ["schedule", "jadwal", "sched", "queue", "primetime", "prime"]:
            _engine.cache.set_setting(f"autopost_{chat_id}", "schedule")
            await msg.reply_text(
                "⏰ <b>Mode Posting PRIME-TIME JADWAL Diaktifkan!</b>\n\n"
                "Mulai sekarang, setiap video yang dikirim ke bot akan otomatis dimasukkan ke antrean prime-time:\n"
                "• <b>Jam Tayang:</b> 16:00, 17:00, 18:00 WIB (Sore) & 20:00, 21:00, 22:00 WIB (Malam).\n"
                "• Jika film > 6, jeda otomatis dibagi rata tiap 30 menit.\n"
                "• Cek antrean live kapan saja dengan perintah <code>/queue</code>.",
                parse_mode=ParseMode.HTML
            )
            return
        elif subcmd in ["on", "auto", "otomatis", "1", "true"]:
            _engine.cache.set_setting(f"autopost_{chat_id}", "on")
            await msg.reply_text(
                "✅ <b>Mode Auto-Post Instan DIAKTIFKAN!</b>\n\n"
                "Mulai sekarang, setiap kali Anda kirim atau forward video film ke bot ini:\n"
                "• Bot akan otomatis merapikan thumbnail & caption.\n"
                "• <b>Langsung otomatis diterbitkan ke channel</b> tanpa perlu klik tombol lagi!\n\n"
                "<i>Untuk mode jadwal, ketik <code>/autopost schedule</code>. Untuk manual, ketik <code>/autopost off</code>.</i>",
                parse_mode=ParseMode.HTML
            )
            return
        elif subcmd in ["off", "manual", "0", "false"]:
            _engine.cache.set_setting(f"autopost_{chat_id}", "off")
            await msg.reply_text(
                "✋ <b>Mode Posting Diubah ke MANUAL!</b>\n\n"
                "Setiap kali Anda kirim/forward video ke bot:\n"
                "• Bot hanya akan mengirimkan pratinjau hasil rapi di chat ini.\n"
                "• Anda bisa memeriksa atau mengedit teks dulu sebelum menekan tombol <b>🚀 Posting ke Channel</b> atau <b>⏰ Jadwal Prime-Time</b>.",
                parse_mode=ParseMode.HTML
            )
            return

    curr = _engine.cache.get_setting(f"autopost_{chat_id}", "off")
    wm = _get_user_watermark(chat_id)
    if curr == "schedule":
        status_label = "⏰ Jadwal Prime-Time (16-18 & 20-22 WIB)"
    elif curr in ("on", "auto"):
        status_label = "⚡ Otomatis Instan (Langsung Terbit ke Channel)"
    else:
        status_label = "✋ Manual (Pratinjau Dulu)"

    text = (
        "⚙️ <b>PENGATURAN MODE POSTING FILM:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• Status Saat Ini: <b>{status_label}</b>\n"
        f"• Channel Tujuan: <b>{wm}</b>\n\n"
        "<b>Pilihan Mode:</b>\n"
        "1. <b>⏰ Jadwal Prime-Time</b>:\n"
        "   Film otomatis disebar merata di jam pulang kerja & malam santai (16:00, 17:00, 18:00 & 20:00, 21:00, 22:00 WIB).\n\n"
        "2. <b>⚡ Otomatis Instan</b>:\n"
        "   Media langsung diterbitkan seketika saat di-upload.\n\n"
        "3. <b>✋ Manual</b>:\n"
        "   Bot memberi pratinjau dulu sebelum Anda tentukan mau langsung terbit atau dijadwalkan.\n\n"
        "👇 <b>Pilih mode posting di bawah:</b>"
    )

    await msg.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=get_autopost_kb(curr)
    )


@app.on_callback_query(filters.regex(r"^autopost:(on|off|schedule)$"))
async def handle_autopost_callback(client: Client, call: CallbackQuery):
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    target_mode = call.matches[0].group(1)

    _engine.cache.set_setting(f"autopost_{chat_id}", target_mode)
    if target_mode == "schedule":
        status_label = "⏰ Jadwal Prime-Time (16-18 & 20-22 WIB)"
    elif target_mode == "on":
        status_label = "⚡ Otomatis Instan (Langsung Terbit ke Channel)"
    else:
        status_label = "✋ Manual (Pratinjau Dulu)"
    wm = _get_user_watermark(chat_id)

    await call.answer(f"Mode posting diubah ke: {status_label}")

    text = (
        "⚙️ <b>PENGATURAN MODE POSTING FILM:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• Status Saat Ini: <b>{status_label}</b>\n"
        f"• Channel Tujuan: <b>{wm}</b>\n\n"
        "<b>Pilihan Mode:</b>\n"
        "1. <b>⏰ Jadwal Prime-Time</b>:\n"
        "   Film otomatis disebar merata di jam pulang kerja & malam santai (16:00, 17:00, 18:00 & 20:00, 21:00, 22:00 WIB).\n\n"
        "2. <b>⚡ Otomatis Instan</b>:\n"
        "   Media langsung diterbitkan seketika saat di-upload.\n\n"
        "3. <b>✋ Manual</b>:\n"
        "   Bot memberi pratinjau di sini dulu. Anda bisa memeriksa atau mengedit teks sebelum memposting.\n\n"
        "👇 <b>Pilih mode posting di bawah:</b>"
    )

    try:
        await call.message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=get_autopost_kb(target_mode)
        )
    except Exception:
        pass


# ================= FORCE-SUBSCRIBE (FSUB) HANDLERS =================
@app.on_message(filters.command(["fsub", "forcesub", "wajibjoin"]))
async def fsub_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split(maxsplit=1)
    if len(args) > 1:
        val = args[1].strip().lower()
        if val in ("on", "aktif", "1", "enable", "true"):
            _engine.cache.set_fsub_status(True)
            await msg.reply_text(
                "✅ <b>Force-Subscribe (FSUB) DIAKTIFKAN!</b>\n\n"
                "Mulai sekarang, member yang belum subscribe channel Anda akan otomatis dikunci dan diwajibkan bergabung terlebih dahulu sebelum bisa request atau mencari film.",
                parse_mode=ParseMode.HTML
            )
            return
        elif val in ("off", "mati", "0", "disable", "false"):
            _engine.cache.set_fsub_status(False)
            await msg.reply_text(
                "🔓 <b>Force-Subscribe (FSUB) DIMATIKAN!</b>\n\n"
                "Semua pengguna (termasuk yang belum join channel) kini bebas mengakses fitur bot tanpa kewajiban bergabung channel.",
                parse_mode=ParseMode.HTML
            )
            return

    curr_status = _engine.cache.get_fsub_status()
    status_str = "🔒 Aktif (Wajib Join Channel)" if curr_status else "🔓 Mati (Bebas Akses)"
    wm = _get_user_watermark(chat_id)

    text = (
        "📢 <b>PENGATURAN FORCE-SUBSCRIBE (FSUB):</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• Status Saat Ini: <b>{status_str}</b>\n"
        f"• Channel Target: <b>{wm}</b>\n\n"
        "Fitur ini mewajibkan setiap user untuk bergabung ke channel Anda sebelum dapat:\n"
        "• Melakukan Request Film\n"
        "• Menggunakan fitur Pencarian Film (/cari)\n"
        "• Menonton daftar episode serial\n\n"
        "<i>Gunakan tombol di bawah untuk menyalakan/mematikan FSUB:</i>"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Aktifkan FSUB" if not curr_status else "🔒 FSUB Sudah Aktif", callback_data="fsub:on"),
            InlineKeyboardButton("🔓 Matikan FSUB" if curr_status else "✅ FSUB Sudah Mati", callback_data="fsub:off")
        ]
    ])
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


@app.on_callback_query(filters.regex(r"^fsub:(on|off)$"))
async def cb_fsub_toggle(client: Client, call: CallbackQuery):
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return
    mode = call.matches[0].group(1) == "on"
    _engine.cache.set_fsub_status(mode)
    status_str = "🔒 Aktif (Wajib Join Channel)" if mode else "🔓 Mati (Bebas Akses)"
    wm = _get_user_watermark(call.message.chat.id)
    await call.answer(f"FSUB diubah: {status_str}")

    text = (
        "📢 <b>PENGATURAN FORCE-SUBSCRIBE (FSUB):</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• Status Saat Ini: <b>{status_str}</b>\n"
        f"• Channel Target: <b>{wm}</b>\n\n"
        "Fitur ini mewajibkan setiap user untuk bergabung ke channel Anda sebelum dapat:\n"
        "• Melakukan Request Film\n"
        "• Menggunakan fitur Pencarian Film (/cari)\n"
        "• Menonton daftar episode serial\n\n"
        "<i>Gunakan tombol di bawah untuk menyalakan/mematikan FSUB:</i>"
    )
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Aktifkan FSUB" if not mode else "🔒 FSUB Sudah Aktif", callback_data="fsub:on"),
            InlineKeyboardButton("🔓 Matikan FSUB" if mode else "✅ FSUB Sudah Mati", callback_data="fsub:off")
        ]
    ])
    try:
        await call.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^fsub_retry$"))
async def cb_fsub_retry(client: Client, call: CallbackQuery):
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    first_name = call.from_user.first_name if call.from_user else "Sobat Film"
    chat_id = call.message.chat.id

    is_sub = await check_fsub_member(client, user_id, chat_id)
    if not is_sub:
        await call.answer("❌ Kamu belum terdeteksi bergabung di channel kami. Silakan klik tombol 'Gabung Channel' di atas dulu ya!", show_alert=True)
        return

    await call.answer("🎉 Terima kasih sudah bergabung! Akses bot kini telah terbuka.", show_alert=True)
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}"

    unlocked_text = (
        f"🎉 <b>Akses Terbuka! Selamat Datang, {first_name}!</b>\n\n"
        f"Terima kasih telah bergabung di channel resmi kami <b>@{clean_wm}</b> 🎬🍿\n\n"
        f"🔍 <b>Sekarang kamu bisa bebas menikmati fitur bot:</b>\n"
        f"• <b>Request Film:</b> Tekan tombol di bawah untuk mengajukan judul film favoritmu.\n"
        f"• <b>Cari Film Cepat:</b> Ketik <code>/cari [judul film]</code> di sini.\n"
        f"• <b>Katalog Lengkap:</b> Buka pinned message di channel kami.\n\n"
        f"<i>Silakan pilih aksi yang ingin kamu lakukan:</i>"
    )
    unlocked_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("💬 Request Film Sekarang", callback_data="btn_start_request")],
        [InlineKeyboardButton("🔍 Cari Film Instan", switch_inline_query_current_chat="")],
        [InlineKeyboardButton("📌 Buka Katalog Channel", url=channel_url)]
    ])
    try:
        await call.message.edit_text(unlocked_text, parse_mode=ParseMode.HTML, reply_markup=unlocked_kb)
    except Exception:
        await call.message.reply_text(unlocked_text, parse_mode=ParseMode.HTML, reply_markup=unlocked_kb)


# ================= PRIME-TIME QUEUE HANDLERS =================
@app.on_message(filters.command(["queue", "jadwal", "antrean"]))
async def queue_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return
    ensure_scheduler_worker(client)
    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    pending = _engine.cache.get_pending_scheduled_posts()
    text, kb = format_queue_dashboard(pending, wm)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)


async def post_schedule_to_channel_action(client: Client, chat_id: int) -> Tuple[bool, str, Optional[str]]:
    """Posts the current prime-time upcoming queue announcement to the channel."""
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "").lstrip("@").strip()
    if not clean_wm or not wm.startswith("@"):
        return False, "⚠️ <b>Channel belum diatur!</b> Gunakan <code>/setwatermark @namachannel</code> terlebih dahulu.", None

    pending = _engine.cache.get_pending_scheduled_posts()
    if not pending:
        return False, "📭 <b>Antrean kosong!</b> Tidak ada film yang sedang dijadwalkan untuk diposting.", None

    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "") or ""
    ann_text, ann_kb = format_schedule_announcement(pending, wm, bot_uname)

    try:
        channel_target = f"@{clean_wm}"
        sent = await client.send_message(
            chat_id=channel_target,
            text=ann_text,
            reply_markup=ann_kb,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )
        if sent:
            await _apply_channel_post_styling(channel_target, sent.id, ann_kb)
        post_link = f"https://t.me/{clean_wm}/{sent.id}" if getattr(sent, "id", None) else f"https://t.me/{clean_wm}"
        return True, (
            f"✅ <b>Jadwal Tayang Berhasil Diposting ke Channel @{clean_wm}!</b>\n\n"
            f"📊 Total film dijadwalkan: <b>{len(pending)} film</b>\n"
            f"👉 <a href=\"{post_link}\">Lihat Postingan Jadwal di Channel</a>"
        ), post_link
    except Exception as e:
        logger.error(f"Failed to post schedule announcement: {e}")
        return False, f"❌ <b>Gagal memposting jadwal ke channel:</b> {e}\n\n<i>Pastikan bot sudah dijadikan Administrator di channel @{clean_wm} dengan izin kirim pesan.</i>", None


@app.on_callback_query(filters.regex(r"^sched_post_schedule$"))
async def cb_sched_post_schedule(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    ok, text, post_link = await post_schedule_to_channel_action(client, chat_id)
    if ok:
        await call.answer("✅ Jadwal berhasil diposting ke channel!", show_alert=False)
        await call.message.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    else:
        await call.answer("Gagal memposting jadwal.", show_alert=True)
        await call.message.reply_text(text, parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["postjadwal", "broadcastjadwal"]))
async def post_jadwal_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    ok, text, post_link = await post_schedule_to_channel_action(client, chat_id)
    await msg.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


@app.on_message(filters.command(["recoverqueue", "recoveriqueue", "pulihkanantrean", "restorequeue"]))
async def recover_queue_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    user_id = msg.from_user.id if msg.from_user else chat_id

    # 1. If replied directly to a json document:
    if msg.reply_to_message and msg.reply_to_message.document and msg.reply_to_message.document.file_name.lower().endswith(".json"):
        status_msg = await msg.reply_text("⏳ <i>Sedang membaca file backup yang di-reply...</i>", parse_mode=ParseMode.HTML)
        temp_file = await msg.reply_to_message.download()
        try:
            with open(temp_file, "r", encoding="utf-8") as f:
                content = f.read()
            imported = _engine.cache.import_scheduled_posts_json(content)
            if imported > 0:
                await sync_queue_backup_to_owner(client)
                ensure_scheduler_worker(client)
                pending = _engine.cache.get_pending_scheduled_posts()
                items_preview = []
                for i, p in enumerate(pending[:8], 1):
                    dt = datetime.datetime.fromtimestamp(p["scheduled_timestamp"], WIB).strftime("%d %b, %H:%M WIB")
                    items_preview.append(f"<b>#{i}.</b> 🎬 <b>{p['title']}</b> (🕒 <code>{dt}</code>)")
                list_str = "\n".join(items_preview)
                if len(pending) > 8:
                    list_str += f"\n<i>...dan {len(pending) - 8} film lainnya.</i>"
                await status_msg.edit_text(
                    f"🎉 <b>[PEMULIHAN ANTREAN BERHASIL]</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"✅ Berhasil memulihkan <b>{imported} film</b> dari file <code>{msg.reply_to_message.document.file_name}</code>!\n"
                    f"📊 Total antrean aktif: <b>{len(pending)} film</b>\n\n"
                    f"📋 <b>Daftar Antrean Tayang:</b>\n{list_str}\n\n"
                    f"<i>Ketik <code>/queue</code> untuk melihat antrean lengkap.</i>",
                    parse_mode=ParseMode.HTML
                )
                return
            else:
                await status_msg.edit_text("ℹ️ File antrean valid, namun seluruh film di dalamnya sudah ada di antrean aktif.")
                return
        except Exception as e:
            await status_msg.edit_text(f"❌ Gagal memulihkan dari file: <code>{e}</code>", parse_mode=ParseMode.HTML)
            return
        finally:
            try:
                os.remove(temp_file)
            except Exception:
                pass

    # 2. Set interactive state and ask user to forward/upload the JSON file
    _user_states[user_id] = "waiting_queue_backup"
    await msg.reply_text(
        "📥 <b>PULIHKAN ANTREAN — SILAKAN FORWARD FILE JSON</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Silakan <b>teruskan (forward)</b> atau <b>kirimkan file <code>antrean_backup.json</code></b> ke bot ini sekarang!\n\n"
        "💡 <b>Langkah Mudah:</b>\n"
        "1. Cari pesan file <code>antrean_backup.json</code> di riwayat chat ini.\n"
        "2. Tekan & tahan file tersebut, lalu pilih <b>Forward (Teruskan)</b> ke bot ini.\n"
        "<i>(Atau Reply file tersebut langsung dengan perintah <code>/recoverqueue</code>)</i>\n\n"
        "❌ Ketik <code>/cancel</code> jika ingin membatalkan.",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^sched_refresh$"))
async def cb_sched_refresh(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return
    wm = _get_user_watermark(call.message.chat.id)
    pending = _engine.cache.get_pending_scheduled_posts()
    text, kb = format_queue_dashboard(pending, wm)
    await call.answer("🔄 Antrean diperbarui!")
    try:
        await call.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^sched_recover$"))
async def cb_sched_recover(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    user_id = call.from_user.id if call.from_user else chat_id
    _user_states[user_id] = "waiting_queue_backup"
    await call.answer("📥 Menunggu file antrean_backup.json...")
    await call.message.reply_text(
        "📥 <b>PULIHKAN ANTREAN — SILAKAN FORWARD FILE JSON</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Silakan <b>teruskan (forward)</b> atau <b>kirimkan file <code>antrean_backup.json</code></b> ke bot ini sekarang!\n\n"
        "💡 <b>Langkah Mudah:</b>\n"
        "1. Cari pesan file <code>antrean_backup.json</code> di riwayat chat ini.\n"
        "2. Tekan & tahan file tersebut, lalu pilih <b>Forward (Teruskan)</b> ke bot ini.\n"
        "<i>(Atau Reply file tersebut langsung dengan perintah <code>/recoverqueue</code>)</i>\n\n"
        "❌ Ketik <code>/cancel</code> jika ingin membatalkan.",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^sched_clear_all$"))
async def cb_sched_clear_all(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return
    count = _engine.cache.clear_all_scheduled_posts()
    asyncio.create_task(sync_queue_backup_to_owner(client))
    await call.answer(f"🗑 {count} film dihapus dari antrean!", show_alert=True)
    wm = _get_user_watermark(call.message.chat.id)
    text, kb = format_queue_dashboard([], wm)
    try:
        await call.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^sched_flush_all$"))
async def cb_sched_flush_all(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    pending = _engine.cache.get_pending_scheduled_posts()
    if not pending:
        await call.answer("Antrean kosong, tidak ada film untuk diterbitkan.", show_alert=True)
        return

    await call.answer(f"⚡ Menerbitkan {len(pending)} film sekarang...", show_alert=False)
    success = 0
    for item in pending:
        try:
            await publish_video_to_channel(
                client=client,
                chat_id=item["chat_id"],
                video_file_id=item["video_file_id"],
                caption_text=item["caption_text"],
                metadata=item["metadata"],
                watermark=item["watermark"],
                update_pin=True
            )
            _engine.cache.mark_scheduled_post_done(item["id"])
            success += 1
            await asyncio.sleep(2.0)
        except Exception as pe:
            logger.error(f"Error flushing scheduled post {item['id']}: {pe}")

    asyncio.create_task(sync_queue_backup_to_owner(client))
    wm = _get_user_watermark(call.message.chat.id)
    rem = _engine.cache.get_pending_scheduled_posts()
    text, kb = format_queue_dashboard(rem, wm)
    try:
        await call.message.edit_text(
            f"✅ <b>Selesai!</b> {success} film berhasil diterbitkan ke channel.\n\n" + text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb
        )
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^sched:(\d+)$"))
async def cb_sched_add_movie(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Khusus Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    if not job:
        if call.message and call.message.video:
            cap = call.message.caption or ""
            parsed_meta = _engine.extract_metadata(cap, "")
            job = {
                "caption_text": cap,
                "metadata": parsed_meta,
                "filename": parsed_meta.get("title") or "Film",
                "sent_msg": call.message
            }
        else:
            await call.answer("Job pratinjau sudah kadaluarsa. Silakan kirim ulang video.", show_alert=True)
            return

    wm = _get_user_watermark(chat_id)
    if not wm.startswith("@") or len(wm) <= 1:
        await call.answer("Channel belum diatur. Gunakan /setwatermark @namachannel", show_alert=True)
        return

    meta = job.get("metadata", {})
    title_meta = meta.get("title") or job.get("filename") or "Film"
    video_fid = job.get("video_fid")
    if not video_fid and job.get("sent_msg") and getattr(job["sent_msg"], "video", None):
        video_fid = job["sent_msg"].video.file_id
    if not video_fid and call.message and getattr(call.message, "video", None):
        video_fid = call.message.video.file_id
    if not video_fid and job.get("video_msg"):
        vm = job["video_msg"]
        vm_m = getattr(vm, "video", None) or getattr(vm, "document", None)
        video_fid = getattr(vm_m, "file_id", None)

    if not video_fid:
        await call.answer("❌ Video tidak ditemukan dalam job.", show_alert=True)
        return

    row_id = _engine.cache.add_scheduled_post(
        chat_id=chat_id,
        video_file_id=video_fid,
        caption_text=job["caption_text"],
        metadata=meta,
        watermark=wm,
        title=title_meta
    )
    asyncio.create_task(sync_queue_backup_to_owner(client))

    pending = _engine.cache.get_pending_scheduled_posts()
    this_item = next((p for p in pending if p["id"] == row_id), None)
    sched_str = "Segera"
    if this_item:
        sched_dt = datetime.datetime.fromtimestamp(this_item["scheduled_timestamp"], WIB)
        sched_str = sched_dt.strftime("%d %b %Y, %H:%M WIB")

    await call.answer("✅ Film dimasukkan ke antrean Prime-Time!", show_alert=True)
    await call.message.reply_text(
        f"⏰ <b>Film Berhasil Dijadwalkan ke Prime-Time!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 <b>Judul:</b> {title_meta}\n"
        f"📢 <b>Channel:</b> {wm}\n"
        f"🕒 <b>Jadwal Tayang:</b> <b>{sched_str}</b>\n"
        f"📊 <b>Posisi Antrean:</b> #{len(pending)}\n\n"
        f"<i>Ketik <code>/queue</code> untuk melihat antrean lengkap.</i>",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["stats", "statistik", "analitik"]))
async def stats_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    target_wm = args[0] if args else _get_user_watermark(chat_id)
    clean_wm = (target_wm or "").lstrip("@").strip().lower()

    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/stats @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    stats = _engine.cache.get_catalog_stats(clean_wm)
    if not stats or stats.get("total", 0) == 0:
        await msg.reply_text(
            f"ℹ️ <b>Katalog @{clean_wm} masih kosong.</b>\n"
            f"Ketik <code>/synckatalog</code> terlebih dahulu untuk membaca film dari channel.",
            parse_mode=ParseMode.HTML
        )
        return

    genres_text = "\n".join(f"  • {g}: <b>{c} film</b>" for g, c in stats["top_genres"]) if stats.get("top_genres") else "  <i>Belum terdata</i>"
    qualities_text = "\n".join(f"  • {q}: <b>{c} film</b>" for q, c in stats["qualities"]) if stats.get("qualities") else "  <i>Belum terdata</i>"
    decades_text = "\n".join(f"  • {d}: <b>{c} film</b>" for d, c in stats["decades"]) if stats.get("decades") else "  <i>Belum terdata</i>"

    top_text = ""
    if stats.get("top_rated"):
        top_lines = []
        for i, m in enumerate(stats["top_rated"], 1):
            t_name = m.get("title") or "Film"
            t_year = f" ({m.get('year')})" if m.get("year") else ""
            t_rate = m.get("rating") or "?"
            t_link = f"https://t.me/{clean_wm}/{m.get('message_id')}" if m.get("message_id") else f"https://t.me/{clean_wm}"
            top_lines.append(f"  {i}. <a href=\"{t_link}\">{t_name}{t_year}</a> - ⭐ <b>{t_rate}</b>")
        top_text = "\n".join(top_lines)
    else:
        top_text = "  <i>Belum ada data rating</i>"

    text = (
        f"📊 <b>STATISTIK KOLEKSI FILM CHANNEL</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📢 <b>Channel:</b> @{clean_wm}\n"
        f"🎬 <b>Total Koleksi:</b> <b>{stats['total']}</b> judul film unik\n"
        f"🛡️ <b>Kesiapan Restore:</b> <b>{stats['with_file_id']}/{stats['total']}</b> film ({stats['backup_ready_pct']}%)\n"
        f"⭐ <b>Rata-rata Rating:</b> ⭐ <b>{stats['avg_rating']}</b> / 10 ({stats['rated_count']} film terdata)\n\n"
        f"🎭 <b>TOP 5 GENRE TERBANYAK:</b>\n"
        f"{genres_text}\n\n"
        f"🎞️ <b>DISTRIBUSI KUALITAS:</b>\n"
        f"{qualities_text}\n\n"
        f"🗓️ <b>ERA & TAHUN RILIS:</b>\n"
        f"{decades_text}\n\n"
        f"🏆 <b>FILM DENGAN RATING TERTINGGI:</b>\n"
        f"{top_text}\n\n"
        f"📌 <i>Data dihitung otomatis dari database katalog film channel Anda.</i>"
    )

    await msg.reply_text(text, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


# ==========================================================================
# EDITORIAL FEATURES (Top 10 / Film Acak / Digest Mingguan)
# Semua fitur ini HANYA menambah pesan baru — format rich article channel
# tidak diubah sama sekali.
# ==========================================================================
_MEDALS = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]


def build_top10_payload(clean_wm: str, picks: List[Dict[str, Any]], heading: str = "🏆 TOP 10 FILM RATING TERTINGGI") -> Tuple[str, Optional[InlineKeyboardMarkup]]:
    """Bentuk teks + tombol untuk post Top 10 (dipakai /top10 dan digest otomatis)."""
    lines = [
        f"{heading}",
        "━━━━━━━━━━━━━━━━━━━━",
        f"📢 <b>@{clean_wm}</b> • <i>Pilihan terbaik dari koleksi kami</i>",
        ""
    ]
    for idx, m in enumerate(picks[:10]):
        medal = _MEDALS[idx] if idx < len(_MEDALS) else f"{idx + 1}."
        title = html.escape(m.get("title") or "Film")
        year = f" ({m['year']})" if m.get("year") else ""
        rating = m.get("rating_value") or 0
        r_txt = f"⭐ {rating:.1f}" if rating else "⭐ -"
        mid = m.get("message_id")
        if mid:
            lines.append(f"{medal} <a href=\"https://t.me/{clean_wm}/{mid}\"><b>{title}</b>{year}</a> — {r_txt}")
        else:
            lines.append(f"{medal} <b>{title}</b>{year} — {r_txt}")

    lines.append("")
    lines.append("🍿 <i>Ketuk judul untuk langsung menonton.</i>")

    buttons = []
    row = []
    for m in picks[:6]:
        mid = m.get("message_id")
        if not mid:
            continue
        label = (m.get("title") or "Film")[:22]
        row.append(InlineKeyboardButton(f"🎬 {label}", url=f"https://t.me/{clean_wm}/{mid}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(f"📢 Buka Semua Film @{clean_wm}", url=f"https://t.me/{clean_wm}")])

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


@app.on_message(filters.command(["top10", "top", "terbaik"]))
async def top10_cmd(client: Client, msg: Message):
    """Posting daftar Top 10 film rating tertinggi ke channel."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    target_wm = args[0] if args else _get_user_watermark(chat_id)
    clean_wm = (target_wm or "").lstrip("@").strip().lower()
    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/top10 @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    picks = _engine.cache.get_top_picks(clean_wm, limit=10)
    if not picks:
        await msg.reply_text(
            f"ℹ️ <b>Belum ada film dengan rating</b> di @{clean_wm}.\n"
            f"<i>Rating terisi otomatis saat film diposting ulang / tersedia di TMDb.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    text, kb = build_top10_payload(clean_wm, picks)
    status = await msg.reply_text("📤 <i>Mempublikasikan Top 10 ke channel...</i>", parse_mode=ParseMode.HTML)
    try:
        sent = await client.send_message(
            chat_id=f"@{clean_wm}",
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True
        )
        await status.edit_text(
            f"✅ <b>Top 10 berhasil dipublikasikan ke @{clean_wm}!</b>\n\n"
            f"👉 <a href=\"https://t.me/{clean_wm}/{sent.id}\">Lihat postingan</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )
    except Exception as e:
        logger.warning(f"Gagal posting Top 10: {e}")
        await status.edit_text(
            f"❌ <b>Gagal posting ke @{clean_wm}:</b> <code>{html.escape(str(e)[:150])}</code>",
            parse_mode=ParseMode.HTML
        )


@app.on_message(filters.command(["acak", "random", "shuffle", "pilihkan"]))
async def random_movie_cmd(client: Client, msg: Message):
    """Pilih 1 film acak dari katalog — buat bingung mau nonton apa."""
    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    clean_wm = _get_user_watermark(chat_id).lstrip("@").strip().lower()
    genre_hint = " ".join(args) if args else ""

    movie = _engine.cache.pick_random_movie(clean_wm, genre_hint=genre_hint) if clean_wm else None
    if not movie:
        await msg.reply_text(
            "🎲 <b>Belum bisa memilih film.</b>\n"
            "<i>Katalog channel masih kosong atau genre yang diminta tidak ada. "
            "Coba <code>/acak</code> tanpa genre.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    title = html.escape(movie.get("title") or "Film")
    year = f" ({movie['year']})" if movie.get("year") else ""
    mid = movie.get("message_id")
    link = f"https://t.me/{clean_wm}/{mid}" if mid else f"https://t.me/{clean_wm}"

    await msg.reply_text(
        f"🎲 <b>PILIHAN FILM MALAM INI</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 <b>{title}</b>{year}\n"
        f"⭐ <b>{html.escape(str(movie.get('rating') or '-'))}</b> • 🎭 {html.escape(str(movie.get('genre') or '-'))}\n\n"
        f"👉 <a href=\"{link}\">Klik untuk menonton</a>\n\n"
        f"<i>Bingung mau nonton apa? Biar bot yang pilihkan 🍿</i>",
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🍿 Tonton Sekarang", url=link)],
            [InlineKeyboardButton("🎲 Acak Lagi", callback_data="random_again")],
        ])
    )


@app.on_callback_query(filters.regex(r"^random_again$"))
async def cb_random_again(client: Client, call: CallbackQuery):
    """Tombol 'Acak Lagi' — pilih ulang film acak tanpa perlu ketik ulang."""
    chat_id = call.message.chat.id
    clean_wm = _get_user_watermark(chat_id).lstrip("@").strip().lower()
    movie = _engine.cache.pick_random_movie(clean_wm) if clean_wm else None
    if not movie:
        await call.answer("Katalog masih kosong.", show_alert=True)
        return
    title = html.escape(movie.get("title") or "Film")
    year = f" ({movie['year']})" if movie.get("year") else ""
    mid = movie.get("message_id")
    link = f"https://t.me/{clean_wm}/{mid}" if mid else f"https://t.me/{clean_wm}"
    await call.answer("🎲 Pilihan baru!")
    try:
        await call.message.edit_text(
            f"🎲 <b>PILIHAN FILM MALAM INI</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 <b>{title}</b>{year}\n"
            f"⭐ <b>{html.escape(str(movie.get('rating') or '-'))}</b> • 🎭 {html.escape(str(movie.get('genre') or '-'))}\n\n"
            f"👉 <a href=\"{link}\">Klik untuk menonton</a>\n\n"
            f"<i>Bingung mau nonton apa? Biar bot yang pilihkan 🍿</i>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🍿 Tonton Sekarang", url=link)],
                [InlineKeyboardButton("🎲 Acak Lagi", callback_data="random_again")],
            ])
        )
    except Exception:
        pass


async def publish_weekly_digest(client: Client, chat_id: int, clean_wm: str) -> bool:
    """Kirim digest mingguan (Top 10) ke channel. Dipanggil manual via /digest atau scheduler."""
    picks = _engine.cache.get_top_picks(clean_wm, limit=10)
    if not picks:
        return False
    stats = _engine.cache.get_catalog_stats(clean_wm) or {}
    total = stats.get("total", 0)
    avg = stats.get("avg_rating", 0)

    heading = "🏆 TOP 10 FILM PILIHAN MINGGU INI"
    text, kb = build_top10_payload(clean_wm, picks, heading=heading)
    if total:
        text += f"\n\n📊 <i>Total koleksi: {total} film • Rata-rata rating {avg}/10</i>"

    try:
        await client.send_message(
            chat_id=f"@{clean_wm}",
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
            disable_web_page_preview=True
        )
        return True
    except Exception as e:
        logger.warning(f"Weekly digest gagal dikirim ke @{clean_wm}: {e}")
        return False


@app.on_message(filters.command(["digest", "weekly", "topminggu"]))
async def digest_cmd(client: Client, msg: Message):
    """Atur / kirim digest Top 10 mingguan."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = [a.lower() for a in (msg.text.split()[1:] if msg.text else [])]
    clean_wm = _get_user_watermark(chat_id).lstrip("@").strip().lower()
    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/setwatermark @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    key = f"digest_enabled_{clean_wm}"
    mode = args[0] if args else ""

    if mode in ("on", "off"):
        _engine.cache.set_setting(key, mode)
        state = "✅ <b>Aktif</b> — dikirim otomatis tiap Senin 19:00 WIB" if mode == "on" else "⏸️ <b>Nonaktif</b>"
        await msg.reply_text(
            f"📅 <b>Digest Mingguan Top 10</b>\n"
            f"📢 Channel: @{clean_wm}\n"
            f"Status: {state}",
            parse_mode=ParseMode.HTML
        )
        return

    if mode in ("now", "kirim", "send"):
        ok = await publish_weekly_digest(client, chat_id, clean_wm)
        await msg.reply_text(
            "✅ <b>Digest mingguan berhasil dikirim ke channel!</b>" if ok
            else "⚠️ <b>Gagal mengirim digest.</b> Pastikan katalog punya film dengan rating.",
            parse_mode=ParseMode.HTML
        )
        return

    enabled = _engine.cache.get_setting(key, "on")
    last_sent = _engine.cache.get_setting(f"digest_last_{clean_wm}", "-")
    await msg.reply_text(
        f"📅 <b>DIGEST MINGGUAN TOP 10</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📢 <b>Channel:</b> @{clean_wm}\n"
        f"⚙️ <b>Status:</b> {'✅ Aktif' if enabled == 'on' else '⏸️ Nonaktif'}\n"
        f"🕖 <b>Jadwal:</b> Setiap <b>Senin 19:00 WIB</b>\n"
        f"📤 <b>Terakhir dikirim:</b> <code>{html.escape(last_sent)}</code>\n\n"
        f"<b>Perintah:</b>\n"
        f"• <code>/digest on</code> — nyalakan otomatis\n"
        f"• <code>/digest off</code> — matikan otomatis\n"
        f"• <code>/digest now</code> — kirim sekarang\n"
        f"• <code>/top10</code> — posting Top 10 seketika",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["resetcloud", "pulihkandata", "fixcloud"]))
async def reset_cloud_cmd(client: Client, msg: Message):
    """Bersihkan tabel katalog di Supabase lalu isi ulang dari katalog lokal.

    Aman: butuh konfirmasi `ya`, dan menolak jika katalog lokal terlalu sedikit.
    """
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = [a.lower() for a in (msg.text.split()[1:] if msg.text else [])]
    clean_wm = _get_user_watermark(chat_id).lstrip("@").strip().lower()
    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur.", parse_mode=ParseMode.HTML)
        return

    if "ya" not in args:
        local_count = 0
        try:
            local_count = len(_engine.cache.get_deduplicated_catalog(clean_wm))
        except Exception:
            pass
        cloud_count = -1
        try:
            cloud_count = await _engine.cache.cloud.async_count_cloud_catalog()
        except Exception:
            pass
        await msg.reply_text(
            f"🧹 <b>BERSIHKAN KATALOG CLOUD</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"💾 <b>Film di database lokal:</b> {local_count}\n"
            f"☁️ <b>Film di Supabase:</b> {cloud_count if cloud_count >= 0 else 'tidak tersedia'}\n\n"
            f"<b>Apa yang akan dilakukan:</b>\n"
            f"1. Menghapus semua baris katalog di Supabase\n"
            f"2. Mengisi ulang dari katalog lokal\n"
            f"3. Membuat index unik baru yang bersih\n\n"
            f"⚠️ <i>Pastikan jumlah lokal sudah benar (jalankan /synckatalog dulu).</i>\n\n"
            f"Ketik <code>/resetcloud ya</code> untuk melanjutkan.",
            parse_mode=ParseMode.HTML
        )
        return

    status = await msg.reply_text("🧹 <i>Membersihkan & mengisi ulang katalog cloud...</i>", parse_mode=ParseMode.HTML)
    res = await _engine.cache.async_rebuild_cloud_catalog(clean_wm, min_movies=10)
    if res.get("ok"):
        await status.edit_text(
            f"✅ <b>KATALOG CLOUD BERHASIL DIBERSIHKAN</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🗑️ <b>Baris lama dihapus:</b> {res.get('deleted')}\n"
            f"☁️ <b>Film diunggah ulang:</b> {res.get('pushed')}/{res.get('local')}\n\n"
            f"<i>Sekarang restart bot — log harus menampilkan jumlah film yang sama, bukan 0.</i>",
            parse_mode=ParseMode.HTML
        )
    else:
        await status.edit_text(
            f"⚠️ <b>Gagal / dibatalkan:</b>\n"
            f"<code>{html.escape(str(res.get('reason') or 'tidak diketahui')[:300])}</code>\n\n"
            f"💾 Lokal: {res.get('local')} film • ☁️ Terhapus: {res.get('deleted')} • ⬆️ Terkirim: {res.get('pushed')}",
            parse_mode=ParseMode.HTML
        )


@app.on_message(filters.command(["healthcheck", "auditkatalog", "audit"]))
async def healthcheck_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    target_wm = args[0] if args else _get_user_watermark(chat_id)
    clean_wm = (target_wm or "").lstrip("@").strip().lower()

    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/healthcheck @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text(
        f"🩺 <b>Memulai Audit Kesehatan Channel @{clean_wm}...</b>\n\n"
        f"<i>Memeriksa apakah postingan film masih ada atau sudah terhapus/takedown di Telegram...</i>",
        parse_mode=ParseMode.HTML
    )

    try:
        movies = _engine.cache.get_deduplicated_catalog(clean_wm)
        if not movies:
            await auto_hydrate_channel_catalog(client, clean_wm)
            movies = _engine.cache.get_deduplicated_catalog(clean_wm)

        if not movies:
            await status_msg.edit_text(f"ℹ️ Katalog @{clean_wm} kosong.", parse_mode=ParseMode.HTML)
            return

        total_checked = len(movies)
        dead_ids = []
        batch_size = 100
        msg_ids = [m["message_id"] for m in movies if m.get("message_id")]

        for i in range(0, len(msg_ids), batch_size):
            batch = msg_ids[i:i + batch_size]
            try:
                fetched = await client.get_messages(clean_wm, message_ids=batch)
                if not isinstance(fetched, list):
                    fetched = [fetched]
                for req_id, ch_m in zip(batch, fetched):
                    if not ch_m or getattr(ch_m, "empty", False):
                        dead_ids.append(req_id)
            except Exception as be:
                logger.warning(f"Healthcheck batch error: {be}")
            await asyncio.sleep(0.05)

        dead_count = len(dead_ids)
        if dead_count > 0:
            _engine.cache.delete_movie_posts(dead_ids)
            await update_pinned_catalog(client, f"@{clean_wm}", chat_id=chat_id)
            if chat_id and chat_id > 0:
                await send_or_update_backup_document(client, chat_id, clean_wm, is_auto=True)

        healthy_count = total_checked - dead_count
        await status_msg.edit_text(
            f"✅ <b>AUDIT KESEHATAN CHANNEL SELESAI</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"📊 <b>Total Film Diperiksa:</b> {total_checked} postingan\n"
            f"💚 <b>Postingan Sehat & Aktif:</b> {healthy_count} film\n"
            f"🗑️ <b>Post Terhapus / Link Mati:</b> {dead_count} postingan dibersihkan\n\n"
            f"📌 <i>Pinned Catalog A-Z dan file backup telah otomatis disinkronkan sehingga bebas dari link mati!</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.exception("Healthcheck error")
        await status_msg.edit_text(f"❌ <b>Gagal menjalankan audit:</b> <code>{e}</code>", parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["pingsupabase", "keepalive"]))
async def ping_supabase_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text("⏳ <i>Mengirim ping keepalive ke Supabase Cloud...</i>", parse_mode=ParseMode.HTML)
    t0 = time.time()
    res = await _engine.cache.async_ping_supabase_keepalive()
    dur = (time.time() - t0) * 1000

    if res.get("success"):
        methods_str = ", ".join(res.get("methods", []))
        ts = res.get("timestamp", "-")
        text = (
            "⚡ <b>SUPABASE KEEPALIVE BERHASIL!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Status:</b> 🟢 Aktif & Terkoneksi\n"
            f"• <b>Metode:</b> <code>{methods_str}</code>\n"
            f"• <b>Latensi:</b> <code>{dur:.1f}ms</code>\n"
            f"• <b>Waktu Ping:</b> <code>{ts}</code>\n\n"
            "🛡️ <i>Database Supabase Anda diping otomatis setiap 24 jam agar <b>TIDAK PERNAH DIJEDA (PAUSE)</b> oleh sistem 7-hari Supabase Free Plan!</i>"
        )
    else:
        err = res.get("error", "Koneksi tidak diaktifkan / konfigurasi belum lengkap")
        text = (
            "⚠️ <b>SUPABASE KEEPALIVE GAGAL</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• <b>Penyebab:</b> <code>{html.escape(str(err))}</code>\n\n"
            "💡 <i>Pastikan DATABASE_URL atau SUPABASE_URL & SUPABASE_KEY terpasang dengan benar di .env / Render environment!</i>"
        )
    await status_msg.edit_text(text, parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["retarget", "updateposts", "updatebuttons"]))
async def retarget_posts_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "").lstrip("@").strip().lower()

    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/setwatermark @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    status_msg = await msg.reply_text(
        f"⏳ <b>Menyiapkan Pembaruan Tombol Massal di @{clean_wm}...</b>\n\n"
        f"<i>Bot akan memperbarui tombol [ Gabung ], [ Trailer ], [ Request ], dan [ Bagikan ] pada semua postingan lama di channel agar sinkron dengan pengaturan saat ini.</i>",
        parse_mode=ParseMode.HTML
    )

    try:
        movies = _engine.cache.get_deduplicated_catalog(clean_wm)
        if not movies:
            await status_msg.edit_text(f"ℹ️ Tidak ada film di katalog @{clean_wm}.", parse_mode=ParseMode.HTML)
            return

        total_posts = len(movies)
        updated_count = 0
        bot_user = getattr(client, "me", None)
        bot_uname = bot_user.username if bot_user else ""
        req_link = _get_user_request_link(chat_id, bot_username=bot_uname)
        channel_url = f"https://t.me/{clean_wm}"

        await status_msg.edit_text(
            f"🚀 <b>Mulai Memperbarui Tombol {total_posts} Film di @{clean_wm}...</b>\n"
            f"⏱️ <i>Jeda anti-spam 1.2 detik per edit agar aman dari limit Telegram.</i>",
            parse_mode=ParseMode.HTML
        )

        for idx, m in enumerate(movies, 1):
            m_id = m.get("message_id")
            if not m_id:
                continue

            t_title = m.get("title") or "Film"
            t_year = m.get("year")
            t_disp = f"{t_title} ({t_year})" if t_year else t_title

            share_text = f"Nonton film {t_disp} di @{clean_wm}!"
            share_url = f"https://t.me/share/url?url={urllib.parse.quote(channel_url)}&text={urllib.parse.quote(share_text)}"
            new_kb = build_channel_post_keyboard(
                watermark=f"@{clean_wm}",
                title=t_title,
                year=t_year,
                request_link=req_link
            )

            for attempt in range(3):
                try:
                    await client.edit_message_reply_markup(
                        chat_id=f"@{clean_wm}",
                        message_id=m_id,
                        reply_markup=new_kb
                    )
                    await _apply_channel_post_styling(f"@{clean_wm}", m_id, new_kb)
                    updated_count += 1
                    break
                except FloodWait as fw:
                    await asyncio.sleep(fw.value + 2)
                except Exception as ee:
                    logger.debug(f"Skip edit markup for msg {m_id}: {ee}")
                    break

            if idx % 10 == 0 or idx == total_posts:
                try:
                    pct = int((idx / total_posts) * 100)
                    await status_msg.edit_text(
                        f"⏳ <b>Memperbarui Tombol Postingan di @{clean_wm}...</b>\n\n"
                        f"📊 <b>Progres:</b> {idx}/{total_posts} film ({pct}%)\n"
                        f"✅ <b>Berhasil:</b> {updated_count} postingan\n"
                        f"⏱️ <i>Jeda anti-spam aktif...</i>",
                        parse_mode=ParseMode.HTML
                    )
                except Exception:
                    pass

            await asyncio.sleep(1.2)

        # Update Pinned Catalog in channel so its Request Film button is also refreshed
        try:
            await update_pinned_catalog(client, clean_wm, chat_id=chat_id)
        except Exception as pe:
            logger.warning(f"Could not refresh pinned catalog during retarget: {pe}")

        await status_msg.edit_text(
            f"🎉 <b>PEMBARUAN TOMBOL MASSAL SELESAI!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"✅ <b>Postingan Diperbarui:</b> {updated_count} film\n"
            f"📌 <b>Pinned Catalog:</b> Tombol request ikut diperbarui!\n\n"
            f"<i>Semua tombol di channel sekarang sudah memakai link bot request terbaru!</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.exception("Retarget error")
        await status_msg.edit_text(f"❌ <b>Gagal memperbarui tombol:</b> <code>{e}</code>", parse_mode=ParseMode.HTML)


async def send_channel_recommendation(client: Client, channel_username: str, chat_id: Optional[int] = None) -> Optional[Message]:
    import random
    clean_wm = (channel_username or "").lstrip("@").strip().lower()
    if not clean_wm:
        return None

    movies = _engine.cache.get_deduplicated_catalog(clean_wm)
    if not movies:
        return None

    rated_movies = []
    for m in movies:
        r_str = m.get("rating") or ""
        m_num = re.search(r"([\d\.]+)", str(r_str))
        if m_num:
            try:
                if float(m_num.group(1)) >= 6.5:
                    rated_movies.append(m)
            except ValueError:
                pass

    chosen = random.choice(rated_movies) if rated_movies else random.choice(movies)

    c_title = chosen.get("title") or "Film"
    c_year = chosen.get("year")
    c_disp = f"{c_title} ({c_year})" if c_year else c_title
    c_rate = chosen.get("rating") or "Belum dinilai"
    c_genre = chosen.get("genre") or "Umum"
    c_qual = chosen.get("quality") or "1080p FHD"
    c_msg_id = chosen.get("message_id")
    watch_url = f"https://t.me/{clean_wm}/{c_msg_id}" if c_msg_id else f"https://t.me/{clean_wm}"

    caption = chosen.get("caption") or ""
    synopsis_excerpt = ""
    m_syn = re.search(r"<blockquote[^>]*>(.*?)</blockquote>", caption, flags=re.S)
    if m_syn:
        synopsis_excerpt = re.sub(r"<[^>]+>", "", m_syn.group(1)).strip()
        if len(synopsis_excerpt) > 200:
            synopsis_excerpt = synopsis_excerpt[:197] + "..."

    highlight_text = (
        f"🍿 <b>REKOMENDASI FILM HARI INI</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 <b>{c_disp}</b>\n"
        f"⭐ <b>Rating:</b> ⭐ <b>{c_rate}</b>\n"
        f"🎭 <b>Genre:</b> {c_genre}\n"
        f"🎞️ <b>Kualitas:</b> {c_qual}\n"
    )
    if synopsis_excerpt:
        highlight_text += f"\n<blockquote expandable>{synopsis_excerpt}</blockquote>\n"
    highlight_text += f"\n🍿 <i>Mau nonton sekarang? Langsung klik tombol di bawah untuk menuju ke videonya!</i>"

    btn_watch = InlineKeyboardButton("🎬 Tonton Film Ini Sekarang", url=watch_url)
    btn_watch.style = "primary"
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
    search_url = f"https://t.me/{bot_uname}?start=cari" if bot_uname else f"https://t.me/{clean_wm}"
    btn_search = InlineKeyboardButton("🔍 Cari Koleksi Film Lainnya", url=search_url)
    btn_search.style = "success"
    hl_kb = InlineKeyboardMarkup([
        [btn_watch],
        [btn_search]
    ])

    sent_hl = await client.send_message(
        chat_id=f"@{clean_wm}",
        text=highlight_text,
        reply_markup=hl_kb,
        parse_mode=ParseMode.HTML
    )
    if sent_hl:
        await _apply_expandable_caption(f"@{clean_wm}", sent_hl.id, highlight_text, hl_kb)
        await _send_channel_divider(client, chat_id or 0, f"@{clean_wm}")

    return sent_hl


@app.on_message(filters.command(["rekomendasi", "highlight", "filmhariini"]))
async def rekomendasi_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    target_wm = args[0] if args else _get_user_watermark(chat_id)
    clean_wm = (target_wm or "").lstrip("@").strip().lower()

    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/rekomendasi @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    try:
        sent_hl = await send_channel_recommendation(client, clean_wm, chat_id=chat_id)
        if sent_hl:
            post_link = f"https://t.me/{clean_wm}/{sent_hl.id}"
            await msg.reply_text(
                f"✅ <b>Rekomendasi Film Berhasil Diposting ke @{clean_wm}!</b>\n\n"
                f"👉 <a href=\"{post_link}\">Lihat Postingan Rekomendasi di Channel</a>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
        else:
            await msg.reply_text(f"ℹ️ Tidak ada film di katalog @{clean_wm} untuk direkomendasikan.", parse_mode=ParseMode.HTML)
    except Exception as e:
        logger.exception("Rekomendasi error")
        await msg.reply_text(f"❌ Gagal memposting rekomendasi: <code>{e}</code>", parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["sethighlight", "autohighlight"]))
async def set_highlight_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "").lstrip("@").strip().lower()
    args = msg.text.split(maxsplit=1)

    if len(args) > 1:
        subcmd = args[1].strip().lower()
        if subcmd in ["on", "1", "aktif"]:
            _engine.cache.set_setting(f"highlight_{clean_wm}", "on")
            await msg.reply_text("✅ <b>Rekomendasi Film Otomatis Diaktifkan!</b>\n\nBot akan otomatis memilih dan memposting 1 film pilihan ke channel setiap hari.", parse_mode=ParseMode.HTML)
            return
        elif subcmd in ["off", "0", "mati"]:
            _engine.cache.set_setting(f"highlight_{clean_wm}", "off")
            await msg.reply_text("⏹️ <b>Rekomendasi Film Otomatis Dinonaktifkan.</b>", parse_mode=ParseMode.HTML)
            return

    curr = _engine.cache.get_setting(f"highlight_{clean_wm}", "off")
    st_text = "Aktif (On)" if curr == "on" else "Mati (Off)"
    await msg.reply_text(
        f"⚙️ <b>PENGATURAN REKOMENDASI FILM HARIAN</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Status saat ini: <b>{st_text}</b>\n"
        f"• Channel target: <b>@{clean_wm}</b>\n\n"
        f"<b>Perintah:</b>\n"
        f"• <code>/sethighlight on</code> (Aktifkan posting harian otomatis)\n"
        f"• <code>/sethighlight off</code> (Matikan posting harian otomatis)\n"
        f"• <code>/rekomendasi</code> (Kirim postingan rekomendasi sekarang)",
        parse_mode=ParseMode.HTML
    )


async def _daily_highlight_worker(client: Client):
    """Background worker: automatically posts daily film highlight if enabled."""
    while True:
        try:
            await asyncio.sleep(4 * 3600)  # Check every 4 hours
            clean_wm = (CHANNEL_WATERMARK or "@film_indonesia1").lstrip("@").strip().lower()
            if clean_wm:
                is_on = _engine.cache.get_setting(f"highlight_{clean_wm}", "off") == "on"
                if is_on:
                    last_str = _engine.cache.get_setting(f"last_highlight_ts_{clean_wm}", "0")
                    now_ts = int(time.time())
                    if now_ts - int(last_str) >= 86400:
                        await send_channel_recommendation(client, clean_wm)
                        _engine.cache.set_setting(f"last_highlight_ts_{clean_wm}", str(now_ts))
        except Exception as e:
            logger.debug(f"Daily highlight worker: {e}")


async def _supabase_keepalive_worker():
    """Background worker: automatically pings Supabase every 24 hours to prevent 7-day free tier pause."""
    try:
        await asyncio.sleep(20)  # Initial wait on boot
        while True:
            try:
                if _engine.cache.cloud.is_enabled:
                    res = await _engine.cache.async_ping_supabase_keepalive()
                    if res.get("success"):
                        logger.info("🛡️ Supabase auto-keepalive executed successfully (anti 7-day pause active).")
                await asyncio.sleep(86400)  # Ping every 24 hours
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Supabase keepalive worker loop warning: {e}")
                await asyncio.sleep(3600)  # Retry in 1 hour on error
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.warning(f"Supabase keepalive worker fatal error: {e}")


def _seconds_until_next_wib_time(target_hour: int = 3, target_minute: int = 0) -> float:
    """Calculate seconds until the next occurrence of target_hour:target_minute in WIB (UTC+7)."""
    tz_wib = datetime.timezone(datetime.timedelta(hours=7))
    now = datetime.datetime.now(tz_wib)
    target = now.replace(hour=target_hour, minute=target_minute, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return max(1.0, (target - now).total_seconds())


async def _daily_backup_worker(client: Client):
    """Background worker: automatically sends a consolidated backup JSON to admin once daily at 03:00 WIB.
    Replaces spamming backup files on every single post with a clean once-daily overnight sync.
    """
    try:
        await asyncio.sleep(20)  # Initial wait on boot
        while True:
            sleep_sec = _seconds_until_next_wib_time(target_hour=3, target_minute=0)
            hours = int(sleep_sec // 3600)
            minutes = int((sleep_sec % 3600) // 60)
            logger.info(f"Daily backup scheduled in {hours}h {minutes}m (03:00 WIB)")
            await asyncio.sleep(sleep_sec)

            try:
                clean_wm = (CHANNEL_WATERMARK or "@film_indonesia1").lstrip("@").strip().lower()
                target_ids = set(ADMIN_USER_IDS) | {1166479771} | set(_ABSOLUTE_ADMIN_IDS)
                cached_admins = _engine.cache.get_admin_ids()
                target_ids.update(cached_admins)

                for admin_id in target_ids:
                    if admin_id and int(admin_id) > 0:
                        try:
                            await send_or_update_backup_document(client, int(admin_id), clean_wm, is_auto=True)
                            logger.info(f"Daily 03:00 WIB backup JSON delivered to admin {admin_id}")
                        except Exception as ae:
                            logger.warning(f"Could not deliver daily backup to admin {admin_id}: {ae}")
            except Exception as be:
                logger.error(f"Error executing daily 03:00 WIB backup: {be}")

            # Sleep 65s so it won't re-trigger within the same 03:00 minute
            await asyncio.sleep(65)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.warning(f"Daily backup worker fatal error: {e}")


def parse_movie_from_channel_message(msg: Message) -> Optional[Dict[str, Any]]:
    caption = getattr(msg, "caption", "") or getattr(msg, "text", "") or ""
    plain = re.sub(r"<[^>]+>", "", caption).strip() if caption else ""

    # Instant rejection for non-movie posts, announcements, and pinned catalog messages
    first_check_line = plain.splitlines()[0][:200] if plain else ""
    if is_invalid_movie_title(first_check_line, caption):
        return None

    media = msg.video or msg.document or msg.photo
    if not media and not caption:
        return None

    # Check if media is a real video or video document
    has_video = bool(msg.video)
    if msg.document:
        mime = getattr(msg.document, "mime_type", "") or ""
        fname = getattr(msg.document, "file_name", "") or ""
        if mime.startswith("video/") or re.search(r"\.(mp4|mkv|avi|webm|mov)$", fname, re.I):
            has_video = True

    # If it has NO video file, it MUST have an explicit movie header 🎬 and a 4-digit release year
    if not has_video:
        if not re.search(r"🎬\s*[^\n]+", plain) or not re.search(r"\b(19\d\d|20\d\d)\b", plain):
            return None

    title, year, rating, genre, quality = None, None, None, None, None

    if plain:
        m_head = re.search(r"🎬\s*([^\n\(•]+)(?:\s*\((\d{4})\))?", plain)
        if m_head:
            cand = m_head.group(1).strip()
            if not is_invalid_movie_title(cand, plain):
                title = cand
                if m_head.group(2):
                    try:
                        year = int(m_head.group(2))
                    except ValueError:
                        pass

        if not year:
            m_year = re.search(r"(?:Tahun|🗓️)[^\d\n]*(\d{4})", plain, re.I)
            if m_year:
                try:
                    year = int(m_year.group(1))
                except ValueError:
                    pass

        m_rate = re.search(r"⭐[^\d\n]*([\d\.]+(?:/\d+)?)", plain)
        if m_rate:
            rating = m_rate.group(1).strip()

        m_genre = re.search(r"(?:🎭|Genre)[^\n:]*:\s*([^\n]+)", plain, re.I)
        if m_genre:
            genre = m_genre.group(1).strip()

        m_qual = re.search(r"(?:🎞️|Kualitas|Resolusi)[^\n:]*:\s*([^\n]+)", plain, re.I)
        if m_qual:
            quality = m_qual.group(1).strip()

        # Only fall back to first line if the post actually has a real video file attached!
        if not title and has_video:
            lines = [l.strip() for l in plain.split("\n") if l.strip() and not l.startswith("━")]
            if lines:
                first_line = lines[0]
                if not is_invalid_movie_title(first_line, plain):
                    parsed_line = _engine.parser.parse(first_line)
                    cand_title = parsed_line.get("title")
                    if cand_title and not is_invalid_movie_title(cand_title, plain):
                        title = cand_title
                        if not year and parsed_line.get("year"):
                            year = parsed_line["year"]
                        if not quality and parsed_line.get("resolution"):
                            quality = parsed_line["resolution"]

    if not title and has_video:
        file_name = getattr(media, "file_name", "") or ""
        if file_name:
            parsed = _engine.parser.parse(file_name)
            cand_title = parsed.get("title")
            if cand_title and not is_invalid_movie_title(cand_title, plain or file_name):
                title = cand_title
                if not year and parsed.get("year"):
                    year = parsed.get("year")
                if not quality and parsed.get("resolution"):
                    quality = parsed.get("resolution")

    if not title or is_invalid_movie_title(title, plain):
        return None

    f_id = getattr(media, "file_id", None)
    if not f_id and getattr(msg, "photo", None):
        f_id = msg.photo.file_id

    return {
        "title": title,
        "year": year,
        "rating": rating,
        "genre": genre,
        "quality": quality,
        "message_id": msg.id,
        "caption": caption,
        "file_id": f_id
    }


def hydrate_catalog_from_telegraph(channel_username: str = "film_indonesia1") -> int:
    """Fallback self-healing hydration: parses Telegraph catalog pages to populate database.
    Guarantees 230+ movies are instantly available even if channel message fetching fails or cloud is empty."""
    clean_chan = (channel_username or "film_indonesia1").lstrip("@").strip().lower()
    index_url = "https://telegra.ph/KATALOG-FILM-FILM-INDONESIA1-10-24"
    try:
        req = urllib.request.Request(index_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            html_txt = resp.read().decode("utf-8")
            subpages = re.findall(r'href=[\"\'](/Katalog-[^\"\']+)[\"\']', html_txt)
    except Exception as ie:
        logger.warning(f"Telegraph index fetch failed: {ie}")
        return 0

    added = 0
    for sp in subpages:
        url = f"https://telegra.ph{sp}"
        try:
            r = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(r, timeout=10) as resp:
                content = resp.read().decode("utf-8")
                for m in re.finditer(r'<a\s+href=[\"\']https://t.me/([^/]+)/(\d+)[\"\'][^>]*>(.*?)</a>', content, re.S):
                    chan = m.group(1).lower()
                    mid = int(m.group(2))
                    raw_title = re.sub(r'<[^>]+>', '', m.group(3)).strip()
                    raw_title = re.sub(r'^[🎬🎥🍿\s]+', '', raw_title).strip()
                    t, y, k = normalize_movie_title_and_year(raw_title)
                    if not t:
                        continue
                    if not _engine.cache.find_movie_by_msg_id(chan, mid):
                        _engine.cache.save_movie_post(
                            title=t,
                            year=y,
                            channel_username=chan,
                            message_id=mid
                        )
                        added += 1
        except Exception as se:
            logger.debug(f"Telegraph subpage {url} error: {se}")
    logger.info(f"Telegraph fallback hydration added {added} movies to catalog.")
    return added


async def auto_hydrate_channel_catalog(
    client: Client,
    channel_username: str,
    scan_limit: int = 5000
) -> int:
    """Scans channel history in fast batches to populate the local database cache with all existing movies.
    Ensures that when a bot restarts or redeploys, it never loses older movies from the catalog.
    """
    clean_channel = (channel_username or "").lstrip("@").strip().lower()
    if not clean_channel:
        return 0

    chat = None
    try:
        chat = await client.get_chat(channel_username)
    except Exception:
        pass

    db_max = 0
    try:
        m_list = _engine.cache.get_deduplicated_catalog(clean_channel)
        if m_list:
            db_max = max((m.get("message_id") or 0) for m in m_list)
    except Exception:
        db_max = 0

    pin_id = chat.pinned_message.id if (chat and getattr(chat, "pinned_message", None)) else 0
    if not pin_id:
        stored_pin = _engine.cache.get_setting(f"pinned_catalog_{clean_channel}", "")
        pin_id = int(stored_pin) if stored_pin and stored_pin.isdigit() else 2000

    max_id = max(db_max + 150, pin_id + 500, 3000)

    start_id = max(1, max_id - scan_limit)
    batch_size = 50
    scanned_movies = 0

    for batch_start in range(start_id, max_id + 1, batch_size):
        batch_ids = list(range(batch_start, min(batch_start + batch_size, max_id + 1)))
        try:
            msgs = await client.get_messages(channel_username, message_ids=batch_ids)
            if not isinstance(msgs, list):
                msgs = [msgs]
            for ch_msg in msgs:
                if not ch_msg or getattr(ch_msg, "empty", False):
                    continue
                if getattr(ch_msg, "service", None) or getattr(ch_msg, "pinned_message", None):
                    continue
                msg_text = getattr(ch_msg, "text", "") or getattr(ch_msg, "caption", "") or ""
                if is_invalid_movie_title(msg_text[:60], msg_text):
                    continue

                info = parse_movie_from_channel_message(ch_msg)
                if info:
                    scanned_movies += 1
                    _engine.cache.save_movie_post(
                        title=info["title"],
                        year=info["year"],
                        rating=info["rating"],
                        genre=info["genre"],
                        quality=info["quality"],
                        channel_username=clean_channel,
                        message_id=info["message_id"],
                        caption=info["caption"],
                        file_id=info.get("file_id")
                    )
        except FloodWait as fw:
            logger.warning(f"FloodWait during catalog hydration: {fw.value}s")
            await asyncio.sleep(fw.value + 1)
        except Exception as be:
            logger.debug(f"Hydration batch fetch error: {be}")
        await asyncio.sleep(0.25)

    if scanned_movies == 0 and len(_engine.cache.get_deduplicated_catalog(clean_channel)) < 20:
        logger.info(f"Channel scan returned 0. Triggering fallback Telegraph catalog hydration for @{clean_channel}...")
        telegraph_added = await asyncio.to_thread(hydrate_catalog_from_telegraph, clean_channel)
        scanned_movies += telegraph_added

    _engine.cache.set_setting(f"synced_{clean_channel}", "yes")
    return scanned_movies


def _homepage_setting_key(clean_channel: str, name: str) -> str:
    return f"homepage_{name}_{clean_channel}"


def _homepage_today_schedule(clean_channel: str) -> List[Tuple[str, str]]:
    """Pending scheduled posts for today in WIB, capped to two entries."""
    try:
        now = datetime.datetime.now(WIB)
        start = datetime.datetime.combine(now.date(), datetime.time.min, tzinfo=WIB)
        end = start + datetime.timedelta(days=1)
        slots = []
        for post in _engine.cache.get_pending_scheduled_posts():
            watermark = (post.get("watermark") or "").lstrip("@").strip().lower()
            if watermark != clean_channel:
                continue
            try:
                timestamp = int(post.get("scheduled_timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if not (start.timestamp() <= timestamp < end.timestamp()):
                continue
            title = post.get("title") or (post.get("metadata") or {}).get("title") or "Film"
            label = datetime.datetime.fromtimestamp(timestamp, WIB).strftime("%H:%M")
            slots.append((label, str(title)))
            if len(slots) >= 2:
                break
        return slots
    except Exception as exc:
        logger.debug(f"Could not build homepage schedule: {exc}")
        return []


async def _pin_single_channel_message(
    client: Client,
    channel_username: str,
    message_id: int,
    old_ids: Optional[List[int]] = None
) -> None:
    """Leaves exactly one pinned message and removes the pin service notices."""
    stray_ids = [mid for mid in (old_ids or []) if mid and mid != message_id]
    if stray_ids:
        try:
            await client.delete_messages(channel_username, stray_ids)
        except Exception as de:
            logger.warning(f"Could not delete older pinned messages {stray_ids}: {de}")

    try:
        await client.unpin_all_chat_messages(channel_username)
        pinned_res = await client.pin_chat_message(
            chat_id=channel_username,
            message_id=message_id,
            disable_notification=True
        )
        if pinned_res and getattr(pinned_res, "id", None) and (
            getattr(pinned_res, "service", None) or getattr(pinned_res, "pinned_message", None)
        ):
            try:
                await client.delete_messages(channel_username, [pinned_res.id])
            except Exception:
                pass

        try:
            service_ids = []
            async for message in client.get_chat_history(channel_username, limit=10):
                if message and message.id != message_id and (
                    getattr(message, "service", None) or getattr(message, "pinned_message", None)
                ):
                    service_ids.append(message.id)
            if service_ids:
                await client.delete_messages(channel_username, service_ids)
                logger.info(f"Cleaned {len(service_ids)} service messages in {channel_username}: {service_ids}")
        except Exception:
            pass
    except Exception as pe:
        logger.warning(f"Pin management error in {channel_username}: {pe}")


async def _http_edit_homepage_media(
    bot_token: str,
    chat_id: str,
    message_id: int,
    image_path: str,
    caption: str,
    keyboard: Any,
) -> bool:
    """Fast HTTP Bot API editMessageMedia fallback when Pyrogram DC5 media upload lags or times out."""
    if not bot_token or not image_path or not os.path.exists(image_path):
        return False
    clean_chat = str(chat_id).strip()
    if not clean_chat.startswith("@") and not clean_chat.startswith("-"):
        clean_chat = f"@{clean_chat}"

    def _sync_edit():
        import uuid as _uuid

        boundary = f"----WebKitFormBoundary{_uuid.uuid4().hex}"
        body = bytearray()

        def _field(name: str, value: str):
            body.extend(f"--{boundary}\r\n".encode())
            body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            body.extend(value.encode("utf-8"))
            body.extend(b"\r\n")

        media_obj = {
            "type": "photo",
            "media": "attach://homepage_photo",
            "caption": caption,
            "parse_mode": "HTML",
        }
        _field("chat_id", clean_chat)
        _field("message_id", str(int(message_id)))
        _field("media", json.dumps(media_obj))
        markup = _build_bot_api_reply_markup(keyboard) if keyboard else None
        if markup:
            _field("reply_markup", json.dumps(markup))

        body.extend(f"--{boundary}\r\n".encode())
        body.extend(b'Content-Disposition: form-data; name="homepage_photo"; filename="homepage.jpg"\r\n')
        body.extend(b"Content-Type: image/jpeg\r\n\r\n")
        with open(image_path, "rb") as _f:
            body.extend(_f.read())
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode())

        req = urllib.request.Request(
            f"https://api.telegram.org/bot{bot_token}/editMessageMedia",
            data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        res = await asyncio.to_thread(_sync_edit)
        if res and res.get("ok"):
            return True
        desc = str((res or {}).get("description") or "").lower()
        if "message is not modified" in desc:
            return True
        logger.warning(f"HTTP editMessageMedia homepage rejected: {res}")
        return False
    except urllib.error.HTTPError as he:
        err_body = he.read().decode("utf-8", errors="ignore")
        if "message is not modified" in err_body.lower():
            return True
        logger.warning(f"HTTP editMessageMedia homepage HTTP {he.code}: {err_body}")
        return False
    except Exception as exc:
        logger.warning(f"HTTP editMessageMedia homepage error: {exc}")
        return False


async def update_pinned_homepage(
    client: Client,
    channel_username: str,
    movies: List[Dict[str, Any]],
    telegraph_url: str = "",
    bot_username: str = "",
    chat_id: Optional[int] = None
) -> bool:
    """Create or refresh the photo homepage pinned post.

    Returns True when the pinned post is in a good state (including "old photo
    kept because refresh failed"). Returns False only when no homepage could be
    created, so the caller may use the legacy text catalog.
    """
    clean_channel = (channel_username or "").lstrip("@").strip().lower()
    if not clean_channel or not movies:
        return False

    lock = _homepage_locks.setdefault(clean_channel, asyncio.Lock())
    async with lock:
        newest = _engine.cache.get_newest_movies(clean_channel, 5)
        if not newest:
            return False
        # Jaga-jaga: pastikan film dengan message_id terbesar (paling baru) selalu di nomor 1.
        newest = [m for m in newest if m.get("message_id")]
        newest.sort(key=lambda m: int(m.get("message_id") or 0), reverse=True)
        total = len(movies)
        title_label = _engine.cache.get_setting(
            _homepage_setting_key(clean_channel, "title"), "FILM INDONESIA"
        ) or "FILM INDONESIA"
        subtitle_label = _engine.cache.get_setting(
            _homepage_setting_key(clean_channel, "subtitle"), "Pusat Film Indonesia"
        ) or "Pusat Film Indonesia"

        stored_key = _homepage_setting_key(clean_channel, "msg")
        sig_key = _homepage_setting_key(clean_channel, "sig")
        caption_sig_key = _homepage_setting_key(clean_channel, "caption_sig")
        stored_raw = _engine.cache.get_setting(stored_key, "")
        stored_id = int(stored_raw) if stored_raw.isdigit() else None

        pinned_message = None
        try:
            chat_info = await client.get_chat(channel_username)
            pinned_message = getattr(chat_info, "pinned_message", None)
        except Exception as ce:
            logger.warning(f"Could not read pinned message for @{clean_channel}: {ce}")

        target_id = stored_id
        target_message = pinned_message if (pinned_message and pinned_message.id == target_id) else None
        if target_id and target_message is None:
            try:
                target_message = await client.get_messages(channel_username, target_id)
                if getattr(target_message, "empty", False):
                    target_message = None
            except Exception:
                target_message = None

        if (
            (not target_message or not getattr(target_message, "photo", None))
            and pinned_message
            and getattr(pinned_message, "photo", None)
        ):
            target_id = pinned_message.id
            target_message = pinned_message

        is_photo = bool(target_id and target_message and getattr(target_message, "photo", None))
        existing_homepage = bool(stored_id or is_photo)

        old_text_id = None
        if pinned_message and not getattr(pinned_message, "photo", None):
            pin_text = (getattr(pinned_message, "text", "") or getattr(pinned_message, "caption", "") or "").upper()
            if "KATALOG" in pin_text:
                old_text_id = pinned_message.id

        try:
            assets = await asyncio.to_thread(
                resolve_homepage_assets, _engine.cache, newest, _engine.tmdb_service
            )
            signature = homepage_signature(clean_channel, assets, total)
            schedule = _homepage_today_schedule(clean_channel)
            caption = build_homepage_caption(
                newest, clean_channel, total, schedule=schedule,
                channel_title=title_label, subtitle=subtitle_label
            )
            search_url = (
                f"https://t.me/{bot_username}?start=cari"
                if bot_username else f"https://t.me/{clean_channel}"
            )
            request_url = _get_user_request_link(chat_id or 0, bot_username=bot_username)
            keyboard = build_homepage_keyboard(
                clean_channel, total, telegraph_url=telegraph_url,
                bot_username=bot_username, request_url=request_url,
                search_url=search_url
            )
            keyboard_sig = "|".join(
                f"{getattr(button, 'text', '')}:{getattr(button, 'url', '')}"
                for row in keyboard.inline_keyboard for button in row
            )
            caption_signature = hashlib.sha1(f"{caption}\n{keyboard_sig}".encode("utf-8")).hexdigest()
        except Exception as build_error:
            logger.warning(f"Homepage build failed for @{clean_channel}: {build_error}")
            _engine.cache.set_setting(
                _homepage_setting_key(clean_channel, "last_error"), str(build_error)
            )
            return existing_homepage

        if is_photo and not pinned_message:
            try:
                pinned_message = (await client.get_chat(channel_username)).pinned_message
            except Exception:
                pinned_message = None

        if (
            is_photo
            and _engine.cache.get_setting(sig_key, "") == signature
            and _engine.cache.get_setting(caption_sig_key, "") == caption_signature
        ):
            return True

        if is_photo and _engine.cache.get_setting(sig_key, "") == signature:
            try:
                await client.edit_message_caption(
                    chat_id=channel_username,
                    message_id=target_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard
                )
                await _apply_channel_post_styling(channel_username, target_id, keyboard)
                _engine.cache.set_setting(caption_sig_key, caption_signature)
                _engine.cache.set_setting(stored_key, str(target_id))
                _engine.cache.set_setting(f"pinned_catalog_{clean_channel}", str(target_id))
                return True
            except Exception as ce:
                logger.warning(f"Homepage caption edit failed for @{clean_channel}: {ce}")

        image_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
                image_path = tmp.name
            await asyncio.to_thread(
                _homepage_renderer.render, assets, clean_channel, total, image_path,
                title_label, subtitle_label
            )

            if is_photo:
                edited_media = False
                try:
                    await asyncio.wait_for(
                        client.edit_message_media(
                            chat_id=channel_username,
                            message_id=target_id,
                            media=InputMediaPhoto(
                                media=image_path,
                                caption=caption,
                                parse_mode=ParseMode.HTML
                            ),
                            reply_markup=keyboard
                        ),
                        timeout=20.0
                    )
                    await _apply_channel_post_styling(channel_username, target_id, keyboard)
                    edited_media = True
                except Exception as media_error:
                    logger.warning(
                        f"Pyrogram editMessageMedia failed for @{clean_channel}: {media_error}; "
                        f"trying HTTP Bot API editMessageMedia..."
                    )
                    if BOT_TOKEN:
                        edited_media = await _http_edit_homepage_media(
                            BOT_TOKEN, channel_username, target_id, image_path, caption, keyboard
                        )

                if edited_media:
                    _engine.cache.set_setting(stored_key, str(target_id))
                    _engine.cache.set_setting(sig_key, signature)
                    _engine.cache.set_setting(caption_sig_key, caption_signature)
                    _engine.cache.set_setting(f"pinned_catalog_{clean_channel}", str(target_id))
                    _engine.cache.set_setting(_homepage_setting_key(clean_channel, "last_error"), "")
                    if not pinned_message or pinned_message.id != target_id:
                        await _pin_single_channel_message(client, channel_username, target_id)
                    return True
                logger.warning(
                    f"Homepage editMessageMedia failed for @{clean_channel}, "
                    f"falling back to a new pinned post."
                )

            sent = await client.send_photo(
                chat_id=channel_username,
                photo=image_path,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=keyboard
            )
            target_id = sent.id
            await _apply_channel_post_styling(channel_username, target_id, keyboard)

            old_ids = [mid for mid in (stored_id, old_text_id, target_message.id if target_message else None) if mid]
            await _pin_single_channel_message(client, channel_username, target_id, old_ids)

            _engine.cache.set_setting(stored_key, str(target_id))
            _engine.cache.set_setting(sig_key, signature)
            _engine.cache.set_setting(caption_sig_key, caption_signature)
            _engine.cache.set_setting(f"pinned_catalog_{clean_channel}", str(target_id))
            _engine.cache.set_setting(_homepage_setting_key(clean_channel, "last_error"), "")
            logger.info(f"Homepage pinned in @{clean_channel} (msg {target_id})")
            return True
        except Exception as error:
            logger.error(f"Homepage render/publish failed for @{clean_channel}: {error}")
            _engine.cache.set_setting(
                _homepage_setting_key(clean_channel, "last_error"), str(error)
            )
            return existing_homepage
        finally:
            if image_path and os.path.exists(image_path):
                try:
                    os.remove(image_path)
                except Exception:
                    pass


async def send_homepage_preview(
    client: Client,
    chat_id: int,
    channel_username: str,
    bot_username: str = ""
) -> bool:
    """Render the homepage and send it to an admin DM without touching the channel."""
    clean_channel = (channel_username or "").lstrip("@").strip().lower()
    movies = _engine.cache.get_deduplicated_catalog(clean_channel)
    if not movies:
        await client.send_message(
            chat_id,
            "🔎 Database lokal kosong. Memindai channel untuk mengambil katalog... "
            "Ini bisa memakan waktu beberapa menit."
        )
        try:
            await auto_hydrate_channel_catalog(client, clean_channel)
        except Exception as exc:
            logger.warning(f"Preview hydration failed for @{clean_channel}: {exc}")
        movies = _engine.cache.get_deduplicated_catalog(clean_channel)
    newest = [m for m in _engine.cache.get_newest_movies(clean_channel, 5) if m.get("message_id")]
    if not movies or not newest:
        await client.send_message(chat_id, "❌ Katalog masih kosong. Tidak ada film untuk preview.")
        return False

    telegraph_url = ""
    cached_path = _engine.cache.get_setting(f"telegraph_path_{clean_channel}", "")
    if cached_path:
        telegraph_url = f"https://telegra.ph/{cached_path}"
    if not telegraph_url:
        try:
            telegraph_url = await asyncio.to_thread(
                publish_or_update_telegraph_catalog,
                movies, clean_channel, _engine.cache, bot_username
            ) or ""
        except Exception as exc:
            logger.debug(f"Could not prepare Telegraph catalog for preview: {exc}")

    title_label = _engine.cache.get_setting(
        _homepage_setting_key(clean_channel, "title"), "FILM INDONESIA"
    ) or "FILM INDONESIA"
    subtitle_label = _engine.cache.get_setting(
        _homepage_setting_key(clean_channel, "subtitle"), "Pusat Film Indonesia"
    ) or "Pusat Film Indonesia"
    image_path = None
    try:
        assets = await asyncio.to_thread(
            resolve_homepage_assets, _engine.cache, newest, _engine.tmdb_service
        )
        caption = build_homepage_caption(
            newest, clean_channel, len(movies),
            schedule=_homepage_today_schedule(clean_channel),
            channel_title=title_label, subtitle=subtitle_label
        )
        search_url = (
            f"https://t.me/{bot_username}?start=cari"
            if bot_username else f"https://t.me/{clean_channel}"
        )
        keyboard = build_homepage_keyboard(
            clean_channel, len(movies), telegraph_url=telegraph_url,
            bot_username=bot_username,
            request_url=_get_user_request_link(chat_id, bot_username=bot_username),
            search_url=search_url
        )
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
            image_path = tmp.name
        await asyncio.to_thread(
            _homepage_renderer.render, assets, clean_channel, len(movies), image_path,
            title_label, subtitle_label
        )
        await client.send_photo(
            chat_id=chat_id,
            photo=image_path,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=keyboard
        )
        return True
    except Exception as exc:
        logger.error(f"Homepage preview failed: {exc}")
        await client.send_message(chat_id, f"❌ Preview gagal: {html.escape(str(exc))}")
        return False
    finally:
        if image_path and os.path.exists(image_path):
            try:
                os.remove(image_path)
            except Exception:
                pass


async def update_pinned_catalog(
    client: Client,
    channel_username: str,
    chat_id: Optional[int] = None,
    old_catalog_ids: Optional[List[int]] = None
) -> int:
    """Update or create the pinned alphabetical A-Z catalog in the channel.
    Guarantees that older duplicate catalog messages are deleted and unpinned,
    leaving strictly ONE clean pinned catalog in the channel.
    """
    clean_channel = (channel_username or "").lstrip("@").strip().lower()
    if not clean_channel:
        return 0

    movies = _engine.cache.get_deduplicated_catalog(clean_channel)

    # AUTO-HYDRATION SAFEGUARD:
    # Only hydrate if database has never been synced AND has 0 movies to avoid redundant scans
    has_synced = _engine.cache.get_setting(f"synced_{clean_channel.lower()}", "no")
    if has_synced != "yes" and not movies:
        logger.info(f"Channel @{clean_channel} has 0 movies in local DB (synced={has_synced}). Auto-hydrating...")
        try:
            await auto_hydrate_channel_catalog(client, clean_channel)
            movies = _engine.cache.get_deduplicated_catalog(clean_channel)
            _engine.cache.set_setting(f"synced_{clean_channel.lower()}", "yes")
            logger.info(f"Auto-hydration completed for @{clean_channel}. Total movies: {len(movies)}")
        except Exception as he:
            logger.warning(f"Auto-hydration error in update_pinned_catalog: {he}")

    bot_user = getattr(client, "me", None)
    if not bot_user:
        try:
            bot_user = await client.get_me()
        except Exception:
            pass
    bot_username = bot_user.username if bot_user else ""

    cached_path = _engine.cache.get_setting(f"telegraph_path_{clean_channel}", "")
    cached_telegraph_url = f"https://telegra.ph/{cached_path}" if cached_path else ""
    homepage_enabled = _engine.cache.get_setting(f"homepage_visual_{clean_channel}", "off").lower() == "on"

    # Jika homepage visual aktif dan URL Telegraph master sudah ada di cache,
    # perbarui pesan tersemat (foto + caption) TERLEBIH DAHULU sambil memperbarui
    # halaman Telegraph di background thread agar pesan tersemat langsung update (~2 detik).
    if homepage_enabled and cached_telegraph_url:
        async def _refresh_telegraph_bg():
            try:
                await asyncio.to_thread(
                    publish_or_update_telegraph_catalog,
                    movies, clean_channel, _engine.cache, bot_username
                )
            except Exception as tg_err:
                logger.warning(f"Background Telegraph refresh failed for @{clean_channel}: {tg_err}")

        asyncio.create_task(_refresh_telegraph_bg())
        try:
            homepage_ok = await update_pinned_homepage(
                client, channel_username, movies,
                telegraph_url=cached_telegraph_url,
                bot_username=bot_username,
                chat_id=chat_id
            )
            if homepage_ok:
                return len(movies)
        except Exception as homepage_error:
            logger.warning(f"Visual homepage failed for @{clean_channel}: {homepage_error}")
        telegraph_url = cached_telegraph_url
    else:
        # Publish / update Telegra.ph Instant View page in worker thread (never block event loop)
        telegraph_url = await asyncio.to_thread(
            publish_or_update_telegraph_catalog,
            movies, clean_channel, _engine.cache, bot_username
        )
        if not telegraph_url and cached_telegraph_url:
            telegraph_url = cached_telegraph_url

        if homepage_enabled:
            try:
                homepage_ok = await update_pinned_homepage(
                    client, channel_username, movies,
                    telegraph_url=telegraph_url or "",
                    bot_username=bot_username,
                    chat_id=chat_id
                )
                if homepage_ok:
                    return len(movies)
            except Exception as homepage_error:
                logger.warning(f"Visual homepage failed for @{clean_channel}: {homepage_error}")

    catalog_text = format_pinned_catalog(movies, clean_channel, bot_username, telegraph_url)

    buttons = []
    if telegraph_url:
        btn_cat = InlineKeyboardButton(f"⚡ BUKA KATALOG LENGKAP ({len(movies)} Film)", url=telegraph_url)
        btn_cat.style = "primary"
        buttons.append([btn_cat])

    search_url = f"https://t.me/{bot_username}?start=cari" if bot_username else f"https://t.me/{clean_channel}"
    btn_search = InlineKeyboardButton("🔍 Cari Koleksi Film", url=search_url)
    btn_search.style = "success"

    req_link = _get_user_request_link(chat_id or 0, bot_username=bot_username)
    if req_link and req_link != "off":
        btn_req = InlineKeyboardButton("💬 Request Film", url=req_link)
        btn_req.style = "danger"
        buttons.append([btn_search, btn_req])
    else:
        buttons.append([btn_search])

    catalog_kb = InlineKeyboardMarkup(buttons)

    pinned_key = f"pinned_catalog_{clean_channel}"
    stored_msg_id_str = _engine.cache.get_setting(pinned_key, "")
    stored_msg_id = int(stored_msg_id_str) if stored_msg_id_str and stored_msg_id_str.isdigit() else None

    # Track all known older catalog message IDs
    all_old_ids = set()
    if old_catalog_ids:
        all_old_ids.update(old_catalog_ids)
    if stored_msg_id:
        all_old_ids.add(stored_msg_id)

    # Check Telegram channel pinned message directly
    current_pin_id = None
    try:
        chat_info = await client.get_chat(channel_username)
        if chat_info.pinned_message:
            current_pin_id = chat_info.pinned_message.id
            pin_text = getattr(chat_info.pinned_message, "text", "") or getattr(chat_info.pinned_message, "caption", "") or ""
            if "KATALOG" in pin_text or "BUKA KATALOG" in pin_text:
                all_old_ids.add(current_pin_id)
    except Exception as ce:
        logger.warning(f"Could not check chat pinned message: {ce}")

    # Determine target message ID to reuse
    target_msg_id = max(all_old_ids) if all_old_ids else None
    edited_successfully = False

    if target_msg_id:
        try:
            await client.edit_message_text(
                chat_id=channel_username,
                message_id=target_msg_id,
                text=catalog_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=catalog_kb
            )
            await _apply_channel_post_styling(channel_username, target_msg_id, catalog_kb)
            edited_successfully = True
            logger.info(f"Edited active catalog in {channel_username} (msg {target_msg_id})")
        except Exception as e:
            logger.warning(f"Could not edit catalog message {target_msg_id}: {e}")

    if not edited_successfully:
        try:
            new_msg = await client.send_message(
                chat_id=channel_username,
                text=catalog_text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=catalog_kb
            )
            target_msg_id = new_msg.id
            await _apply_channel_post_styling(channel_username, target_msg_id, catalog_kb)
            logger.info(f"Created new catalog message in {channel_username} (msg {target_msg_id})")
        except Exception as e:
            logger.error(f"Failed to send catalog message in {channel_username}: {e}")
            return len(movies)

    _engine.cache.set_setting(pinned_key, str(target_msg_id))

    # Ensure strictly ONE pin and delete older duplicate catalog messages.
    await _pin_single_channel_message(
        client, channel_username, target_msg_id, list(all_old_ids)
    )

    return len(movies)


async def send_or_update_backup_document(
    client: Client,
    chat_id: int,
    channel_username: str,
    is_auto: bool = False
) -> Optional[Message]:
    """Generates an up-to-date backup JSON file and sends it to the user.
    Automatically deletes the previous backup JSON document message from the chat
    so the conversation stays clean and tidy with only the latest backup file.
    """
    if not chat_id or chat_id < 0:
        return None

    clean_wm = (channel_username or "").lstrip("@").strip().lower()
    if not clean_wm:
        return None

    temp_path = None
    try:
        movies = _engine.cache.get_deduplicated_catalog(clean_wm)
        if not movies:
            return None

        json_str = _engine.cache.export_catalog_json(clean_wm)
        # BACKUP FIX: gzip jika >1MB agar upload.SaveFilePart tidak timeout di Render free.
        # Isi tetap lengkap (caption+file_id), hanya dikompres. Restore tetap baca .json maupun .json.gz.
        import gzip as _gzip
        raw_bytes = json_str.encode("utf-8")
        use_gzip = len(raw_bytes) > 1024 * 1024
        if use_gzip:
            with tempfile.NamedTemporaryFile(suffix=".json.gz", delete=False) as tf:
                temp_path = tf.name
            with _gzip.open(temp_path, "wb") as gz:
                gz.write(raw_bytes)
        else:
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8") as tf:
                tf.write(json_str)
                temp_path = tf.name

        # Delete previously sent backup JSON message in this user's PM
        old_msg_id = _engine.cache.get_setting(f"last_backup_msg_{chat_id}_{clean_wm}", "")
        if old_msg_id and old_msg_id.isdigit():
            try:
                await client.delete_messages(chat_id, int(old_msg_id))
            except Exception as de:
                logger.debug(f"Could not delete old backup message {old_msg_id}: {de}")

        doc_name = f"katalog_backup_{clean_wm}.json.gz" if use_gzip else f"katalog_backup_{clean_wm}.json"
        status_label = "🔄 <b>AUTO-UPDATE BACKUP FILM (HARIAN 03:00 WIB)</b>" if is_auto else "💾 <b>BACKUP KATALOG KOLEKSI FILM</b>"
        caption = (
            f"{status_label}\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"🎬 <b>Total Koleksi:</b> {len(movies)} judul film\n"
            f"🔑 <b>Cloud File ID:</b> Tersimpan lengkap\n\n"
            f"💡 <i>File backup otomatis diperbarui setiap hari pada pukul 03:00 WIB (Subuh). Pesan file lama otomatis dibersihkan agar chat bot tetap rapi.</i>\n\n"
            f"🛡️ <b>Jika Channel Kena Banned / Pindah:</b>\n"
            f"Reply file ini dengan: <code>/restorechannel @channel_baru</code>"
        )

        sent_doc = None
        # BACKUP FIX v2: HTTP Bot API DULUAN (60s), MTProto baru cadangan (45s).
        # Alasan: jalur MTProto upload.SaveFilePart dari Render ke DC5 media
        # timeout berulang + reconnect loop, sedangkan HTTP api.telegram.org
        # tetap tembus. Tampilan channel tidak diubah sama sekali.
        last_err = None

        # --- 1. HTTP Bot API sendDocument (jalur utama backup) ---
        if BOT_TOKEN and temp_path and os.path.exists(temp_path):
            try:
                import uuid as _uuid

                def _http_send():
                    boundary = f"----WebKitFormBoundary{_uuid.uuid4().hex}"
                    body = bytearray()

                    def _field(name, value):
                        body.extend(f"--{boundary}\r\n".encode())
                        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
                        body.extend(str(value).encode())
                        body.extend(b"\r\n")

                    _field("chat_id", chat_id)
                    _field("caption", caption)
                    _field("parse_mode", "HTML")
                    body.extend(f"--{boundary}\r\n".encode())
                    body.extend(f'Content-Disposition: form-data; name="document"; filename="{doc_name}"\r\n'.encode())
                    body.extend(b"Content-Type: application/octet-stream\r\n\r\n")
                    with open(temp_path, "rb") as _f:
                        body.extend(_f.read())
                    body.extend(b"\r\n")
                    body.extend(f"--{boundary}--\r\n".encode())
                    req = urllib.request.Request(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                        data=bytes(body),
                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                    )
                    with urllib.request.urlopen(req, timeout=60) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                res = await asyncio.wait_for(asyncio.to_thread(_http_send), timeout=75.0)
                if res and res.get("ok") and res.get("result"):
                    _mid = res["result"].get("message_id")

                    class _HttpDoc:
                        def __init__(self, mid):
                            self.id = mid

                    sent_doc = _HttpDoc(_mid)
                    logger.info(f"Backup terkirim via HTTP Bot API (msg {_mid})")
                else:
                    last_err = RuntimeError(str(res)[:200])
                    logger.warning(f"Backup HTTP Bot API rejected: {last_err}")
            except Exception as _he:
                last_err = _he
                logger.warning(f"Backup HTTP Bot API failed: {_he}")

        # --- 2. Cadangan: MTProto (kalau HTTP diblokir) ---
        if not sent_doc:
            try:
                sent_doc = await asyncio.wait_for(
                    client.send_document(
                        chat_id=chat_id,
                        document=temp_path,
                        file_name=doc_name,
                        caption=caption,
                        parse_mode=ParseMode.HTML
                    ),
                    timeout=45.0
                )
                logger.info("Backup terkirim via MTProto fallback")
            except FloodWait as _fw:
                _wait = int(getattr(_fw, "value", 10) or 10) + 5
                logger.warning(f"Backup MTProto FloodWait {_wait}s")
                await asyncio.sleep(_wait)
                last_err = _fw
            except Exception as _se:
                last_err = _se
                logger.warning(f"Backup MTProto fallback failed: {_se}")

        if not sent_doc and last_err is not None:
            raise last_err

        if sent_doc:
            _engine.cache.set_setting(f"last_backup_msg_{chat_id}_{clean_wm}", str(sent_doc.id))

        return sent_doc
    except Exception as e:
        logger.warning(f"Error in send_or_update_backup_document: {e}")
        return None
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except Exception:
                pass


async def prune_dead_channel_catalog(
    client: Client,
    watermark: str,
    clean_wm: str,
    batch_size: int = 100
) -> Tuple[int, int, int]:
    """Inspects all movies in database for clean_wm and verifies message existence on Telegram.
    Deletes any dead/removed messages and returns (total_checked, alive_count, pruned_count).
    Ensures rich posts and legacy video posts that still exist in channel are kept safe.
    """
    clean_chan = (clean_wm or "").lstrip("@").strip().lower()
    if not clean_chan:
        return 0, 0, 0

    target_chat = watermark if (watermark.startswith("@") or str(watermark).startswith("-100")) else f"@{clean_chan}"

    try:
        conn = _engine.cache._conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT message_id FROM movie_catalog WHERE LOWER(channel_username) = ? AND message_id IS NOT NULL",
            (clean_chan,)
        )
        stored_mids = [r[0] for r in cur.fetchall() if r[0]]
    except Exception as e:
        logger.error(f"Failed to query stored message IDs for prune: {e}")
        return 0, 0, 0

    if not stored_mids:
        return 0, 0, 0

    dead_ids = []
    alive_count = 0

    for i in range(0, len(stored_mids), batch_size):
        chunk = stored_mids[i:i + batch_size]
        try:
            msgs = await client.get_messages(target_chat, message_ids=chunk)
            if not isinstance(msgs, list):
                msgs = [msgs]
            for idx, mid in enumerate(chunk):
                m = msgs[idx] if idx < len(msgs) else None
                if not m or getattr(m, "empty", False):
                    dead_ids.append(mid)
                elif (
                    getattr(m, "service", False)
                    or getattr(m, "pinned_message", False)
                    or getattr(m, "sticker", None) is not None
                ):
                    dead_ids.append(mid)
                else:
                    alive_count += 1
        except FloodWait as fw:
            logger.warning(f"FloodWait during prune: {fw.value}s")
            await asyncio.sleep(fw.value + 1)
        except Exception as be:
            logger.warning(f"Error checking message batch in prune: {be}")
        await asyncio.sleep(0.15)

    if dead_ids:
        _engine.cache.delete_movie_posts(dead_ids, clean_chan)
        logger.info(f"Pruned {len(dead_ids)} dead movie posts from channel @{clean_chan}")

    return len(stored_mids), alive_count, len(dead_ids)


@app.on_message(filters.command(["synckatalog", "scanchannel"]))
async def sync_catalog_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "").lstrip("@").strip()
    if not clean_wm:
        await msg.reply_text("❌ Channel watermark belum diatur. Gunakan <code>/setwatermark @namachannel</code> terlebih dahulu.")
        return

    # Check optional scan limit (default 1000 messages)
    args = msg.text.split(maxsplit=1)
    scan_limit = 1000
    if len(args) > 1:
        arg_val = args[1].strip().lower()
        if arg_val == "all":
            scan_limit = 10000
        elif arg_val.isdigit():
            scan_limit = min(10000, max(50, int(arg_val)))

    status_msg = await msg.reply_text(
        f"⏳ <b>Memulai Pemindaian & Sinkronisasi Channel @{clean_wm}...</b>\n\n"
        f"• Memverifikasi link aktif & membersihkan film yang telah dihapus...\n"
        f"• Membaca postingan baru hingga {scan_limit} riwayat...\n"
        "• Menyaring film duplikat (mengambil post paling terbaru)...\n"
        "• Membersihkan pesan tersemat (pin) & notifikasi lama...\n"
        "• Memperbarui Pinned Catalog A-Z & Telegra.ph...",
        parse_mode=ParseMode.HTML
    )

    try:
        # Phase 1: Prune any deleted/dead links from existing database records first
        tot_chk, alive_k, pruned_k = await prune_dead_channel_catalog(client, wm, clean_wm)

        # Phase 2: Probe highest message ID
        try:
            probe = await client.send_message(wm, "🔄 Sinkronisasi katalog...", disable_notification=True)
            max_id = probe.id
            await probe.delete()
        except Exception as pe:
            logger.warning(f"Could not probe max message id in {wm}: {pe}")
            stored_pin = _engine.cache.get_setting(f"pinned_catalog_{clean_wm}", "")
            max_id = int(stored_pin) if stored_pin and stored_pin.isdigit() else 500

        found_catalog_msg_ids = []
        found_service_msg_ids = []
        scanned_total = 0
        scanned_movies = 0
        start_id = max(1, max_id - scan_limit)
        batch_size = 100

        for batch_start in range(start_id, max_id, batch_size):
            batch_ids = list(range(batch_start, min(batch_start + batch_size, max_id)))
            try:
                msgs = await client.get_messages(wm, message_ids=batch_ids)
                if not isinstance(msgs, list):
                    msgs = [msgs]
                for idx, mid in enumerate(batch_ids):
                    ch_msg = msgs[idx] if idx < len(msgs) else None
                    if not ch_msg or getattr(ch_msg, "empty", False):
                        _engine.cache.delete_movie_posts([mid], clean_wm)
                        continue

                    # Auto-detect service notification messages (e.g. "menyematkan...")
                    if getattr(ch_msg, "service", None) or getattr(ch_msg, "pinned_message", None):
                        found_service_msg_ids.append(ch_msg.id)
                        continue

                    msg_text = getattr(ch_msg, "text", "") or getattr(ch_msg, "caption", "") or ""
                    if "KATALOG KOLEKSI FILM" in msg_text or "KATALOG & DAFTAR ISI" in msg_text:
                        found_catalog_msg_ids.append(ch_msg.id)
                        continue

                    scanned_total += 1
                    info = parse_movie_from_channel_message(ch_msg)
                    if info:
                        scanned_movies += 1
                        _engine.cache.save_movie_post(
                            title=info["title"],
                            year=info["year"],
                            rating=info["rating"],
                            genre=info["genre"],
                            quality=info["quality"],
                            channel_username=clean_wm,
                            message_id=info["message_id"],
                            caption=info["caption"],
                            file_id=info.get("file_id")
                        )
            except Exception as be:
                logger.warning(f"Batch fetch error for ids {batch_ids[:2]}..: {be}")
            await asyncio.sleep(0.05)

        # Delete any service notification messages found in channel
        if found_service_msg_ids:
            try:
                unique_serv_ids = list(set(found_service_msg_ids))
                await client.delete_messages(wm, unique_serv_ids)
                logger.info(f"Cleaned {len(unique_serv_ids)} old service messages from channel {wm}")
            except Exception as se:
                logger.warning(f"Could not delete old service messages: {se}")

        unique_count = await update_pinned_catalog(client, wm, chat_id=chat_id, old_catalog_ids=found_catalog_msg_ids)

        # CLOUD FIX: simpan katalog hasil scan ke Supabase (anti 'catalog: 0' saat restart)
        try:
            pushed = await _engine.cache.async_push_catalog_to_cloud(clean_wm)
            if pushed:
                logger.info(f"Katalog @{clean_wm} tersimpan ke cloud: {pushed} film")
        except Exception as _ce:
            logger.warning(f"Gagal push katalog ke cloud: {_ce}")

        await status_msg.edit_text(
            f"✅ <b>Sinkronisasi & Pinned Catalog Selesai!</b>\n\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"📊 <b>Total Pesan Diperiksa:</b> {scanned_total}\n"
            f"🗑️ <b>Link Mati Dibersihkan:</b> {pruned_k} judul terhapus dibuang\n"
            f"🧹 <b>Pesan Lama Dihapus:</b> {len(found_catalog_msg_ids)} pin & {len(found_service_msg_ids)} notifikasi\n"
            f"📚 <b>Koleksi Unik di Pinned Catalog:</b> {unique_count} film aktif (termasuk Rich Post)\n\n"
            f"📌 <i>Pesan indeks katalog A-Z telah diperbarui dan di-pin bersih di channel!</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.exception("Sync catalog error")
        await status_msg.edit_text(
            f"❌ <b>Gagal Menyinkronkan Channel:</b>\n\n<code>{e}</code>\n\n"
            "<i>Pastikan bot sudah dijadikan Administrator di channel dengan izin Kirim & Pin Pesan!</i>",
            parse_mode=ParseMode.HTML
        )


@app.on_message(filters.command(["bersihkatalog", "cleankatalog", "prunekatalog", "verifikasikatalog"]))
async def clean_catalog_cmd(client: Client, msg: Message):
    """Verifies all movie entries in database against Telegram, removes deleted/dead posts,
    and updates Telegra.ph and Pinned Catalog with strictly active movies (including Rich Posts)."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    target_wm = args[0] if args else _get_user_watermark(chat_id)
    clean_wm = (target_wm or "").lstrip("@").strip().lower()

    if not clean_wm:
        await msg.reply_text("❌ Channel watermark belum diatur. Gunakan <code>/setwatermark @namachannel</code> terlebih dahulu.")
        return

    status_msg = await msg.reply_text(
        f"🧹 <b>Memulai Pembersihan Link Mati @{clean_wm}...</b>\n\n"
        f"• Memeriksa seluruh tautan film di database terhadap postingan aktif di Telegram...\n"
        f"• Mendeteksi dan membuang postingan yang telah dihapus dari channel...\n"
        f"• Mempertahankan film aktif (termasuk seluruh postingan Rich Post)...\n"
        f"• Menyinkronkan Telegra.ph & Pinned Catalog...",
        parse_mode=ParseMode.HTML
    )

    try:
        total_checked, alive_count, pruned_count = await prune_dead_channel_catalog(client, f"@{clean_wm}", clean_wm)
        unique_count = await update_pinned_catalog(client, f"@{clean_wm}", chat_id=chat_id)

        await status_msg.edit_text(
            f"✅ <b>Pembersihan Katalog Selesai!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 <b>Channel:</b> @{clean_wm}\n"
            f"📊 <b>Total Film Diperiksa:</b> {total_checked} judul\n"
            f"🎬 <b>Film Aktif Dipertahankan:</b> {alive_count} film (termasuk Rich Post)\n"
            f"🗑️ <b>Post Terhapus / Link Mati:</b> {pruned_count} judul dibersihkan\n"
            f"📚 <b>Total Koleksi Aktif di Katalog:</b> {unique_count} film\n\n"
            f"📌 <i>Katalog Telegra.ph & Pinned Catalog channel berhasil diperbarui hanya dengan film yang postingannya masih aktif!</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.exception("Clean catalog error")
        await status_msg.edit_text(
            f"❌ <b>Gagal membersihkan katalog:</b>\n\n<code>{e}</code>",
            parse_mode=ParseMode.HTML
        )


async def _update_previous_episode_post(
    client: Client,
    watermark: str,
    clean_wm: str,
    title_meta: str,
    season: int,
    prev_ep: int,
    prev_mid: int,
    next_ep: int,
    next_mid: int,
    existing_eps: dict,
    chat_id: int
):
    """Updates the previous episode's reply markup in-place to point forward to the newly published episode."""
    nav_row = []
    # If prev_ep - 1 exists, add left button
    if (prev_ep - 1) in existing_eps:
        p_mid = existing_eps[prev_ep - 1]
        btn_prev = InlineKeyboardButton(f"◀️ Eps {prev_ep - 1}", url=f"https://t.me/{clean_wm}/{p_mid}")
        btn_prev.style = "primary"
        nav_row.append(btn_prev)

    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
    clean_slug = re.sub(r'[^a-zA-Z0-9]', '_', title_meta).strip('_')[:32]
    list_url = f"https://t.me/{bot_uname}?start=series_{clean_slug}" if bot_uname else f"https://t.me/{clean_wm}?q={urllib.parse.quote(title_meta)}"
    btn_list = InlineKeyboardButton("📑 List Episode", url=list_url)
    btn_list.style = "success"
    nav_row.append(btn_list)

    # Right button: forward to newly posted episode!
    btn_next = InlineKeyboardButton(f"Eps {next_ep} ▶️", url=f"https://t.me/{clean_wm}/{next_mid}")
    btn_next.style = "primary"
    nav_row.append(btn_next)

    req_link = _get_user_request_link(chat_id, bot_username=bot_uname)
    updated_kb = build_channel_post_keyboard(
        watermark=watermark,
        title=title_meta,
        request_link=req_link,
        series_nav_row=nav_row
    )
    try:
        await client.edit_message_reply_markup(
            chat_id=watermark,
            message_id=prev_mid,
            reply_markup=updated_kb
        )
        await _apply_channel_post_styling(watermark, prev_mid, updated_kb)
        logger.info(f"Updated in-place post for {title_meta} Eps {prev_ep} (mid={prev_mid}) with forward link to Eps {next_ep} (mid={next_mid})")
    except Exception as e:
        logger.warning(f"Failed to update previous episode post {prev_mid}: {e}")


def _is_same_collection_part(p_title: str, p_year: Optional[int], target_title: str, target_year: Optional[int]) -> bool:
    """Helper to check if a collection part refers to the target movie."""
    if not p_title or not target_title:
        return False
    from .services.metadata.cache import extract_movie_sequel_tag
    s1 = extract_movie_sequel_tag(p_title)
    s2 = extract_movie_sequel_tag(target_title)
    if s1 != s2:
        return False
    if p_year and target_year and abs(int(p_year) - int(target_year)) > 1:
        return False
    n1 = re.sub(r"[^\w\s]", "", p_title).lower().strip()
    n2 = re.sub(r"[^\w\s]", "", target_title).lower().strip()
    if n1 == n2 or n1.replace("q", "k") == n2.replace("q", "k"):
        return True
    w1 = n1.split()
    w2 = n2.split()
    if len(w1) == len(w2) and difflib.SequenceMatcher(None, n1, n2).ratio() >= 0.90:
        return True
    return False


def _build_franchise_watch_order_block(
    collection: Dict[str, Any],
    sibling_title: str,
    sibling_year: Optional[int],
    clean_channel: str,
    cache: Any,
    style: str = "blockquote"
) -> str:
    """Generates the formatted 'Urutan Nonton' section for a specific sibling movie."""
    parts = collection.get("parts", [])
    if not parts or len(parts) < 2:
        return ""
    col_name = collection.get("name") or "Universe"
    number_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
    part_lines = []

    for idx, part in enumerate(parts):
        num = number_emojis[idx] if idx < len(number_emojis) else f"{idx + 1}."
        p_title = (part.get("title") or "Film").strip()
        p_year = part.get("year")
        p_year_str = f" ({p_year})" if p_year else ""

        if _is_same_collection_part(p_title, p_year, sibling_title, sibling_year):
            part_lines.append(f"{num} <b>{html.escape(p_title)}{p_year_str}</b> 📍 <i>(Film Ini)</i>")
        else:
            existing = cache.find_existing_movie(p_title, p_year, clean_channel) if (cache and clean_channel) else None
            if existing and existing.get("message_id"):
                mid = existing["message_id"]
                part_lines.append(f'{num} <a href="https://t.me/{clean_channel}/{mid}">{html.escape(p_title)}{p_year_str}</a>')
            else:
                part_lines.append(f"{num} {html.escape(p_title)}{p_year_str}")

    if not part_lines:
        return ""

    if style == "details":
        return f"<details>\n<summary>🗺️ Urutan Nonton: {html.escape(col_name)}</summary>\n" + "<br/>\n".join(part_lines) + "\n</details>"
    else:
        return f"<blockquote expandable>\n🗺️ <b>URUTAN NONTON: {html.escape(col_name).upper()}</b>\n" + "\n".join(part_lines) + "\n</blockquote>"


def _update_caption_with_franchise_links(
    orig_caption: str,
    collection: Dict[str, Any],
    sibling_title: str,
    sibling_year: Optional[int],
    clean_channel: str,
    cache: Any
) -> Optional[str]:
    """Replaces or inserts the watch order block in a caption with the latest sibling links."""
    if not orig_caption or not collection:
        return None

    pat_details = re.compile(r"<details>\s*<summary>[^<]*Urutan Nonton:[^<]*</summary>.*?</details>", re.DOTALL | re.IGNORECASE)
    pat_bq = re.compile(r"<blockquote(?:\s+expandable)?>\s*🗺️\s*<b>\s*URUTAN NONTON:[^<]*</b>.*?</blockquote>", re.DOTALL | re.IGNORECASE)
    pat_plain = re.compile(r"🗺️\s*(?:<b>\s*)?URUTAN NONTON:[^\n]*(?:</b>)?\n(?:[1-9🔟\u0030-\u0039\ufe0f\u20e3\.\s][^\n]*\n?)+", re.IGNORECASE)

    if pat_details.search(orig_caption):
        new_block = _build_franchise_watch_order_block(collection, sibling_title, sibling_year, clean_channel, cache, style="details")
        return pat_details.sub(new_block, orig_caption, count=1)
    elif pat_bq.search(orig_caption):
        new_block = _build_franchise_watch_order_block(collection, sibling_title, sibling_year, clean_channel, cache, style="blockquote")
        return pat_bq.sub(new_block, orig_caption, count=1)
    elif pat_plain.search(orig_caption):
        new_block = _build_franchise_watch_order_block(collection, sibling_title, sibling_year, clean_channel, cache, style="blockquote")
        return pat_plain.sub(new_block, orig_caption, count=1)
    else:
        new_block = _build_franchise_watch_order_block(collection, sibling_title, sibling_year, clean_channel, cache, style="blockquote")
        if not new_block:
            return None
        m_tag = re.search(r"(\n(?:#\w+))", orig_caption)
        if m_tag:
            pos = m_tag.start()
            return orig_caption[:pos] + "\n\n" + new_block + "\n" + orig_caption[pos:]
        m_chan = re.search(r"(\n🍿\s*<b>Channel)", orig_caption, re.IGNORECASE)
        if m_chan:
            pos = m_chan.start()
            return orig_caption[:pos] + "\n\n" + new_block + "\n" + orig_caption[pos:]
        return orig_caption.rstrip() + "\n\n" + new_block


async def sync_collection_sibling_posts(
    client: Client,
    channel_username: str,
    new_title: str,
    new_year: Optional[int],
    new_message_id: int,
    collection: Optional[Dict[str, Any]] = None,
    chat_id: Optional[int] = None,
    force_rebuild: bool = False
):
    """Automatically updates all existing sibling movie posts in the channel that belong to the same
    franchise/collection, so their 'Urutan Nonton' section contains a clickable link to this newly uploaded movie."""
    clean_channel = (channel_username or "").lstrip("@").strip().lower()
    if not clean_channel or not new_title or not new_message_id:
        return

    try:
        # 1. Retrieve collection if not supplied
        if not collection:
            clean_t = re.sub(r"[^\w\s]", "", new_title).strip()
            c_key = f"rating_v2_{clean_t.lower()}_{new_year}" if new_year else f"rating_v2_{clean_t.lower()}"
            cached_raw = _engine.cache.get_setting(c_key, "")
            if cached_raw:
                try:
                    c_data = json.loads(cached_raw)
                    collection = c_data.get("collection")
                except Exception:
                    pass
            if not collection:
                try:
                    rate_res = await _engine.rating_service.get_rating_and_genre(new_title, new_year)
                    if rate_res and rate_res.get("collection"):
                        collection = rate_res["collection"]
                except Exception as ce:
                    logger.warning(f"sync_collection_sibling_posts: could not fetch collection for '{new_title}': {ce}")

        if not collection or not isinstance(collection, dict):
            logger.warning(f"sync_collection_sibling_posts: no collection data for '{new_title}' — skip")
            return

        parts = collection.get("parts", [])
        if not parts or len(parts) < 2:
            return

        col_name = collection.get("name") or "Universe"
        logger.info(f"Syncing sibling posts in '{col_name}' ({len(parts)} parts) for new post '{new_title}' (#{new_message_id})...")

        clean_chat = channel_username if (isinstance(channel_username, int) or str(channel_username).startswith("-100")) else f"@{clean_channel}"

        for part in parts:
            p_title = (part.get("title") or "").strip()
            p_year = part.get("year")
            if not p_title:
                continue

            # Skip the newly uploaded movie itself
            if _is_same_collection_part(p_title, p_year, new_title, new_year):
                continue

            # Find sibling in channel catalog
            sibling_item = _engine.cache.find_existing_movie(p_title, p_year, clean_channel)
            if not sibling_item or not sibling_item.get("message_id"):
                continue

            sibling_mid = sibling_item["message_id"]
            if sibling_mid == new_message_id:
                continue

            logger.info(f"Updating sibling '{p_title}' (#{sibling_mid}) with link to '{new_title}' (#{new_message_id})")

            # Fetch current sibling message (for file_id fallback & media detection)
            target_msg = None
            try:
                target_msg = await client.get_messages(clean_channel, sibling_mid)
            except Exception as fe:
                logger.debug(f"Could not fetch sibling message #{sibling_mid}: {fe}")

            sibling_file_id = (target_msg.video.file_id if target_msg and getattr(target_msg, "video", None) else None) or sibling_item.get("file_id")

            # Check if this is a media message (has video/photo/doc) vs text/rich message
            has_media = bool(
                target_msg and (
                    getattr(target_msg, "video", None)
                    or getattr(target_msg, "photo", None)
                    or getattr(target_msg, "document", None)
                    or getattr(target_msg, "audio", None)
                )
            ) or bool(sibling_file_id)

            orig_caption = (
                (getattr(target_msg, "caption", None) or getattr(target_msg, "text", None))
                if target_msg else None
            ) or sibling_item.get("caption") or ""

            # 1. Update caption via franchise block updater
            updated_caption = _update_caption_with_franchise_links(
                orig_caption=orig_caption,
                collection=collection,
                sibling_title=p_title,
                sibling_year=p_year,
                clean_channel=clean_channel,
                cache=_engine.cache
            )

            # Fallback line regex if block updater didn't produce changes
            if not updated_caption and orig_caption:
                new_url = f"https://t.me/{clean_channel}/{new_message_id}"
                year_str = f" ({new_year})" if new_year else ""
                link_html = f'<a href="{new_url}">{html.escape(new_title)}{year_str}</a>'
                pat = rf'(?P<num>[1-9🔟\u0030-\u0039\ufe0f\u20e3\.]+\s*)(?:<a\s+[^>]*>)?(?:<b>)?(?:{re.escape(new_title)}|{re.escape(p_title)})(?:\s*\(\d{{4}}\))?(?:</b>)?(?:</a>)?'
                if re.search(pat, orig_caption, re.I):
                    updated_caption = re.sub(pat, rf'\g<num>{link_html}', orig_caption, count=1, flags=re.I)

            # Prepare reply markup if available
            reply_markup_bot_api = None
            reply_markup_client = getattr(target_msg, "reply_markup", None) if target_msg else None
            if reply_markup_client:
                reply_markup_bot_api = _build_bot_api_reply_markup(reply_markup_client)

            # Metadata for rich post rebuild
            s_clean_t = re.sub(r"[^\w\s]", "", p_title).strip()
            s_key = f"rating_v2_{s_clean_t.lower()}_{p_year}" if p_year else f"rating_v2_{s_clean_t.lower()}"
            sibling_meta = None
            s_cached = _engine.cache.get_setting(s_key, "")
            if s_cached:
                try:
                    sibling_meta = json.loads(s_cached)
                except Exception:
                    pass
            if not sibling_meta:
                try:
                    sibling_meta = await _engine.rating_service.get_rating_and_genre(p_title, p_year)
                except Exception:
                    sibling_meta = {}
            if not sibling_meta:
                sibling_meta = {}
            if not sibling_meta.get("title"):
                sibling_meta["title"] = p_title
            if not sibling_meta.get("year") and p_year:
                sibling_meta["year"] = p_year
            if not sibling_meta.get("rating") and sibling_item.get("rating"):
                sibling_meta["rating"] = sibling_item["rating"]
            if not sibling_meta.get("genre") and sibling_item.get("genre"):
                sibling_meta["genre"] = sibling_item["genre"]
            sibling_meta["collection"] = collection

            poster_url = sibling_meta.get("poster_url") or sibling_meta.get("poster_path")

            bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
            req_link = _get_user_request_link(chat_id or 0, bot_username=bot_uname)
            sibling_kb = build_channel_post_keyboard(
                watermark=f"@{clean_channel}",
                title=p_title,
                trailer_url=sibling_meta.get("trailer_url"),
                request_link=req_link
            )
            rich_kb = _build_bot_api_reply_markup(sibling_kb)

            cached_fid = _engine.cache.get_setting(f"video_fid_{s_clean_t.lower()}_{p_year}", "") or _engine.cache.get_setting(f"video_fid_{s_clean_t.lower()}", "")
            actual_fid = sibling_file_id or cached_fid or sibling_item.get("file_id")

            cached_banner = _engine.cache.get_setting(f"banner_fid_{s_clean_t.lower()}_{p_year}", "") or _engine.cache.get_setting(f"banner_fid_{s_clean_t.lower()}", "")
            banner_url = sibling_meta.get("banner_url") or sibling_meta.get("backdrop_url") or cached_banner

            sibling_variants = _load_video_variants(p_title, p_year)
            if sibling_variants and actual_fid and not any(v.get("file_id") == actual_fid for v in sibling_variants):
                sibling_variants = _upsert_video_variant(
                    sibling_variants,
                    actual_fid,
                    sibling_meta.get("resolution") or "Video"
                )

            rich_payload = build_rich_article_payload(
                chat_id=clean_chat,
                metadata=sibling_meta,
                watermark=f"@{clean_channel}",
                video_file_id=actual_fid,
                banner_file_id_or_url=banner_url,
                poster_file_id_or_url=poster_url,
                reply_markup=rich_kb,
                video_variants=sibling_variants
            )

            caption_updated = False

            # --- ATTEMPT 1: Telegram Bot API HTTP ---
            if BOT_TOKEN:
                # 1. Primary: Rich Article Card update via editMessageText
                if rich_payload and "rich_message" in rich_payload:
                    edit_url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
                    edit_body = {
                        "chat_id": clean_chat,
                        "message_id": sibling_mid,
                        "rich_message": rich_payload["rich_message"],
                        "reply_markup": rich_kb
                    }

                    def _edit_rich():
                        req = urllib.request.Request(
                            edit_url,
                            data=json.dumps(edit_body).encode("utf-8"),
                            headers={"Content-Type": "application/json"}
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    try:
                        res = await asyncio.to_thread(_edit_rich)
                        if res and res.get("ok"):
                            caption_updated = True
                            logger.info(f"✅ Updated rich post #{sibling_mid} for {p_title} with link to {new_title}")
                        elif res and "message is not modified" in str(res.get("description", "")).lower():
                            caption_updated = True
                    except urllib.error.HTTPError as he:
                        body_err = he.read().decode("utf-8", errors="ignore")
                        if "message is not modified" in body_err.lower():
                            caption_updated = True
                        else:
                            logger.debug(f"editMessageText (rich) HTTP {he.code} #{sibling_mid}: {body_err}")
                    except Exception as r_err:
                        logger.debug(f"editMessageText (rich) #{sibling_mid}: {r_err}")

                # 2. Fallback: editMessageCaption for legacy media posts (video/photo)
                if not caption_updated and updated_caption:
                    cap_url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageCaption"
                    cap_payload = {
                        "chat_id": clean_chat,
                        "message_id": sibling_mid,
                        "caption": updated_caption,
                        "parse_mode": "HTML"
                    }
                    if reply_markup_bot_api:
                        cap_payload["reply_markup"] = reply_markup_bot_api

                    def _edit_cap():
                        req = urllib.request.Request(
                            cap_url,
                            data=json.dumps(cap_payload).encode("utf-8"),
                            headers={"Content-Type": "application/json"}
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    try:
                        res = await asyncio.to_thread(_edit_cap)
                        if res and res.get("ok"):
                            caption_updated = True
                            logger.info(f"✅ Updated caption #{sibling_mid} for {p_title} with link to {new_title}")
                        elif res and "message is not modified" in str(res.get("description", "")).lower():
                            caption_updated = True
                    except urllib.error.HTTPError as he:
                        body_err = he.read().decode("utf-8", errors="ignore")
                        if "message is not modified" in body_err.lower():
                            caption_updated = True
                        else:
                            logger.debug(f"editMessageCaption HTTP {he.code} #{sibling_mid}: {body_err}")
                    except Exception as e:
                        logger.debug(f"editMessageCaption #{sibling_mid}: {e}")

                # 3. Fallback: editMessageText for legacy plain text posts
                if not caption_updated and updated_caption:
                    edit_url = f"https://api.telegram.org/bot{BOT_TOKEN}/editMessageText"
                    text_body = {
                        "chat_id": clean_chat,
                        "message_id": sibling_mid,
                        "text": updated_caption,
                        "parse_mode": "HTML"
                    }
                    if reply_markup_bot_api:
                        text_body["reply_markup"] = reply_markup_bot_api

                    def _edit_txt():
                        req = urllib.request.Request(
                            edit_url,
                            data=json.dumps(text_body).encode("utf-8"),
                            headers={"Content-Type": "application/json"}
                        )
                        with urllib.request.urlopen(req, timeout=10) as resp:
                            return json.loads(resp.read().decode("utf-8"))

                    try:
                        res = await asyncio.to_thread(_edit_txt)
                        if res and res.get("ok"):
                            caption_updated = True
                            logger.info(f"✅ Updated text post #{sibling_mid} for {p_title} with link to {new_title}")
                        elif res and "message is not modified" in str(res.get("description", "")).lower():
                            caption_updated = True
                    except Exception as t_err:
                        logger.debug(f"editMessageText (plain) #{sibling_mid}: {t_err}")

            # --- ATTEMPT 2: Pyrogram Client Fallback ---
            if not caption_updated and updated_caption:
                try:
                    if has_media:
                        await client.edit_message_caption(
                            chat_id=clean_channel,
                            message_id=sibling_mid,
                            caption=updated_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=reply_markup_client
                        )
                    else:
                        await client.edit_message_text(
                            chat_id=clean_channel,
                            message_id=sibling_mid,
                            text=updated_caption,
                            parse_mode=ParseMode.HTML,
                            reply_markup=reply_markup_client
                        )
                    caption_updated = True
                    logger.info(f"✅ Updated sibling post (client) #{sibling_mid} for {p_title}")
                except Exception as c_err:
                    if "message is not modified" in str(c_err).lower():
                        caption_updated = True
                    else:
                        logger.warning(f"client edit failed for #{sibling_mid}: {c_err}")

            # Update database catalog (SQLite & Supabase cloud) with the latest caption
            final_cap = updated_caption or orig_caption
            if final_cap:
                try:
                    conn = _engine.cache._conn()
                    conn.execute(
                        "UPDATE movie_catalog SET caption = ? WHERE LOWER(channel_username) = ? AND message_id = ?",
                        (final_cap, clean_channel, sibling_mid)
                    )
                    conn.commit()
                except Exception as db_err:
                    logger.debug(f"Catalog DB update error: {db_err}")

                if getattr(_engine.cache, "cloud", None) and _engine.cache.cloud.is_enabled:
                    try:
                        s_copy = dict(sibling_item)
                        s_copy["caption"] = final_cap
                        asyncio.create_task(_engine.cache.cloud.async_save_catalog(s_copy))
                    except Exception as cl_err:
                        logger.debug(f"Cloud catalog update error: {cl_err}")

    except Exception as e:
        logger.warning(f"Error in sync_collection_sibling_posts: {e}")


@app.on_message(filters.command(["refresh_series", "refresh_collection", "sync_series"]))
async def cmd_refresh_series(client: Client, msg: Message):
    """Admin-only: paksa ulang sinkronisasi link koleksi/series untuk semua post di channel aktif."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    user_id = msg.from_user.id if msg.from_user else chat_id
    if user_id not in ABSOLUTE_ADMIN_USER_IDS:
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Hanya Owner Absolut yang dapat menjalankan perintah ini.", parse_mode=ParseMode.HTML)
        return

    wm = _get_user_watermark(chat_id)
    clean_wm = wm.lstrip("@").strip().lower()
    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan /setwatermark @namachannel", parse_mode=ParseMode.HTML)
        return

    # Ambil semua film di katalog channel
    try:
        movies = _engine.cache.get_deduplicated_catalog(clean_wm)
    except Exception:
        movies = []

    if not movies:
        await msg.reply_text("❌ Tidak ada film di katalog channel ini.", parse_mode=ParseMode.HTML)
        return

    await msg.reply_text(
        f"🔄 <b>Memulai refresh koleksi channel @{clean_wm}...</b>\n"
        f"Ditemukan {len(movies)} film di katalog.",
        parse_mode=ParseMode.HTML
    )

    updated = 0
    skipped = 0
    for m in movies:
        m_title = m.get("title") or "Film"
        m_year = m.get("year")
        m_mid = m.get("message_id")
        if not m_mid:
            skipped += 1
            continue

        # Coba ambil collection data dari cache
        clean_t = re.sub(r"[^\w\s]", "", m_title).strip()
        c_key = f"rating_v2_{clean_t.lower()}_{m_year}" if m_year else f"rating_v2_{clean_t.lower()}"
        cached_raw = _engine.cache.get_setting(c_key, "")
        collection = None
        if cached_raw:
            try:
                c_data = json.loads(cached_raw)
                collection = c_data.get("collection")
            except Exception:
                pass

        if not collection:
            try:
                rate_res = await _engine.rating_service.get_rating_and_genre(m_title, m_year)
                if rate_res and rate_res.get("collection"):
                    collection = rate_res["collection"]
            except Exception:
                pass

        if not collection:
            skipped += 1
            continue

        # Panggil sync untuk setiap film yang memiliki collection
        try:
            await sync_collection_sibling_posts(
                client=client,
                channel_username=wm,
                new_title=m_title,
                new_year=m_year,
                new_message_id=m_mid,
                collection=collection,
                chat_id=chat_id,
                force_rebuild=True
            )
            updated += 1
        except Exception as e:
            logger.debug(f"Refresh failed for {m_title}: {e}")
            skipped += 1

        await asyncio.sleep(0.5)

    await msg.reply_text(
        f"✅ <b>Refresh koleksi selesai!</b>\n"
        f"📢 Channel: @{clean_wm}\n"
        f"✅ Diupdate: {updated}\n"
        f"⏭️ Dilewati: {skipped}\n\n"
        f"<i>Post-post yang memiliki koleksi TMDb telah diperbarui dengan link 'Urutan Nonton' terbaru.</i>",
        parse_mode=ParseMode.HTML
    )


async def publish_video_to_channel(
    client: Client,
    chat_id: int,
    video_file_id: str,
    caption_text: str,
    metadata: dict,
    watermark: str,
    update_pin: bool = True,
    thumb_path: Optional[str] = None,
    with_banner: Optional[bool] = None,
    poster_source: Optional[str] = None,
    pregenerated_banner_path: Optional[str] = None,
    video_variants: Optional[List[Dict[str, str]]] = None
) -> Optional[Message]:
    """Publishes a video post to the channel with buttons, divider sticker, cache update, and pinned catalog refresh."""
    # P0-4: throttle per-channel (tidak ubah isi/tampilan, hanya jeda anti FloodWait)
    try:
        await _throttle_channel_post(watermark, min_interval=3.0)
    except Exception:
        pass
    clean_wm = watermark.lstrip("@").strip()
    channel_url = f"https://t.me/{clean_wm}"

    meta = metadata or {}
    title_meta = meta.get("title") or "Film Ini"
    year_meta = meta.get("year")
    season_meta = meta.get("season")
    episode_meta = meta.get("episode")

    # Multi-quality: explicit variants from the upload session, else stored variants for this film
    variants = video_variants
    if variants is None:
        variants = _load_video_variants(title_meta, year_meta)
    if variants and video_file_id and not any(v.get("file_id") == video_file_id for v in variants):
        primary_q = str(meta.get("resolution") or "").strip().lower()
        if len(variants) >= 1 and primary_q and str(variants[0].get("quality") or "").strip().lower() == primary_q:
            variants[0]["file_id"] = video_file_id
        else:
            variants = _upsert_video_variant(variants, video_file_id, meta.get("resolution") or "Video")

    title_display = f"{title_meta} ({year_meta})" if year_meta else title_meta
    share_text = f"Nonton film {title_display} di {watermark}!"
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(channel_url)}&text={urllib.parse.quote(share_text)}"

    trailer_url = meta.get("trailer_url")
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "")
    req_link = _get_user_request_link(chat_id, bot_username=bot_uname)

    # Series & Drakor Auto-Navigation Row
    nav_row = None
    if episode_meta is not None:
        curr_ep = int(episode_meta)
        curr_s = int(season_meta or 1)
        existing_eps = _engine.cache.get_series_episodes(clean_wm, title_meta, curr_s)

        nav_row = []
        # Previous episode button
        if (curr_ep - 1) in existing_eps:
            prev_mid = existing_eps[curr_ep - 1]
            btn_prev = InlineKeyboardButton(f"◀️ Eps {curr_ep - 1}", url=f"https://t.me/{clean_wm}/{prev_mid}")
            btn_prev.style = "primary"
            nav_row.append(btn_prev)

        # Middle button: List Episode
        clean_slug = re.sub(r'[^a-zA-Z0-9]', '_', title_meta).strip('_')[:32]
        list_url = f"https://t.me/{bot_uname}?start=series_{clean_slug}" if bot_uname else f"https://t.me/{clean_wm}?q={urllib.parse.quote(title_meta)}"
        btn_list = InlineKeyboardButton("📑 List Episode", url=list_url)
        btn_list.style = "success"
        nav_row.append(btn_list)

        # Next episode button
        if (curr_ep + 1) in existing_eps:
            next_mid = existing_eps[curr_ep + 1]
            btn_next = InlineKeyboardButton(f"Eps {curr_ep + 1} ▶️", url=f"https://t.me/{clean_wm}/{next_mid}")
            btn_next.style = "primary"
            nav_row.append(btn_next)

    # Telegraph Instant View Digital Brochure Button
    instant_view_url = None
    try:
        instant_view_url = publish_movie_instant_view(meta, watermark, _engine.cache)
    except Exception as ie:
        logger.debug(f"Failed to generate instant view brochure: {ie}")

    channel_kb = build_channel_post_keyboard(
        watermark=watermark,
        title=title_meta,
        year=year_meta,
        trailer_url=trailer_url,
        instant_view_url=instant_view_url,
        request_link=req_link,
        series_nav_row=nav_row
    )

    protect_flag = _engine.cache.get_protect_content(chat_id)

    banner_mode = _engine.cache.get_setting("banner_post_mode", "off")
    use_banner = (with_banner is True) or (with_banner is None and banner_mode == "on")
    sent_banner = None
    banner_file_id = None
    poster_file_id = None

    # Pre-generate Banner HD and Poster locally for rich article slideshow
    banner_path = None
    cleanup_banner = False
    poster_path = None
    cleanup_poster = False

    try:
        if pregenerated_banner_path and os.path.exists(pregenerated_banner_path):
            banner_path = pregenerated_banner_path
            cleanup_banner = False
        else:
            poster_src = (
                poster_source
                or meta.get("poster_url")
                or meta.get("poster_path")
                or meta.get("thumb_path")
                or thumb_path
            )
            if poster_src:
                with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as banner_tmp:
                    banner_path = banner_tmp.name
                cleanup_banner = True
                _engine.banner_gen.create_banner(
                    metadata=meta,
                    poster_source=poster_src,
                    watermark=watermark,
                    output_path=banner_path
                )
    except Exception as be:
        logger.warning(f"Failed to generate banner for rich post: {be}")
        banner_path = None

    try:
        raw_poster = (
            poster_source
            or meta.get("poster_url")
            or meta.get("poster_path")
            or meta.get("thumb_path")
            or thumb_path
        )
        if raw_poster:
            if os.path.exists(str(raw_poster)):
                poster_path = str(raw_poster)
            elif str(raw_poster).startswith("http"):
                with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as p_tmp:
                    poster_path = p_tmp.name
                cleanup_poster = True
                req = urllib.request.Request(
                    str(raw_poster),
                    headers={"User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req, timeout=10) as resp, open(poster_path, "wb") as out_f:
                    out_f.write(resp.read())
    except Exception as pe:
        logger.debug(f"Failed to prepare local poster for rich post: {pe}")
        poster_path = None

    # === TRY RICH ARTICLE POST (sendRichMessage, Bot API 10.1+) ===
    sent_channel = None
    rich_post_success = False
    rich_post_timed_out = False

    if BOT_TOKEN:
        try:
            # Build reply markup for Bot API format
            rich_kb = _build_bot_api_reply_markup(channel_kb)

            # Send native rich article post via Bot API sendRichMessage with multipart file attachment
            # Direct attachment via attach:// completely avoids sending temporary photos to the bot chat
            result = await async_send_rich_article_post(
                bot_token=BOT_TOKEN,
                chat_id=watermark,
                metadata=meta,
                watermark=watermark,
                video_file_id=video_file_id,
                banner_path=banner_path,
                poster_path=poster_path,
                reply_markup=rich_kb,
                protect_content=protect_flag,
                video_variants=variants
            )

            if result and result.get("message_id"):
                # Create a minimal Message-like object for downstream compatibility
                class _RichMsg:
                    def __init__(self, mid, cid=None):
                        self.id = mid
                        self.chat_id = cid
                        self._is_rich_post = True
                chat_id_res = result.get("chat", {}).get("id") if isinstance(result.get("chat"), dict) else None
                sent_channel = _RichMsg(result["message_id"], chat_id_res)
                rich_post_success = True
                logger.info(f"Rich article post published: {title_display} (msg_id={sent_channel.id})")
                _record_rich_outcome(True)
            elif result and result.get("_timed_out"):
                rich_post_timed_out = True
                _record_rich_outcome(False)
            else:
                rich_err_detail = get_last_rich_post_error()
                if rich_err_detail:
                    _engine.cache.set_setting("last_rich_post_error", rich_err_detail[:400])
                _record_rich_outcome(False)
        except Exception as rich_err:
            logger.info(f"sendRichMessage not available or failed, falling back to legacy: {rich_err}")
            rich_post_success = False
            _engine.cache.set_setting("last_rich_post_error", str(rich_err)[:400])
            _record_rich_outcome(False)

    if rich_post_timed_out:
        if cleanup_banner and banner_path and os.path.exists(banner_path):
            try:
                os.remove(banner_path)
            except Exception:
                pass
        if cleanup_poster and poster_path and os.path.exists(poster_path):
            try:
                os.remove(poster_path)
            except Exception:
                pass
        logger.warning(
            f"sendRichMessage timeout untuk '{title_display}' di {watermark}; "
            f"fallback legacy dibatalkan untuk mencegah postingan double."
        )
        raise RuntimeError(
            f"Waktu tunggu respons Telegram (sendRichMessage) habis untuk {title_display}. "
            f"Cek channel {watermark} — Rich Post kemungkinan sudah terkirim (fallback legacy dibatalkan agar tidak double)."
        )

    # === FALLBACK: Legacy sendVideo with caption ===
    if not rich_post_success:
        # P1: caption guard — cegah MESSAGE_TOO_LONG tanpa ubah tampilan normal
        try:
            caption_text = _safe_channel_caption(caption_text, meta, watermark)
        except Exception:
            pass
        if use_banner and banner_path and os.path.exists(banner_path):
            try:
                sent_banner = await client.send_photo(
                    chat_id=watermark,
                    photo=banner_path,
                    caption=caption_text,
                    parse_mode=ParseMode.HTML,
                    protect_content=protect_flag
                )
                if sent_banner:
                    await _apply_expandable_caption(watermark, sent_banner.id, caption_text, None)
            except Exception as be:
                logger.warning(f"Failed to publish banner photo to {watermark}: {be}")
                sent_banner = None

        # Video caption: format with article card layout (collapsible poster, synopsis, specs)
        if sent_banner:
            v_lines = [f"🎬 <b>{html.escape(title_display.upper())}</b>"]
            tech_parts = []
            if meta.get("resolution"):
                tech_parts.append(html.escape(str(meta['resolution'])))
            if meta.get("source"):
                tech_parts.append(html.escape(str(meta['source'])))
            if meta.get("fileSize"):
                tech_parts.append(html.escape(str(meta['fileSize'])))
            elif meta.get("duration"):
                tech_parts.append(html.escape(str(meta['duration'])))
            if tech_parts:
                v_lines.append(f"📦 {' • '.join(tech_parts)}")
            v_lines.append(f"🍿 <b>Channel Resmi:</b> <a href=\"{html.escape(channel_url, quote=True)}\">{html.escape(watermark)}</a>")
            video_caption = "\n".join(v_lines)
        else:
            if "POSTER & BANNER HD" not in caption_text:
                try:
                    article_caption = _engine.caption_gen.generate(meta, custom_watermark=watermark, style="article")
                    video_caption = article_caption or caption_text
                except Exception:
                    video_caption = caption_text
            else:
                video_caption = caption_text

        # Ensure thumbnail exists (prioritize Banner HD, then branded poster)
        final_thumb = thumb_path
        cleanup_thumb = False
        if not final_thumb or not os.path.exists(final_thumb):
            banner_src = pregenerated_banner_path if (pregenerated_banner_path and os.path.exists(pregenerated_banner_path)) else None
            poster_src = banner_src or meta.get("poster_url") or meta.get("poster_path") or meta.get("thumb_path")
            if poster_src:
                try:
                    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                        final_thumb = tf.name
                    _engine.thumb_gen.create_thumbnail(
                        source=poster_src,
                        watermark=watermark,
                        title=title_display,
                        output_path=final_thumb
                    )
                    cleanup_thumb = True
                except Exception as te:
                    logger.debug(f"Failed to auto-generate thumb for channel post: {te}")
                    final_thumb = None

        try:
            sent_channel = await client.send_video(
                chat_id=watermark,
                video=video_file_id,
                caption=video_caption,
                parse_mode=ParseMode.HTML,
                thumb=final_thumb if (final_thumb and os.path.exists(final_thumb)) else None,
                supports_streaming=True,
                protect_content=protect_flag,
                reply_markup=channel_kb
            )
        finally:
            if cleanup_thumb and final_thumb and os.path.exists(final_thumb):
                try:
                    os.remove(final_thumb)
                except Exception:
                    pass

        if sent_channel:
            if not sent_banner and video_caption and "<blockquote expandable>" in video_caption:
                await _apply_expandable_caption(watermark, sent_channel.id, video_caption, channel_kb)
            else:
                await _apply_channel_post_styling(watermark, sent_channel.id, channel_kb)

    # Cleanup banner and poster files
    if cleanup_banner and banner_path and os.path.exists(banner_path):
        try:
            os.remove(banner_path)
        except Exception:
            pass

    if cleanup_poster and poster_path and os.path.exists(poster_path):
        try:
            os.remove(poster_path)
        except Exception:
            pass

    # Reaksi acak otomatis ke postingan baru di channel
    if sent_channel and hasattr(sent_channel, "id") and sent_channel.id:
        try:
            target_chat = getattr(sent_channel, "chat_id", None) or getattr(getattr(sent_channel, "chat", None), "id", None) or watermark
            await _send_random_channel_reaction(client, target_chat, sent_channel.id)
        except Exception as rx_err:
            logger.warning(f"Failed to send random channel reaction: {rx_err}")

    # Kirim stiker pemisah otomatis di bawah film
    await _send_channel_divider(client, chat_id, watermark)

    # 1. SECRET VAULT: Silent mirror video to private backup archive channel
    vault_target = _engine.cache.get_vault_channel(chat_id, VAULT_CHANNEL)
    if vault_target:
        try:
            clean_vault = vault_target if str(vault_target).startswith("-100") else ("@" + vault_target.lstrip("@"))
            await client.send_video(
                chat_id=clean_vault,
                video=video_file_id,
                caption=(
                    f"🛡️ <b>[BRANKAS ARSIP]</b>\n"
                    f"🎬 <b>{title_display}</b>\n"
                    f"📢 Channel Asal: {watermark}\n"
                    f"🔗 Post Asli: https://t.me/{clean_wm}/{sent_channel.id}"
                ),
                parse_mode=ParseMode.HTML,
                supports_streaming=True
            )
            logger.info(f"Mirrored movie {title_display} to vault: {clean_vault}")
        except Exception as ve:
            logger.warning(f"Failed to mirror to vault {vault_target}: {ve}")

    # 2. SMART REQUEST: Notify members who requested this film
    try:
        fulfilled_reqs = _engine.cache.fulfill_movie_requests(title_meta, clean_wm, year=year_meta)
        for req in fulfilled_reqs:
            req_uid = req.get("user_id")
            if req_uid and req_uid != chat_id:
                try:
                    await client.send_message(
                        chat_id=req_uid,
                        text=(
                            f"🎉 <b>KABAR GEMBIRA DARI @{clean_wm}!</b>\n\n"
                            f"Film yang pernah kamu request:\n"
                            f"🎬 <b>{title_display}</b>\n\n"
                            f"Sekarang <b>sudah resmi tayang</b> di channel! 🍿\n"
                            f"👉 <a href=\"https://t.me/{clean_wm}/{sent_channel.id}\">Klik di sini untuk langsung menonton</a>\n\n"
                            f"<i>Selamat menonton & jangan lupa bagikan ke teman-temanmu!</i>"
                        ),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True
                    )
                    logger.info(f"Sent fulfilled notification for {title_display} to user {req_uid}")
                except Exception as ne:
                    logger.debug(f"Could not send request fulfilled DM to {req_uid}: {ne}")

        if fulfilled_reqs and chat_id:
            try:
                names = [f"@{r['username']}" if r.get('username') else f"User {r.get('user_id')}" for r in fulfilled_reqs[:5]]
                names_str = ", ".join(names)
                if len(fulfilled_reqs) > 5:
                    names_str += f" dan {len(fulfilled_reqs) - 5} lainnya"
                await client.send_message(
                    chat_id=chat_id,
                    text=(
                        f"🎉 <b>AUTO-FULFILL REQUEST BERHASIL:</b>\n\n"
                        f"Film 🎬 <b>{title_display}</b> memenuhi permintaan dari <b>{len(fulfilled_reqs)} member</b> ({names_str})!\n"
                        f"✅ Bot telah otomatis mengirim notifikasi chat & link tonton ke pemohon."
                    ),
                    parse_mode=ParseMode.HTML
                )
            except Exception as ade:
                logger.debug(f"Could not send fulfill summary to admin: {ade}")
    except Exception as re_err:
        logger.warning(f"Error checking request fulfillment: {re_err}")

    # 3. SERIES NAVIGATION: In-place update previous episode post to link forward to this new episode
    if episode_meta is not None:
        curr_ep = int(episode_meta)
        curr_s = int(season_meta or 1)
        existing_eps = _engine.cache.get_series_episodes(clean_wm, title_meta, curr_s)
        if (curr_ep - 1) in existing_eps:
            prev_mid = existing_eps[curr_ep - 1]
            try:
                await _update_previous_episode_post(
                    client=client,
                    watermark=watermark,
                    clean_wm=clean_wm,
                    title_meta=title_meta,
                    season=curr_s,
                    prev_ep=curr_ep - 1,
                    prev_mid=prev_mid,
                    next_ep=curr_ep,
                    next_mid=sent_channel.id,
                    existing_eps=existing_eps,
                    chat_id=chat_id
                )
            except Exception as pe:
                logger.debug(f"Failed to update prev episode navigation: {pe}")

    # Simpan ke katalog pencarian film beserta file_id cloud Telegram
    # AKURASI: sertakan tmdb_id + original_title (kolom baru, tampilan tidak berubah)
    try:
        _engine.cache.save_movie_post(
            title=title_meta,
            year=year_meta,
            rating=meta.get("rating"),
            genre=meta.get("genre"),
            quality=meta.get("resolution") or meta.get("quality"),
            channel_username=clean_wm,
            message_id=sent_channel.id,
            caption=caption_text,
            file_id=video_file_id,
            season=season_meta,
            episode=episode_meta,
            tmdb_id=meta.get("tmdb_id"),
            original_title=meta.get("original_title")
        )
        clean_t = re.sub(r"[^\w\s]", "", title_meta).strip()
        if video_file_id:
            if year_meta:
                _engine.cache.set_setting(f"video_fid_{clean_t.lower()}_{year_meta}", video_file_id)
            _engine.cache.set_setting(f"video_fid_{clean_t.lower()}", video_file_id)
        banner_src = meta.get("banner_url") or meta.get("backdrop_url") or poster_source or meta.get("poster_url")
        if banner_src:
            if year_meta:
                _engine.cache.set_setting(f"banner_fid_{clean_t.lower()}_{year_meta}", str(banner_src))
            _engine.cache.set_setting(f"banner_fid_{clean_t.lower()}", str(banner_src))

        # Poster/backdrop URLs for the visual pinned homepage.
        homepage_poster = meta.get("poster_url") or poster_source or meta.get("poster_path") or meta.get("thumb_path")
        homepage_backdrop = meta.get("backdrop_url") or meta.get("banner_url")
        if homepage_poster and str(homepage_poster).startswith(("http://", "https://")):
            if year_meta:
                _engine.cache.set_setting(f"homepage_poster_{clean_t.lower()}_{year_meta}", str(homepage_poster))
            _engine.cache.set_setting(f"homepage_poster_{clean_t.lower()}", str(homepage_poster))
        if homepage_backdrop and str(homepage_backdrop).startswith(("http://", "https://")):
            if year_meta:
                _engine.cache.set_setting(f"homepage_backdrop_{clean_t.lower()}_{year_meta}", str(homepage_backdrop))
            _engine.cache.set_setting(f"homepage_backdrop_{clean_t.lower()}", str(homepage_backdrop))
        try:
            _save_video_variants(title_meta, year_meta, variants or [])
        except Exception as ve:
            logger.debug(f"Gagal menyimpan video variants: {ve}")
    except Exception as ce:
        logger.warning(f"Gagal mencatat ke katalog film: {ce}")

    # 4. FRANCHISE / COLLECTION SYNC: Automatically update existing sibling movies in the collection
    # so their 'Urutan Nonton' section contains a clickable link to this newly uploaded movie!
    try:
        collection_meta = meta.get("collection")
        asyncio.create_task(
            sync_collection_sibling_posts(
                client=client,
                channel_username=clean_wm,
                new_title=title_meta,
                new_year=year_meta,
                new_message_id=sent_channel.id,
                collection=collection_meta,
                chat_id=chat_id
            )
        )
    except Exception as sc_err:
        logger.warning(f"Franchise sync task error: {sc_err}")

    # Update pinned catalog channel otomatis
    if update_pin:
        try:
            await update_pinned_catalog(client, watermark, chat_id=chat_id)
        except Exception as pce:
            logger.warning(f"Gagal memperbarui pinned catalog: {pce}")

        # Note: Auto-backup JSON kini dikonsolidasikan otomatis sekali sehari pada 03:00 WIB via _daily_backup_worker

    return sent_channel


# Guard anti-tumpuk untuk /backup (channel yang sedang diproses).
_backup_inflight: set = set()


@app.on_message(filters.command(["myid", "idku", "whoami"]))
async def myid_cmd(client: Client, msg: Message):
    """Diagnostik: tampilkan ID Telegram + status admin (tidak mengubah channel)."""
    uid = msg.from_user.id if msg.from_user else msg.chat.id
    uname = (msg.from_user.username if msg.from_user else "") or "-"
    adm = is_admin(uid, "" if uname == "-" else uname)
    owner_saved = ""
    try:
        owner_saved = _engine.cache.get_setting("owner_user_id", "")
    except Exception:
        pass
    await msg.reply_text(
        f"🪪 <b>Identitas Anda</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 <b>User ID:</b> <code>{uid}</code>\n"
        f"🔗 <b>Username:</b> @{html.escape(uname) if uname != '-' else '-'}\n"
        f"🛡️ <b>Status Admin:</b> {'✅ Ya' if adm else '❌ Tidak'}\n"
        f"👑 <b>Owner tersimpan:</b> <code>{owner_saved or '-'}</code>",
        parse_mode=ParseMode.HTML
    )


@app.on_message(filters.command(["backup", "backupkatalog"]))
async def backup_catalog_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []
    if args:
        target_wm = args[0]
    else:
        target_wm = _get_user_watermark(chat_id)

    clean_wm = (target_wm or "").lstrip("@").strip().lower()
    if not clean_wm:
        await msg.reply_text("❌ Channel belum diatur. Gunakan <code>/backup @namachannel</code>.", parse_mode=ParseMode.HTML)
        return

    # BACKUP GUARD: cegah /backup ditekan berulang -> antrean upload menumpuk.
    if clean_wm in _backup_inflight:
        await msg.reply_text(
            "⏳ <b>Backup sedang berjalan.</b>\n\n"
            "<i>Tekan berulang justru membuat antrean upload menumpuk dan makin lambat. "
            "Tunggu pesan hasilnya muncul.</i>",
            parse_mode=ParseMode.HTML
        )
        return
    _backup_inflight.add(clean_wm)

    status_msg = await msg.reply_text(
        f"⏳ <b>Mengekspor data katalog channel @{clean_wm}...</b>\n"
        f"<i>Mengirim via jalur HTTP (cepat, ±1 menit).</i>",
        parse_mode=ParseMode.HTML
    )

    try:
        movies = _engine.cache.get_deduplicated_catalog(clean_wm)
        if not movies:
            await auto_hydrate_channel_catalog(client, clean_wm)
            movies = _engine.cache.get_deduplicated_catalog(clean_wm)

        if not movies:
            await status_msg.edit_text(
                f"ℹ️ <b>Katalog Kosong:</b> Tidak ada data film untuk @{clean_wm}.\n"
                f"Ketik <code>/synckatalog</code> terlebih dahulu di channel aktif.",
                parse_mode=ParseMode.HTML
            )
            return

        # CLOUD FIX: dorong katalog ke Supabase agar restart berikutnya
        # tidak lagi 'catalog: 0' dan tidak perlu scan ulang channel.
        try:
            pushed = await _engine.cache.async_push_catalog_to_cloud(clean_wm)
            if pushed:
                logger.info(f"Katalog @{clean_wm} tersimpan ke cloud: {pushed} film")
        except Exception as _ce:
            logger.warning(f"Gagal push katalog ke cloud: {_ce}")

        sent_doc = await send_or_update_backup_document(client, chat_id, clean_wm, is_auto=False)
        if sent_doc:
            await status_msg.delete()
        else:
            # BACKUP FIX: pesan gagal yang jelas — data tetap aman di DB/Supabase.
            await status_msg.edit_text(
                "⚠️ <b>Upload file backup timeout (jaringan Render → Telegram media sibuk).</b>\n\n"
                f"📢 Channel: @{clean_wm}\n"
                f"🎬 Data: <b>{len(movies)} film tetap aman</b> di database bot.\n\n"
                "<i>Jangan tekan /backup berulang — tiap tekan bikin antrean baru. "
                "Tunggu 10 menit lalu coba 1x lagi, atau biarkan auto-backup 03:00 WIB yang kirim.</i>",
                parse_mode=ParseMode.HTML
            )
    except Exception as e:
        logger.exception("Backup export error")
        try:
            await status_msg.edit_text(f"❌ <b>Gagal membuat backup:</b> <code>{e}</code>", parse_mode=ParseMode.HTML)
        except Exception:
            pass
    finally:
        _backup_inflight.discard(clean_wm)


@app.on_message(filters.command(["restorechannel", "migrasichannel", "restore"]))
async def restore_channel_cmd(client: Client, msg: Message):
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Perintah ini khusus Administrator channel.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    args = msg.text.split()[1:] if msg.text else []

    reply = msg.reply_to_message
    movies = []
    source_channel = ""
    target_channel = ""

    # Mode 1: User replies to a backup JSON file
    if reply and reply.document and (reply.document.file_name or "").endswith((".json", ".json.gz")):
        if not args:
            await msg.reply_text(
                "⚠️ <b>Tentukan Channel Tujuan!</b>\n\n"
                "Balas file JSON backup dengan perintah:\n"
                "<code>/restorechannel @channel_baru</code>",
                parse_mode=ParseMode.HTML
            )
            return
        target_channel = args[0]
        status_msg = await msg.reply_text("📥 <b>Membaca file backup JSON...</b>", parse_mode=ParseMode.HTML)
        downloaded = None
        try:
            downloaded = await client.download_media(reply.document)
            # BACKUP FIX: baca .json maupun .json.gz (hasil kompresi otomatis)
            if str(downloaded or "").endswith(".gz") or str((reply.document.file_name or "")).endswith(".gz"):
                import gzip as _rgzip
                with _rgzip.open(downloaded, "rt", encoding="utf-8") as f:
                    content = f.read()
            else:
                with open(downloaded, "r", encoding="utf-8") as f:
                    content = f.read()

            data = json.loads(content)
            movies = data.get("movies", [])
            source_channel = data.get("channel", "")
            # Sync into local DB for the new target channel as well
            clean_tgt = target_channel.lstrip("@").strip().lower()
            _engine.cache.import_catalog_json(content, target_channel=clean_tgt)
        except Exception as je:
            await status_msg.edit_text(f"❌ <b>File JSON tidak valid:</b> <code>{je}</code>", parse_mode=ParseMode.HTML)
            return
        finally:
            if downloaded:
                try:
                    os.remove(downloaded)
                except Exception:
                    pass
    else:
        # Mode 2: User restores from database
        if len(args) == 1:
            source_channel = _get_user_watermark(chat_id)
            target_channel = args[0]
        elif len(args) >= 2:
            source_channel = args[0]
            target_channel = args[1]
        else:
            await msg.reply_text(
                "📖 <b>CARA PENGGUNAAN RESTORE CHANNEL:</b>\n\n"
                "<b>Cara 1 (Rekomendasi dari File):</b>\n"
                "Reply file <code>katalog_backup.json</code> dengan perintah:\n"
                "<code>/restorechannel @channel_baru</code>\n\n"
                "<b>Cara 2 (Dari Database Bot):</b>\n"
                "<code>/restorechannel @channel_lama @channel_baru</code>\n\n"
                "⚠️ <i>Pastikan bot sudah dijadikan Administrator di channel baru sebelum memulai!</i>",
                parse_mode=ParseMode.HTML
            )
            return

        status_msg = await msg.reply_text("⏳ <b>Memeriksa data katalog film...</b>", parse_mode=ParseMode.HTML)
        clean_src = (source_channel or "").lstrip("@").strip().lower()
        movies = _engine.cache.get_deduplicated_catalog(clean_src)

    clean_target = (target_channel or "").lstrip("@").strip().lower()
    clean_src = (source_channel or "").lstrip("@").strip().lower()

    if not clean_target:
        await status_msg.edit_text("❌ Channel tujuan tidak valid!", parse_mode=ParseMode.HTML)
        return

    # Check bot permission in target channel
    try:
        test_msg = await client.send_message(f"@{clean_target}", "🔄 <i>Menguji hak akses bot untuk migrasi...</i>", parse_mode=ParseMode.HTML, disable_notification=True)
        await test_msg.delete()
    except Exception as pe:
        await status_msg.edit_text(
            f"❌ <b>Bot Tidak Bisa Mengakses Channel @{clean_target}:</b>\n\n"
            f"<code>{pe}</code>\n\n"
            f"Pastikan:\n"
            f"1. Bot sudah ditambahkan ke channel @{clean_target}.\n"
            f"2. Bot dijadikan <b>Administrator</b> dengan izin Kirim & Pin Pesan.",
            parse_mode=ParseMode.HTML
        )
        return

    # Filter movies with valid file_id
    valid_movies = [m for m in movies if m.get("file_id")]
    if not valid_movies:
        await status_msg.edit_text(
            f"❌ <b>Tidak Ada Film yang Bisa Diposting!</b>\n\n"
            f"Ditemukan {len(movies)} judul film, namun tidak ada yang memiliki <code>file_id</code> Telegram yang tersimpan.\n"
            f"<i>Lakukan sinkronisasi atau posting film agar bot dapat mencatat file_id video.</i>",
            parse_mode=ParseMode.HTML
        )
        return

    total_count = len(valid_movies)
    await status_msg.edit_text(
        f"🚀 <b>MEMULAI RESTORE KE CHANNEL BARU</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📢 <b>Channel Tujuan:</b> @{clean_target}\n"
        f"🎬 <b>Total Film Siap Diposting:</b> {total_count} judul\n"
        f"⏱️ <b>Jeda Anti-Spam:</b> 3.5 detik per film\n"
        f"🛡️ <b>Proteksi Spam Telegram:</b> Aktif\n\n"
        f"<i>Proses sedang berjalan. Mohon jangan hapus bot dari channel selama proses berlangsung...</i>",
        parse_mode=ParseMode.HTML
    )

    success_count = 0
    fail_count = 0

    # P0-4 FIX: resume restore — simpan progres tiap 5 film agar FloodWait/restart tidak ulang dari 0
    progress_key = f"restore_progress_{clean_target.lower()}"
    for idx, m in enumerate(valid_movies, 1):
        m_title = m.get("title") or "Film"
        m_year = m.get("year")
        m_fid = m.get("file_id")
        caption = m.get("caption") or ""

        # Replace old watermark channel with new watermark channel in caption
        if clean_src and clean_src != clean_target:
            caption = re.sub(re.escape(f"@{clean_src}"), f"@{clean_target}", caption, flags=re.I)
            caption = re.sub(re.escape(f"t.me/{clean_src}"), f"t.me/{clean_target}", caption, flags=re.I)

        metadata = {
            "title": m_title,
            "year": m_year,
            "rating": m.get("rating"),
            "genre": m.get("genre"),
            "resolution": m.get("quality")
        }

        # Send with retry on FloodWait
        posted = False
        for attempt in range(3):
            try:
                sent = await publish_video_to_channel(
                    client=client,
                    chat_id=chat_id,
                    video_file_id=m_fid,
                    caption_text=caption,
                    metadata=metadata,
                    watermark=f"@{clean_target}",
                    update_pin=False  # Do not pin on every movie!
                )
                if sent:
                    success_count += 1
                    posted = True
                break
            except FloodWait as fw:
                wait_sec = fw.value + 5
                logger.warning(f"FloodWait during restore: waiting {wait_sec}s (idx {idx}/{total_count})")
                try:
                    await status_msg.edit_text(
                        f"⏳ <b>Telegram Rate-Limit (FloodWait) Terdeteksi!</b>\n\n"
                        f"Menunggu jeda <b>{wait_sec} detik</b> secara otomatis agar aman dari spam...\n"
                        f"Progres saat ini: {idx-1}/{total_count} film.",
                        parse_mode=ParseMode.HTML
                    )
                except Exception:
                    pass
                try:
                    _engine.cache.set_setting(progress_key, str(idx))
                except Exception:
                    pass
                await asyncio.sleep(wait_sec)
            except Exception as e:
                logger.error(f"Error publishing {m_title} during restore: {e}")
                break

        if not posted:
            fail_count += 1

        # Periodic status update in user PM every 5 movies or last movie
        if idx % 5 == 0 or idx == total_count:
            try:
                pct = int((idx / total_count) * 100)
                await status_msg.edit_text(
                    f"⏳ <b>Restoring Film ke @{clean_target}...</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"📊 <b>Progres:</b> {idx}/{total_count} ({pct}%)\n"
                    f"✅ <b>Berhasil:</b> {success_count} film\n"
                    f"❌ <b>Gagal:</b> {fail_count} film\n"
                    f"▶️ <b>Terakhir:</b> {m_title}" + (f" ({m_year})" if m_year else "") + "\n\n"
                    f"⏱️ <i>Jeda anti-spam 3.5 detik per posting...</i>",
                    parse_mode=ParseMode.HTML
                )
            except Exception:
                pass

        # JEDA ANTI-SPAM (delay between sending movie files to avoid spam limit)
        if idx < total_count:
            await asyncio.sleep(3.5)
        # Simpan progres tiap 5 film (resume aman, tidak ubah tampilan)
        if idx % 5 == 0 or idx == total_count:
            try:
                _engine.cache.set_setting(progress_key, str(idx))
            except Exception:
                pass

    # Done posting all movies! Now create and pin the catalog ONCE on the new channel
    try:
        await status_msg.edit_text(
            f"📌 <b>Membuat & Menyematkan Pinned Catalog di Channel Baru...</b>\n\n"
            f"📢 <b>Channel:</b> @{clean_target}\n"
            f"🎬 <b>Total Film Terkirim:</b> {success_count}/{total_count}\n\n"
            f"<i>Menata indeks A-Z dan menerbitkan Telegra.ph...</i>",
            parse_mode=ParseMode.HTML
        )
        _engine.cache.set_setting(f"synced_{clean_target.lower()}", "yes")
        unique_pins = await update_pinned_catalog(client, f"@{clean_target}", chat_id=chat_id)
    except Exception as pe:
        logger.warning(f"Error updating pinned catalog after restore: {pe}")
        unique_pins = success_count

    await status_msg.edit_text(
        f"🎉 <b>RESTORE & MIGRASI CHANNEL SELESAI!</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📢 <b>Channel Baru:</b> @{clean_target}\n"
        f"✅ <b>Berhasil Diposting:</b> {success_count} film\n"
        f"❌ <b>Gagal:</b> {fail_count} film\n"
        f"📌 <b>Pinned Catalog:</b> Aktif ({unique_pins} film A-Z)\n"
        f"⚡ <b>Telegra.ph Instant View:</b> Siap digunakan\n\n"
        f"✨ <i>Channel baru Anda sekarang sudah lengkap berisi semua koleksi film dengan tombol interaktif, pemisah stiker, dan pinned catalog yang rapi!</i>",
        parse_mode=ParseMode.HTML
    )


async def _process_video_task(client: Client, msg: Message):
    media = msg.video or msg.document
    if not media:
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    filename = extract_filename(media, msg)
    file_size_bytes = getattr(media, "file_size", 0) or 0
    file_size_str = format_size(file_size_bytes)
    duration_str = format_duration(getattr(media, "duration", 0))

    extra = {}
    if file_size_str:
        extra["fileSize"] = file_size_str
    if duration_str:
        extra["duration"] = duration_str

    syn_enabled = _engine.cache.get_setting(f"synopsis_{chat_id}", "on") != "off"
    result = await _engine.process(filename, extra=extra, watermark=wm, enable_synopsis=syn_enabled)
    caption = result["caption"]

    # Clean up previous job's temp directory and banner session if one exists
    old_job = _jobs.get(chat_id)
    if old_job and old_job.get("temp_dir") and os.path.isdir(old_job["temp_dir"]):
        shutil.rmtree(old_job["temp_dir"], ignore_errors=True)
    _banner_sessions.pop(chat_id, None)

    tmp = tempfile.mkdtemp()
    thumb_path = None
    raw_thumb_path = None
    meta = result.get("metadata", {})
    poster_src = meta.get("poster_url") or meta.get("poster_path")
    title_meta = meta.get("title") or filename
    try:
        if getattr(media, "thumbs", None):
            try:
                raw_auto = os.path.join(tmp, "raw_auto.jpg")
                await client.download_media(media.thumbs[0].file_id, file_name=raw_auto)
                raw_thumb_path = raw_auto
            except Exception as dte:
                logger.debug(f"Failed to download video original thumb: {dte}")

        thumb_path = os.path.join(tmp, "thumb.jpg")
        # Priority: 1. Official movie poster, 2. Original video thumb, 3. Branded gradient slate
        poster_bytes = _download_image_bytes(poster_src) if poster_src else None
        if poster_bytes:
            active_thumb_src = poster_bytes
        elif raw_thumb_path and os.path.exists(raw_thumb_path):
            active_thumb_src = raw_thumb_path
        else:
            active_thumb_src = poster_src
        try:
            _engine.thumb_gen.create_thumbnail(
                source=active_thumb_src,
                watermark=wm,
                title=title_meta,
                output_path=thumb_path
            )
        except Exception as gte:
            logger.debug(f"Thumbnail generator fallback: {gte}")
            thumb_path = None

        try:
            sent = await client.send_video(
                chat_id=chat_id,
                video=media.file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                thumb=thumb_path if (thumb_path and os.path.exists(thumb_path)) else None,
                supports_streaming=True,
                reply_markup=get_caption_kb(msg.id, wm)
            )
        except Exception as sve:
            if "MEDIA_CAPTION_TOO_LONG" in str(sve) or "MESSAGE_TOO_LONG" in str(sve):
                logger.warning(f"send_video caption too long ({len(caption)} chars), falling back to safe caption: {sve}")
                t_str = html.escape((meta.get("title") or filename).upper())
                y_str = f" ({meta.get('year')})" if meta.get("year") else ""
                g_str = f"\n🎭 <i>{html.escape(str(meta.get('genre')))}</i>" if meta.get("genre") else ""
                caption = f"🎬 <b>{t_str}{y_str}</b>{g_str}\n🍿 <b>Channel:</b> {wm}"
                sent = await client.send_video(
                    chat_id=chat_id,
                    video=media.file_id,
                    caption=caption,
                    parse_mode=ParseMode.HTML,
                    thumb=thumb_path if (thumb_path and os.path.exists(thumb_path)) else None,
                    supports_streaming=True,
                    reply_markup=get_caption_kb(msg.id, wm)
                )
            else:
                raise sve
        if sent:
            await _apply_expandable_caption(chat_id, sent.id, caption, get_caption_kb(msg.id, wm))

        primary_fid = (
            sent.video.file_id if (sent and getattr(sent, "video", None))
            else (sent.document.file_id if (sent and getattr(sent, "document", None)) else media.file_id)
        )
        primary_quality = _detect_quality(meta.get("resolution")) or _detect_quality(filename) or "Original"
        variants = [{"quality": primary_quality, "file_id": primary_fid}]
        try:
            _save_video_variants(title_meta, meta.get("year"), variants)
        except Exception:
            pass

        current_job = {
            "chat_id": chat_id,
            "filename": filename,
            "sent_msg": sent,
            "video_fid": primary_fid,
            "raw_file_id": media.file_id,
            "caption_text": caption,
            "extra": extra,
            "watermark": wm,
            "metadata": meta,
            "thumb_path": thumb_path,
            "raw_thumb_path": raw_thumb_path,
            "poster_url": poster_src,
            "temp_dir": tmp,
            "video_msg": msg,
            "video_variants": variants
        }
        _jobs[chat_id] = current_job
        if sent:
            _jobs_by_msg[sent.id] = current_job
        _jobs_by_msg[msg.id] = current_job

        # DUPE ALERT: Check if movie already exists in channel catalog
        meta = result.get("metadata", {})
        meta_title = meta.get("title") or filename
        meta_year = meta.get("year")
        if not meta_year and filename:
            ym_all = re.findall(r"(?<!\d)(19\d\d|20\d\d)(?!\d)", filename)
            if ym_all:
                try:
                    meta_year = int(ym_all[-1])
                except ValueError:
                    pass

        clean_wm = (wm or "").lstrip("@").strip().lower()

        existing_movie = _engine.cache.find_existing_movie(meta_title, meta_year, clean_wm) if clean_wm else None
        if existing_movie:
            ex_msg_id = existing_movie.get("message_id")
            ex_title = existing_movie.get("title") or meta_title
            ex_year = existing_movie.get("year")
            clean_ex_t, clean_ex_y, _ = normalize_movie_title_and_year(ex_title, ex_year)
            disp_title = clean_ex_t.title() if clean_ex_t else ex_title
            disp_year = clean_ex_y or ex_year
            ex_disp = f"{disp_title} ({disp_year})" if disp_year else disp_title
            ex_link = f"https://t.me/{clean_wm}/{ex_msg_id}" if ex_msg_id else f"https://t.me/{clean_wm}"
            await msg.reply_text(
                f"⚠️ <b>PERINGATAN DUPLIKAT TERDETEKSI:</b>\n\n"
                f"Film <b>{ex_disp}</b> tampaknya sudah pernah ada di channel @{clean_wm} sebelumnya!\n"
                f"👉 <a href=\"{ex_link}\">Klik di sini untuk melihat postingan lama</a>\n\n"
                f"<i>Catatan: Tombol posting tetap tersedia di atas jika Anda ingin mengunggah versi baru.</i>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )

        # MEMBER REQUEST MATCH ALERT: Check if any members requested this film
        matching_reqs = _engine.cache.find_matching_requests(meta_title, year=meta_year)
        if matching_reqs:
            req_count = len(matching_reqs)
            names = [f"@{r['username']}" if r.get("username") else f"User {r.get('user_id')}" for r in matching_reqs[:5]]
            names_str = ", ".join(names)
            if req_count > 5:
                names_str += f" dan {req_count - 5} member lainnya"

            await msg.reply_text(
                f"💌 <b>PERMINTAAN MEMBER DITEMUKAN!</b>\n\n"
                f"Ada <b>{req_count} member</b> yang sedang menunggu film ini:\n"
                f"👥 <b>Pemohon:</b> {names_str}\n\n"
                f"✨ <i>Saat Anda menekan '🚀 Posting ke Channel', bot akan otomatis mengirim notifikasi chat ke semua pemohon di atas!</i>",
                parse_mode=ParseMode.HTML
            )

        # Check Auto-Post setting
        autopost_mode = _engine.cache.get_setting(f"autopost_{chat_id}", "off")
        if autopost_mode == "schedule":
            if not wm.startswith("@") or len(wm) <= 1:
                await msg.reply_text(
                    "⚠️ <b>Jadwal Prime-Time aktif tetapi channel watermark belum diatur!</b>\n\n"
                    "Gunakan <code>/setwatermark @namachannel</code> agar bot bisa menjadwalkan posting otomatis.",
                    parse_mode=ParseMode.HTML
                )
            else:
                sent_video_fid = sent.video.file_id if (sent and getattr(sent, "video", None)) else media.file_id
                title_name = result.get("metadata", {}).get("title") or filename
                row_id = _engine.cache.add_scheduled_post(
                    chat_id=chat_id,
                    video_file_id=sent_video_fid,
                    caption_text=caption,
                    metadata=result.get("metadata", {}),
                    watermark=wm,
                    title=title_name
                )
                asyncio.create_task(sync_queue_backup_to_owner(client))
                pending = _engine.cache.get_pending_scheduled_posts()
                this_item = next((p for p in pending if p["id"] == row_id), None)
                sched_str = "Segera"
                if this_item:
                    sched_dt = datetime.datetime.fromtimestamp(this_item["scheduled_timestamp"], WIB)
                    sched_str = sched_dt.strftime("%d %b %Y, %H:%M WIB")

                await msg.reply_text(
                    f"⏰ <b>Film Berhasil Dijadwalkan ke Prime-Time Queue!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🎬 <b>Judul:</b> {title_name}\n"
                    f"📢 <b>Channel:</b> {wm}\n"
                    f"🕒 <b>Jadwal Tayang:</b> <b>{sched_str}</b>\n"
                    f"📊 <b>Posisi Antrean:</b> #{len(pending)}\n\n"
                    f"<i>Ketik <code>/queue</code> untuk melihat antrean lengkap.</i>",
                    parse_mode=ParseMode.HTML
                )
        elif autopost_mode in ("on", "auto"):
            if not wm.startswith("@") or len(wm) <= 1:
                await msg.reply_text(
                    "⚠️ <b>Auto-Post aktif tetapi channel watermark belum diatur!</b>\n\n"
                    "Gunakan <code>/setwatermark @namachannel</code> agar bot bisa posting otomatis ke channel Anda.",
                    parse_mode=ParseMode.HTML
                )
            else:
                try:
                    sent_video_fid = sent.video.file_id if (sent and getattr(sent, "video", None)) else media.file_id
                    # ================================================================
                    # DUPLIKAT AUTO-REPLACE (AUTO-POST MODE)
                    # ----------------------------------------------------------------
                    # JANGAN DIHAPUS / DIUBAH LOGIKA INI!
                    # Jika film sudah ada di channel, hapus post lama + stiker
                    # pembatas sebelum posting versi baru. Channel tetap bersih.
                    # ================================================================
                    if existing_movie and existing_movie.get("message_id"):
                        old_mid_ap = existing_movie["message_id"]
                        old_disp_ap = f"{existing_movie.get('title', meta_title)} ({existing_movie.get('year', '')})"
                        logger.info(f"Auto-post duplikat replace: '{old_disp_ap}' (#{old_mid_ap}) akan dihapus.")
                        del_ok_ap, del_err_ap = await async_delete_channel_post(client, BOT_TOKEN, wm, [old_mid_ap, old_mid_ap + 1])
                        if del_ok_ap:
                            _engine.cache.delete_movie_posts([old_mid_ap], clean_wm)
                        else:
                            logger.error(f"Auto-post gagal menghapus post #{old_mid_ap} dari {wm}: {del_err_ap}")

                    sent_channel = await publish_video_to_channel(
                        client=client,
                        chat_id=chat_id,
                        video_file_id=sent_video_fid,
                        caption_text=caption,
                        metadata=result.get("metadata", {}),
                        watermark=wm
                    )
                    clean_wm = wm.lstrip("@").strip()
                    title_name = result.get("metadata", {}).get("title") or filename
                    post_link = f"https://t.me/{clean_wm}/{sent_channel.id}" if sent_channel else f"https://t.me/{clean_wm}"
                    replaced_note = ""
                    if existing_movie and existing_movie.get("message_id"):
                        replaced_note = "🗑️ <i>Post duplikat lama otomatis dihapus & diganti versi baru!</i>\n\n"
                    await msg.reply_text(
                        f"🚀 <b>Auto-Post: Berhasil Diposting ke Channel!</b>\n\n"
                        f"🎬 <b>Film:</b> {title_name}\n"
                        f"📢 <b>Channel:</b> {wm}\n\n"
                        f"{replaced_note}"
                        f"• Tombol interaktif lengkap otomatis dibuat.\n"
                        f"• Pinned Catalog A-Z channel otomatis diperbarui.\n"
                        f"• Stiker pembatas channel otomatis dikirim.\n\n"
                        f"👉 <a href=\"{post_link}\">Lihat Postingan di {wm}</a>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True
                    )
                except Exception as ape:
                    logger.exception("Auto-post error")
                    await msg.reply_text(
                        f"❌ <b>Gagal Auto-Post ke {wm}:</b>\n\n<code>{ape}</code>\n\n"
                        f"<i>Pastikan bot sudah dijadikan Administrator di channel dengan izin kirim pesan!</i>",
                        parse_mode=ParseMode.HTML
                    )
    except Exception as e:
        logger.exception("Send video error")
        await msg.reply_text(f"❌ Gagal: {str(e)[:100]}")
        shutil.rmtree(tmp, ignore_errors=True)





@app.on_callback_query(filters.regex(r"^probe_streams:(\d+)$"))
async def handle_probe_streams_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    msg_id = call.matches[0].group(1)
    job = _jobs_by_msg.get(int(msg_id)) or _jobs.get(chat_id)
    if not job:
        await call.answer("Job film kadaluarsa.", show_alert=True)
        return

    await call.answer("🔍 Memeriksa stream video & audio...")
    meta = job.setdefault("metadata", {})
    wm = job.get("watermark") or _get_user_watermark(chat_id)

    video_path = job.get("video_path")
    info = None
    if video_path and os.path.exists(video_path):
        info = await inspect_media_streams(video_path)

    if not info or info.get("error"):
        cur_aud = meta.get("audio") or "Indonesian (Stereo)"
        cur_sub = meta.get("subtitle") or "Softsub Indo"
        meta["audio"] = cur_aud
        meta["subtitle"] = cur_sub
    else:
        if info.get("audio"):
            meta["audio"] = info["audio"]
        if info.get("subtitle"):
            meta["subtitle"] = info["subtitle"]
        if info.get("resolution") and not meta.get("resolution"):
            meta["resolution"] = info["resolution"]

    new_caption = _engine.caption_gen.generate(meta, custom_watermark=wm)
    job["caption_text"] = new_caption

    sent_msg = job.get("sent_msg")
    kb = get_caption_kb(int(msg_id), wm)
    if sent_msg:
        try:
            await sent_msg.edit_caption(caption=new_caption, parse_mode=ParseMode.HTML, reply_markup=kb)
            await _apply_expandable_caption(chat_id, sent_msg.id, new_caption, kb)
        except Exception as ee:
            logger.debug(f"Edit sent_msg caption failed: {ee}")

    aud_res = meta.get("audio") or "Stereo"
    sub_res = meta.get("subtitle") or "None"
    alert = f"✅ Terdeteksi:\n• Audio: {aud_res}\n• Subtitle: {sub_res}"
    await call.answer(alert, show_alert=True)


# ================= MOOD RECOMMENDER =================

def get_mood_selection_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("👻 Horor & Mencekam", callback_data="mood:horror"),
            InlineKeyboardButton("😂 Komedi & Ngakak", callback_data="mood:comedy")
        ],
        [
            InlineKeyboardButton("💥 Aksi & Menegangkan", callback_data="mood:action"),
            InlineKeyboardButton("❤️ Romantis & Baper", callback_data="mood:romance")
        ],
        [
            InlineKeyboardButton("👨‍👩‍👧 Keluarga & Animasi", callback_data="mood:family"),
            InlineKeyboardButton("🎲 Surprise Me (Acak)", callback_data="mood:random")
        ],
        [
            InlineKeyboardButton("🔙 Tutup", callback_data="mood_close")
        ]
    ])


@app.on_message(filters.command(["mood", "genre", "rekomendasimood"]))
async def mood_recommender_cmd(client: Client, msg: Message):
    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()

    text = (
        f"🎭 <b>REKOMENDASI FILM SESUAI MOOD KAMU</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Lagi pengen nonton suasana seperti apa hari ini?\n"
        f"Pilih kategori di bawah, dan bot akan menyajikan film-film terbaik dengan rating tertinggi dari channel @{clean_wm}!"
    )
    await msg.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=get_mood_selection_kb())


@app.on_callback_query(filters.regex(r"^btn_mood_menu$"))
async def cb_mood_menu(client: Client, call: CallbackQuery):
    chat_id = call.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()

    text = (
        f"🎭 <b>REKOMENDASI FILM SESUAI MOOD KAMU</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Lagi pengen nonton suasana seperti apa hari ini?\n"
        f"Pilih kategori di bawah, dan bot akan menyajikan film-film terbaik dengan rating tertinggi dari channel @{clean_wm}!"
    )
    try:
        await call.message.edit_text(text, parse_mode=ParseMode.HTML, reply_markup=get_mood_selection_kb())
    except Exception:
        await call.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=get_mood_selection_kb())
    await call.answer()


@app.on_callback_query(filters.regex(r"^mood:(\w+)$"))
async def cb_mood_select(client: Client, call: CallbackQuery):
    mood_key = call.matches[0].group(1)
    chat_id = call.message.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip()

    mood_labels = {
        "horror": ("👻", "Horor & Mencekam"),
        "comedy": ("😂", "Komedi & Ngakak"),
        "action": ("💥", "Aksi & Menegangkan"),
        "romance": ("❤️", "Romantis & Baper"),
        "family": ("👨‍👩‍👧", "Keluarga & Animasi"),
        "random": ("🎲", "Pilihan Acak (Surprise Me)")
    }
    emoji, label = mood_labels.get(mood_key, ("🍿", mood_key.title()))

    results = _engine.cache.get_movies_by_mood(mood_key, channel_username=clean_wm, limit=5)

    if not results:
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("🎲 Coba Mood Lain", callback_data="btn_mood_menu")],
            [InlineKeyboardButton("💬 Request Film Favorit", callback_data="btn_start_request")]
        ])
        await call.message.edit_text(
            f"ℹ️ Belum ada film dengan genre <b>{label}</b> di katalog @{clean_wm}.\n\n"
            f"Yuk ajukan request film agar admin bisa menambahkannya segera!",
            parse_mode=ParseMode.HTML,
            reply_markup=kb
        )
        await call.answer()
        return

    lines = [
        f"{emoji} <b>REKOMENDASI FILM: {label.upper()}</b>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"Berikut film terbaik dengan rating tertinggi di @{clean_wm}:\n"
    ]

    buttons = []
    for idx, item in enumerate(results, 1):
        t = item.get("title", "Film")
        y = f" ({item['year']})" if item.get("year") else ""
        r = f"⭐ {item['rating']} | " if item.get("rating") else ""
        g = f"🎭 {item['genre']}" if item.get("genre") else ""
        info = f"{r}{g}".strip(" | ")
        mid = item.get("message_id")
        p_url = f"https://t.me/{clean_wm}/{mid}" if mid else f"https://t.me/{clean_wm}"

        lines.append(f"<b>#{idx}.</b> 🎬 <b>{html.escape(t)}{y}</b>")
        if info:
            lines.append(f"   {html.escape(info)}")
        lines.append(f"   👉 <a href=\"{p_url}\">Tonton di Channel</a>\n")

        buttons.append([InlineKeyboardButton(f"🎬 {idx}. {t}{y}", url=p_url)])

    buttons.append([
        InlineKeyboardButton("🎲 Mood Lain", callback_data="btn_mood_menu"),
        InlineKeyboardButton("💬 Request Film", callback_data="btn_start_request")
    ])

    await call.message.edit_text(
        "\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await call.answer()


@app.on_callback_query(filters.regex(r"^mood_close$"))
async def cb_mood_close(client: Client, call: CallbackQuery):
    await call.answer("Ditutup")
    try:
        await call.message.delete()
    except Exception:
        pass


async def video_queue_worker(client: Client):
    global _is_processing
    logger.info("Video queue worker started")
    while True:
        try:
            item = await _video_queue.get()
            _is_processing = True
            cl, m = item
            await _process_video_task(cl, m)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.exception(f"Error in video_queue_worker: {e}")
        finally:
            _is_processing = False
            _video_queue.task_done()


async def _handle_quality_video_upload(client: Client, msg: Message, target_chat_id: int):
    """Handle a deliberate second-quality upload and attach it to the active film job."""
    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    _user_states.pop(user_id, None)

    media = msg.video or msg.document
    is_video = bool(msg.video or (msg.document and str(msg.document.mime_type or "").startswith("video")))
    if not media or not is_video:
        await msg.reply_text("❌ Kirim <b>video</b> untuk menambah kualitas, bukan dokumen lain.", parse_mode=ParseMode.HTML)
        return

    job = _jobs.get(target_chat_id)
    if not job:
        await msg.reply_text("❌ Sesi film sudah kadaluarsa. Kirim ulang video utama filmnya.", parse_mode=ParseMode.HTML)
        return

    meta = job.get("metadata") or {}
    title = meta.get("title") or job.get("filename") or "Film"
    year = meta.get("year")
    file_id = media.file_id
    filename = extract_filename(media, msg)

    variants = job.get("video_variants") or _load_video_variants(title, year)
    known_fids = {v.get("file_id") for v in variants if v.get("file_id")}
    if job.get("raw_file_id"):
        known_fids.add(job["raw_file_id"])
    if job.get("video_fid"):
        known_fids.add(job["video_fid"])
    if job.get("sent_msg") and getattr(job["sent_msg"], "video", None):
        known_fids.add(job["sent_msg"].video.file_id)
    if job.get("video_msg"):
        vm = job["video_msg"]
        vm_m = getattr(vm, "video", None) or getattr(vm, "document", None)
        if vm_m and getattr(vm_m, "file_id", None):
            known_fids.add(vm_m.file_id)

    if file_id in known_fids:
        await msg.reply_text(
            "⚠️ <b>Video ini sudah tersimpan</b> sebagai salah satu kualitas film tersebut.",
            parse_mode=ParseMode.HTML
        )
        return

    quality = _detect_quality(filename)
    if not quality:
        job["pending_quality"] = {"file_id": file_id, "quality": "", "filename": filename}
        await msg.reply_text(
            f"🎬 <b>{html.escape(title)}</b>{f' ({html.escape(str(year))})' if year else ''}\n"
            f"📦 <code>{html.escape(filename)}</code>\n\n"
            f"⚠️ Kualitas tidak terdeteksi dari nama file. Pilih kualitas video ini:",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("🎞️ 1080p", callback_data=f"qualitypick:{target_chat_id}:1080p"),
                    InlineKeyboardButton("🎞️ 720p", callback_data=f"qualitypick:{target_chat_id}:720p")
                ],
                [
                    InlineKeyboardButton("🎞️ 480p", callback_data=f"qualitypick:{target_chat_id}:480p"),
                    InlineKeyboardButton("🎞️ 360p", callback_data=f"qualitypick:{target_chat_id}:360p")
                ],
                [
                    InlineKeyboardButton("❌ Batal", callback_data=f"qualitycancel:{target_chat_id}")
                ]
            ])
        )
        return

    await _confirm_quality_attachment(msg, target_chat_id, job, title, year, file_id, quality, filename)


async def _confirm_quality_attachment(
    msg: Message,
    target_chat_id: int,
    job: Dict[str, Any],
    title: str,
    year: Optional[Any],
    file_id: str,
    quality: str,
    filename: str
):
    variants = job.get("video_variants") or []
    info_note = ""
    if any(str(v.get("quality") or "").strip().lower() == quality.lower() for v in variants):
        info_note = (
            f"\nℹ️ <i>Film sudah memiliki varian {html.escape(quality)}. "
            f"Video ini akan ditambahkan sebagai varian tambahan.</i>"
        )

    job["pending_quality"] = {"file_id": file_id, "quality": quality, "filename": filename}

    await msg.reply_text(
        f"➕ <b>Tambah Kualitas Video</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 Film: <b>{html.escape(title)}</b>{f' ({html.escape(str(year))})' if year else ''}\n"
        f"📦 File: <code>{html.escape(filename)}</code>\n"
        f"🎞️ Kualitas: <b>{html.escape(quality)}</b>"
        f"{info_note}\n\n"
        f"Lampirkan video ini ke film di atas?",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Lampirkan ke Film", callback_data=f"qualityconfirm:{target_chat_id}"),
                InlineKeyboardButton("❌ Batal", callback_data=f"qualitycancel:{target_chat_id}")
            ]
        ])
    )


def _apply_quality_variant(job: Dict[str, Any], pending: Dict[str, str]) -> bool:
    meta = job.get("metadata") or {}
    title = meta.get("title") or job.get("filename") or "Film"
    year = meta.get("year")
    variants = job.get("video_variants") or _load_video_variants(title, year)
    variants = _upsert_video_variant(variants, pending["file_id"], pending["quality"])
    job["video_variants"] = variants
    _save_video_variants(title, year, variants)
    return True


@app.on_callback_query(filters.regex(r"^addquality:(\d+)$"))
async def handle_addquality_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    if not job:
        await call.answer("Sesi film sudah kadaluarsa. Kirim ulang videonya.", show_alert=True)
        return

    user_id = call.from_user.id if call.from_user else chat_id
    _user_states[user_id] = f"waiting_quality_video:{chat_id}"

    meta = job.get("metadata") or {}
    title = meta.get("title") or job.get("filename") or "Film"
    year = meta.get("year")
    variants = job.get("video_variants") or []
    labels = ", ".join(dict.fromkeys(v.get("quality") or "Original" for v in variants)) or "belum ada"

    await call.answer("Kirim video kualitas lain")
    await call.message.reply_text(
        f"➕ <b>Tambah Kualitas Video</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 Film: <b>{html.escape(title)}</b>{f' ({html.escape(str(year))})' if year else ''}\n"
        f"🎞️ Kualitas saat ini: <b>{html.escape(labels)}</b>\n\n"
        f"Kirim <b>video</b> kualitas lain ke bot.\n"
        f"<i>Bot menampilkan konfirmasi target film sebelum melampirkan video.</i>",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^qualityconfirm:(\d+)$"))
async def handle_quality_confirm_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    target_chat_id = int(call.matches[0].group(1))
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    _user_states.pop(user_id, None)

    job = _jobs.get(target_chat_id)
    pending = job.get("pending_quality") if job else None
    if not pending:
        await call.answer("Sesi kualitas sudah kadaluarsa.", show_alert=True)
        return

    job.pop("pending_quality", None)
    _apply_quality_variant(job, pending)

    meta = job.get("metadata") or {}
    title = meta.get("title") or job.get("filename") or "Film"
    year = meta.get("year")
    labels = ", ".join(dict.fromkeys(v.get("quality") or "Original" for v in job.get("video_variants") or []))

    await call.answer("✅ Kualitas ditambahkan")
    try:
        await call.message.edit_text(
            f"✅ <b>Kualitas {html.escape(pending['quality'])} ditambahkan</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 Film: <b>{html.escape(title)}</b>{f' ({html.escape(str(year))})' if year else ''}\n"
            f"🎞️ Kualitas tersedia: <b>{html.escape(labels)}</b>\n\n"
            f"Tekan <b>🚀 Posting ke Channel</b> di pesan preview untuk menerbitkan.",
            parse_mode=ParseMode.HTML
        )
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^qualitypick:(\d+):(\w+)$"))
async def handle_quality_pick_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    target_chat_id = int(call.matches[0].group(1))
    quality = call.matches[0].group(2)
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    _user_states.pop(user_id, None)

    job = _jobs.get(target_chat_id)
    pending = job.get("pending_quality") if job else None
    if not pending:
        await call.answer("Sesi kualitas sudah kadaluarsa.", show_alert=True)
        return

    pending["quality"] = quality
    job.pop("pending_quality", None)
    _apply_quality_variant(job, pending)

    meta = job.get("metadata") or {}
    title = meta.get("title") or job.get("filename") or "Film"
    year = meta.get("year")
    labels = ", ".join(dict.fromkeys(v.get("quality") or "Original" for v in job.get("video_variants") or []))

    await call.answer(f"✅ Kualitas {quality} ditambahkan")
    try:
        await call.message.edit_text(
            f"✅ <b>Kualitas {html.escape(quality)} ditambahkan</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 Film: <b>{html.escape(title)}</b>{f' ({html.escape(str(year))})' if year else ''}\n"
            f"🎞️ Kualitas tersedia: <b>{html.escape(labels)}</b>",
            parse_mode=ParseMode.HTML
        )
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^qualitycancel:(\d+)$"))
async def handle_quality_cancel_callback(client: Client, call: CallbackQuery):
    target_chat_id = int(call.matches[0].group(1))
    user_id = call.from_user.id if call.from_user else call.message.chat.id
    _user_states.pop(user_id, None)

    job = _jobs.get(target_chat_id)
    if job:
        job.pop("pending_quality", None)

    await call.answer("Dibatalkan")
    try:
        await call.message.edit_text("❌ <b>Penambahan kualitas video dibatalkan.</b>", parse_mode=ParseMode.HTML)
    except Exception:
        pass


@app.on_message((filters.video | filters.document) & ~filters.bot & ~filters.me)
async def receive_video(client: Client, msg: Message):
    # Ignore outgoing messages or messages from bots / self
    if msg.outgoing:
        return
    if msg.from_user and (msg.from_user.is_bot or msg.from_user.is_self):
        return

    my_id = getattr(client, "me", None) and getattr(client.me, "id", None)
    bot_token_id = int(BOT_TOKEN.split(":")[0]) if (BOT_TOKEN and ":" in BOT_TOKEN) else None
    sender_id = msg.from_user.id if msg.from_user else msg.chat.id
    if (my_id and sender_id == my_id) or (bot_token_id and sender_id == bot_token_id):
        return

    # Ignore catalog backup files completely (they are restored via /restorechannel)
    if msg.document and msg.document.file_name:
        fname = msg.document.file_name.lower()
        if fname.startswith("katalog_backup_") and (fname.endswith(".json") or fname.endswith(".json.gz")):
            return

    media = msg.video or msg.document
    if not media:
        return

    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    username = msg.from_user.username if msg.from_user else ""
    if not is_admin(user_id, username):
        # DIAGNOSTIK: catat siapa yang ditolak agar mudah diperbaiki (tidak mengubah tampilan channel).
        logger.warning(
            f"Media ditolak (bukan admin): user_id={user_id} username={username or '-'} "
            f"has_from_user={bool(msg.from_user)} chat_id={msg.chat.id} "
            f"file={(msg.document.file_name if msg.document else 'video')}"
        )
        await msg.reply_text(
            "⛔ <b>Akses Ditolak:</b>\n"
            "Hanya Administrator yang dapat memproses dan mengunggah film ke channel.\n"
            "Tekan tombol di bawah jika Anda ingin me-request film favorit Anda!\n\n"
            f"<i>ID Telegram Anda: <code>{user_id}</code>\n"
            f"Kalau Anda pemilik bot, minta ID ini ditambahkan ke ADMIN_USER_IDS.</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("💬 Request Film", callback_data="btn_start_request")]
            ])
        )
        return

    # Multi-quality: intercept video upload when admin is adding another quality
    state_val = _user_states.get(user_id, "")
    if state_val.startswith("waiting_quality_video:"):
        target_chat_str = state_val.split(":", 1)[1] if ":" in state_val else str(chat_id)
        try:
            target_chat_id = int(target_chat_str)
        except ValueError:
            target_chat_id = chat_id
        await _handle_quality_video_upload(client, msg, target_chat_id)
        return

    # Check if this document is a JSON file (Antrean backup or catalog backup)
    if msg.document and msg.document.file_name and msg.document.file_name.lower().endswith(".json"):
        _user_states.pop(user_id, None)
        status_msg = await msg.reply_text("⏳ <i>Sedang membaca & memverifikasi file backup JSON...</i>", parse_mode=ParseMode.HTML)
        temp_file = await msg.download()
        try:
            with open(temp_file, "r", encoding="utf-8") as f:
                content = f.read()

            imported = _engine.cache.import_scheduled_posts_json(content)
            if imported > 0:
                await sync_queue_backup_to_owner(client)
                ensure_scheduler_worker(client)
                pending = _engine.cache.get_pending_scheduled_posts()
                items_preview = []
                for i, p in enumerate(pending[:10], 1):
                    dt = datetime.datetime.fromtimestamp(p["scheduled_timestamp"], WIB).strftime("%d %b, %H:%M WIB")
                    items_preview.append(f"<b>#{i}.</b> 🎬 <b>{p['title']}</b> (🕒 <code>{dt}</code>)")
                list_str = "\n".join(items_preview)
                if len(pending) > 10:
                    list_str += f"\n<i>...dan {len(pending) - 10} film lainnya.</i>"

                await status_msg.edit_text(
                    f"🎉 <b>[PEMULIHAN ANTREAN BERHASIL]</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"✅ Berhasil memulihkan <b>{imported} film</b> dari file <code>{msg.document.file_name}</code> ke jadwal Prime-Time!\n"
                    f"📊 Total film dalam antrean saat ini: <b>{len(pending)} film</b>\n\n"
                    f"📋 <b>Daftar Antrean Tayang:</b>\n{list_str}\n\n"
                    f"<i>Ketik <code>/queue</code> untuk melihat live dashboard antrean.</i>",
                    parse_mode=ParseMode.HTML
                )
                return
            else:
                # Check if it's channel catalog JSON
                try:
                    raw_data = json.loads(content)
                    if isinstance(raw_data, list) and raw_data and "channel_username" in raw_data[0]:
                        await status_msg.edit_text(
                            "⚠️ <b>File ini adalah Backup Katalog Channel, bukan antrean tayang.</b>\n\n"
                            "Untuk memulihkan film dari katalog channel ini, reply file tersebut dengan:\n"
                            "<code>/restorechannel @namachannel</code>",
                            parse_mode=ParseMode.HTML
                        )
                        return
                except Exception:
                    pass

                pending = _engine.cache.get_pending_scheduled_posts()
                if pending:
                    await status_msg.edit_text(
                        f"ℹ️ File valid, namun seluruh film di dalamnya sudah ada di antrean aktif ({len(pending)} film).\n"
                        f"Ketik <code>/queue</code> untuk memeriksa antrean lengkap.",
                        parse_mode=ParseMode.HTML
                    )
                else:
                    await status_msg.edit_text(
                        "❌ <b>Format File Tidak Sesuai:</b>\n"
                        "File JSON tidak berisi data antrean film yang valid. Pastikan file yang Anda forward/kirim adalah <code>antrean_backup.json</code>.",
                        parse_mode=ParseMode.HTML
                    )
                return
        except Exception as je:
            logger.exception("Error restoring json backup from document")
            await status_msg.edit_text(f"❌ Gagal memproses file JSON: <code>{je}</code>", parse_mode=ParseMode.HTML)
            return
        finally:
            try:
                os.remove(temp_file)
            except Exception:
                pass
    global _queue_worker_task
    if _queue_worker_task is None or _queue_worker_task.done():
        _queue_worker_task = asyncio.create_task(video_queue_worker(client))

    qsize = _video_queue.qsize()
    if _is_processing or qsize > 0:
        pos = qsize + 1
        fn = extract_filename(media, msg)
        await msg.reply_text(
            f"⏳ <b>Video Ditambahkan ke Antrean (#{pos})</b>\n\n"
            f"🎬 <b>File:</b> <code>{fn}</code>\n"
            f"<i>Film akan diproses otomatis satu per satu secara berurutan agar server aman dari lonjakan memori (RAM).</i>",
            parse_mode=ParseMode.HTML
        )

    await _video_queue.put((client, msg))


@app.on_callback_query(filters.regex(r"^copy:"))
async def handle_copy_callback(client: Client, call: CallbackQuery):
    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    caption = job.get("caption_text") if job else (call.message.caption or "")

    if not caption:
        await call.answer("Caption tidak ditemukan.", show_alert=True)
        return

    await call.answer("Teks siap disalin!")
    await call.message.reply_text(
        f"📋 <b>Salin Caption (Klik teks di bawah untuk copy):</b>\n\n"
        f"<code>{caption}</code>",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^thumbmenu:(\d+)$"))
async def handle_thumbmenu_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    msg_id = call.matches[0].group(1)

    has_poster = bool(job and job.get("poster_url"))
    buttons = []
    if has_poster:
        buttons.append([InlineKeyboardButton("🌟 Pasang Poster Resmi Bioskop", callback_data=f"setthumb:poster:{msg_id}")])
    buttons.append([InlineKeyboardButton("🎬 Pasang Snapshot Video Bawaan", callback_data=f"setthumb:orig:{msg_id}")])
    buttons.append([InlineKeyboardButton("🔙 Tutup Menu", callback_data=f"thumbback:{msg_id}")])

    await call.message.reply_text(
        "🖼️ <b>Menu Pengaturan Cover / Thumbnail Video:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Pilih cover yang ingin ditampilkan saat video tayang di channel:\n\n"
        "• <b>Poster Resmi:</b> Ambil poster film bioskop HD dari database.\n"
        "• <b>Snapshot Video:</b> Pakai thumbnail bawaan video.\n"
        "• <b>Custom Foto:</b> <i>Reply pesan ini atau kirim foto apa saja ke bot untuk pasang gambar pilihan Anda sendiri!</i>\n\n"
        "✨ <i>Semua cover otomatis diberi badge watermark resmi channel!</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await call.answer()


@app.on_callback_query(filters.regex(r"^thumbback:(\d+)$"))
async def handle_thumbback_callback(client: Client, call: CallbackQuery):
    await call.answer("Ditutup")
    try:
        await call.message.delete()
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^setthumb:(poster|orig):(\d+)$"))
async def handle_setthumb_choice(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    choice = call.matches[0].group(1)
    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    if not job:
        await call.answer("Job film kadaluarsa. Kirim ulang videonya.", show_alert=True)
        return

    # Acknowledge immediately to dismiss Telegram client spinner and avoid timeout
    await call.answer("⏳ Memperbarui cover film...")

    wm = job.get("watermark") or _get_user_watermark(chat_id)
    title = job.get("metadata", {}).get("title") or job.get("filename") or "Film"
    tmp = job.get("temp_dir")
    if not tmp or not os.path.isdir(tmp):
        tmp = tempfile.mkdtemp()
        job["temp_dir"] = tmp
    os.makedirs(tmp, exist_ok=True)
    new_thumb = os.path.join(tmp, f"thumb_{choice}.jpg")

    if choice == "poster":
        poster_src = job.get("poster_url")
        if not poster_src:
            await call.answer("Poster resmi tidak tersedia untuk judul ini.", show_alert=True)
            return
        _engine.thumb_gen.create_thumbnail(source=poster_src, watermark=wm, title=title, output_path=new_thumb)
        job["thumb_path"] = new_thumb
        await call.answer("✅ Cover diubah ke Poster Resmi Bioskop!", show_alert=True)
    else:
        orig_src = job.get("raw_thumb_path")
        _engine.thumb_gen.create_thumbnail(source=orig_src, watermark=wm, title=title, output_path=new_thumb)
        job["thumb_path"] = new_thumb
        await call.answer("✅ Cover diubah ke Snapshot Video Bawaan!", show_alert=True)

    choice_label = "Poster Resmi Bioskop" if choice == "poster" else "Snapshot Video Bawaan"
    try:
        await call.message.edit_text(
            f"✅ <b>Cover Berhasil Diperbarui:</b>\n"
            f"Pilihan: <b>{choice_label}</b>\n"
            f"Watermark: <code>{wm}</code>\n\n"
            f"<i>Pratinjau foto cover ber-watermark telah dikirim di bawah.</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as ee:
        logger.debug(f"Failed to edit message text: {ee}")

    # Send visual preview photo directly to the admin so they can see the generated cover
    if os.path.exists(new_thumb):
        try:
            await client.send_photo(
                chat_id=chat_id,
                photo=new_thumb,
                caption=(
                    f"🖼️ <b>[PRATINJAU COVER BER-WATERMARK]</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🎬 <b>{html.escape(title)}</b>\n"
                    f"🏷️ Watermark: <code>{html.escape(wm)}</code>\n"
                    f"📌 Pilihan: <b>{choice_label}</b>\n\n"
                    f"✅ <i>Cover ini telah disimpan di memori bot dan siap disematkan.</i>\n\n"
                    f"💡 <b>Tips Tampilan Channel Mewah:</b>\n"
                    f"Klik tombol <b>🎨 Banner Promosi</b> untuk posting Banner Sinematik 1280x720 HD tepat di atas film saat tayang di channel!"
                ),
                parse_mode=ParseMode.HTML
            )
        except Exception as pe:
            logger.debug(f"Failed to send cover preview photo: {pe}")


@app.on_message(filters.photo)
async def handle_custom_photo_thumbnail(client: Client, msg: Message):
    user_id = msg.from_user.id if msg.from_user else msg.chat.id
    username = msg.from_user.username if msg.from_user else ""
    if not is_admin(user_id, username):
        return

    chat_id = msg.chat.id
    is_waiting_fixb = _user_states.get(user_id, "").startswith("waiting_fixb_photo:")
    if is_waiting_fixb:
        state_val = _user_states.pop(user_id)
        target_chat_str = state_val.split(":", 1)[1] if ":" in state_val else str(chat_id)
        target_chat_id = int(target_chat_str) if target_chat_str.lstrip("-").isdigit() else chat_id
    else:
        target_chat_id = chat_id

    job = _jobs.get(target_chat_id)
    session = _banner_sessions.get(target_chat_id)
    if session and job and not _is_matching_banner_session(session, job):
        session = None
        _banner_sessions.pop(target_chat_id, None)
    if not job and not session:
        await msg.reply_text(
            "ℹ️ <b>Tidak ada video atau banner yang sedang aktif.</b>\n"
            "Kirimkan video film atau gunakan <code>/banner Judul Film</code> terlebih dahulu, lalu kirim atau reply foto ini untuk mengganti cover/poster.",
            parse_mode=ParseMode.HTML
        )
        return

    status = await msg.reply_text("⏳ <i>Sedang mengunduh foto & meracik cover serta banner baru...</i>", parse_mode=ParseMode.HTML)
    try:
        tmp = (job.get("temp_dir") if job else None) or tempfile.mkdtemp()
        if job:
            job["temp_dir"] = tmp
        os.makedirs(tmp, exist_ok=True)
        photo_raw = os.path.join(tmp, "custom_photo_raw.jpg")
        await client.download_media(msg.photo.file_id, file_name=photo_raw)

        wm = (job.get("watermark") if job else None) or (session.get("watermark") if session else None) or _get_user_watermark(target_chat_id)
        meta = (job.get("metadata") if job else None) or (session.get("metadata") if session else {}) or {}
        title = meta.get("title") or (job.get("filename") if job else "Film")

        # 1. Update Video Thumbnail and Metadata if job exists
        if job:
            new_thumb = os.path.join(tmp, "thumb_custom.jpg")
            _engine.thumb_gen.create_thumbnail(source=photo_raw, watermark=wm, title=title, output_path=new_thumb)
            job["thumb_path"] = new_thumb
            job["poster_url"] = photo_raw
            if "metadata" not in job:
                job["metadata"] = {}
            job["metadata"]["poster_url"] = photo_raw
            job["metadata"]["poster_path"] = photo_raw

        # 2. Update Banner Session & Re-create Banner
        banner_path = os.path.join(tmp, "banner_custom.jpg")
        meta["poster_url"] = photo_raw
        meta["poster_path"] = photo_raw

        _engine.banner_gen.create_banner(
            metadata=meta,
            poster_source=photo_raw,
            watermark=wm,
            output_path=banner_path
        )

        if job:
            job["banner_path"] = banner_path

        _banner_sessions[target_chat_id] = {
            "metadata": meta,
            "poster_url": photo_raw,
            "banner_path": banner_path,
            "watermark": wm,
            "query": title,
            "timestamp": time.time()
        }

        title_disp = meta.get("title") or title
        year_disp = f" ({meta['year']})" if meta.get("year") else ""
        caption = (
            f"🎉 <b>[BANNER & COVER CUSTOM BERHASIL DIPASANG]</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎬 <b>{html.escape(title_disp)}{year_disp}</b>\n"
            f"⭐ Rating: {html.escape(str(meta.get('rating') or 'Belum ada'))}\n"
            f"🏷️ Badge Watermark: <code>{html.escape(wm)}</code>\n\n"
            f"✅ <i>Foto kustom Anda telah dipasang ke Banner Promosi HD dan Cover Video!</i>"
        )

        await client.send_photo(
            chat_id=target_chat_id,
            photo=banner_path,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=get_banner_action_kb(target_chat_id)
        )
        await status.delete()
    except Exception as pe:
        logger.exception("Error processing custom photo thumbnail and banner")
        await status.edit_text(f"❌ Gagal memproses foto: <code>{pe}</code>", parse_mode=ParseMode.HTML)


@app.on_callback_query(filters.regex(r"^audiosub:(\d+)$"))
async def handle_audiosub_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    msg_id = call.matches[0].group(1)
    job = _jobs_by_msg.get(int(msg_id)) or _jobs.get(chat_id)

    meta = job.get("metadata", {}) if job else {}
    curr_aud = meta.get("audio") or meta.get("audioCodec") or "Belum diatur"
    curr_sub = meta.get("subtitle") or "Belum diatur"

    buttons = [
        [
            InlineKeyboardButton("🇮🇩 Dub Indo", callback_data=f"setaud:Dub Indo:{msg_id}"),
            InlineKeyboardButton("🇬🇧 English Ori", callback_data=f"setaud:English Ori:{msg_id}")
        ],
        [
            InlineKeyboardButton("🔊 Dual (ID+EN)", callback_data=f"setaud:Dual Audio (ID+EN):{msg_id}"),
            InlineKeyboardButton("🇰🇷 Korea", callback_data=f"setaud:Korean:{msg_id}"),
            InlineKeyboardButton("🇯🇵 Jepang", callback_data=f"setaud:Japanese:{msg_id}")
        ],
        [
            InlineKeyboardButton("💬 Softsub Indo", callback_data=f"setsub:Softsub Indo:{msg_id}"),
            InlineKeyboardButton("💬 Hardsub Indo", callback_data=f"setsub:Hardsub Indo:{msg_id}")
        ],
        [
            InlineKeyboardButton("💬 English Sub", callback_data=f"setsub:English Sub:{msg_id}"),
            InlineKeyboardButton("❌ Tanpa Subtitle", callback_data=f"setsub:none:{msg_id}")
        ],
        [
            InlineKeyboardButton("🔍 Auto-Detect Audio & Sub", callback_data=f"probe_streams:{msg_id}")
        ],
        [
            InlineKeyboardButton("🔙 Tutup Menu", callback_data=f"audiosubback:{msg_id}")
        ]
    ]

    await call.message.reply_text(
        f"🔊 <b>Pengaturan Cepat Audio & Subtitle:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"Pilih preset audio atau subtitle untuk langsung memperbarui teks caption:\n\n"
        f"• 🔊 <b>Audio Sekarang:</b> <code>{html.escape(str(curr_aud))}</code>\n"
        f"• 💬 <b>Subtitle Sekarang:</b> <code>{html.escape(str(curr_sub))}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup(buttons)
    )
    await call.answer()


@app.on_callback_query(filters.regex(r"^audiosubback:(\d+)$"))
async def handle_audiosubback_callback(client: Client, call: CallbackQuery):
    await call.answer("Ditutup")
    try:
        await call.message.delete()
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^(setaud|setsub):(.+):(\d+)$"))
async def handle_setaudiosub_choice(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    action = call.matches[0].group(1)
    val = call.matches[0].group(2)
    msg_id = call.matches[0].group(3)
    chat_id = call.message.chat.id
    job = _jobs_by_msg.get(int(msg_id)) or _jobs.get(chat_id)
    if not job:
        await call.answer("Job film kadaluarsa. Kirim ulang videonya.", show_alert=True)
        return

    meta = job.setdefault("metadata", {})
    wm = job.get("watermark") or _get_user_watermark(chat_id)

    if action == "setaud":
        meta["audio"] = val
        alert_text = f"✅ Audio diubah ke: {val}"
    else:
        if val == "none":
            meta.pop("subtitle", None)
            alert_text = "✅ Subtitle dihapus dari caption."
        else:
            meta["subtitle"] = val
            alert_text = f"✅ Subtitle diubah ke: {val}"

    # Regenerate caption
    new_caption = _engine.caption_gen.generate(meta, custom_watermark=wm)
    job["caption_text"] = new_caption

    # Update sent video caption
    sent_msg = job.get("sent_msg")
    kb = get_caption_kb(int(msg_id), wm)
    if sent_msg:
        try:
            await sent_msg.edit_caption(
                caption=new_caption,
                parse_mode=ParseMode.HTML,
                reply_markup=kb
            )
            await _apply_expandable_caption(chat_id, sent_msg.id, new_caption, kb)
        except Exception as ee:
            logger.debug(f"Edit sent_msg caption failed: {ee}")

    # Update the audiosub menu message
    curr_aud = meta.get("audio") or meta.get("audioCodec") or "Belum diatur"
    curr_sub = meta.get("subtitle") or "Belum diatur"
    try:
        await call.message.edit_text(
            f"🔊 <b>Pengaturan Cepat Audio & Subtitle:</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Pilih preset audio atau subtitle untuk langsung memperbarui teks caption:\n\n"
            f"• 🔊 <b>Audio Sekarang:</b> <code>{html.escape(str(curr_aud))}</code>\n"
            f"• 💬 <b>Subtitle Sekarang:</b> <code>{html.escape(str(curr_sub))}</code>\n\n"
            f"<i>{alert_text}</i>",
            parse_mode=ParseMode.HTML,
            reply_markup=call.message.reply_markup
        )
    except Exception:
        pass

    await call.answer(alert_text, show_alert=True)


@app.on_callback_query(filters.regex(r"^noop$"))
async def handle_noop_callback(client: Client, call: CallbackQuery):
    try:
        await call.answer()
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^post(_banner|_video)?:(\d+)$"))
async def handle_post_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator yang dapat memposting ke channel!", show_alert=True)
        return

    action_type = call.matches[0].group(1)  # "_banner", "_video", or None
    with_banner = True if action_type == "_banner" else (False if action_type == "_video" else None)

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    if not job:
        if call.message and call.message.video:
            cap = call.message.caption or ""
            parsed_meta = _engine.extract_metadata(cap, "")
            job = {
                "caption_text": cap,
                "metadata": parsed_meta,
                "filename": parsed_meta.get("title") or "Film",
                "sent_msg": call.message
            }
        else:
            await call.answer("Job kadaluarsa.", show_alert=True)
            return

    # In-flight lock & debounce: cegah eksekusi ganda jika tombol diklik berkali-kali atau MTProto reconnect
    if chat_id in _posting_inflight or job.get("is_posting"):
        try:
            await call.answer("⏳ Postingan sedang diproses ke channel, mohon tunggu sebentar...", show_alert=True)
        except Exception:
            pass
        return

    if job.get("posted"):
        try:
            await call.answer("✅ Film ini sudah berhasil diposting ke channel!", show_alert=True)
        except Exception:
            pass
        return

    wm = _get_user_watermark(chat_id)
    if not wm.startswith("@") or len(wm) <= 1:
        await call.answer("Channel belum diatur. Gunakan /setwatermark @namachannel", show_alert=True)
        return

    progress_text = "🚀 Mengirim ke channel + Banner HD..." if with_banner else "🚀 Mengirim video ke channel..."
    try:
        await call.answer(progress_text)
    except Exception as ce:
        logger.debug(f"Failed to answer callback query: {ce}")

    _posting_inflight.add(chat_id)
    job["is_posting"] = True

    # Segera ganti tombol di pesan admin jadi disabled agar tidak bisa diklik berulang kali di UI
    try:
        meta_tmp = job.get("metadata", {})
        title_tmp = meta_tmp.get("title") or job.get("filename") or "Film"
        if call.message:
            await call.message.edit_reply_markup(
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"⏳ Sedang Mengunggah ({title_tmp})...", callback_data="noop")]
                ])
            )
    except Exception:
        pass

    try:
        meta = job.get("metadata", {})
        title_meta = meta.get("title") or job.get("filename") or "Film Ini"
        video_fid = job.get("video_fid")
        if not video_fid and job.get("sent_msg") and getattr(job["sent_msg"], "video", None):
            video_fid = job["sent_msg"].video.file_id
        if not video_fid and call.message and getattr(call.message, "video", None):
            video_fid = call.message.video.file_id
        if not video_fid and job.get("video_msg"):
            vm = job["video_msg"]
            vm_m = getattr(vm, "video", None) or getattr(vm, "document", None)
            video_fid = getattr(vm_m, "file_id", None)
        if not video_fid:
            await call.message.reply_text("❌ Video tidak ditemukan dalam job.")
            return

        raw_fid = job.get("raw_file_id")
        if not raw_fid and job.get("video_msg"):
            vm = job["video_msg"]
            vm_m = getattr(vm, "video", None) or getattr(vm, "document", None)
            raw_fid = getattr(vm_m, "file_id", None)

        variants = job.get("video_variants") or []
        if raw_fid and video_fid and raw_fid != video_fid:
            for v in variants:
                if v.get("file_id") == raw_fid:
                    v["file_id"] = video_fid
            seen_fids = set()
            cleaned = []
            for v in variants:
                fid = v.get("file_id")
                if fid and fid not in seen_fids:
                    seen_fids.add(fid)
                    cleaned.append(v)
            variants = cleaned
            job["video_variants"] = variants

        # ================================================================
        # DUPLIKAT AUTO-REPLACE: Hapus post lama dari channel jika duplikat
        # ----------------------------------------------------------------
        # JANGAN DIHAPUS / DIUBAH LOGIKA INI!
        # Fitur ini memastikan channel tetap bersih tanpa duplikasi.
        # Saat user tekan "Posting ke Channel" dan film sudah pernah ada,
        # post lama + stiker pembatas di bawahnya otomatis dihapus,
        # lalu katalog di-update. Film baru menggantikan yang lama.
        # ================================================================
        clean_wm_dup = wm.lstrip("@").strip().lower()
        meta_year = meta.get("year")
        old_movie = _engine.cache.find_existing_movie(title_meta, meta_year, clean_wm_dup) if clean_wm_dup else None
        if old_movie and old_movie.get("message_id"):
            old_mid = old_movie["message_id"]
            old_disp = f"{old_movie.get('title', title_meta)} ({old_movie.get('year', '')})"
            logger.info(f"Duplikat terdeteksi: '{old_disp}' (#{old_mid}) akan dihapus dan diganti versi baru.")
            # Hapus post lama + stiker pembatas via Bot API & Pyrogram
            del_ok, del_err = await async_delete_channel_post(client, BOT_TOKEN, f"@{clean_wm_dup}", [old_mid, old_mid + 1])

            if del_ok:
                # Hapus dari katalog database HANYA jika terbukti berhasil dihapus dari Telegram
                _engine.cache.delete_movie_posts([old_mid], clean_wm_dup)
                await call.message.reply_text(
                    f"🗑️ <b>Duplikat Lama Dihapus:</b>\n"
                    f"Post <b>{html.escape(old_disp)}</b> (#{old_mid}) berhasil dihapus dari @{clean_wm_dup}.\n"
                    f"<i>Mengunggah versi terbaru sekarang...</i>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True
                )
            else:
                logger.error(f"Gagal menghapus post duplikat #{old_mid} dari channel @{clean_wm_dup}: {del_err}")
                await call.message.reply_text(
                    f"⚠️ <b>Gagal Menghapus Post Lama #{old_mid}:</b>\n"
                    f"Telegram menolak: <code>{html.escape(str(del_err or 'Izin ditolak'))}</code>\n\n"
                    f"<i>Melanjutkan upload versi terbaru...</i>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True
                )

        session = _banner_sessions.get(chat_id)
        if session and not _is_matching_banner_session(session, job):
            session = None
            _banner_sessions.pop(chat_id, None)

        latest_poster = (
            job.get("poster_url")
            or meta.get("poster_url")
            or meta.get("poster_path")
            or (session.get("poster_url") if session else None)
            or job.get("thumb_path")
        )
        if latest_poster:
            meta["poster_url"] = latest_poster
            meta["poster_path"] = latest_poster
            if "metadata" in job:
                job["metadata"]["poster_url"] = latest_poster
                job["metadata"]["poster_path"] = latest_poster

        banner_file = job.get("banner_path") or (session.get("banner_path") if session else None)
        if banner_file and not os.path.exists(banner_file):
            banner_file = None

        sent_channel = await publish_video_to_channel(
            client=client,
            chat_id=chat_id,
            video_file_id=video_fid,
            caption_text=job["caption_text"],
            metadata=meta,
            watermark=wm,
            thumb_path=job.get("thumb_path"),
            with_banner=with_banner,
            poster_source=latest_poster,
            pregenerated_banner_path=banner_file,
            video_variants=job.get("video_variants")
        )

        job["posted"] = True
        _jobs.pop(chat_id, None)
        _banner_sessions.pop(chat_id, None)

        if call.message:
            try:
                await call.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton(f"✅ Sudah Diposting ke {wm}", callback_data="noop")]
                    ])
                )
            except Exception:
                pass

        clean_wm = wm.lstrip("@").strip()
        post_link = f"https://t.me/{clean_wm}/{sent_channel.id}" if sent_channel else f"https://t.me/{clean_wm}"
        if sent_channel and getattr(sent_channel, "_is_rich_post", False):
            mode_label = "Format Artikel Interaktif (Rich Article Post)"
        else:
            last_err = _engine.cache.get_setting("last_rich_post_error", "")
            mode_label = f"Format Standar (Fallback — Rich Post ditolak: {last_err[:80]})" if last_err else "Format Standar (Fallback)"

        await call.message.reply_text(
            f"✅ <b>Berhasil Diposting ke {wm}!</b>\n\n"
            f"• Mode: <b>{mode_label}</b>\n"
            f"• Film sudah terbit lengkap dengan tombol [ Gabung ], [ Trailer ], [ Request ], dan [ Bagikan ]\n"
            f"• Film otomatis masuk ke katalog pencarian (<code>/cari {title_meta}</code>)\n"
            f"• Pinned Catalog A-Z di channel otomatis diperbarui!\n"
            f"• Stiker pemisah otomatis terkirim di bawahnya sebagai pembatas!\n\n"
            f"👉 <a href=\"{post_link}\">Buka Postingan di Channel</a>",
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True
        )
    except Exception as e:
        logger.exception("Post to channel error")
        err_msg = str(e)
        if call.message:
            try:
                message_id = call.matches[0].group(2)
                await call.message.edit_reply_markup(
                    reply_markup=get_caption_kb(int(message_id), wm)
                )
            except Exception:
                pass
        await call.message.reply_text(
            f"❌ <b>Gagal Posting ke {wm}:</b>\n\n"
            f"<code>{err_msg[:120]}</code>\n\n"
            f"💡 <b>Solusi:</b>\n"
            f"1. Buka channel <b>{wm}</b> Anda di Telegram.\n"
            f"2. Tambahkan bot ini sebagai <b>Administrator</b> (izin Post Messages).\n"
            f"3. Tekan lagi tombol <b>🚀 Posting ke Channel</b>!",
            parse_mode=ParseMode.HTML
        )
    finally:
        _posting_inflight.discard(chat_id)
        if job:
            job.pop("is_posting", None)


@app.on_callback_query(filters.regex(r"^banner:"))
async def handle_banner_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator yang dapat membuat banner!", show_alert=True)
        return

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    if not job:
        if call.message and (call.message.video or call.message.caption):
            cap = call.message.caption or ""
            parsed_meta = _engine.extract_metadata(cap, "")
            job = {
                "caption_text": cap,
                "metadata": parsed_meta,
                "filename": parsed_meta.get("title") or "Film",
                "sent_msg": call.message
            }
        else:
            await call.answer("Job tidak ditemukan atau sesi telah berakhir.", show_alert=True)
            return

    meta = job.get("metadata", {})
    title = meta.get("title") or job.get("filename") or "Film Ini"
    await call.answer("🎨 Sedang meracik banner sinematik...")

    status_msg = await call.message.reply_text(f"🎨 <i>Meracik banner sinematik untuk: <b>{html.escape(title)}</b>...</i>", parse_mode=ParseMode.HTML)

    banner_path = None
    try:
        wm = _get_user_watermark(chat_id)
        poster_src = meta.get("poster_url") or meta.get("poster_path") or meta.get("thumb_path")
        poster_bytes = _download_image_bytes(poster_src) if poster_src else None

        # Poster kosong / gagal diunduh -> ambil langsung dari TMDb, jangan tampilkan banner hampa.
        if not poster_bytes:
            meta = await rescue_poster_metadata(meta, title, meta.get("year"), _engine.tmdb_service)
            job["metadata"] = meta
            poster_src = meta.get("poster_url") or meta.get("poster_path") or poster_src
            poster_bytes = _download_image_bytes(poster_src) if poster_src else None

        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            banner_path = tf.name

        _engine.banner_gen.create_banner(
            metadata=meta,
            poster_source=poster_bytes or poster_src,
            watermark=wm,
            output_path=banner_path
        )

        title_disp = meta.get("title") or title
        year_disp = f" ({meta['year']})" if meta.get("year") else ""
        caption = (
            f"🎨 <b>Banner Promosi Sinematik HD (1280x720)</b>\n\n"
            f"🎬 <b>{html.escape(title_disp)}{year_disp}</b>\n"
            f"⭐ Rating: {html.escape(str(meta.get('rating') or 'Belum ada'))}\n"
            f"🎭 Genre: {html.escape(str(meta.get('genre') or 'Film'))}\n"
            f"📢 Channel: {html.escape(wm)}\n\n"
            f"<i>Banner HD &amp; Poster ini otomatis dimasukkan ke dalam lipatan card postingan channel (1 card bersama video).</i>"
        )

        _banner_sessions[chat_id] = {
            "metadata": meta,
            "poster_url": poster_src,
            "watermark": wm,
            "query": title,
            "source_type": "job",
            "timestamp": time.time()
        }

        await client.send_photo(
            chat_id=chat_id,
            photo=banner_path,
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=get_banner_action_kb(chat_id)
        )
        await status_msg.delete()
    except Exception as e:
        logger.exception("Banner callback error")
        await status_msg.edit_text(f"❌ <b>Gagal membuat banner:</b> {html.escape(str(e))}", parse_mode=ParseMode.HTML)
    finally:
        if banner_path and os.path.exists(banner_path):
            try:
                os.remove(banner_path)
            except Exception:
                pass


@app.on_callback_query(filters.regex(r"^fixbanner:?(\d+)?$"))
async def handle_fixbanner_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)
    session = _banner_sessions.get(chat_id)
    if session and job and not _is_matching_banner_session(session, job):
        session = None
        _banner_sessions.pop(chat_id, None)
    if not session and not job:
        await call.answer("Sesi poster atau film tidak ditemukan atau sudah kadaluarsa.", show_alert=True)
        return

    meta = (job.get("metadata") if job else None) or (session.get("metadata") if session else {})
    title = meta.get("title") or (job.get("filename") if job else "Film")

    await call.answer("🛠️ Menu Perbaikan Poster")
    await call.message.reply_text(
        f"🎨 <b>Menu Perbaikan & Generate Ulang Poster:</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎬 Film: <b>{html.escape(title)}</b>\n\n"
        f"Pilih metode perbaikan:\n"
        f"• <b>🔍 Cari Ulang Judul:</b> Masukkan judul atau tahun baru untuk mengambil poster resmi baru secara otomatis dari database TMDb (fallback IMDb/OMDB).\n"
        f"• <b>🖼️ Upload Foto Sendiri:</b> Kirimkan gambar poster pilihan Anda sendiri langsung ke bot.\n\n"
        f"<i>Setelah diperbaiki, banner HD dan cover film akan otomatis diracik ulang!</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=get_banner_fix_menu_kb(chat_id)
    )


@app.on_callback_query(filters.regex(r"^fixb_search:?(\d+)?$"))
async def handle_fixb_search_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    user_id = call.from_user.id if call.from_user else chat_id
    _user_states[user_id] = f"waiting_fixb_title:{chat_id}"

    await call.answer()
    await call.message.reply_text(
        "🔍 <b>Mode Cari Ulang Judul & Poster Film:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Ketik <b>Judul Film (Tahun)</b> yang benar di bawah ini:\n"
        "<i>Contoh:</i>\n"
        "• <code>Avatar: The Way of Water (2022)</code>\n"
        "• <code>Pengabdi Setan 2 (2022)</code>\n"
        "• <code>Interstellar (2014)</code>\n\n"
        "👉 <i>Bot akan mencari ulang poster resmi & metadata di TMDb (fallback IMDb/OMDB).</i>\n"
        "<i>(Ketik <code>/cancel</code> untuk membatalkan)</i>",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^fixb_photo:?(\d+)?$"))
async def handle_fixb_photo_callback(client: Client, call: CallbackQuery):
    if not check_admin(call):
        await call.answer("⛔ Hanya Administrator!", show_alert=True)
        return

    chat_id = call.message.chat.id
    user_id = call.from_user.id if call.from_user else chat_id
    _user_states[user_id] = f"waiting_fixb_photo:{chat_id}"

    await call.answer()
    await call.message.reply_text(
        "🖼️ <b>Mode Upload Foto Poster Sendiri:</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Silakan <b>kirim atau reply foto poster</b> yang ingin Anda gunakan ke bot ini sekarang.\n\n"
        "✨ <i>Bot akan otomatis memotong, meracik banner sinematik HD, dan memperbarui cover film dengan foto Anda!</i>\n"
        "<i>(Ketik <code>/cancel</code> untuk membatalkan)</i>",
        parse_mode=ParseMode.HTML
    )


@app.on_callback_query(filters.regex(r"^(fixb_cancel|closebanner):?(\d+)?$"))
async def handle_fixb_cancel_callback(client: Client, call: CallbackQuery):
    chat_id = call.message.chat.id
    user_id = call.from_user.id if call.from_user else chat_id
    if _user_states.get(user_id, "").startswith(("waiting_fixb_title:", "waiting_fixb_photo:")):
        _user_states.pop(user_id, None)
    await call.answer("Ditutup")
    try:
        await call.message.delete()
    except Exception:
        pass


@app.on_callback_query(filters.regex(r"^info:"))
async def handle_info_callback(client: Client, call: CallbackQuery):
    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)

    if not job:
        await call.answer("Job kadaluarsa.", show_alert=True)
        return

    wm = _get_user_watermark(chat_id)
    await call.answer("🔄 Memformat ulang...")
    try:
        syn_enabled = _engine.cache.get_setting(f"synopsis_{chat_id}", "on") != "off"
        result = await _engine.process(job["filename"], extra=job.get("extra"), watermark=wm, enable_synopsis=syn_enabled)
        caption = result["caption"]
        job["caption_text"] = caption
        job["metadata"] = result.get("metadata", {})
        await call.message.edit_caption(
            caption=caption,
            parse_mode=ParseMode.HTML,
            reply_markup=get_caption_kb(call.message.id, wm)
        )
        await _apply_expandable_caption(chat_id, call.message.id, caption, get_caption_kb(call.message.id, wm))
        await call.answer("✅ Selesai diformat ulang!")
    except Exception as e:
        logger.exception("Info fetch error")
        await call.answer(f"❌ Gagal: {str(e)[:50]}")


@app.on_callback_query(filters.regex(r"^edit:"))
async def handle_edit_callback(client: Client, call: CallbackQuery):
    chat_id = call.message.chat.id
    job = _jobs.get(chat_id)

    if not job:
        await call.answer("Job kadaluarsa.", show_alert=True)
        return

    caption = job.get("caption_text", "")
    if not caption:
        await call.answer("Belum ada caption.")
        return

    _jobs[chat_id]["state"] = "waiting_edit"
    _jobs[chat_id]["edit_timeout"] = time.time() + 300  # 5 menit

    safe_caption = html.escape(caption)
    await call.message.reply_text(
        "✏️ <b>Mode Edit Caption</b> (5 menit)\n\n"
        "Salin, edit bagian yang mau diubah, lalu kirim balik:\n\n"
        f"<code>{safe_caption}</code>",
        parse_mode=ParseMode.HTML
    )
    await call.answer("Mode edit aktif (5 menit)")


@app.on_message(filters.text)
async def handle_incoming_text(client: Client, msg: Message):
    if msg.command:
        return
    chat_id = msg.chat.id
    user_id = msg.from_user.id if msg.from_user else chat_id
    username = msg.from_user.username if msg.from_user else ""
    first_name = msg.from_user.first_name if msg.from_user else ""

    _engine.cache.register_bot_user(user_id, username, first_name)

    # 1. Handle admin caption editing
    job = _jobs.get(chat_id)
    if job and job.get("state") == "waiting_edit":
        if time.time() > job.get("edit_timeout", 0):
            _jobs[chat_id].pop("state", None)
            _jobs[chat_id].pop("edit_timeout", None)
            await msg.reply_text("⏰ Waktu edit habis (5 menit).")
            return

        new_caption = msg.text.strip()
        if not new_caption:
            await msg.reply_text("Caption kosong.")
            return

        try:
            sent_id = _jobs[chat_id]["sent_msg"].id
            wm = _get_user_watermark(chat_id)
            kb = get_caption_kb(sent_id, wm)
            await client.edit_message_caption(
                chat_id=chat_id,
                message_id=sent_id,
                caption=msg.text,
                parse_mode=ParseMode.HTML
            )
            await _apply_expandable_caption(chat_id, sent_id, msg.text, kb)
            _jobs[chat_id]["caption_text"] = msg.text
            _jobs[chat_id].pop("state", None)
            _jobs[chat_id].pop("edit_timeout", None)
            await msg.reply_text("✅ Caption berhasil diperbarui!")
        except Exception as e:
            logger.exception("Edit caption error")
            await msg.reply_text(f"❌ Gagal: {str(e)[:100]}")
        return

    # 2. Handle interactive fix banner / poster search state
    if _user_states.get(user_id, "").startswith("waiting_fixb_title:"):
        state_val = _user_states.pop(user_id)
        target_chat_str = state_val.split(":", 1)[1] if ":" in state_val else str(chat_id)
        target_chat_id = int(target_chat_str) if target_chat_str.lstrip("-").isdigit() else chat_id

        query = msg.text.strip()
        if query.lower() in ("batal", "cancel", "/batal", "/cancel", "tidak", "ga jadi", "nggak"):
            await msg.reply_text("❌ <b>Pencarian ulang judul dibatalkan.</b>", parse_mode=ParseMode.HTML)
            return

        status_msg = await msg.reply_text(f"⏳ <i>Mencari poster resmi & metadata untuk: <b>{html.escape(query)}</b>...</i>", parse_mode=ParseMode.HTML)
        banner_path = None
        try:
            wm = _get_user_watermark(target_chat_id)
            parsed = _engine.parser.parse(query)
            meta = await _engine.enrich_metadata(parsed, query=query)
            poster_src = meta.get("poster_url")

            with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                banner_path = tf.name

            _engine.banner_gen.create_banner(
                metadata=meta,
                poster_source=poster_src,
                watermark=wm,
                output_path=banner_path
            )

            # Update persistent banner file
            job = _jobs.get(target_chat_id)
            job_tmp = (job.get("temp_dir") if job else None) or tempfile.gettempdir()
            banner_save_path = os.path.join(job_tmp, "banner_repaired.jpg")
            try:
                shutil.copy2(banner_path, banner_save_path)
            except Exception:
                banner_save_path = banner_path

            # Update banner session
            _banner_sessions[target_chat_id] = {
                "metadata": meta,
                "poster_url": poster_src,
                "banner_path": banner_save_path,
                "watermark": wm,
                "query": query,
                "timestamp": time.time()
            }

            # Sync with video job if active in target_chat_id
            if job:
                job["metadata"].update(meta)
                job["banner_path"] = banner_save_path
                if poster_src:
                    job["poster_url"] = poster_src
                    job["metadata"]["poster_url"] = poster_src
                    job["metadata"]["poster_path"] = poster_src
                    job_tmp = job.get("temp_dir") or tempfile.mkdtemp()
                    job["temp_dir"] = job_tmp
                    new_thumb = os.path.join(job_tmp, "thumb_poster.jpg")
                    try:
                        _engine.thumb_gen.create_thumbnail(
                            source=poster_src,
                            watermark=wm,
                            title=meta.get("title") or query,
                            output_path=new_thumb
                        )
                        job["thumb_path"] = new_thumb
                    except Exception as te:
                        logger.debug(f"Thumb update error on fixb: {te}")

            title_disp = meta.get("title") or query
            year_disp = f" ({meta['year']})" if meta.get("year") else ""
            caption = (
                f"🎨 <b>Banner Promosi Sinematik HD (1280x720) [DIPERBARUI]</b>\n\n"
                f"🎬 <b>{html.escape(title_disp)}{year_disp}</b>\n"
                f"⭐ Rating: {html.escape(str(meta.get('rating') or 'Belum ada'))}\n"
                f"🎭 Genre: {html.escape(str(meta.get('genre') or 'Film'))}\n"
                f"📢 Channel: {html.escape(wm)}\n\n"
                f"<i>Poster & metadata berhasil diperbarui dan siap diposting!</i>"
            )

            await client.send_photo(
                chat_id=target_chat_id,
                photo=banner_path,
                caption=caption,
                parse_mode=ParseMode.HTML,
                reply_markup=get_banner_action_kb(target_chat_id)
            )
            await status_msg.delete()
        except Exception as e:
            logger.exception("Fix banner title error")
            await status_msg.edit_text(f"❌ <b>Gagal memperbarui banner:</b> {html.escape(str(e))}", parse_mode=ParseMode.HTML)
        finally:
            if banner_path and os.path.exists(banner_path):
                try:
                    os.remove(banner_path)
                except Exception:
                    pass
        return

    # Handle interactive waiting queue backup state (when user sends text instead of json file)
    if _user_states.get(user_id) == "waiting_queue_backup":
        query = msg.text.strip()
        if query.lower() in ("batal", "cancel", "/batal", "/cancel", "tidak", "ga jadi", "nggak"):
            _user_states.pop(user_id, None)
            await msg.reply_text("❌ <b>Pemulihan antrean dibatalkan.</b>", parse_mode=ParseMode.HTML)
            return

        await msg.reply_text(
            "⚠️ <b>Mohon kirimkan dokumen file <code>antrean_backup.json</code></b> (bukan teks).\n\n"
            "💡 Silakan forward (teruskan) pesan file backup tersebut ke sini, atau ketik <code>/cancel</code> untuk membatalkan.",
            parse_mode=ParseMode.HTML
        )
        return

    # Handle custom request reply from admin
    if _user_states.get(user_id, "").startswith("waiting_custom_req_reply:"):
        state_val = _user_states.pop(user_id)
        req_id_str = state_val.split(":", 1)[1]
        req_id = int(req_id_str) if req_id_str.isdigit() else 0

        custom_text = msg.text.strip()
        if custom_text.lower() in ("batal", "cancel", "/batal", "/cancel", "tidak", "ga jadi"):
            await msg.reply_text("❌ <b>Pengiriman balasan kustom dibatalkan.</b>", parse_mode=ParseMode.HTML)
            return

        req = _engine.cache.get_request_by_id(req_id)
        if not req:
            await msg.reply_text("❌ <b>Permintaan tidak ditemukan atau sudah diselesaikan sebelumnya.</b>", parse_mode=ParseMode.HTML)
            return

        title = req.get("movie_title", "Film")
        clean_chan = (req.get("channel_username") or "film_indonesia1").lstrip("@").strip().lower()

        body_text = f"✉️ <i>\"{html.escape(custom_text)}\"</i>"
        await send_official_answer_to_requesters(client, msg, req_id, title, clean_chan, body_text, "Pesan Khusus Owner")
        return

    # 2. Handle interactive admin movie input
    if _user_states.get(user_id) == "waiting_admin_movie_input":
        _user_states.pop(user_id, None)
        query = msg.text.strip()
        if query.lower() in ("batal", "cancel", "/batal", "/cancel", "tidak", "ga jadi", "nggak"):
            await msg.reply_text("❌ <b>Input judul film dibatalkan.</b>", parse_mode=ParseMode.HTML)
            return

        wm = _get_user_watermark(chat_id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()
        owner = is_owner(user_id, username)
        greet = "Tuan Darfin" if owner else "Admin"

        # Check existing in channel
        existing = _engine.cache.find_existing_movie(query, channel_username=clean_wm)
        if not existing:
            search_res = _engine.cache.search_catalog(query, limit=1)
            if search_res:
                existing = search_res[0]

        if existing:
            ex_title = existing.get("title") or query
            ex_year = existing.get("year")
            ex_disp = f"{ex_title} ({ex_year})" if ex_year else ex_title
            ex_msg_id = existing.get("message_id")
            ex_link = f"https://t.me/{clean_wm}/{ex_msg_id}" if ex_msg_id else f"https://t.me/{clean_wm}"
            await msg.reply_text(
                f"✅ <b>Laporan untuk {greet}:</b>\n\n"
                f"🎬 Film <b>{ex_disp}</b> sudah terbit di channel @{clean_wm}!\n"
                f"👉 <a href=\"{ex_link}\">Lihat Postingan di Channel</a>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True
            )
            return

        # Fetch metadata preview
        raw_meta = _engine.extract_metadata(query, "")
        meta = await _engine.enrich_metadata(raw_meta, query)
        m_title = meta.get("title") or query
        m_year = meta.get("year") or "-"
        m_genre = meta.get("genre") or "-"
        m_rating = meta.get("rating") or "-"
        m_synopsis = meta.get("synopsis") or "Sinopsis belum tersedia."

        await msg.reply_text(
            f"🎬 <b>Hasil Pengecekan Film — {greet}</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 <b>Judul:</b> {m_title} ({m_year})\n"
            f"⭐ <b>Rating:</b> {m_rating}\n"
            f"🎭 <b>Genre:</b> {m_genre}\n"
            f"📢 <b>Status di Channel:</b> <i>Belum tersedia (Bisa segera di-upload)</i>\n\n"
            f"📖 <b>Ringkasan Sinopsis:</b>\n"
            f"<i>{m_synopsis[:350]}...</i>\n\n"
            f"💡 <i>Kirim file video film ke bot kapan saja untuk langsung diproses & dijadwalkan!</i>",
            parse_mode=ParseMode.HTML
        )
        return

    # 3. Handle interactive movie request state
    if _user_states.get(user_id) == "waiting_movie_request":
        _user_states.pop(user_id, None)
        query = msg.text.strip()

        if query.lower() in ("batal", "cancel", "/batal", "/cancel", "tidak", "ga jadi", "nggak"):
            await msg.reply_text(
                "❌ <b>Request film dibatalkan.</b>",
                parse_mode=ParseMode.HTML,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Request Film Lagi", callback_data="btn_start_request")]
                ])
            )
            return

        wm = _get_user_watermark(chat_id)
        clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()
        raw_username = msg.from_user.username if msg.from_user else ""
        username = raw_username or (msg.from_user.first_name if msg.from_user else "Member")
        first_name = msg.from_user.first_name if msg.from_user else "Sobat Film"

        await execute_movie_request_flow(
            client=client,
            user_id=user_id,
            username=username,
            raw_username=raw_username,
            first_name=first_name,
            query=query,
            clean_wm=clean_wm,
            reply_msg=msg
        )
        return

    # 4. Handle casual search in PM (member & admin) or group mention
    is_group = msg.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or "filmindbot"
    is_bot_mentioned = bool(bot_uname and f"@{bot_uname.lower()}" in msg.text.lower())

    if (msg.chat.type == ChatType.PRIVATE) or (is_group and is_bot_mentioned):
        raw_text = msg.text.strip()
        query = re.sub(rf"^@?{re.escape(bot_uname)}\s*", "", raw_text, flags=re.IGNORECASE).strip()
        query = " ".join(query.split())
        if len(query) >= 2:
            wm = _get_user_watermark(chat_id)
            clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()
            results = _engine.cache.search_catalog(query, limit=5)
            safe_query = html.escape(query)
            if results:
                lines = [f"🔍 <b>Hasil Pencarian untuk '{safe_query}':</b>\n"]
                kb_rows = []
                for item in results:
                    t = item["title"]
                    safe_t = html.escape(t)
                    y = f" ({item['year']})" if item.get("year") else ""
                    m_id = item.get("message_id")
                    url = f"https://t.me/{clean_wm}/{m_id}" if m_id else f"https://t.me/{clean_wm}"
                    lines.append(f"• 🎬 <a href=\"{url}\"><b>{safe_t}{y}</b></a>")
                    if len(kb_rows) < 3 and m_id:
                        kb_rows.append([InlineKeyboardButton(f"🍿 Tonton {t[:20]}", url=url)])
                kb_rows.append([InlineKeyboardButton("💬 Request Film Lain", callback_data="btn_start_request")])
                lines.append(f"\n📢 Channel: @{clean_wm}")
                await msg.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb_rows), disable_web_page_preview=True)
                return
            else:
                clean_q = query.encode("utf-8")[:40].decode("utf-8", "ignore")
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("💬 Ya, Request Film Ini", callback_data=f"auto_req:{clean_q}")],
                    [InlineKeyboardButton("🔍 Cari Judul Lain", switch_inline_query_current_chat="")]
                ])
                await msg.reply_text(
                    f"🔍 Film <b>{safe_query}</b> belum ditemukan di channel @{clean_wm}.\n\n"
                    f"Apakah kamu ingin me-request film ini ke admin?",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb
                )
                return


@app.on_inline_query()
async def inline_search_handler(client: Client, query: InlineQuery):
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or "filmindbot"
    raw_q = query.query or ""
    clean_q = re.sub(rf"^@?{re.escape(bot_uname)}\s*", "", raw_q, flags=re.IGNORECASE).strip()
    q = " ".join(clean_q.split())
    try:
        results = _engine.cache.search_catalog(q, limit=15)
    except Exception as se:
        logger.error(f"Error searching catalog for inline query '{q}': {se}")
        results = []

    articles = []
    for idx, item in enumerate(results):
        try:
            title = item.get("title", "")
            year = f" ({item['year']})" if item.get("year") else ""
            full_title = f"{title}{year}"
            rating = f"⭐ {item['rating']}" if item.get("rating") else ""
            genre = str(item.get("genre") or "").strip()
            desc_parts = [p for p in [rating, genre] if p]
            base_desc = " | ".join(desc_parts) or "Koleksi Film Channel"
            description = f"💡 Maksud: {full_title} • {base_desc}" if item.get("_is_fuzzy") else base_desc
            channel = (item.get("channel_username") or "film_indonesia1").lstrip("@")
            msg_id = item.get("message_id")
            post_url = f"https://t.me/{channel}/{msg_id}" if msg_id else f"https://t.me/{channel}"

            safe_full_title = html.escape(full_title)
            safe_rating = html.escape(str(item.get('rating') or '-'))
            safe_genre = html.escape(str(item.get('genre') or '-'))

            msg_content = (
                f"🎬 <b>{safe_full_title}</b>\n\n"
                f"⭐ Rating: {safe_rating}\n"
                f"🎭 Genre: {safe_genre}\n"
                f"📢 Channel: @{channel}\n\n"
                f"👉 <a href='{post_url}'>Klik di sini untuk menonton film</a>"
            )

            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🍿 Tonton Film di Channel", url=post_url)]
            ])

            articles.append(
                InlineQueryResultArticle(
                    id=f"movie_{msg_id}_{idx}",
                    title=full_title,
                    description=description,
                    input_message_content=InputTextMessageContent(
                        message_text=msg_content,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False
                    ),
                    reply_markup=kb
                )
            )
        except Exception as ie:
            logger.debug(f"Error formatting inline article #{idx}: {ie}")

    # Fallback article when no results found (never leave Telegram spinner hanging)
    bot_uname = (client.me.username if getattr(client, "me", None) else "") or "filmindbot"
    if not articles:
        if q:
            safe_q = html.escape(q)
            req_url = f"https://t.me/{bot_uname}?start=request"
            articles.append(
                InlineQueryResultArticle(
                    id=f"not_found_{int(time.time())}",
                    title=f"🔍 Film '{q}' belum ada di channel",
                    description="Ketuk di sini untuk request judul film ini ke admin!",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            f"🎬 <b>Permintaan Film:</b> <code>{safe_q}</code>\n\n"
                            f"Film ini belum ditemukan di channel kami.\n"
                            f"Klik tombol di bawah untuk langsung request ke admin!"
                        ),
                        parse_mode=ParseMode.HTML
                    ),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("💬 Request Film Ini ke Admin", url=req_url)]
                    ])
                )
            )
        else:
            articles.append(
                InlineQueryResultArticle(
                    id=f"empty_prompt_{int(time.time())}",
                    title="🍿 Cari Koleksi Film Indonesia",
                    description="Ketik judul film yang ingin kamu cari (contoh: Agak Laen, Dilan, Siksa Kubur)",
                    input_message_content=InputTextMessageContent(
                        message_text=(
                            "🍿 <b>Koleksi Film Indonesia (@film_indonesia1)</b>\n\n"
                            "Ketik <code>@filmindbot judul film</code> untuk mencari dan menonton langsung dari channel!"
                        ),
                        parse_mode=ParseMode.HTML
                    ),
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("📢 Kunjungi Channel", url="https://t.me/film_indonesia1")]
                    ])
                )
            )

    try:
        await query.answer(
            results=articles,
            cache_time=1,
            is_personal=True,
            switch_pm_text="💬 Request Film ke Admin" if (q and not results) else "",
            switch_pm_parameter="request" if (q and not results) else ""
        )
    except Exception as e:
        logger.error(f"Inline query answer error: {e}")


@app.on_chat_join_request()
async def auto_approve_join_request(client: Client, req: ChatJoinRequest):
    autojoin_status = _engine.cache.get_setting("global_autojoin", "on")
    if autojoin_status == "off":
        return

    try:
        await req.approve()
        logger.info(f"Auto-approved join request for user {req.from_user.id} in chat {req.chat.id}")
        _engine.cache.register_bot_user(req.from_user.id, req.from_user.username or "", req.from_user.first_name or "")
    except Exception as e:
        logger.error(f"Gagal menyetujui join request: {e}")
        return

    try:
        chat_title = req.chat.title or "Channel Film"
        user_name = req.from_user.first_name or "Sobat Film"
        bot_uname = (client.me.username if getattr(client, "me", None) else "") or _engine.cache.get_setting("bot_username", "") or "filmindbot"
        req_link = f"https://t.me/{bot_uname}?start=request"

        welcome_text = (
            f"🎬 <b>Selamat Datang di {chat_title}!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"Halo <b>{user_name}</b>, permintaan bergabung Anda telah disetujui otomatis. Selamat menikmati koleksi film terbaik kami! 🍿\n\n"
            f"💬 <b>Mau request film apa hari ini?</b>\n"
            f"Tekan tombol <b>Request Film</b> di bawah, ketik judulnya, dan bot akan otomatis memberi tahu kamu lewat DM saat film sudah tayang!"
        )

        buttons = [
            [InlineKeyboardButton("💬 Request Film Sekarang", url=req_link)]
        ]
        if req.chat.username:
            buttons.append([InlineKeyboardButton(f"🍿 Masuk ke Channel", url=f"https://t.me/{req.chat.username}")])
        buttons.append([InlineKeyboardButton("🔍 Cari Koleksi Film", switch_inline_query_current_chat="")])

        await client.send_message(
            chat_id=req.from_user.id,
            text=welcome_text,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(buttons)
        )
    except Exception as e:
        logger.debug(f"Info PM user welcome join request: {e}")


@app.on_deleted_messages()
async def auto_sync_deleted_movies(client: Client, messages: List[Message]):
    """Automatically removes deleted movie posts from catalog and updates pinned message in real-time."""
    if not messages:
        return

    deleted_ids = [m.id for m in messages if getattr(m, "id", None)]
    if not deleted_ids:
        return

    try:
        chan_hint = None
        if messages and messages[0].chat:
            if getattr(messages[0].chat, "username", None):
                chan_hint = messages[0].chat.username.lstrip("@").strip().lower()
            elif getattr(messages[0].chat, "id", None):
                try:
                    c = await client.get_chat(messages[0].chat.id)
                    if c and c.username:
                        chan_hint = c.username.lstrip("@").strip().lower()
                except Exception:
                    pass

        affected_channels = _engine.cache.delete_movie_posts(deleted_ids, channel_username=chan_hint)
        if not affected_channels and chan_hint:
            affected_channels = _engine.cache.delete_movie_posts(deleted_ids)

        for channel in affected_channels:
            logger.info(f"🗑️ Detected deleted movie in @{channel} (IDs: {deleted_ids}), auto-updating pinned catalog...")
            asyncio.create_task(update_pinned_catalog(client, channel))
    except Exception as e:
        logger.error(f"Error handling deleted messages sync: {e}")


@app.on_edited_message(filters.channel)
async def auto_sync_edited_movie_post(client: Client, msg: Message):
    """Automatically updates movie metadata in catalog when a channel post is edited,
    and refreshes the pinned catalog message in real-time."""
    if not msg or not msg.chat:
        return

    clean_channel = (msg.chat.username or "").lstrip("@").strip().lower()
    if not clean_channel:
        return

    try:
        msg_text = getattr(msg, "text", "") or getattr(msg, "caption", "") or ""
        first_msg_line = msg_text.splitlines()[0][:200] if msg_text else ""
        if is_invalid_movie_title(first_msg_line, msg_text):
            return
        if any(h in msg_text for h in ("KATALOG KOLEKSI FILM", "KATALOG & DAFTAR ISI", "PUSAT FILM INDONESIA")):
            return

        info = parse_movie_from_channel_message(msg)
        if info:
            _engine.cache.save_movie_post(
                title=info["title"],
                year=info["year"],
                rating=info["rating"],
                genre=info["genre"],
                quality=info["quality"],
                channel_username=clean_channel,
                message_id=info["message_id"],
                caption=info["caption"],
                file_id=info.get("file_id")
            )
            logger.info(f"Updated edited movie #{msg.id} in @{clean_channel}: {info['title']} (rating: {info['rating']})")
            await update_pinned_catalog(client, clean_channel)
    except Exception as e:
        logger.error(f"Error handling edited channel message #{msg.id}: {e}")


@app.on_message(filters.channel & ~filters.service & ~filters.pinned_message)
async def auto_sync_new_channel_post(client: Client, msg: Message):
    """Automatically adds new movie to catalog in real-time whenever a movie post is published in the channel."""
    if not msg or not msg.chat:
        return

    clean_channel = (msg.chat.username or "").lstrip("@").strip().lower()
    if not clean_channel:
        return

    try:
        msg_text = getattr(msg, "text", "") or getattr(msg, "caption", "") or ""
        first_msg_line = msg_text.splitlines()[0][:200] if msg_text else ""
        if is_invalid_movie_title(first_msg_line, msg_text):
            return
        if any(h in msg_text for h in ("KATALOG KOLEKSI FILM", "KATALOG & DAFTAR ISI", "PUSAT FILM INDONESIA")):
            return

        # Cegah proses ulang bila postingan ini baru saja diterbitkan & disimpan oleh bot sendiri
        if _engine.cache.is_message_in_catalog(clean_channel, msg.id):
            logger.debug(f"Pesan channel #{msg.id} di @{clean_channel} sudah tercatat di katalog, lewati auto-sync duplikat.")
            return

        info = parse_movie_from_channel_message(msg)
        if info:
            _engine.cache.save_movie_post(
                title=info["title"],
                year=info["year"],
                rating=info["rating"],
                genre=info["genre"],
                quality=info["quality"],
                channel_username=clean_channel,
                message_id=info["message_id"],
                caption=info["caption"],
                file_id=info.get("file_id")
            )
            logger.info(f"✨ Auto-synced NEW movie post #{msg.id} in @{clean_channel}: {info['title']}")
            try:
                _engine.cache.fulfill_movie_requests(info["title"], clean_channel, info["year"])
            except Exception as fe:
                logger.debug(f"Request fulfill error: {fe}")
            asyncio.create_task(update_pinned_catalog(client, clean_channel))
            asyncio.create_task(
                sync_collection_sibling_posts(
                    client=client,
                    channel_username=clean_channel,
                    new_title=info["title"],
                    new_year=info["year"],
                    new_message_id=info["message_id"]
                )
            )
    except Exception as e:
        logger.error(f"Error handling new channel message #{msg.id}: {e}")


@app.on_message(filters.channel & (filters.service | filters.pinned_message))
async def auto_delete_channel_service_messages(client: Client, msg: Message):
    """Automatically delete service notification messages (e.g. 'channel menyematkan...') in channel chat."""
    try:
        await msg.delete()
        logger.info(f"Auto-deleted service notification message {msg.id} in channel {msg.chat.id}")
    except Exception as e:
        logger.debug(f"Could not auto-delete service message {msg.id}: {e}")


@app.on_message(filters.command(["syncchannel", "sync_catalog", "refreshcatalog"]))
async def sync_channel_catalog_cmd(client: Client, msg: Message):
    """Admin command to trigger immediate full sync of channel posts into database."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    status_msg = await msg.reply_text(
        f"🔄 <b>Memulai Sinkronisasi Channel @{clean_wm}...</b>\n"
        f"<i>Sedang memindai postingan channel dan memperbarui database...</i>",
        parse_mode=ParseMode.HTML
    )

    try:
        scanned = await auto_hydrate_channel_catalog(client, clean_wm)
        await update_pinned_catalog(client, clean_wm)
        total_now = len(_engine.cache.get_deduplicated_catalog(clean_wm))
        await status_msg.edit_text(
            f"✅ <b>Sinkronisasi Channel Berhasil!</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📢 Channel: @{clean_wm}\n"
            f"📥 Postingan Dipindai/Disinkronkan: <b>{scanned}</b>\n"
            f"🎬 Total Koleksi di Database: <b>{total_now} Film</b>\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"<i>Database katalog channel kini 100% mutakhir & langsung muncul di inline query! 🍿</i>",
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Error in manual syncchannel cmd: {e}")
        await status_msg.edit_text(f"❌ <b>Gagal sinkronisasi:</b> <code>{html.escape(str(e))}</code>", parse_mode=ParseMode.HTML)


@app.on_message(filters.command(["hapusfilm", "delmovie", "deletemovie"]))
async def delete_movie_cmd(client: Client, msg: Message):
    """Admin command to remove a movie from catalog by title or message ID."""
    if not check_admin(msg):
        await msg.reply_text("⛔ <b>Akses Ditolak:</b> Khusus Administrator.", parse_mode=ParseMode.HTML)
        return

    query = " ".join(msg.command[1:]).strip()
    if not query:
        await msg.reply_text(
            "ℹ️ <b>Format Perintah:</b>\n"
            "<code>/hapusfilm [judul film atau message_id]</code>\n\n"
            "<b>Contoh:</b>\n"
            "• <code>/hapusfilm Agak Laen</code>\n"
            "• <code>/hapusfilm 539</code>",
            parse_mode=ParseMode.HTML
        )
        return

    chat_id = msg.chat.id
    wm = _get_user_watermark(chat_id)
    clean_wm = (wm or "@film_indonesia1").lstrip("@").strip().lower()

    # If query is numeric, treat as message_id
    if query.isdigit():
        msg_id = int(query)
        affected = _engine.cache.delete_movie_posts([msg_id], channel_username=clean_wm)
        if not affected:
            affected = _engine.cache.delete_movie_posts([msg_id])
        if affected:
            for ch in affected:
                asyncio.create_task(update_pinned_catalog(client, ch))
            total_now = len(_engine.cache.get_deduplicated_catalog(clean_wm))
            await msg.reply_text(
                f"✅ <b>Film Berhasil Dihapus!</b>\n\n"
                f"🗑️ Postingan ID: <code>#{msg_id}</code>\n"
                f"📢 Channel: @{clean_wm}\n"
                f"🎬 Sisa Koleksi: <b>{total_now} Film</b>\n\n"
                f"<i>Daftar katalog disematkan & Telegra.ph sudah otomatis diperbarui!</i>",
                parse_mode=ParseMode.HTML
            )
            return
        else:
            await msg.reply_text(f"⚠️ Tidak ditemukan film dengan message ID <code>#{msg_id}</code> di katalog.", parse_mode=ParseMode.HTML)
            return

    # Otherwise search by title
    matches = _engine.cache.search_catalog(query, limit=5, channel_username=clean_wm)
    if not matches:
        await msg.reply_text(f"🔍 Film <b>{html.escape(query)}</b> tidak ditemukan di katalog.", parse_mode=ParseMode.HTML)
        return

    target_movie = matches[0]
    target_title = target_movie["title"]
    m_id = target_movie.get("message_id")

    if m_id:
        affected = _engine.cache.delete_movie_posts([m_id], channel_username=clean_wm)
    else:
        affected = _engine.cache.delete_movie_by_title(target_title, channel_username=clean_wm)

    for ch in (affected or [clean_wm]):
        asyncio.create_task(update_pinned_catalog(client, ch))

    total_now = len(_engine.cache.get_deduplicated_catalog(clean_wm))
    y_str = f" ({target_movie['year']})" if target_movie.get("year") else ""
    await msg.reply_text(
        f"✅ <b>Film Berhasil Dihapus dari Katalog!</b>\n\n"
        f"🎬 <b>{html.escape(target_title)}{y_str}</b>\n"
        f"📢 Channel: @{clean_wm}\n"
        f"📊 Sisa Koleksi: <b>{total_now} Film</b>\n\n"
        f"<i>Katalog disematkan di channel, Telegra.ph, dan pencarian inline telah diperbarui secara instan!</i>",
        parse_mode=ParseMode.HTML
    )


async def on_bot_startup(client: Client):
    """Background startup task: automatically sets bot commands, hydrates the channel catalog and restores the pinned message."""
    try:
        # 1. Supabase Cloud Database Hydration (Zero data loss on Render Free restarts)
        if _engine.cache.cloud.is_enabled:
            try:
                logger.info("⚡ Memeriksa & memulihkan database dari Supabase Cloud...")
                hydrated = _engine.cache.hydrate_from_cloud()
                logger.info(f"⚡ Supabase Cloud hydration result: {hydrated}")
            except Exception as se:
                logger.warning(f"Supabase hydration warning: {se}")

        # Cache bot username for deep-link request button
        try:
            me = getattr(client, "me", None) or await client.get_me()
            if me and me.username:
                _engine.cache.set_setting("bot_username", me.username)
                logger.info(f"Bot username @{me.username} cached for request deep-linking.")
        except Exception as me_err:
            logger.debug(f"Could not cache bot username on startup: {me_err}")

        # Register all bot commands in Telegram UI menu immediately
        try:
            await client.set_bot_commands(BOT_COMMANDS_LIST)
            logger.info("Bot commands successfully registered to Telegram menu on startup.")
        except Exception as ce:
            logger.warning(f"Could not register bot commands on startup: {ce}")

        clean_wm = (CHANNEL_WATERMARK or "@film_indonesia1").lstrip("@").strip().lower()

        async def _background_startup_hydration():
            try:
                await asyncio.sleep(5)
                if clean_wm:
                    logger.info(f"Bot startup: Checking & hydrating channel catalog for @{clean_wm}...")
                    scanned = await auto_hydrate_channel_catalog(client, clean_wm)
                    logger.info(f"Bot startup: Scanned {scanned} movies from channel @{clean_wm}.")
                    await update_pinned_catalog(client, clean_wm)
                    logger.info(f"Bot startup: Catalog for @{clean_wm} successfully restored and pinned!")
            except Exception as bge:
                logger.warning(f"Background startup hydration error: {bge}")

        asyncio.create_task(_background_startup_hydration())

        # Start background daily highlight worker
        asyncio.create_task(_daily_highlight_worker(client))

        # Start background daily 03:00 WIB backup worker (consolidated overnight backup)
        asyncio.create_task(_daily_backup_worker(client))

        # Start background Supabase anti-pause keepalive worker (24h loop)
        asyncio.create_task(_supabase_keepalive_worker())

        # Start prime-time scheduler worker (auto-restores queue from Telegram backup on startup)
        ensure_scheduler_worker(client)

        # Start background video upload queue worker
        global _queue_worker_task
        if _queue_worker_task is None or _queue_worker_task.done():
            _queue_worker_task = asyncio.create_task(video_queue_worker(client))
    except Exception as e:
        logger.warning(f"Bot startup hydration error: {e}")