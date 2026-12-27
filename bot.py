import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timezone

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
logger = logging.getLogger("stripchat_bot")

# --- Konfiguratsiya ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "9086282120:AAE4RwKPbRPibSFMEWJ2nZhEUC4qZt3vgyY").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN environment o'zgaruvchisi topilmadi.")

WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook/stripchat").strip()
if not WEBHOOK_PATH.startswith("/"):
    WEBHOOK_PATH = "/" + WEBHOOK_PATH

HOST = os.getenv("HOST", "0.0.0.0").strip()
PORT = int(os.getenv("PORT", "8080"))

BANNER_URL = os.getenv("BANNER_URL", "").strip()
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "@diora_vip").strip()
SITE_URL = "https://stripchat.global/"
DEMO_URL = "https://stripchat.global/"
BUY_URL = os.getenv("BUY_URL", "https://t.me/+bE3wJOIiVc1jZDM6").strip()
DB_PATH = os.getenv("DB_PATH", "bot_metrics.db").strip()

ADMIN_IDS = {8250878878}

START_CAPTION = (
    "<b>STRIPCHAT 🍒</b>\n"
    "Jonli efirlar, interaktiv chat va 18+ hamjamiyat.\n\n"
    "Kerakli bo'limni pastdagi tugmalar orqali tanlang."
)

VIP_OFFER = (
    "🌸 Ширинларим, 18+ VIP каналимга кириш очилди. 🔓\n\n"
    "Аввал биринчи ойни 399 ⭐ га улайсиз, кейинги ойларда эса эркалабгина "
    "199 ⭐ тўлайсиз (ярим нархидадек 🥰).\n\n"
    "Ичкарида ҳаммаси жуда шахсий ва қайноқ... 🔥 Кириш учун ёзинг 💋"
)


class BroadcastFlow(StatesGroup):
    waiting_payload = State()


# --- Ma'lumotlar bazasi ---
def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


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
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS members (
                uid INTEGER PRIMARY KEY,
                full_name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                joined_at TEXT NOT NULL,
                seen_at TEXT NOT NULL,
                clicks INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def touch_member(uid: int, full_name: str, username: str | None) -> tuple[bool, int]:
    now = utc_now()
    uname = (username or "").lstrip("@")
    conn = db_connect()
    try:
        row = conn.execute("SELECT uid FROM members WHERE uid = ?", (uid,)).fetchone()
        is_new = row is None
        if is_new:
            conn.execute(
                """
                INSERT INTO members (uid, full_name, username, joined_at, seen_at, clicks)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (uid, full_name, uname, now, now),
            )
        else:
            conn.execute(
                """
                UPDATE members
                SET full_name = ?, username = ?, seen_at = ?, clicks = clicks + 1
                WHERE uid = ?
                """,
                (full_name, uname, now, uid),
            )
        total = conn.execute("SELECT COUNT(*) AS c FROM members").fetchone()["c"]
        conn.commit()
        return is_new, int(total)
    finally:
        conn.close()


def fetch_audience_stats() -> dict[str, int]:
    conn = db_connect()
    try:
        total = conn.execute("SELECT COUNT(*) AS c FROM members").fetchone()["c"]
        new_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM members WHERE joined_at >= datetime('now', '-1 day')"
        ).fetchone()["c"]
        active_24h = conn.execute(
            "SELECT COUNT(*) AS c FROM members WHERE seen_at >= datetime('now', '-1 day')"
        ).fetchone()["c"]
        active_7d = conn.execute(
            "SELECT COUNT(*) AS c FROM members WHERE seen_at >= datetime('now', '-7 days')"
        ).fetchone()["c"]
        active_30d = conn.execute(
            "SELECT COUNT(*) AS c FROM members WHERE seen_at >= datetime('now', '-30 days')"
        ).fetchone()["c"]
        return {
            "total": int(total),
            "new_24h": int(new_24h),
            "active_24h": int(active_24h),
            "active_7d": int(active_7d),
            "active_30d": int(active_30d),
        }
    finally:
        conn.close()


def fetch_recent_members(limit: int = 10) -> list[sqlite3.Row]:
    conn = db_connect()
    try:
        return conn.execute(
            "SELECT uid, full_name, username, seen_at, clicks FROM members ORDER BY seen_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        conn.close()


def fetch_all_uids() -> list[int]:
    conn = db_connect()
    try:
        rows = conn.execute("SELECT uid FROM members").fetchall()
        return [int(r["uid"]) for r in rows]
    finally:
        conn.close()


# --- Tugmalar (Reply & Inline) ---
def build_main_keyboard(is_admin: bool) -> ReplyKeyboardMarkup:
    keyboard = [
        [KeyboardButton(text="✅ VIP KANAL ✅")],
        [KeyboardButton(text="🌐 Stripchat sayti"), KeyboardButton(text="🔥 Demo / Live")],
        [KeyboardButton(text="ℹ️ Bot haqida")],
    ]
    if is_admin:
        keyboard.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)


def build_sub_keyboard() -> InlineKeyboardMarkup:
    slug = REQUIRED_CHANNEL.lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Kanalga kirish", url=f"https://t.me/{slug}")],
            [InlineKeyboardButton(text="✅ Obunani tekshirish", callback_data="verify_sub")],
        ]
    )


def build_vip_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 VIP ulash", url=BUY_URL)],
            [InlineKeyboardButton(text="🌐 Rasmiy sayt", url=SITE_URL)],
        ]
    )


def build_admin_inline() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📈 Faol & Yangi", callback_data="adm:stats"),
                InlineKeyboardButton(text="👥 Oxirgi userlar", callback_data="adm:recent"),
            ],
            [
                InlineKeyboardButton(text="📣 Reklama (Matn/Media)", callback_data="adm:promo"),
                InlineKeyboardButton(text="🔗 Webhook info", callback_data="adm:hook"),
            ],
            [InlineKeyboardButton(text="🧹 FSM bekor qilish", callback_data="adm:cancel")],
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


async def alert_admins_new_member(bot: Bot, msg: Message, total_users: int) -> None:
    user = msg.from_user
    if not user:
        return
    handle = f"@{user.username}" if user.username else "yo'q"
    text = (
        "🆕 <b>Yangi foydalanuvchi qo'shildi</b>\n"
        f"• Ism: {user.full_name}\n"
        f"• Username: {handle}\n"
        f"• ID: <code>{user.id}</code>\n"
        f"• Jami baza: <b>{total_users}</b>"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text)
        except Exception as exc:
            logger.warning("Admin xabari yuborilmadi (%s): %s", admin_id, exc)


async def deliver_start_ui(msg: Message, is_admin: bool) -> None:
    markup = build_main_keyboard(is_admin=is_admin)
    if BANNER_URL:
        try:
            await msg.answer_photo(photo=BANNER_URL, caption=START_CAPTION, reply_markup=markup)
            return
        except Exception as exc:
            logger.warning("Banner yuborilmadi: %s", exc)
    await msg.answer(START_CAPTION, reply_markup=markup)


def format_stats_report() -> str:
    s = fetch_audience_stats()
    return (
        "📈 <b>Auditoriya hisoboti</b>\n\n"
        f"• Jami foydalanuvchilar: <b>{s['total']}</b>\n"
        f"• Yangi (24 soat): <b>{s['new_24h']}</b>\n"
        f"• Faol (24 soat): <b>{s['active_24h']}</b>\n"
        f"• Faol (7 kun): <b>{s['active_7d']}</b>\n"
        f"• Faol (30 kun): <b>{s['active_30d']}</b>"
    )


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

    is_new, total_users = touch_member(user.id, user.full_name, user.username)
    if is_new:
        await alert_admins_new_member(message.bot, message, total_users)

    if not await check_channel_member(message.bot, user.id):
        await message.answer(
            f"Botdan foydalanish uchun {REQUIRED_CHANNEL} kanaliga obuna bo'ling.",
            reply_markup=build_sub_keyboard(),
        )
        return

    await deliver_start_ui(message, is_admin=user.id in ADMIN_IDS)


@dp.callback_query(F.data == "verify_sub")
async def on_verify_sub(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user:
        return

    if await check_channel_member(callback.bot, user.id):
        try:
            await callback.message.delete()
        except Exception:
            pass
        await deliver_start_ui(callback.message, is_admin=user.id in ADMIN_IDS)
        await callback.answer("Obuna tasdiqlandi!")
    else:
        await callback.answer("Avval kanalga obuna bo'ling!", show_alert=True)


@dp.message(F.text == "✅ VIP KANAL ✅")
async def on_vip_button(message: Message) -> None:
    user = message.from_user
    if not user:
        return
    touch_member(user.id, user.full_name, user.username)

    if not await check_channel_member(message.bot, user.id):
        await message.answer(
            f"VIP bo'lim uchun {REQUIRED_CHANNEL} kanaliga obuna bo'ling.",
            reply_markup=build_sub_keyboard(),
        )
        return

    await message.answer(VIP_OFFER, reply_markup=build_vip_inline())


@dp.message(F.text == "🌐 Stripchat sayti")
async def on_site_button(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🌐 Saytga o'tish", url=SITE_URL)]]
    )
    await message.answer("Rasmiy platforma havolasi:", reply_markup=kb)


@dp.message(F.text == "🔥 Demo / Live")
async def on_demo_button(message: Message) -> None:
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔥 Efirlarni ko'rish", url=DEMO_URL)]]
    )
    await message.answer("Jonli efirlar ro'yxati:", reply_markup=kb)


@dp.message(F.text == "ℹ️ Bot haqida")
async def on_about_button(message: Message) -> None:
    await message.answer(
        "Ushbu bot 18+ VIP kanal ma'lumotlari, tezkor havolalar va faol foydalanuvchilar "
        "uchun bildirishnomalar bilan ishlaydi."
    )


# --- Admin bo'limi ---
@dp.message(Command("admin"))
@dp.message(F.text == "🛠 Admin panel")
async def on_admin_panel(message: Message) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await message.answer("🛠 <b>Admin boshqaruv paneli</b>", reply_markup=build_admin_inline())


@dp.callback_query(F.data == "adm:stats")
async def on_adm_stats(callback: CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id not in ADMIN_IDS:
        return
    await callback.message.answer(format_stats_report(), reply_markup=build_admin_inline())
    await callback.answer()


@dp.callback_query(F.data == "adm:recent")
async def on_adm_recent(callback: CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id not in ADMIN_IDS:
        return
    rows = fetch_recent_members(10)
    if not rows:
        await callback.message.answer("Hozircha foydalanuvchilar yo'q.")
        await callback.answer()
        return

    lines = ["👥 <b>Oxirgi 10 ta faol foydalanuvchi</b>\n"]
    for idx, r in enumerate(rows, start=1):
        handle = f"@{r['username']}" if r["username"] else "—"
        lines.append(f"{idx}. <code>{r['uid']}</code> | {handle} | {r['clicks']}x | {r['seen_at']}")
    await callback.message.answer("\n".join(lines), reply_markup=build_admin_inline())
    await callback.answer()


@dp.callback_query(F.data == "adm:hook")
async def on_adm_hook(callback: CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id not in ADMIN_IDS:
        return
    info = await callback.bot.get_webhook_info()
    text = (
        "🔗 <b>Webhook holati</b>\n"
        f"• URL: <code>{info.url or 'yoq'}</code>\n"
        f"• Kutilayotgan update: <b>{info.pending_update_count}</b>\n"
        f"• Oxirgi xato: <code>{info.last_error_message or 'yoq'}</code>"
    )
    await callback.message.answer(text, reply_markup=build_admin_inline())
    await callback.answer()


@dp.callback_query(F.data == "adm:cancel")
async def on_adm_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or callback.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await callback.message.answer("Jarayon bekor qilindi.", reply_markup=build_admin_inline())
    await callback.answer()


@dp.callback_query(F.data == "adm:promo")
async def on_adm_promo(callback: CallbackQuery, state: FSMContext) -> None:
    if not callback.from_user or callback.from_user.id not in ADMIN_IDS:
        return
    await state.set_state(BroadcastFlow.waiting_payload)
    await callback.message.answer(
        "📣 Reklama yuborish uchun <b>matn</b>, <b>rasm (caption bilan)</b> yoki "
        "<b>video (caption bilan)</b> yuboring.\n"
        "Bekor qilish: /cancel"
    )
    await callback.answer()


@dp.message(Command("cancel"))
async def on_cancel_cmd(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()
    await message.answer("Bekor qilindi.", reply_markup=build_admin_inline())


async def send_promo_copy(bot: Bot, uid: int, src: Message) -> None:
    if src.photo:
        await bot.send_photo(
            uid,
            photo=src.photo[-1].file_id,
            caption=src.caption,
            reply_markup=src.reply_markup,
        )
    elif src.video:
        await bot.send_video(
            uid,
            video=src.video.file_id,
            caption=src.caption,
            reply_markup=src.reply_markup,
        )
    elif src.text:
        await bot.send_message(uid, src.text, reply_markup=src.reply_markup)
    else:
        await src.copy_to(uid)


@dp.message(BroadcastFlow.waiting_payload)
async def on_promo_payload(message: Message, state: FSMContext) -> None:
    if not message.from_user or message.from_user.id not in ADMIN_IDS:
        return
    await state.clear()

    uids = fetch_all_uids()
    delivered = 0
    errors = 0

    for uid in uids:
        try:
            await send_promo_copy(message.bot, uid, message)
            delivered += 1
            await asyncio.sleep(0.03)
        except Exception:
            errors += 1

    await message.answer(
        f"✅ Reklama yakunlandi.\n• Yetkazildi: <b>{delivered}</b>\n• Xato: <b>{errors}</b>",
        reply_markup=build_admin_inline(),
    )


# --- Render Webhook Lifecycle ---
async def on_startup(bot: Bot) -> None:
    setup_storage()
    webhook_url = resolve_webhook_url()
    await bot.set_webhook(url=webhook_url, drop_pending_updates=True)
    logger.info("Webhook faol: %s", webhook_url)


async def on_shutdown(bot: Bot) -> None:
    await bot.session.close()


async def health_handler(_: web.Request) -> web.Response:
    return web.Response(text="OK")


def main() -> None:
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    app: web.Application = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)

    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
