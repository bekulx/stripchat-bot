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
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook/bot").strip()
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH

HOST = os.getenv("HOST", "0.0.0.0").strip()
PORT = int(os.getenv("PORT", "8080"))

BANNER_URL = os.getenv("BANNER_URL", "").strip()
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "@diora_vip").strip()
VIP_INVITE_LINK = "https://t.me/+0e3wz6mwQe1mNjYy"
DB_PATH = os.getenv("DB_PATH", "bot_metrics.db").strip()
WEBHOOK_SECRET_TOKEN = os.getenv("WEBHOOK_SECRET_TOKEN", "").strip() or None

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
    except Exception as exc:
        logger.warning("Majburiy obuna tekshiruvida xato (%s, uid=%s): %s", REQUIRED_CHANNEL, uid, exc)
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
    if not rec:
        await message.answer("Foydalanuvchi ma'lumotlari topilmadi.")
        return

    vip_until = parse_dt(rec["vip_until"])
    vip_text = (
        vip_until.strftime("%d.%m.%Y %H:%M UTC")
        if vip_until and vip_until > utc_now_dt()
        else "Faol emas"
    )
    await message.answer(
        f"💰 <b>Balansingiz:</b> {int(rec['balance']):,} so'm\n"
        f"💎 <b>VIP obuna:</b> {vip_text}",
        reply_markup=build_vip_inline(),
    )


@dp.message(F.text == "👥 Referal")
async def on_referral(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    touch_user(user.id, user.full_name, user.username)
    me = await message.bot.get_me()
    referrals = count_user_referrals(user.id)
    link = f"https://t.me/{me.username}?start=ref_{user.id}"
    await message.answer(
        "👥 <b>Referal dasturi</b>\n\n"
        f"Har bir taklif qilgan do'stingiz majburiy kanalga obuna bo'lgach "
        f"balansingizga <b>{REFERRAL_REWARD:,} so'm</b> qo'shiladi.\n\n"
        f"✅ Mukofotlangan referallar: <b>{referrals}</b>\n\n"
        f"🔗 Sizning referal havolangiz:\n<code>{link}</code>"
    )


@dp.message(F.text == "🎟 Promo kod")
async def on_promo_start(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user:
        return
    touch_user(user.id, user.full_name, user.username)
    await state.set_state(UserFlow.waiting_promo_code)
    await message.answer("5 belgidan iborat promo kodni yuboring. Bekor qilish uchun /cancel yozing.")


@dp.message(UserFlow.waiting_promo_code)
async def on_promo_code(message: Message, state: FSMContext) -> None:
    if not message.from_user or not message.text:
        await message.answer("Promo kod matn ko'rinishida yuborilishi kerak.")
        return
    if message.text.strip().lower() == "/cancel":
        await state.clear()
        await message.answer("Promo kod kiritish bekor qilindi.")
        return

    touch_user(message.from_user.id, message.from_user.full_name, message.from_user.username)
    ok, result = redeem_promo_code(message.from_user.id, message.text)
    await state.clear()
    await message.answer(
        ("✅ " if ok else "❌ ") + result,
        reply_markup=build_main_keyboard(message.from_user.id in ADMIN_IDS),
    )


@dp.message(F.text == "✅ VIP KANAL ✅")
async def on_vip_channel(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    touch_user(user.id, user.full_name, user.username)
    rec = get_user_record(user.id)
    vip_until = parse_dt(rec["vip_until"]) if rec else None
    if vip_until and vip_until > utc_now_dt():
        await message.answer(
            f"💎 VIP obunangiz faol.\nAmal qilish muddati: "
            f"<b>{vip_until.strftime('%d.%m.%Y %H:%M UTC')}</b>\n\n"
            f"🔗 VIP kanal: {VIP_INVITE_LINK}"
        )
    else:
        await message.answer(
            "VIP kanalga kirish uchun 30 kunlik obuna xarid qiling.",
            reply_markup=build_vip_inline(),
        )


@dp.message(F.text == "ℹ️ Bot haqida")
async def on_about(message: Message) -> None:
    await message.answer(
        "<b>VIP & Referal Bot</b>\n\n"
        "• Referal orqali balans yig'ing.\n"
        "• Promo kod orqali balansni to'ldiring.\n"
        "• 30 000 so'm evaziga 30 kunlik VIP obuna oling.\n"
        "• VIP obuna faollashgach, kanal havolasi taqdim etiladi."
    )


@dp.message(Command("cancel"))
async def on_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Amal bekor qilindi.",
        reply_markup=build_main_keyboard(bool(message.from_user and message.from_user.id in ADMIN_IDS)),
    )


@dp.message(F.text == "🛠 Admin panel")
async def on_admin_panel(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await message.answer("🛠 <b>Admin panel</b>", reply_markup=build_admin_inline())


@dp.callback_query(F.data == "buy_vip")
async def on_buy_vip(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user:
        await callback.answer()
        return

    touch_user(user.id, user.full_name, user.username)
    if not await check_channel_member(callback.bot, user.id):
        await callback.answer("Avval majburiy kanalga obuna bo'ling.", show_alert=True)
        if callback.message:
            await callback.message.answer(
                f"Obunani tekshirish uchun {REQUIRED_CHANNEL} kanaliga a'zo bo'ling.",
                reply_markup=build_sub_keyboard(),
            )
        return

    ok, result, vip_until = buy_subscription_with_balance(user.id)
    if not ok:
        await callback.answer("Balans yetarli emas.", show_alert=True)
        if callback.message:
            await callback.message.answer(result)
        return

    await callback.answer("VIP obuna faollashtirildi!")
    if callback.message:
        await callback.message.answer(
            f"🎉 {result}\n"
            f"Amal qilish muddati: <b>{vip_until}</b>\n\n"
            f"🔗 VIP kanal: {VIP_INVITE_LINK}"
        )


def is_admin_callback(callback: CallbackQuery) -> bool:
    return bool(callback.from_user and callback.from_user.id in ADMIN_IDS)


@dp.callback_query(F.data.startswith("adm:"))
async def on_admin_callback(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin_callback(callback):
        await callback.answer("Ruxsat yo'q.", show_alert=True)
        return

    action = (callback.data or "").split(":", 1)[1]
    await callback.answer()

    if action == "cancel":
        await state.clear()
        if callback.message:
            await callback.message.answer("Amal bekor qilindi.")
        return

    if action == "promo_new":
        await state.clear()
        await state.set_state(AdminFlow.waiting_promo_amount)
        if callback.message:
            await callback.message.answer("Promo kod summasini so'mda kiriting (masalan: 5000).")
        return

    if action == "promo_confirm":
        data = await state.get_data()
        if not all(k in data for k in ("promo_amount", "promo_uses", "promo_code")):
            if callback.message:
                await callback.message.answer("Tasdiqlash uchun tayyor promo kod topilmadi.")
            return
        ok, expires = create_promo_in_db(
            str(data["promo_code"]),
            int(data["promo_amount"]),
            int(data["promo_uses"]),
            callback.from_user.id,
        )
        await state.clear()
        if callback.message:
            if ok:
                await callback.message.answer(
                    f"✅ Promo kod yaratildi: <code>{data['promo_code']}</code>\\n"
                    f"Amal qilish muddati: <b>{expires} UTC</b>"
                )
            else:
                await callback.message.answer("Bu promo kod allaqachon mavjud. Yangi kod yarating.")
        return

    if action == "promo_regen":
        data = await state.get_data()
        if not all(k in data for k in ("promo_amount", "promo_uses")):
            if callback.message:
                await callback.message.answer("Avval promo kod yaratish jarayonini boshlang.")
            return
        code = generate_promo_code()
        await state.update_data(promo_code=code)
        if callback.message:
            await callback.message.answer(
                f"🎟 <b>Yangi promo kod</b>\\n\\n"
                f"Kod: <code>{code}</code>\\n"
                f"Qiymati: <b>{int(data['promo_amount']):,} so'm</b>\\n"
                f"Ishlatish limiti: <b>{int(data['promo_uses'])}</b>\\n"
                f"Amal qilish muddati: <b>{PROMO_TTL_HOURS} soat</b>",
                reply_markup=build_promo_confirm_inline(),
            )
        return

    if action == "promo_list":
        rows = fetch_recent_promos(15)
        if not callback.message:
            return
        if not rows:
            await callback.message.answer("Hozircha promo kodlar mavjud emas.")
            return
        lines = ["🎟 <b>Oxirgi promo kodlar</b>"]
        for row in rows:
            exp = row["expires_at"] or "Noma'lum"
            lines.append(
                f"<code>{row['code']}</code> — {int(row['amount']):,} so'm; "
                f"ishlatilgan: {row['used_count']}/{row['max_uses']}; tugash: {exp}"
            )
        await callback.message.answer("\n".join(lines))
        return

    if action in {"stats", "activity"}:
        stats = fetch_stats()
        if action == "stats":
            text = (
                "📈 <b>Bot statistikasi</b>\n\n"
                f"Jami foydalanuvchilar: <b>{stats['total']}</b>\n"
                f"So'nggi 24 soatda yangi: <b>{stats['new_24h']}</b>\n"
                f"Faol 24 soat: <b>{stats['active_24h']}</b>\n"
                f"Faol 7 kun: <b>{stats['active_7d']}</b>\n"
                f"Faol 30 kun: <b>{stats['active_30d']}</b>\n"
                f"Mukofotlangan referallar: <b>{stats['refs']}</b>\n"
                f"Faol promo kodlar: <b>{stats['promos']}</b>\n"
                f"Faol VIP obunalar: <b>{stats['active_vip']}</b>"
            )
        else:
            text = (
                "⚡ <b>Faollik</b>\n\n"
                f"24 soat ichida: <b>{stats['active_24h']}</b>\n"
                f"7 kun ichida: <b>{stats['active_7d']}</b>\n"
                f"30 kun ichida: <b>{stats['active_30d']}</b>"
            )
        if callback.message:
            await callback.message.answer(text)
        return

    if action == "recent":
        rows = fetch_recent_users(15)
        if not callback.message:
            return
        if not rows:
            await callback.message.answer("Hozircha foydalanuvchilar yo'q.")
            return
        lines = ["👥 <b>Oxirgi foydalanuvchilar</b>"]
        for row in rows:
            username = f"@{row['username']}" if row["username"] else "username yo'q"
            lines.append(
                f"ID: <code>{row['uid']}</code> | {username} | "
                f"Balans: {int(row['balance']):,} | Bosishlar: {row['clicks']}"
            )
        await callback.message.answer("\n".join(lines))
        return

    if action == "broadcast":
        await state.set_state(AdminFlow.waiting_broadcast)
        if callback.message:
            await callback.message.answer(
                "Barcha foydalanuvchilarga yuboriladigan xabarni jo'nating. "
                "Bekor qilish uchun /cancel yozing."
            )


@dp.message(AdminFlow.waiting_promo_amount)
async def admin_promo_amount(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    try:
        amount = int((message.text or "").replace(" ", "").replace(",", ""))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Musbat butun son kiriting. Masalan: 5000")
        return
    await state.update_data(promo_amount=amount)
    await state.set_state(AdminFlow.waiting_promo_uses)
    await message.answer("Promo kod necha marta ishlatilishi mumkin? (masalan: 10)")


@dp.message(AdminFlow.waiting_promo_uses)
async def admin_promo_uses(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    try:
        uses = int((message.text or "").strip())
        if uses <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Musbat butun son kiriting. Masalan: 10")
        return

    data = await state.get_data()
    code = generate_promo_code()
    await state.update_data(promo_uses=uses, promo_code=code)
    await state.set_state(AdminFlow.waiting_promo_uses)
    await message.answer(
        f"🎟 <b>Promo kod tayyor</b>\n\n"
        f"Kod: <code>{code}</code>\n"
        f"Qiymati: <b>{int(data['promo_amount']):,} so'm</b>\n"
        f"Ishlatish limiti: <b>{uses}</b>\n"
        f"Amal qilish muddati: <b>{PROMO_TTL_HOURS} soat</b>\n\n"
        "Saqlash uchun /promo_confirm, bekor qilish uchun /cancel yuboring."
    )


@dp.message(Command("promo_confirm"))
async def admin_promo_confirm_command(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    data = await state.get_data()
    if not all(k in data for k in ("promo_amount", "promo_uses", "promo_code")):
        await message.answer("Tasdiqlash uchun tayyor promo kod yo'q.")
        return
    ok, expires = create_promo_in_db(
        str(data["promo_code"]), int(data["promo_amount"]), int(data["promo_uses"]), message.from_user.id
    )
    await state.clear()
    if ok:
        await message.answer(
            f"✅ Promo kod yaratildi: <code>{data['promo_code']}</code>\n"
            f"Amal qilish muddati: <b>{expires} UTC</b>"
        )
    else:
        await message.answer("Bu kod allaqachon mavjud. Qayta urinib ko'ring.")


@dp.message(AdminFlow.waiting_broadcast)
async def admin_broadcast(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        await state.clear()
        return
    if message.text and message.text.strip().lower() == "/cancel":
        await state.clear()
        await message.answer("Xabar tarqatish bekor qilindi.")
        return

    await state.clear()
    uids = fetch_all_uids()
    sent = 0
    failed = 0
    status = await message.answer(f"📣 Xabar yuborish boshlandi. Jami: {len(uids)}")
    for uid in uids:
        try:
            await message.copy_to(chat_id=uid)
            sent += 1
        except Exception as exc:
            failed += 1
            logger.info("Broadcast failed for uid=%s: %s", uid, exc)
        await asyncio.sleep(0.05)

    await status.edit_text(
        f"📣 <b>Xabar tarqatish yakunlandi</b>\n"
        f"Yuborildi: <b>{sent}</b>\n"
        f"Yuborilmadi: <b>{failed}</b>"
    )


async def on_startup(app: web.Application) -> None:
    bot: Bot = app["bot"]
    webhook_url = resolve_webhook_url()
    if os.getenv("WEBHOOK_BASE_URL") or os.getenv("RENDER_EXTERNAL_URL") or os.getenv("WEBHOOK_URL"):
        pass
    else:
        raise RuntimeError(
            "WEBHOOK_BASE_URL yoki RENDER_EXTERNAL_URL Environment Variable sozlanmagan."
        )

    if WEBHOOK_SECRET_TOKEN:
        await bot.set_webhook(
            url=webhook_url,
            drop_pending_updates=True,
            secret_token=WEBHOOK_SECRET_TOKEN,
        )
    else:
        await bot.set_webhook(url=webhook_url, drop_pending_updates=True)
    logger.info("Webhook o'rnatildi: %s", webhook_url)


async def on_shutdown(app: web.Application) -> None:
    bot: Bot = app["bot"]
    await bot.session.close()
    logger.info("Bot sessiyasi yopildi.")


async def health_check(request: web.Request) -> web.Response:
    return web.Response(text="Bot is running", status=200)


def main() -> None:
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN Environment Variable topilmadi.")

    setup_storage()
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    app = web.Application()
    app["bot"] = bot
    app.router.add_get("/", health_check)

    request_handler_kwargs = {"dispatcher": dp, "bot": bot}
    if WEBHOOK_SECRET_TOKEN:
        request_handler_kwargs["secret_token"] = WEBHOOK_SECRET_TOKEN

    SimpleRequestHandler(**request_handler_kwargs).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)
    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)

    logger.info("Bot server ishga tushmoqda: %s:%s", HOST, PORT)
    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
