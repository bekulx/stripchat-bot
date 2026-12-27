import os
import sqlite3
from datetime import datetime, timedelta, timezone
from aiogram import Bot, Dispatcher, F
from aiogram.enums import ChatMemberStatus
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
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

BOT_TOKEN = "9086282120:AAG_qNkz5K__3iGAnj66Sshebfyu82E79AA"
WEBHOOK_BASE_URL = os.getenv("WEBHOOK_URL", "").strip()
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/webhook/stripchat").strip()
BANNER_URL = os.getenv("BANNER_URL", "").strip()
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8080"))

ADMIN_IDS = {8250878878}
REQUIRED_CHANNEL = "@diora_vip"
BUY_URL = "https://t.me/+bE3wJOIiVc1jZDM6"

WELCOME_TEXT = (
    "Stripchat — dunyodagi eng yaxshi 18+ sayt boʻlib, real aloqa "
    "va kattalar uchun jonli koʻngil ochish imkonini beradi. 🔞"
)

VIP_TEXT = (
    "🌸 Ширинларим, 18+ VIP каналимга кириш очилди. 🔓\n\n"
    "Аввал биринчи ойни 399 ⭐ га улайсиз, кейинги ойларда эса "
    "эркалабгина 199 ⭐ тўлайсиз (ярим нархидадек 🥰).\n\n"
    "Ичкарида ҳаммаси жуда шахсий ва қайноқ... 🔥 Кириш учун ёзинг 💋"
)

DB_PATH = os.getenv("DB_PATH", "bot_data.db")


class AdminStates(StatesGroup):
    waiting_broadcast = State()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_db() -> None:
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_seen TEXT NOT NULL,
                last_active TEXT NOT NULL
            )
            """
        )
        conn.commit()
    finally:
        conn.close()


def upsert_user(user_id: int, username: str | None) -> bool:
    now = utc_now_iso()
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO users (user_id, username, first_seen, last_active)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, username or "", now, now),
            )
            conn.commit()
            return True

        conn.execute(
            """
            UPDATE users
            SET username = ?, last_active = ?
            WHERE user_id = ?
            """,
            (username or "", now, user_id),
        )
        conn.commit()
        return False
    finally:
        conn.close()


def get_stats() -> dict[str, int]:
    now = datetime.now(timezone.utc)
    day_ago = (now - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    week_ago = (now - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")

    conn = sqlite3.connect(DB_PATH)
    try:
        total = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        daily_new = conn.execute(
            "SELECT COUNT(*) FROM users WHERE first_seen >= ?",
            (day_ago,),
        ).fetchone()[0]
        weekly_new = conn.execute(
            "SELECT COUNT(*) FROM users WHERE first_seen >= ?",
            (week_ago,),
        ).fetchone()[0]
        daily_active = conn.execute(
            "SELECT COUNT(*) FROM users WHERE last_active >= ?",
            (day_ago,),
        ).fetchone()[0]
        return {
            "total": int(total),
            "daily_new": int(daily_new),
            "weekly_new": int(weekly_new),
            "daily_active": int(daily_active),
        }
    finally:
        conn.close()


def get_all_users() -> list[int]:
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute("SELECT user_id FROM users").fetchall()
        return [int(r[0]) for r in rows]
    finally:
        conn.close()


def main_reply_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text="✅ VIP KANAL ✅")]]
    if is_admin:
        rows.append([KeyboardButton(text="🛠 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def sub_keyboard() -> InlineKeyboardMarkup:
    channel_clean = REQUIRED_CHANNEL.lstrip("@")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📢 Kanalga oʻtish",
                    url=f"https://t.me/{channel_clean}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔄 Obunani tekshirish",
                    callback_data="check_sub",
                )
            ],
        ]
    )


def vip_buy_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 Sotib olish", url=BUY_URL)]
        ]
    )


def admin_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📊 Statistika", callback_data="adm_stats")],
            [InlineKeyboardButton(text="📣 Reklama yuborish", callback_data="adm_broadcast")],
        ]
    )


async def is_subscribed(bot: Bot, user_id: int) -> bool:
    if user_id in ADMIN_IDS:
        return True
    try:
        member = await bot.get_chat_member(chat_id=REQUIRED_CHANNEL, user_id=user_id)
        return member.status in {
            ChatMemberStatus.CREATOR,
            ChatMemberStatus.ADMINISTRATOR,
            ChatMemberStatus.MEMBER,
        }
    except Exception:
        return False


async def notify_admins_new_user(bot: Bot, message: Message, total_users: int) -> None:
    user = message.from_user
    if not user:
        return
    uname = f"@{user.username}" if user.username else "yoʻq"
    text = (
        "🆕 Yangi foydalanuvchi kirdi!\n"
        f"👤 Ism: {user.full_name}\n"
        f"🔗 Username: {uname}\n"
        f"🆔 ID: <code>{user.id}</code>\n"
        f"📊 Jami: {total_users}"
    )
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(chat_id=admin_id, text=text, parse_mode="HTML")
        except Exception:
            pass


def format_stats_text() -> str:
    s = get_stats()
    return (
        "📊 <b>Bot statistikasi</b>\n\n"
        f"👥 Umumiy foydalanuvchilar: <b>{s['total']}</b>\n"
        f"🆕 Kunlik yangi (24s): <b>{s['daily_new']}</b>\n"
        f"📅 Haftalik yangi (7k): <b>{s['weekly_new']}</b>\n"
        f"⚡ Kunlik faol (24s): <b>{s['daily_active']}</b>"
    )


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    is_new = upsert_user(user.id, user.username)
    if is_new:
        stats = get_stats()
        await notify_admins_new_user(message.bot, message, stats["total"])

    if not await is_subscribed(message.bot, user.id):
        await message.answer(
            f"Davom etish uchun {REQUIRED_CHANNEL} kanaliga obuna boʻling:",
            reply_markup=sub_keyboard(),
        )
        return

        kb = main_reply_keyboard(is_admin=user.id in ADMIN_IDS)
    if BANNER_URL:
        await message.answer_photo(
            photo=BANNER_URL,
            caption=WELCOME_TEXT,
            reply_markup=kb,
        )
    else:
        await message.answer(
            WELCOME_TEXT,
            reply_markup=kb,
            disable_web_page_preview=False,
        )


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user:
        return

    if await is_subscribed(callback.bot, user.id):
        await callback.message.delete()
        await callback.message.answer(
            WELCOME_TEXT,
            reply_markup=main_reply_keyboard(is_admin=user.id in ADMIN_IDS),
            disable_web_page_preview=False,
        )
        await callback.answer("Obuna tasdiqlandi!")
    else:
        await callback.answer("Hali obuna boʻlmagansiz!", show_alert=True)


@dp.message(F.text == "✅ VIP KANAL ✅")
async def vip_channel_handler(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    upsert_user(user.id, user.username)

    if not await is_subscribed(message.bot, user.id):
        await message.answer(
            f"VIP kanal maʼlumotini koʻrish uchun {REQUIRED_CHANNEL} kanaliga obuna boʻling:",
            reply_markup=sub_keyboard(),
        )
        return

    await message.answer(VIP_TEXT, reply_markup=vip_buy_keyboard())


@dp.message(Command("admin"))
@dp.message(F.text == "🛠 Admin panel")
async def cmd_admin(message: Message) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        return
    await message.answer("Admin panel:", reply_markup=admin_keyboard())


@dp.message(Command("stats"))
async def cmd_stats(message: Message) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        return
    await message.answer(format_stats_text(), parse_mode="HTML")


@dp.callback_query(F.data == "adm_stats")
async def cb_adm_stats(callback: CallbackQuery) -> None:
    user = callback.from_user
    if not user or user.id not in ADMIN_IDS:
        return
    await callback.message.answer(format_stats_text(), parse_mode="HTML")
    await callback.answer()


@dp.callback_query(F.data == "adm_broadcast")
async def cb_adm_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    user = callback.from_user
    if not user or user.id not in ADMIN_IDS:
        return
    await state.set_state(AdminStates.waiting_broadcast)
    await callback.message.answer("Barcha foydalanuvchilarga yuboriladigan reklama matnini yozing:")
    await callback.answer()


@dp.message(AdminStates.waiting_broadcast)
async def process_broadcast(message: Message, state: FSMContext) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        return
    await state.clear()

    text = (message.text or "").strip()
    if not text:
        await message.answer("Matn boʻsh boʻlmasligi kerak.")
        return

    users = get_all_users()
    sent = 0
    failed = 0

    for uid in users:
        try:
            await message.bot.send_message(chat_id=uid, text=text)
            sent += 1
        except Exception:
            failed += 1

    await message.answer(
        f"✅ Reklama yuborildi: {sent}\n❌ Xato: {failed}",
        reply_markup=admin_keyboard(),
    )


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message) -> None:
    user = message.from_user
    if not user or user.id not in ADMIN_IDS:
        return

    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("Foydalanish: /broadcast Reklama matni")
        return

    text = parts[1].strip()
    users = get_all_users()
    sent = 0
    failed = 0

    for uid in users:
        try:
            await message.bot.send_message(chat_id=uid, text=text)
            sent += 1
        except Exception:
            failed += 1

    await message.answer(f"✅ Reklama yuborildi: {sent}\n❌ Xato: {failed}")


@dp.message(F.text)
async def fallback_text(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    is_new = upsert_user(user.id, user.username)
    if is_new:
        stats = get_stats()
        await notify_admins_new_user(message.bot, message, stats["total"])

    if not await is_subscribed(message.bot, user.id):
        await message.answer(
            f"Davom etish uchun {REQUIRED_CHANNEL} kanaliga obuna boʻling:",
            reply_markup=sub_keyboard(),
        )
        return

    await message.answer(
        "Pastdagi tugmalardan foydalaning:",
        reply_markup=main_reply_keyboard(is_admin=user.id in ADMIN_IDS),
    )


async def on_startup(bot: Bot) -> None:
    init_db()
    base_url = WEBHOOK_BASE_URL.strip()
    if base_url.startswith("["):
        base_url = base_url.strip("[]").split("]")[0].strip()
    if not base_url.startswith("https://"):
        base_url = "https://stripchat-bot.onrender.com"
    webhook_url = f"{base_url.rstrip('/')}{WEBHOOK_PATH}"
    await bot.set_webhook(url=webhook_url, drop_pending_updates=True)


async def on_shutdown(bot: Bot) -> None:
    await bot.delete_webhook()


def main() -> None:
    bot = Bot(token=BOT_TOKEN)
    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)

    app = web.Application()
    SimpleRequestHandler(dispatcher=dp, bot=bot).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)

    web.run_app(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
