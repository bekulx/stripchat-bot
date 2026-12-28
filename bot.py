import asyncio
import html
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, LabeledPrice, PreCheckoutQuery,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# ---------------- Configuration ----------------
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
# Supports either the new ADMIN_ID variable or legacy ADMIN_IDS (first ID only).
_admin_value = os.getenv("ADMIN_ID", "").strip()
if not _admin_value:
    _admin_value = os.getenv("ADMIN_IDS", "").split(",")[0].strip()
ADMIN_ID = int(_admin_value) if _admin_value.isdigit() else 0
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "@diora_vip").strip()
VIP_CHANNEL_ID = os.getenv("VIP_CHANNEL_ID", "").strip()
DB_PATH = os.getenv("DB_PATH", "simple_vip_bot.sqlite3")
VIP_PRICE_UZS = 60000
REFERRAL_REWARD_UZS = 2000
DAILY_BONUS_UZS = 1000
STARS_INVITE_URL = "https://t.me/+bE3wJOIiVc1jZDM6"
UZS_VIP_INVITE_URL = "https://t.me/+0e3wz6mwQe1mNjYy"
TZ = timezone(timedelta(hours=5))
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook").strip() or "/webhook"
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH
WEBHOOK_BASE = (
    os.getenv("WEBHOOK_URL", "").strip().rstrip("/")
    or os.getenv("RENDER_EXTERNAL_URL", "").strip().rstrip("/")
)
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET_TOKEN", "").strip() or None
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "10000"))

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("simple-vip-bot")


def now():
    return datetime.now(TZ)


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            referrer_id INTEGER,
            balance INTEGER NOT NULL DEFAULT 0,
            joined_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS referrals(
            referred_id INTEGER PRIMARY KEY,
            referrer_id INTEGER NOT NULL,
            rewarded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS daily_bonus_claims(
            user_id INTEGER PRIMARY KEY,
            claimed_date TEXT NOT NULL
        );
        """)


def main_keyboard(user_id=None):
    rows = [
        [KeyboardButton(text="✅ VIP KANAL ✅")],
        [KeyboardButton(text="🔗 Referal havola"), KeyboardButton(text="💰 Mening balansim")],
        [KeyboardButton(text="📊 Statistika"), KeyboardButton(text="🎁 Kunlik bonus olish")],
    ]
    if user_id == ADMIN_ID and ADMIN_ID != 0:
        rows.append([KeyboardButton(text="🛠 ADMIN PANEL")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def subscription_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 @diora_vip kanaliga obuna bo‘lish",
                              url="https://t.me/diora_vip")],
        [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="check_subscription")],
    ])


def user_row(user_id):
    with db() as c:
        return c.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if not REQUIRED_CHANNEL:
        return True
    try:
        member = await bot.get_chat_member(REQUIRED_CHANNEL, user_id)
        return member.status in ("member", "administrator", "creator")
    except Exception:
        log.exception("Subscription check failed for user %s", user_id)
        return False


async def require_subscription(message: Message, bot: Bot) -> bool:
    if await is_subscribed(bot, message.from_user.id):
        return True
    await message.answer(
        "Botdan foydalanish uchun avval @diora_vip kanaliga obuna bo‘ling.",
        reply_markup=subscription_keyboard(),
    )
    return False


async def add_user(message: Message, referrer_id=None):
    uid = message.from_user.id
    with db() as c:
        existing = c.execute("SELECT user_id FROM users WHERE user_id=?", (uid,)).fetchone()
        if existing:
            c.execute("UPDATE users SET username=?, full_name=? WHERE user_id=?",
                      (message.from_user.username, message.from_user.full_name, uid))
            return False
        if referrer_id == uid or not referrer_id:
            referrer_id = None
        if referrer_id and not c.execute(
            "SELECT user_id FROM users WHERE user_id=?", (referrer_id,)
        ).fetchone():
            referrer_id = None
        c.execute(
            "INSERT INTO users(user_id,username,full_name,referrer_id,joined_at) VALUES(?,?,?,?,?)",
            (uid, message.from_user.username, message.from_user.full_name,
             referrer_id, now().isoformat()),
        )
    return True


async def reward_referral(bot: Bot, referred_id: int):
    """Pay both users once, only after the referred user joins the required channel."""
    with db() as c:
        u = c.execute("SELECT referrer_id FROM users WHERE user_id=?", (referred_id,)).fetchone()
        if not u or not u["referrer_id"]:
            return
        referrer_id = u["referrer_id"]
        if c.execute("SELECT 1 FROM referrals WHERE referred_id=?", (referred_id,)).fetchone():
            return
        if not c.execute("SELECT 1 FROM users WHERE user_id=?", (referrer_id,)).fetchone():
            return
        c.execute("INSERT INTO referrals(referred_id,referrer_id,rewarded_at) VALUES(?,?,?)",
                  (referred_id, referrer_id, now().isoformat()))
        for uid in (referred_id, referrer_id):
            c.execute("UPDATE users SET balance=balance+? WHERE user_id=?",
                      (REFERRAL_REWARD_UZS, uid))
            c.execute(
                "INSERT INTO transactions(user_id,amount,reason,created_at) VALUES(?,?,?,?)",
                (uid, REFERRAL_REWARD_UZS, "Referal bonusi", now().isoformat()),
            )
    for uid in (referred_id, referrer_id):
        try:
            await bot.send_message(uid, "🎉 Referal bonusi: balansingizga +2 000 so‘m qo‘shildi!")
        except Exception:
            log.info("Referral notification failed for %s", uid)


async def start(message: Message, bot: Bot):
    referrer_id = None
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].startswith("ref_"):
        try:
            referrer_id = int(parts[1][4:])
        except ValueError:
            referrer_id = None
    is_new_user = await add_user(message, referrer_id)

    # Notify the administrator only when a user is inserted for the first time.
    if is_new_user and ADMIN_ID:
        user = message.from_user
        full_name = html.escape(user.full_name or "Noma'lum")
        username = f"@{html.escape(user.username)}" if user.username else "Mavjud emas"
        joined_at = now().strftime("%d.%m.%Y %H:%M:%S")
        try:
            await bot.send_message(
                ADMIN_ID,
                "🆕 <b>Yangi foydalanuvchi!</b>\n\n"
                f"👤 Ism: {full_name}\n"
                f"🆔 ID: <code>{user.id}</code>\n"
                f"🔗 Username: {username}\n"
                f"📅 Sana: {joined_at}"
            )
        except Exception:
            log.exception("New-user admin notification failed for user %s", user.id)

    if not await require_subscription(message, bot):
        return
    await reward_referral(bot, message.from_user.id)
    await message.answer(
        "Assalomu alaykum! VIP kanalga kirish yoki referal orqali balans yig‘ishni tanlang.",
        reply_markup=main_keyboard(message.from_user.id),
    )


async def check_subscription_callback(call: CallbackQuery, bot: Bot):
    if await is_subscribed(bot, call.from_user.id):
        await reward_referral(bot, call.from_user.id)
        await call.message.answer("✅ Obuna tasdiqlandi. Botdan foydalanishingiz mumkin.",
                                  reply_markup=main_keyboard(call.from_user.id))
        await call.answer("Tasdiqlandi")
    else:
        await call.answer("Avval @diora_vip kanaliga obuna bo‘ling.", show_alert=True)


async def vip_menu(message: Message, bot: Bot):
    if not await require_subscription(message, bot):
        return
    row = user_row(message.from_user.id)
    balance = row["balance"] if row else 0
    text = (
        "✅ <b>VIP KANAL</b>\n\n"
        "1️⃣ <b>Telegram Stars</b>\n"
        "Narxi: 399 Stars. Tayyor to‘lovli taklif havolasi orqali kirasiz.\n\n"
        "2️⃣ <b>Referal balansi</b>\n"
        f"Narxi: {VIP_PRICE_UZS:,} so‘m.\n"
        f"Balansingiz: {balance:,} so‘m."
    )
    buttons = [
        [InlineKeyboardButton(text="⭐ 399 Stars orqali kirish", url=STARS_INVITE_URL)],
    ]
    if balance >= VIP_PRICE_UZS:
        buttons.append([InlineKeyboardButton(text="💰 60 000 so‘mga VIP olish",
                                             callback_data="buy_vip_balance")])
    else:
        buttons.append([InlineKeyboardButton(
            text=f"🔒 Yana {VIP_PRICE_UZS - balance:,} so‘m yig‘ish kerak",
            callback_data="balance_short",
        )])
    await message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


async def buy_vip_balance(call: CallbackQuery, bot: Bot):
    if not await is_subscribed(bot, call.from_user.id):
        await call.answer("Avval @diora_vip kanaliga obuna bo‘ling.", show_alert=True)
        return
    if not VIP_CHANNEL_ID:
        await call.answer("VIP_CHANNEL_ID sozlanmagan. Admin bilan bog‘laning.", show_alert=True)
        return
    try:
        invite = await bot.create_chat_invite_link(
            chat_id=VIP_CHANNEL_ID,
            member_limit=1,
            expire_date=int((now() + timedelta(hours=1)).timestamp()),
        )
    except Exception:
        log.exception("Could not create VIP invite")
        await call.answer("VIP havolasini yaratib bo‘lmadi. Admin bilan bog‘laning.", show_alert=True)
        return

    with db() as c:
        row = c.execute("SELECT balance FROM users WHERE user_id=?", (call.from_user.id,)).fetchone()
        if not row or row["balance"] < VIP_PRICE_UZS:
            await call.answer("Balans yetarli emas.", show_alert=True)
            return
        c.execute("UPDATE users SET balance=balance-? WHERE user_id=?",
                  (VIP_PRICE_UZS, call.from_user.id))
        c.execute("INSERT INTO transactions(user_id,amount,reason,created_at) VALUES(?,?,?,?)",
                  (call.from_user.id, -VIP_PRICE_UZS, "VIP kanal xaridi", now().isoformat()))
    await call.message.answer(
        "✅ To‘lov muvaffaqiyatli! VIP kanalga kirish havolangiz (1 marta ishlaydi):\n"
        f"{invite.invite_link}"
    )
    await call.answer("VIP faollashtirildi")


async def balance(message: Message, bot: Bot):
    if not await require_subscription(message, bot):
        return
    row = user_row(message.from_user.id)
    amount = row["balance"] if row else 0
    await message.answer(f"💰 Balansingiz: <b>{amount:,} so‘m</b>")


async def referral_link(message: Message, bot: Bot):
    if not await require_subscription(message, bot):
        return
    me = await bot.get_me()
    await message.answer(
        "🔗 Sizning referal havolangiz:\n"
        f"https://t.me/{me.username}?start=ref_{message.from_user.id}\n\n"
        "Do‘stingiz havola orqali kirib, @diora_vip kanaliga obuna bo‘lsa, "
        "ikkalangizga ham 2 000 so‘mdan beriladi."
    )


async def statistics(message: Message, bot: Bot):
    if not await require_subscription(message, bot):
        return
    with db() as c:
        users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
        referrals = c.execute("SELECT COUNT(*) n FROM referrals").fetchone()["n"]
        distributed = c.execute(
            "SELECT COALESCE(SUM(amount),0) n FROM transactions WHERE amount>0"
        ).fetchone()["n"]
    await message.answer(
        "📊 <b>Umumiy statistika</b>\n"
        f"👥 Foydalanuvchilar: {users:,}\n"
        f"🔗 Tasdiqlangan referallar: {referrals:,}\n"
        f"🎁 Tarqatilgan bonuslar: {distributed:,} so‘m"
    )


async def daily_bonus(message: Message, bot: Bot):
    if not await require_subscription(message, bot):
        return

    uid = message.from_user.id
    today = now().date().isoformat()

    # BEGIN IMMEDIATE prevents two simultaneous taps from paying twice.
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        claim = c.execute(
            "SELECT claimed_date FROM daily_bonus_claims WHERE user_id=?",
            (uid,),
        ).fetchone()

        if claim and claim["claimed_date"] == today:
            row = c.execute(
                "SELECT balance FROM users WHERE user_id=?", (uid,)
            ).fetchone()
            balance_amount = row["balance"] if row else 0
            already_claimed = True
        else:
            c.execute(
                """INSERT INTO daily_bonus_claims(user_id, claimed_date)
                   VALUES(?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET claimed_date=excluded.claimed_date""",
                (uid, today),
            )
            c.execute(
                "UPDATE users SET balance=balance+? WHERE user_id=?",
                (DAILY_BONUS_UZS, uid),
            )
            c.execute(
                """INSERT INTO transactions(user_id,amount,reason,created_at)
                   VALUES(?,?,?,?)""",
                (uid, DAILY_BONUS_UZS, "Kunlik bonus", now().isoformat()),
            )
            row = c.execute(
                "SELECT balance FROM users WHERE user_id=?", (uid,)
            ).fetchone()
            balance_amount = row["balance"] if row else 0
            already_claimed = False

    if already_claimed:
        await message.answer(
            "🎁 Bugungi kunlik bonusni olib bo‘lgansiz. "
            "Ertaga yana 1 000 so‘m olishingiz mumkin.\\n"
            f"💰 Balansingiz: {balance_amount:,} so‘m"
        )
    else:
        await message.answer(
            "🎉 Kunlik bonus muvaffaqiyatli olindi: +1 000 so‘m!\\n"
            f"💰 Yangi balans: {balance_amount:,} so‘m"
        )


async def admin_panel(message: Message):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📢 Reklama yuborish", callback_data="admin_broadcast")],
        [InlineKeyboardButton(text="📊 Umumiy statistika", callback_data="admin_stats")],
    ])
    await message.answer("🛠 <b>Admin panel</b>", reply_markup=kb)


async def admin_callback(call: CallbackQuery):
    if call.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        await call.answer("Ruxsat yo‘q.", show_alert=True)
        return
    if call.data == "admin_stats":
        with db() as c:
            users = c.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            referrals = c.execute("SELECT COUNT(*) n FROM referrals").fetchone()["n"]
            balance_sum = c.execute("SELECT COALESCE(SUM(balance),0) n FROM users").fetchone()["n"]
        await call.message.answer(
            "📊 <b>Admin statistikasi</b>\n"
            f"Foydalanuvchilar: {users:,}\n"
            f"Tasdiqlangan referallar: {referrals:,}\n"
            f"Foydalanuvchilar balanslari jami: {balance_sum:,} so‘m"
        )
        await call.answer()
    elif call.data == "admin_broadcast":
        with db() as c:
            c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('broadcast_mode',?)",
                      (str(call.from_user.id),))
        await call.message.answer("Reklama matnini yuboring. Bekor qilish: /cancel")
        await call.answer()


async def admin_message(message: Message, bot: Bot):
    if message.from_user.id != ADMIN_ID or ADMIN_ID == 0:
        return
    if message.text == "/cancel":
        with db() as c:
            c.execute("DELETE FROM settings WHERE key='broadcast_mode'")
        await message.answer("Bekor qilindi.")
        return
    with db() as c:
        mode = c.execute("SELECT value FROM settings WHERE key='broadcast_mode'").fetchone()
    if not mode:
        return
    with db() as c:
        recipients = [r["user_id"] for r in c.execute("SELECT user_id FROM users").fetchall()]
        c.execute("DELETE FROM settings WHERE key='broadcast_mode'")
    sent = failed = 0
    for uid in recipients:
        try:
            await bot.copy_message(uid, message.chat.id, message.message_id)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.04)
    await message.answer(f"📢 Reklama yakunlandi.\nYuborildi: {sent}\nYuborilmadi: {failed}")


async def cancel_command(message: Message):
    with db() as c:
        c.execute("DELETE FROM settings WHERE key='broadcast_mode'")
    await message.answer("Bekor qilindi.")



def normalize_button_text(value: str) -> str:
    """Normalize Telegram reply-keyboard text, ignoring emoji/punctuation differences."""
    import unicodedata
    # U+2139 (ℹ) is classified as a letter and NFKC converts it to "i".
    # Strip non-alphanumeric symbols before normalizing menu button labels.
    value = (value or "").replace("\u2139", "")
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(ch for ch in value if ch.isalnum())


async def handle_text_message(message: Message, bot: Bot):
    """Central router for all reply-keyboard text messages."""
    raw = message.text or ""
    key = normalize_button_text(raw)
    uid = message.from_user.id
    log.info("Incoming text: user_id=%s text=%r normalized=%r", uid, raw, key)

    try:
        # Admin broadcast mode must receive any message (including media).
        if uid == ADMIN_ID and ADMIN_ID:
            with db() as c:
                mode = c.execute(
                    "SELECT value FROM settings WHERE key='broadcast_mode'"
                ).fetchone()
            if key == "cancel":
                with db() as c:
                    c.execute("DELETE FROM settings WHERE key='broadcast_mode'")
                await message.answer("Bekor qilindi.")
                return
            if mode:
                await admin_message(message, bot)
                return

        routes = {
            "vipkanal": lambda: vip_menu(message, bot),
            "referalhavola": lambda: referral_link(message, bot),
            "meningbalansim": lambda: balance(message, bot),
            "statistika": lambda: statistics(message, bot),
            "kunlikbonusolish": lambda: daily_bonus(message, bot),
            "adminpanel": lambda: admin_panel(message),
        }
        if key in routes:
            if key == "adminpanel" and (uid != ADMIN_ID or not ADMIN_ID):
                await message.answer("Bu bo‘lim faqat admin uchun.")
                return
            await routes[key]()
            return
        if key == "admin" and uid == ADMIN_ID and ADMIN_ID:
            await admin_panel(message)
            return
        if raw.startswith("/"):
            return
        await message.answer("Menyudagi tugmalardan foydalaning.")
    except Exception:
        log.exception("Button handler failed: user_id=%s text=%r", uid, raw)
        await message.answer("Xatolik yuz berdi. Iltimos, birozdan keyin qayta urinib ko‘ring.")

def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN environment variable kiritilmagan")
    if not WEBHOOK_BASE:
        raise RuntimeError("WEBHOOK_URL yoki RENDER_EXTERNAL_URL sozlanmagan")
    init_db()
    log.info("Admin configured: %s", bool(ADMIN_ID))
    if ADMIN_ID:
        log.info("Admin Telegram ID loaded: %s", ADMIN_ID)
    else:
        log.warning("ADMIN_ID/ADMIN_IDS is empty or invalid; admin panel will be hidden")
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()

    # IMPORTANT: aiogram handlers must be async callables. A synchronous lambda
    # returning a coroutine is NOT awaited by aiogram, which made every menu
    # button appear completely unresponsive while /start continued to work.
    async def on_check_subscription(call: CallbackQuery):
        await check_subscription_callback(call, bot)

    async def on_buy_vip_balance(call: CallbackQuery):
        await buy_vip_balance(call, bot)

    async def on_balance_short(call: CallbackQuery):
        await call.answer("Balans yetarli emas. Referal havolangizni ulashing.")

    async def on_text_message(message: Message):
        await handle_text_message(message, bot)

    dp.message.register(start, CommandStart())
    dp.callback_query.register(on_check_subscription, F.data == "check_subscription")
    dp.callback_query.register(on_buy_vip_balance, F.data == "buy_vip_balance")
    dp.callback_query.register(on_balance_short, F.data == "balance_short")
    dp.callback_query.register(admin_callback, F.data.in_({"admin_stats", "admin_broadcast"}))

    # One central router handles all reply-keyboard text and broadcast media.
    dp.message.register(on_text_message, F.text | F.photo | F.video | F.document)

    app = web.Application()

    async def health(_request):
        return web.Response(text="Bot is running", status=200)

    app.router.add_get("/", health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET).register(
        app, path=WEBHOOK_PATH
    )
    setup_application(app, dp, bot=bot)

    async def on_startup():
        url = WEBHOOK_BASE if WEBHOOK_BASE.endswith(WEBHOOK_PATH) else WEBHOOK_BASE + WEBHOOK_PATH
        await bot.set_webhook(url=url, secret_token=WEBHOOK_SECRET, drop_pending_updates=False)
        log.info("Webhook configured: %s", url)

    dp.startup.register(on_startup)
    async def on_shutdown():
        await bot.session.close()

    dp.shutdown.register(on_shutdown)
    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
