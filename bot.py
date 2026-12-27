import asyncio
import logging
import os
import secrets
import sqlite3
import string
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatMemberStatus, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("vip_referral_bot")

# --- Konfiguratsiya ---
BOT_TOKEN = "9086282120:AAFoalsgs30hRmhAreeMs-HVFEKVzzKV9dM"

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook/bot").strip()
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH

HOST = os.getenv("HOST", "0.0.0.0").strip()
PORT = int(os.getenv("PORT", "8080"))

BANNER_URL = os.getenv("BANNER_URL", "").strip()
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "@diora_vip").strip()
DB_PATH = os.getenv("DB_PATH", "bot_metrics.db").strip()

ADMIN_IDS = {8250878878}
REFERRAL_REWARD = 1000
SUB_PRICE = 30000
SUB_DAYS = 30
PROMO_TTL_HOURS = 24
PROMO_ALPHABET = string.ascii_uppercase + string.ascii_lowercase + string.digits

START_CAPTION = (
    "<b>VIP &amp; Referal Bot</b>\n\n"
    "• Majburiy obuna orqali har bir referal: <b>1 000 so'm</b>\n"
    "• 1 oylik obuna narxi: <b>30 000 so'm</b>\n"
    "• Promo kod kiritib balansni to'ldirish mumkin"
)


class UserFlow(StatesGroup):
    waiting_promo_code = State()


class AdminFlow(StatesGroup):
    waiting_promo_amount = State()
    waiting_promo_uses = State()
    waiting_broadcast = State()


# --- Baza ---
def utc_now_dt() -> datetime:
    return datetime.now(timezone.utc)


def fmt_dt(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        return datetime.strptime(val, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def db_connect() -> sqlite3.Connection:
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def setup_storage() -> None:
    conn = db_connect()
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                uid INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                balance INTEGER NOT NULL DEFAULT 0,
                referred_by INTEGER,
                referral_rewarded INTEGER NOT NULL DEFAULT 0,
                vip_until TEXT,
                joined_at TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                clicks INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS promo_codes (
                code TEXT PRIMARY KEY,
                amount INTEGER NOT NULL,
                max_uses INTEGER NOT NULL DEFAULT 1,
                used_count INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT
            );

            CREATE TABLE IF NOT EXISTS promo_redemptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                uid INTEGER NOT NULL,
                redeemed_at TEXT NOT NULL,
                UNIQUE(code, uid)
            );
            """
        )
        cols = {
            r["name"]
            for r in conn.execute("PRAGMA table_info(promo_codes)").fetchall()
        }
        if "expires_at" not in cols:
            conn.execute("ALTER TABLE promo_codes ADD COLUMN expires_at TEXT")
        conn.commit()
    finally:
        conn.close()


def generate_promo_code(length: int = 5) -> str:
    return "".join(secrets.choice(PROMO_ALPHABET) for _ in range(length))


def touch_user(
    uid: int,
    full_name: str,
    username: str | None,
    referrer_id: int | None = None,
) -> tuple[bool, int]:
    now = fmt_dt(utc_now_dt())
    uname = (username or "").lstrip("@")
    conn = db_connect()
    try:
        row = conn.execute("SELECT uid, referred_by FROM users WHERE uid = ?", (uid,)).fetchone()
        if row is None:
            valid_ref = (
                referrer_id
                if referrer_id
                and referrer_id != uid
                and conn.execute("SELECT 1 FROM users WHERE uid = ?", (referrer_id,)).fetchone()
                else None
            )
            conn.execute(
                """
                INSERT INTO users (uid, full_name, username, referred_by, joined_at, seen_at, clicks)
                VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (uid, full_name, uname, valid_ref, now, now),
            )
            is_new = True
        else:
            if row["referred_by"] is None and referrer_id and referrer_id != uid:
                if conn.execute("SELECT 1 FROM users WHERE uid = ?", (referrer_id,)).fetchone():
                    conn.execute(
                        "UPDATE users SET referred_by = ? WHERE uid = ?",
                        (referrer_id, uid),
                    )
            conn.execute(
                """
                UPDATE users
                SET full_name = ?, username = ?, seen_at = ?, clicks = clicks + 1
                WHERE uid = ?
                """,
                (full_name, uname, now, uid),
            )
            is_new = False

        total = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        conn.commit()
        return is_new, int(total)
    finally:
        conn.close()


def grant_referral_if_eligible(uid: int) -> tuple[bool, int | None]:
    conn = db_connect()
    try:
        row = conn.execute(
            "SELECT referred_by, referral_rewarded FROM users WHERE uid = ?",
            (uid,),
        ).fetchone()
        if not row or row["referral_rewarded"] or not row["referred_by"]:
            return False, None

        referrer_id = int(row["referred_by"])
        if referrer_id == uid:
            return False, None

        ref_exists = conn.execute("SELECT 1 FROM users WHERE uid = ?", (referrer_id,)).fetchone()
        if not ref_exists:
            return False, None

        conn.execute(
            "UPDATE users SET balance = balance + ? WHERE uid = ?",
            (REFERRAL_REWARD, referrer_id),
        )
        conn.execute(
            "UPDATE users SET referral_rewarded = 1 WHERE uid = ?",
            (uid,),
        )
        conn.commit()
        return True, referrer_id
    finally:
        conn.close()


def get_user_record(uid: int) -> sqlite3.Row | None:
    conn = db_connect()
    try:
        return conn.execute("SELECT * FROM users WHERE uid = ?", (uid,)).fetchone()
    finally:
        conn.close()


def count_user_referrals(uid: int) -> int:
    conn = db_connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE referred_by = ? AND referral_rewarded = 1",
            (uid,),
        ).fetchone()
        return int(row["c"])
    finally:
        conn.close()


def buy_subscription_with_balance(uid: int) -> tuple[bool, str, str | None]:
    now = utc_now_dt()
    conn = db_connect()
    try:
        row = conn.execute("SELECT balance, vip_until FROM users WHERE uid = ?", (uid,)).fetchone()
        if not row:
            return False, "Foydalanuvchi topilmadi.", None

        balance = int(row["balance"])
        if balance < SUB_PRICE:
            need = SUB_PRICE - balance
            return False, f"Balans yetarli emas. Yana <b>{need:,} so'm</b> kerak.", None

        current_vip = parse_dt(row["vip_until"])
        base_dt = current_vip if current_vip and current_vip > now else now
        new_vip_dt = base_dt + timedelta(days=SUB_DAYS)
        new_vip_str = fmt_dt(new_vip_dt)

        conn.execute(
            "UPDATE users SET balance = balance - ?, vip_until = ? WHERE uid = ?",
            (SUB_PRICE, new_vip_str, uid),
        )
        conn.commit()
        return True, "1 oylik obuna muvaffaqiyatli faollashtirildi!", new_vip_str
    finally:
        conn.close()


def create_promo_in_db(code: str, amount: int, max_uses: int, admin_id: int) -> tuple[bool, str]:
    now_dt = utc_now_dt()
    expires_dt = now_dt + timedelta(hours=PROMO_TTL_HOURS)
    expires_str = fmt_dt(expires_dt)

    conn = db_connect()
    try:
        exists = conn.execute("SELECT 1 FROM promo_codes WHERE code = ?", (code,)).fetchone()
        if exists:
            return False, ""
        conn.execute(
            """
            INSERT INTO promo_codes (code, amount, max_uses, used_count, created_by, created_at, expires_at)
            VALUES (?, ?, ?, 0, ?, ?, ?)
            """,
            (code, amount, max_uses, admin_id, fmt_dt(now_dt), expires_str),
        )
        conn.commit()
        return True, expires_str
    finally:
        conn.close()


def redeem_promo_code(uid: int, raw_code: str) -> tuple[bool, str]:
    code = raw_code.strip()
    if len(code) != 5:
        return False, "Promo kod aniq 5 ta belgidan iborat bo'lishi kerak."

    conn = db_connect()
    try:
        promo = conn.execute(
            "SELECT code, amount, max_uses, used_count, expires_at FROM promo_codes WHERE code = ?",
            (code,),
        ).fetchone()
        if not promo:
            return False, "Bunday promo kod mavjud emas."

        exp_dt = parse_dt(promo["expires_at"])
        if exp_dt is None or utc_now_dt() >= exp_dt:
            return False, "Ushbu promo kodning 24 soatlik amal qilish muddati tugagan."

        if int(promo["used_count"]) >= int(promo["max_uses"]):
            return False, "Ushbu promo kod limiti tugagan."

        used = conn.execute(
            "SELECT 1 FROM promo_redemptions WHERE code = ? AND uid = ?",
            (code, uid),
        ).fetchone()
        if used:
            return False, "Siz bu promo kodni allaqachon ishlatgansiz."

        amount = int(promo["amount"])
        conn.execute(
            "INSERT INTO promo_redemptions (code, uid, redeemed_at) VALUES (?, ?, ?)",
            (code, uid, fmt_dt(utc_now_dt())),
        )
        conn.execute(
            "UPDATE promo_codes SET used_count = used_count + 1 WHERE code = ?",
            (code,),
        )
        conn.execute(
            "UPDATE users SET balance = balance + ? WHERE uid = ?",
            (amount, uid),
        )
        conn.commit()
        return True, f"Promo kod qabul qilindi! Balansingizga <b>+{amount:,} so'm</b> qo'shildi."
    finally:
        conn.close()


def fetch_stats() -> dict[str, int]:
    now_dt = utc_now_dt()
    now_str = fmt_dt(now_dt)
    d1 = fmt_dt(now_dt - timedelta(days=1))
    d7 = fmt_dt(now_dt - timedelta(days=7))
    d30 = fmt_dt(now_dt - timedelta(days=30))

    conn = db_connect()
    try:
        total = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        new_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE joined_at >= ?", (d1,)
        ).fetchone()["c"]
        active_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE seen_at >= ?", (d1,)
        ).fetchone()["c"]
        active_7d = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE seen_at >= ?", (d7,)
        ).fetchone()["c"]
        active_30d = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE seen_at >= ?", (d30,)
        ).fetchone()["c"]
        refs = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE referral_rewarded = 1"
        ).fetchone()["c"]
        promos = conn.execute(
            "SELECT COUNT(*) AS c FROM promo_codes WHERE expires_at IS NOT NULL AND expires_at > ?",
            (now_str,),
        ).fetchone()["c"]
        active_vip = conn.execute(
            "SELECT COUNT(*) AS c FROM users WHERE vip_until IS NOT NULL AND vip_until > ?",
            (now_str,),
        ).fetchone()["c"]
        return {
            "total": int(total),
            "new_24h": int(new_24h),
            "active_24h": int(active_24h),
            "active_7d": int(active_7d),
            "active_30d": int(active_30d),
            "refs": int(refs),
            "promos": int(promos),
            "active_vip": int(active_vip),
        }
    finally:
        conn.close()


def fetch_recent_users(limit: int = 10) -> list[sqlite3.Row]:
    conn = db_connect()
    try:
        return conn.execute(
            """
            SELECT uid, username, balance, seen_at, clicks
            FROM users
            ORDER BY seen_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()


def fetch_recent_promos(limit: int = 10) -> list[sqlite3.Row]:
    conn = db_connect()
    try:
        return conn.execute(
            """
            SELECT code, amount, used_count, max_uses, expires_at
            FROM promo_codes
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
    finally:
        conn.close()


def fetch_all_uids() -> list[int]:
    conn = db_connect()
    try:
        rows = conn.execute("SELECT uid FROM users").fetchall()
        return [int(r["uid"]) for r in rows]
    finally:
        conn.close()


# --- Klaviaturalar ---
def build_main_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text="✅ VIP KANAL ✅")],
        [KeyboardButton(text="💰 Balans"), KeyboardButton(text="👥 Referal")],
        [KeyboardButton(text="🎟 Promo kod"), KeyboardButton(text="ℹ️ Bot haqida")],
    ]
    if is_admin:
        keyboard.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(
        keyboard=keyboard,
        resize_keyboard=True,
        is_persistent=True,
    )


def build_sub_keyboard() -> InlineKeyboardMarkup:
    slug = REQUIRED_CHANNEL.lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Kanalga o'tish", url=f"https://t.me/{slug}")],
            [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="verify_sub")],
        ]
    )


def build_vip_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 30 000 so'mga obuna olish", callback_data="buy_vip")],
        ]
    )


def build_admin_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🎟 Promo kod yaratish", callback_data="adm:promo_new"),
                InlineKeyboardButton(text="📋 Promo kodlar", callback_data="adm:promo_list"),
            ],
            [
                InlineKeyboardButton(text="📈 Statistika", callback_data="adm:stats"),
                InlineKeyboardButton(text="⚡ Faollik", callback_data="adm:activity"),
            ],
            [
                InlineKeyboardButton(text="👥 Oxirgi userlar", callback_data="adm:recent"),
                InlineKeyboardButton(text="📣 Xabar yuborish", callback_data="adm:broadcast"),
            ],
            [InlineKeyboardButton(text="🧹 Bekor qilish", callback_data="adm:cancel")],
        ]
    )


def build_promo_confirm_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Tasdiqlash", callback_data="adm:promo_confirm"),
                InlineKeyboardButton(text="🔄 Yangi kod", callback_data="adm:promo_regen"),
            ],
            [InlineKeyboardButton(text="❌ Bekor qilish", callback_data="adm:cancel")],
        ]
    )


# --- Yordamchi funksiyalar ---
async def check_channel_member(bot: Bot, uid: int) -> bool:
    if uid in ADMIN_IDS:
        return True
    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=uid)
        return member.status in {
            ChatMemberStatus.CREATOR,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
        }
    except Exception:
        return False


async def deliver_main_ui(msg: Message, is_admin: bool) -> None:
    markup = build_main_keyboard(is_admin=is_admin)
    if BANNER_URL:
        try:
            await msg.answer_photo(photo=BANNER_URL, caption=START_CAPTION, reply_markup=markup)
            return
        except Exception as exc:
            logger.warning("Banner yuborilmadi: %s", exc)
    await msg.answer(START_CAPTION, reply_markup=markup)


async def finalize_verified_user(bot: Bot, msg: Message, uid: int, is_admin: bool) -> None:
    rewarded, referrer_id = grant_referral_if_eligible(uid)
    if rewarded and referrer_id:
        try:
            await bot.send_message(
                referrer_id,
                f"🎉 Yangi referalingiz majburiy obunadan o'tdi! Balansingizga <b>+{REFERRAL_REWARD:,} so'm</b> qo'shildi.",
            )
        except Exception:
            pass
    await deliver_main_ui(msg, is_admin=is_admin)


def resolve_webhook_url() -> str:
    raw = (
        os.getenv("WEBHOOK_BASE_URL")
        or os.getenv("RENDER_EXTERNAL_URL")
        or os.getenv("WEBHOOK_URL")
        or "https://stripchat-bot.onrender.com"
    ).strip().rstrip("/")
    if not raw.startswith("https://"):
        raw = "https://stripchat-bot.onrender.com"
    if raw.endswith(WEBHOOK_PATH):
        return raw
    return f"{raw}{WEBHOOK_PATH}"


# --- Dispatcher ---
dp = Dispatcher(storage=MemoryStorage())


@dp.message(CommandStart())
async def on_start(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    ref_id: int | None = None
    if message.text:
        parts = message.text.split(maxsplit=1)
        if len(parts) == 2 and parts[1].startswith("ref_"):
            raw_id = parts[1].removeprefix("ref_")
            if raw_id.isdigit():
                ref_id = int(raw_id)

    touch_user(user.id, user.full_name, user.username, referrer_id=ref_id)
    is_admin = user.id in ADMIN_IDS

    if not await check_channel_member(message.bot, user.id):
        await message.answer(
            f"Davom etish uchun avval {REQUIRED_CHANNEL} kanaliga obuna bo'ling.\n"
            f"Referal bonusi (<b>{REFERRAL_REWARD:,} so'm</b>) obunadan keyin beriladi.",
            reply_markup=build_sub_keyboard(),
        )
        return

    await finalize_verified_user(message.bot, message, user.id, is_admin=is_admin)


@dp.callback_query(F.data == "verify_sub")
async def on_verify_sub(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user or not callback.message:
        return

    touch_user(user.id, user.full_name, user.username)
    if not await check_channel_member(callback.bot, user.id):
        await callback.answer("Avval kanalga obuna bo'ling!", show_alert=True)
        return

    try:
        await callback.message.delete()
    except Exception:
        pass
    await finalize_verified_user(callback.bot, callback.message, user.id, is_admin=user.id in ADMIN_IDS)
    await callback.answer("Obuna tasdiqlandi!")


@dp.message(F.text == "💰 Balans")
async def on_balance(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    touch_user(user.id, user.full_name, user.username)
    rec = get_user_record(user.id)
    balance = int(rec["balance"]) if rec else 0
    vip_dt = parse_dt(rec["vip_until"]) if rec else None
    now = utc_now_dt()

    if vip_dt and vip_dt > now:
        vip_status = f"Faol (gacha: <code>{fmt_dt(vip_dt)}</code>)"
    else:
        vip_status = "Faol emas"

    await message.answer(
        f"💰 <b>Balans:</b> <b>{balance:,} so'm</b>\n"
        f"💎 <b>1 oylik obuna:</b> <b>{SUB_PRICE:,} so'm</b>\n"
        f"📌 <b>VIP holati:</b> {vip_status}"
    )
