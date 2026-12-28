import asyncio
import logging
import os
import random
import sqlite3
from datetime import datetime, timedelta, timezone

from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

# -------------------- Configuration --------------------
TOKEN = os.getenv('BOT_TOKEN', '').strip()
ADMINS = {int(x) for x in os.getenv('ADMIN_IDS', '').split(',') if x.strip().isdigit()}
REQ_CHANNEL = os.getenv('REQUIRED_CHANNEL_ID', '').strip()
VIP_CHANNEL = os.getenv('VIP_CHANNEL_ID', '').strip()
DB_PATH = os.getenv('DB_PATH', 'bot.sqlite3')
TZ = timezone(timedelta(hours=5))  # Uzbekistan time
REFERRAL_REWARD = 1000
DAILY_REWARD = 500
VIP_PRICE = int(os.getenv('VIP_PRICE_UZS', '60000'))
VIP_DAYS = int(os.getenv('VIP_DAYS', '30'))
HOST = os.getenv('HOST', '0.0.0.0').strip()
PORT = int(os.getenv('PORT', '10000'))
WEBHOOK_PATH = os.getenv('WEBHOOK_PATH', '/webhook/bot').strip() or '/webhook/bot'
if not WEBHOOK_PATH.startswith('/'):
    WEBHOOK_PATH = '/' + WEBHOOK_PATH
WEBHOOK_BASE = (os.getenv('WEBHOOK_URL', '').strip().rstrip('/')
                or os.getenv('RENDER_EXTERNAL_URL', '').strip().rstrip('/'))
WEBHOOK_SECRET = os.getenv('WEBHOOK_SECRET_TOKEN', '').strip() or None

# Existing game/leaderboard rewards retained from the previous project.
LEVELS = [('Bronze', 0, 0), ('Silver', 5, 2000), ('Gold', 15, 5000),
          ('Platinum', 30, 10000), ('Diamond', 50, 20000)]
SPIN = [(500, 40), (1000, 25), (1500, 15), (2500, 10), (3500, 7), (5000, 3)]
BOX = [(5000, 40), (7000, 25), (10000, 15), (15000, 10), (20000, 7), (30000, 3)]
logging.basicConfig(level=logging.INFO)


def now():
    return datetime.now(TZ)


def ts():
    return now().isoformat()


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=30000')
    return conn


def init_db():
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, username TEXT, name TEXT, referrer INTEGER,
          balance INTEGER NOT NULL DEFAULT 0, refs INTEGER NOT NULL DEFAULT 0,
          level TEXT NOT NULL DEFAULT 'Bronze', streak INTEGER NOT NULL DEFAULT 0,
          daily TEXT, spin TEXT, box TEXT, vip_until TEXT, grace TEXT,
          vip TEXT NOT NULL DEFAULT 'inactive', is_blocked INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS rewards(
          id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
          amount INTEGER NOT NULL, kind TEXT NOT NULL, note TEXT DEFAULT '', at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS referrals(new_id INTEGER PRIMARY KEY, referrer INTEGER NOT NULL, at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS level_awards(user_id INTEGER, level TEXT, PRIMARY KEY(user_id,level));
        CREATE TABLE IF NOT EXISTS admin_state(admin_id INTEGER PRIMARY KEY, action TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS blocked_users(user_id INTEGER PRIMARY KEY, admin_id INTEGER, reason TEXT, at TEXT);
        CREATE TABLE IF NOT EXISTS admin_inbox(admin_id INTEGER, message_id INTEGER, user_id INTEGER NOT NULL,
          PRIMARY KEY(admin_id,message_id));
        CREATE TABLE IF NOT EXISTS weekly(week TEXT PRIMARY KEY, user_id INTEGER, amount INTEGER);
        CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY, title TEXT, description TEXT, reward INTEGER, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS pending(user_id INTEGER PRIMARY KEY, task_id INTEGER);
        CREATE TABLE IF NOT EXISTS submissions(task_id INTEGER, user_id INTEGER, proof TEXT, status TEXT DEFAULT 'pending', PRIMARY KEY(task_id,user_id));
        ''')
        # Safe migration for databases created by older bot versions.
        cols = {r['name'] for r in c.execute('PRAGMA table_info(users)').fetchall()}
        if 'is_blocked' not in cols:
            c.execute('ALTER TABLE users ADD COLUMN is_blocked INTEGER NOT NULL DEFAULT 0')


def get_user(uid):
    with db() as c:
        return c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()


def add_transaction(uid, amount, kind, note=''):
    """Atomically change wallet and write a ledger row."""
    with db() as c:
        row = c.execute('SELECT balance FROM users WHERE id=?', (uid,)).fetchone()
        if not row:
            raise ValueError('Foydalanuvchi topilmadi')
        new_balance = row['balance'] + int(amount)
        if new_balance < 0:
            raise ValueError('Balans yetarli emas')
        c.execute('UPDATE users SET balance=? WHERE id=?', (new_balance, uid))
        c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',
                  (uid, int(amount), kind, note, ts()))
        return row['balance'], new_balance


def choose(items):
    return random.choices([x[0] for x in items], weights=[x[1] for x in items])[0]


def get_level(refs):
    return [x for x in LEVELS if refs >= x[1]][-1]


def keyboard(uid=None):
    rows = [
        [KeyboardButton(text='👤 Profil'), KeyboardButton(text='💰 Balans')],
        [KeyboardButton(text='🎁 Kunlik bonus'), KeyboardButton(text='🎡 Omad g‘ildiragi')],
        [KeyboardButton(text='🎁 Sirli quti')],
        [KeyboardButton(text='🏆 Haftalik TOP'), KeyboardButton(text='🌟 Umumiy TOP')],
        [KeyboardButton(text='🟩 VIP obuna'), KeyboardButton(text='📊 Statistika')],
        [KeyboardButton(text='🔗 Referal havola'), KeyboardButton(text='🧾 Pul tarixi')],
        [KeyboardButton(text='ℹ️ Yordam')],
    ]
    if uid in ADMINS:
        rows.append([KeyboardButton(text='🛠 ADMIN PANEL')])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


async def is_member(bot, uid):
    if not REQ_CHANNEL:
        return True
    try:
        return (await bot.get_chat_member(REQ_CHANNEL, uid)).status in ('member', 'administrator', 'creator')
    except Exception:
        logging.exception('Channel membership check failed')
        return False


async def notify(bot, uid, text):
    try:
        await bot.send_message(uid, text)
    except Exception:
        logging.info('Notification could not be delivered to %s', uid)


async def level_up(bot, uid):
    with db() as c:
        u = c.execute('SELECT refs,level FROM users WHERE id=?', (uid,)).fetchone()
        if not u:
            return
        old_idx = next(i for i, x in enumerate(LEVELS) if x[0] == u['level'])
        new_level = get_level(u['refs'])
        new_idx = next(i for i, x in enumerate(LEVELS) if x[0] == new_level[0])
        if new_idx <= old_idx:
            return
        c.execute('UPDATE users SET level=? WHERE id=?', (new_level[0], uid))
        for lv, _, bonus in LEVELS[old_idx + 1:new_idx + 1]:
            if bonus and not c.execute('SELECT 1 FROM level_awards WHERE user_id=? AND level=?', (uid, lv)).fetchone():
                c.execute('INSERT INTO level_awards VALUES(?,?)', (uid, lv))
                c.execute('UPDATE users SET balance=balance+? WHERE id=?', (bonus, uid))
                c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)', (uid, bonus, 'level', lv, ts()))
    await notify(bot, uid, f'🏅 Yangi daraja: {new_level[0]}! Daraja bonusi balansingizga qo‘shildi.')


async def verify_referral(bot, uid):
    if not await is_member(bot, uid):
        return
    with db() as c:
        u = c.execute('SELECT referrer FROM users WHERE id=?', (uid,)).fetchone()
        if not u or not u['referrer'] or u['referrer'] == uid:
            return
        ref = u['referrer']
        if not c.execute('SELECT 1 FROM referrals WHERE new_id=?', (uid,)).fetchone():
            # A referrer must be an existing different account; unique new_id prevents duplicate payouts.
            if not c.execute('SELECT 1 FROM users WHERE id=?', (ref,)).fetchone():
                return
            c.execute('INSERT INTO referrals(new_id,referrer,at) VALUES(?,?,?)', (uid, ref, ts()))
            for target, note in ((uid, f'Taklif qilgan ID: {ref}'), (ref, f'Taklif qilingan ID: {uid}')):
                c.execute('UPDATE users SET balance=balance+? WHERE id=?', (REFERRAL_REWARD, target))
                c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',
                          (target, REFERRAL_REWARD, 'referral', note, ts()))
            c.execute('UPDATE users SET refs=refs+1 WHERE id=?', (ref,))
        else:
            return
    await level_up(bot, ref)
    await notify(bot, uid, '🎉 Referal bonusi: +1 000 so‘m balansingizga qo‘shildi!')
    await notify(bot, ref, '🎉 Do‘stingiz qo‘shildi. Referal bonusi: +1 000 so‘m!')


async def start(m: Message, bot: Bot):
    existing = get_user(m.from_user.id)
    if existing and existing['is_blocked']:
        return await m.answer('⛔ Botdan foydalanishingiz admin tomonidan cheklangan.')
    ref = None
    args = (m.text or '').split(maxsplit=1)
    if len(args) > 1 and args[1].startswith('ref_'):
        try:
            candidate = int(args[1][4:])
            if candidate != m.from_user.id and get_user(candidate):
                ref = candidate
        except ValueError:
            pass
    with db() as c:
        if not c.execute('SELECT 1 FROM users WHERE id=?', (m.from_user.id,)).fetchone():
            c.execute('INSERT INTO users(id,username,name,referrer) VALUES(?,?,?,?)',
                      (m.from_user.id, m.from_user.username, m.from_user.full_name, ref))
        else:
            c.execute('UPDATE users SET username=?,name=? WHERE id=?',
                      (m.from_user.username, m.from_user.full_name, m.from_user.id))
    if await is_member(bot, m.from_user.id):
        await verify_referral(bot, m.from_user.id)
        await m.answer('Xush kelibsiz!', reply_markup=keyboard(m.from_user.id))
    else:
        url = ('https://t.me/' + REQ_CHANNEL.lstrip('@')) if REQ_CHANNEL.startswith('@') else 'https://t.me/'
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='📢 Kanalga obuna bo‘lish', url=url)],
            [InlineKeyboardButton(text='✅ Obunani tekshirish', callback_data='check')],
        ])
        await m.answer('Avval majburiy kanalga obuna bo‘ling.', reply_markup=kb)


async def check_subscription(q: CallbackQuery, bot: Bot):
    if await is_member(bot, q.from_user.id):
        await verify_referral(bot, q.from_user.id)
        await q.message.answer('Obuna tasdiqlandi!', reply_markup=keyboard(q.from_user.id))
        await q.answer('Tasdiqlandi')
    else:
        await q.answer('Hali kanalga obuna bo‘lmagansiz.', show_alert=True)


async def profile(m: Message):
    u = get_user(m.from_user.id)
    if not u:
        return await m.answer('Avval /start bosing.')
    next_level = next((x for x in LEVELS if x[1] > u['refs']), None)
    await m.answer(
        f"👤 <b>Profil</b>\nID: <code>{u['id']}</code>\nDaraja: {u['level']}\n"
        f"Referallar: {u['refs']}\nKunlik ketma-ketlik: {u['streak']} kun\n"
        f"Balans: <b>{u['balance']:,} so‘m</b>\nVIP: {u['vip']}\n"
        f"VIP tugashi: {u['vip_until'] or '—'}\n" +
        (f"Keyingi daraja: {next_level[0]} ({next_level[1]-u['refs']} ta referal qoldi)" if next_level else 'Eng yuqori daraja!')
    )


async def balance(m: Message):
    u = get_user(m.from_user.id)
    await m.answer(f"💰 Balansingiz: <b>{u['balance']:,} so‘m</b>" if u else 'Avval /start bosing.')


async def daily(m: Message, bot: Bot):
    uid = m.from_user.id
    u = get_user(uid)
    if not u:
        return await m.answer('Avval /start bosing.')
    last = datetime.fromisoformat(u['daily']) if u['daily'] else None
    today = now().date()
    if last and last.date() == today:
        return await m.answer('Bugungi +500 so‘m bonusni oldingiz. Ertaga yana keling!')
    streak = u['streak'] + 1 if last and last.date() == today - timedelta(days=1) else 1
    with db() as c:
        c.execute('UPDATE users SET streak=?,daily=?,balance=balance+? WHERE id=?', (streak, ts(), DAILY_REWARD, uid))
        c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)', (uid, DAILY_REWARD, 'daily', f'{streak}-kun', ts()))
    await m.answer('🎁 Kunlik bonus: <b>+500 so‘m</b>!')
    await notify(bot, uid, '💰 500 so‘m kunlik bonusingiz balansga qo‘shildi.')


async def game(m: Message, kind: str):
    u = get_user(m.from_user.id)
    col = 'spin' if kind == 'spin' else 'box'
    wait = timedelta(hours=24) if col == 'spin' else timedelta(days=7)
    last = datetime.fromisoformat(u[col]) if u and u[col] else None
    if not u:
        return await m.answer('Avval /start bosing.')
    if last and now() - last < wait:
        remain = wait - (now() - last)
        return await m.answer(f'⏳ Hali vaqti kelmadi. Taxminan {remain.seconds//3600} soat kuting.')
    amount = choose(SPIN if col == 'spin' else BOX)
    with db() as c:
        c.execute(f'UPDATE users SET {col}=?,balance=balance+? WHERE id=?', (ts(), amount, m.from_user.id))
        c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)', (m.from_user.id, amount, col, '', ts()))
    await m.answer(f'🎉 Siz <b>{amount:,} so‘m</b> yutdingiz!')
    await notify(m.bot, m.from_user.id, f'💰 {amount:,} so‘m mukofot balansingizga qo‘shildi.')


async def ref_link(m: Message, bot: Bot):
    me = await bot.get_me()
    await m.answer(f"🔗 https://t.me/{me.username}?start=ref_{m.from_user.id}\nHar bir tasdiqlangan taklif uchun sizga va do‘stingizga 1 000 so‘mdan beriladi.")


async def board(m: Message, weekly=False):
    with db() as c:
        if weekly:
            monday = (now().date() - timedelta(days=now().weekday())).isoformat()
            rows = c.execute('''SELECT u.name,COUNT(*) n FROM referrals r JOIN users u ON u.id=r.referrer
                               WHERE substr(r.at,1,10)>=? GROUP BY u.id ORDER BY n DESC LIMIT 10''', (monday,)).fetchall()
        else:
            rows = c.execute('SELECT name,refs n FROM users ORDER BY refs DESC LIMIT 10').fetchall()
    title = '🏆 Haftalik TOP-10' if weekly else '🌟 Umumiy TOP-10'
    await m.answer(title + '\n' + ('\n'.join(f"{i}. {r['name'] or 'User'} — {r['n']} ta" for i, r in enumerate(rows, 1)) or 'Hozircha bo‘sh.'))


async def public_stats(m: Message):
    with db() as c:
        users = c.execute('SELECT COUNT(*) n FROM users').fetchone()['n']
        refs = c.execute('SELECT COUNT(*) n FROM referrals').fetchone()['n']
        paid = c.execute("SELECT COALESCE(SUM(amount),0) n FROM rewards WHERE amount>0").fetchone()['n']
        vip = c.execute("SELECT COUNT(*) n FROM users WHERE vip='active' AND vip_until>?", (ts(),)).fetchone()['n']
    await m.answer(f'📊 <b>Umumiy statistika</b>\n👥 Foydalanuvchilar: {users:,}\n🔗 Tasdiqlangan referallar: {refs:,}\n🎁 Tarqatilgan mukofotlar: {paid:,} so‘m\n🟩 Faol VIP obunalar: {vip:,}')


async def history(m: Message):
    with db() as c:
        rows = c.execute('SELECT amount,kind,note,at FROM rewards WHERE user_id=? ORDER BY id DESC LIMIT 15', (m.from_user.id,)).fetchall()
    if not rows:
        return await m.answer('Hozircha pul operatsiyalari mavjud emas.')
    labels = {'referral':'Referal bonusi','daily':'Kunlik bonus','spin':'Omad g‘ildiragi','box':'Sirli quti','level':'Referal darajasi','admin':'Admin o‘zgarishi','vip':'VIP xaridi'}
    lines = []
    for r in rows:
        sign = '+' if r['amount'] > 0 else ''
        lines.append(f"{r['at'][:16].replace('T',' ')} | {labels.get(r['kind'],r['kind'])} | {sign}{r['amount']:,} so‘m" + (f" | {r['note']}" if r['note'] else ''))
    await m.answer('🧾 <b>Oxirgi 15 ta pul operatsiyasi</b>\n' + '\n'.join(lines))


async def vip(m: Message, bot: Bot):
    u = get_user(m.from_user.id)
    if not u:
        return await m.answer('Avval /start bosing.')
    if not VIP_CHANNEL:
        return await m.answer('VIP kanal sozlanmagan. Admin bilan bog‘laning.')
    if u['vip'] == 'active' and u['vip_until'] and datetime.fromisoformat(u['vip_until']) > now():
        return await m.answer(f"🟩 VIP obunangiz faol. Tugash vaqti: {u['vip_until']}")
    if u['balance'] < VIP_PRICE:
        return await m.answer(f"🟩 <b>VIP obuna — {VIP_DAYS} kun</b>\nNarxi: {VIP_PRICE:,} so‘m\nBalansingiz: {u['balance']:,} so‘m\nYana {VIP_PRICE-u['balance']:,} so‘m yig‘ishingiz kerak.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f'✅ {VIP_PRICE:,} so‘mga xarid qilish', callback_data='vip:buy')],
        [InlineKeyboardButton(text='❌ Bekor qilish', callback_data='vip:cancel')],
    ])
    await m.answer(f"🟩 <b>VIP obuna — {VIP_DAYS} kun</b>\nNarxi: {VIP_PRICE:,} so‘m\nBalansingiz: {u['balance']:,} so‘m\nXaridni tasdiqlaysizmi?", reply_markup=kb)


async def vip_callback(q: CallbackQuery, bot: Bot):
    if q.data == 'vip:cancel':
        await q.answer('Bekor qilindi')
        return await q.message.edit_text('VIP xaridi bekor qilindi.')
    uid = q.from_user.id
    u = get_user(uid)
    if not u or u['balance'] < VIP_PRICE:
        return await q.answer('Balans yetarli emas.', show_alert=True)
    if not VIP_CHANNEL:
        return await q.answer('VIP kanal sozlanmagan.', show_alert=True)
    # Deduct wallet and record ledger in one DB transaction.
    try:
        with db() as c:
            row = c.execute('SELECT balance,vip_until FROM users WHERE id=?', (uid,)).fetchone()
            if not row or row['balance'] < VIP_PRICE:
                return await q.answer('Balans yetarli emas.', show_alert=True)
            start_at = max(datetime.fromisoformat(row['vip_until']), now()) if row['vip_until'] else now()
            until = start_at + timedelta(days=VIP_DAYS)
            c.execute('UPDATE users SET balance=balance-?,vip="active",vip_until=?,grace=NULL WHERE id=?',
                      (VIP_PRICE, until.isoformat(), uid))
            c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',
                      (uid, -VIP_PRICE, 'vip', f'{VIP_DAYS} kun', ts()))
        invite = await bot.create_chat_invite_link(VIP_CHANNEL, member_limit=1,
                                                    expire_date=int((now()+timedelta(hours=1)).timestamp()))
        await q.message.edit_text(f'✅ VIP faollashtirildi!\nAmal qilish muddati: {until.isoformat()}\nKanalga kirish havolasi:\n{invite.invite_link}')
        await notify(bot, uid, f'🟩 VIP obunangiz {VIP_DAYS} kunga faollashtirildi. Balansdan {VIP_PRICE:,} so‘m yechildi.')
        await q.answer('VIP faollashtirildi')
    except Exception:
        logging.exception('VIP purchase failed')
        await q.answer('VIP faollashtirishda xatolik. Admin bilan bog‘laning.', show_alert=True)


async def help_button(m: Message):
    await m.answer('ℹ️ Yordam xizmati\nSavolingiz yoki muammoingizni shu yerga xabar qilib yuboring. Xabaringiz adminga yetkaziladi. Bekor qilish: /cancelhelp')
    with db() as c:
        c.execute('INSERT OR REPLACE INTO admin_state(admin_id,action) VALUES(?,?)', (-m.from_user.id, 'help'))


async def help_message(m: Message, bot: Bot):
    state_id = -m.from_user.id
    with db() as c:
        state = c.execute('SELECT action FROM admin_state WHERE admin_id=?', (state_id,)).fetchone()
    if not state or state['action'] != 'help':
        return False
    if m.text and m.text.startswith('/cancelhelp'):
        with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (state_id,))
        await m.answer('Yordam xabari bekor qilindi.', reply_markup=keyboard(m.from_user.id))
        return True
    delivered = 0
    for aid in ADMINS:
        try:
            header = await bot.send_message(aid, f'📩 <b>Yangi yordam xabari</b>\nFoydalanuvchi: {m.from_user.full_name}\nUsername: @{m.from_user.username or "yo‘q"}\nID: <code>{m.from_user.id}</code>\n\nJavob berish uchun shu xabarga Reply qiling.')
            copied = await bot.copy_message(aid, m.chat.id, m.message_id, reply_to_message_id=header.message_id)
            with db() as c:
                c.execute('INSERT OR REPLACE INTO admin_inbox(admin_id,message_id,user_id) VALUES(?,?,?)',
                          (aid, copied.message_id, m.from_user.id))
            delivered += 1
        except Exception:
            logging.exception('Could not forward help message to admin %s', aid)
    with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (state_id,))
    await m.answer('✅ Xabaringiz adminga yuborildi.' if delivered else 'Hozircha adminga yetkazib bo‘lmadi. Keyinroq urinib ko‘ring.', reply_markup=keyboard(m.from_user.id))
    return True


async def admin_reply(m: Message, bot: Bot):
    if m.from_user.id not in ADMINS or not m.reply_to_message:
        return False
    with db() as c:
        row = c.execute('SELECT user_id FROM admin_inbox WHERE admin_id=? AND message_id=?',
                        (m.from_user.id, m.reply_to_message.message_id)).fetchone()
    if not row:
        return False
    uid = row['user_id']
    try:
        await bot.send_message(uid, '💬 <b>Admin javobi:</b>')
        await bot.copy_message(uid, m.chat.id, m.message_id)
        await m.answer(f'✅ Javob {uid} foydalanuvchiga yuborildi.')
    except Exception:
        logging.exception('Admin reply delivery failed')
        await m.answer('Javob yuborilmadi. Foydalanuvchi botni bloklagan bo‘lishi mumkin.')
    return True


# -------------------- Admin panel --------------------
def admin_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='📊 Statistika', callback_data='ap:stats'), InlineKeyboardButton(text='👥 Foydalanuvchilar', callback_data='ap:users')],
        [InlineKeyboardButton(text='🔎 ID bo‘yicha profil', callback_data='ap:find'), InlineKeyboardButton(text='💰 Balans qo‘shish/ayirish', callback_data='ap:balance')],
        [InlineKeyboardButton(text='✉️ Foydalanuvchiga xabar', callback_data='ap:message'), InlineKeyboardButton(text='🚫 Bloklash/ochish', callback_data='ap:block')],
        [InlineKeyboardButton(text='🟩 VIP nazorati', callback_data='ap:vip')],
    ])


async def admin_state_set(q: CallbackQuery, action: str, prompt: str):
    with db() as c: c.execute('INSERT OR REPLACE INTO admin_state(admin_id,action) VALUES(?,?)', (q.from_user.id, action))
    await q.message.answer(prompt + '\nBekor qilish: /canceladmin')


async def admin_callback(q: CallbackQuery, bot: Bot):
    if q.from_user.id not in ADMINS:
        return await q.answer('Ruxsat yo‘q', show_alert=True)
    key = q.data.split(':', 1)[1]
    await q.answer()
    if key == 'stats':
        await public_stats(q.message)
    elif key == 'users':
        with db() as c:
            rows = c.execute('SELECT id,name,username,balance,refs,vip,is_blocked FROM users ORDER BY id DESC LIMIT 25').fetchall()
        lines = [f"{r['id']} | {r['name'] or '-'} | @{r['username'] or '-'} | {r['balance']:,} so‘m | ref:{r['refs']} | VIP:{r['vip']} | {'🚫' if r['is_blocked'] else '✅'}" for r in rows]
        await q.message.answer('👥 <b>Oxirgi 25 foydalanuvchi</b>\n' + ('\n'.join(lines) or 'Hozircha foydalanuvchilar yo‘q.'))
    elif key == 'find':
        await admin_state_set(q, 'find', 'Foydalanuvchi Telegram ID sini yuboring:')
    elif key == 'balance':
        await admin_state_set(q, 'balance', 'Format: <code>ID +5000 sabab</code> yoki <code>ID -2000 sabab</code>')
    elif key == 'message':
        await admin_state_set(q, 'message', 'Format: <code>ID xabar matni</code>')
    elif key == 'block':
        await admin_state_set(q, 'block', 'Format: <code>ID block sabab</code> yoki <code>ID unblock</code>')
    elif key == 'vip':
        await admin_state_set(q, 'vip', 'VIP profilini ko‘rish uchun foydalanuvchi ID sini yuboring:')


async def admin_text(m: Message, bot: Bot):
    if m.from_user.id not in ADMINS:
        return False
    with db() as c:
        state = c.execute('SELECT action FROM admin_state WHERE admin_id=?', (m.from_user.id,)).fetchone()
    if not state:
        return False
    action = state['action']
    value = (m.text or '').strip()
    if value.startswith('/canceladmin'):
        with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (m.from_user.id,))
        await m.answer('Admin amali bekor qilindi.', reply_markup=admin_kb())
        return True
    try:
        if action == 'find':
            uid = int(value)
            with db() as c: u = c.execute('SELECT * FROM users WHERE id=?', (uid,)).fetchone()
            if not u:
                await m.answer('Foydalanuvchi topilmadi.')
            else:
                with db() as c:
                    total_in = c.execute('SELECT COALESCE(SUM(amount),0) n FROM rewards WHERE user_id=? AND amount>0', (uid,)).fetchone()['n']
                    total_out = c.execute('SELECT COALESCE(SUM(-amount),0) n FROM rewards WHERE user_id=? AND amount<0', (uid,)).fetchone()['n']
                    count = c.execute('SELECT COUNT(*) n FROM rewards WHERE user_id=?', (uid,)).fetchone()['n']
                await m.answer(f"👤 <b>To‘liq profil</b>\nIsm: {u['name'] or '-'}\nUsername: @{u['username'] or '-'}\nID: <code>{uid}</code>\nBalans: {u['balance']:,} so‘m\nReferallar: {u['refs']}\nDaraja: {u['level']}\nKunlik streak: {u['streak']}\nVIP: {u['vip']}\nVIP tugashi: {u['vip_until'] or '-'}\nJami kirim: {total_in:,} so‘m\nJami chiqim: {total_out:,} so‘m\nOperatsiyalar: {count}\nHolat: {'Bloklangan' if u['is_blocked'] else 'Faol'}")
        elif action == 'balance':
            parts = value.split(maxsplit=2)
            uid, delta = int(parts[0]), int(parts[1])
            reason = parts[2] if len(parts) > 2 else 'Admin panel'
            before, after = add_transaction(uid, delta, 'admin', reason)
            await m.answer(f'✅ {uid} balans: {before:,} → {after:,} so‘m')
            await notify(bot, uid, f'Admin balansingizni {delta:+,} so‘mga o‘zgartirdi. Sabab: {reason}')
        elif action == 'message':
            uid_text, msg_text = value.split(maxsplit=1)
            uid = int(uid_text)
            if not get_user(uid):
                await m.answer('Foydalanuvchi topilmadi.')
            else:
                await bot.send_message(uid, '📩 <b>Admin xabari:</b>\n' + msg_text)
                await m.answer(f'✅ Xabar {uid} foydalanuvchiga yuborildi.')
        elif action == 'block':
            parts = value.split(maxsplit=2)
            uid = int(parts[0])
            mode = parts[1].lower() if len(parts) > 1 else 'block'
            reason = parts[2] if len(parts) > 2 else 'Admin qarori'
            with db() as c:
                if not c.execute('SELECT 1 FROM users WHERE id=?', (uid,)).fetchone():
                    await m.answer('Foydalanuvchi topilmadi.')
                elif mode in ('unblock', 'ochish', '0'):
                    c.execute('UPDATE users SET is_blocked=0 WHERE id=?', (uid,))
                    c.execute('DELETE FROM blocked_users WHERE user_id=?', (uid,))
                    await m.answer(f'✅ {uid} blokdan chiqarildi.')
                else:
                    c.execute('UPDATE users SET is_blocked=1 WHERE id=?', (uid,))
                    c.execute('INSERT OR REPLACE INTO blocked_users VALUES(?,?,?,?)', (uid, m.from_user.id, reason, ts()))
                    await m.answer(f'🚫 {uid} bloklandi.')
        elif action == 'vip':
            uid = int(value)
            u = get_user(uid)
            await m.answer(f"ID: {uid}\nVIP: {u['vip']}\nTugash vaqti: {u['vip_until'] or '-'}\nBalans: {u['balance']:,} so‘m" if u else 'Foydalanuvchi topilmadi.')
        with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (m.from_user.id,))
    except (ValueError, IndexError):
        await m.answer('Format noto‘g‘ri. Qayta yuboring yoki /canceladmin bosing.')
    except Exception:
        logging.exception('Admin text action failed')
        await m.answer('Amal bajarilmadi. Ma’lumotlarni tekshirib qayta urinib ko‘ring.')
    return True


async def weekly_award(bot: Bot):
    week_key = now().strftime('%G-W%V')
    monday = (now().date() - timedelta(days=now().weekday())).isoformat()
    with db() as c:
        if c.execute('SELECT 1 FROM weekly WHERE week=?', (week_key,)).fetchone():
            return
        row = c.execute('''SELECT referrer,COUNT(*) n FROM referrals WHERE substr(at,1,10)>=?
                           GROUP BY referrer ORDER BY n DESC LIMIT 1''', (monday,)).fetchone()
        if not row or row['n'] < 10:
            return
        c.execute('UPDATE users SET balance=balance+10000 WHERE id=?', (row['referrer'],))
        c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)', (row['referrer'], 10000, 'weekly_top1', week_key, ts()))
        c.execute('INSERT INTO weekly VALUES(?,?,?)', (week_key, row['referrer'], 10000))
    await notify(bot, row['referrer'], '🏆 Haftalik TOP-1! Sizga 10 000 so‘m mukofot berildi.')


async def weekly_worker(bot: Bot):
    while True:
        try:
            # Sunday, near midnight in Uzbekistan time.
            if now().weekday() == 6 and now().hour == 23 and now().minute >= 59:
                await weekly_award(bot)
        except Exception:
            logging.exception('Weekly award error')
        await asyncio.sleep(30)


async def vip_expiry_worker(bot: Bot):
    while True:
        try:
            with db() as c:
                rows = c.execute("SELECT id,vip_until,grace,vip FROM users WHERE vip_until IS NOT NULL AND vip IN ('active','grace')").fetchall()
            for u in rows:
                end = datetime.fromisoformat(u['vip_until'])
                grace = datetime.fromisoformat(u['grace']) if u['grace'] else None
                if now() >= end and not grace and u['vip'] == 'active':
                    grace = now() + timedelta(hours=24)
                    with db() as c: c.execute("UPDATE users SET vip='grace',grace=? WHERE id=?", (grace.isoformat(), u['id']))
                    await notify(bot, u['id'], '⏰ VIP obunangiz muddati tugadi. 24 soat ichida qayta obuna bo‘lmasangiz, VIP kanalga kirish bekor qilinadi.')
                elif grace and now() >= grace:
                    try:
                        await bot.ban_chat_member(VIP_CHANNEL, u['id'])
                        await bot.unban_chat_member(VIP_CHANNEL, u['id'], only_if_banned=True)
                    except Exception:
                        logging.exception('Could not remove expired VIP member')
                    with db() as c: c.execute("UPDATE users SET vip='expired',grace=NULL WHERE id=?", (u['id'],))
                    await notify(bot, u['id'], 'VIP obunangiz yakunlandi.')
        except Exception:
            logging.exception('VIP expiry worker error')
        await asyncio.sleep(300)


class BlockedUserMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        uid = getattr(getattr(event, 'from_user', None), 'id', None)
        if uid and uid not in ADMINS:
            u = get_user(uid)
            if u and u['is_blocked']:
                try:
                    if isinstance(event, CallbackQuery):
                        await event.answer('⛔ Botdan foydalanishingiz cheklangan.', show_alert=True)
                    else:
                        await event.answer('⛔ Botdan foydalanishingiz admin tomonidan cheklangan.')
                except Exception:
                    pass
                return None
        return await handler(event, data)


async def cancel_admin(m: Message):
    if m.from_user.id in ADMINS:
        with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (m.from_user.id,))
        await m.answer('Admin amali bekor qilindi.', reply_markup=admin_kb())


async def cancel_help(m: Message):
    with db() as c: c.execute('DELETE FROM admin_state WHERE admin_id=?', (-m.from_user.id,))
    await m.answer('Yordam xizmati bekor qilindi.', reply_markup=keyboard(m.from_user.id))


async def main():
    if not TOKEN:
        raise RuntimeError('BOT_TOKEN environment variable kiritilmagan')
    if not WEBHOOK_BASE:
        raise RuntimeError('WEBHOOK_URL yoki RENDER_EXTERNAL_URL kerak')
    init_db()
    bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.message.outer_middleware(BlockedUserMiddleware())
    dp.callback_query.outer_middleware(BlockedUserMiddleware())
    background = set()

    async def on_startup():
        for coro in (vip_expiry_worker(bot), weekly_worker(bot)):
            task = asyncio.create_task(coro)
            background.add(task)
            task.add_done_callback(background.discard)
        url = WEBHOOK_BASE if WEBHOOK_BASE.endswith(WEBHOOK_PATH) else WEBHOOK_BASE + WEBHOOK_PATH
        await bot.set_webhook(url=url, secret_token=WEBHOOK_SECRET, drop_pending_updates=False)
        logging.info('Webhook configured: %s', url)

    async def on_shutdown():
        for task in tuple(background):
            task.cancel()
        if background:
            await asyncio.gather(*background, return_exceptions=True)
        await bot.session.close()

    dp.startup.register(on_startup)
    dp.shutdown.register(on_shutdown)
    dp.message.register(start, CommandStart())
    dp.message.register(cancel_admin, Command('canceladmin'))
    dp.message.register(cancel_help, Command('cancelhelp'))
    dp.callback_query.register(lambda q: check_subscription(q, bot), F.data == 'check')
    dp.callback_query.register(lambda q: vip_callback(q, bot), F.data.startswith('vip:'))
    dp.callback_query.register(lambda q: admin_callback(q, bot), F.data.startswith('ap:'))
    dp.message.register(lambda m: admin_reply(m, bot), F.from_user.id.in_(ADMINS) & F.reply_to_message)

    dp.message.register(profile, F.text == '👤 Profil')
    dp.message.register(balance, F.text == '💰 Balans')
    dp.message.register(lambda m: daily(m, bot), F.text == '🎁 Kunlik bonus')
    dp.message.register(lambda m: game(m, 'spin'), F.text == '🎡 Omad g‘ildiragi')
    dp.message.register(lambda m: game(m, 'box'), F.text == '🎁 Sirli quti')
    dp.message.register(lambda m: board(m, True), F.text == '🏆 Haftalik TOP')
    dp.message.register(lambda m: board(m, False), F.text == '🌟 Umumiy TOP')
    dp.message.register(lambda m: ref_link(m, bot), F.text == '🔗 Referal havola')
    dp.message.register(public_stats, F.text == '📊 Statistika')
    dp.message.register(history, F.text == '🧾 Pul tarixi')
    dp.message.register(lambda m: vip(m, bot), F.text == '🟩 VIP obuna')
    dp.message.register(help_button, F.text == 'ℹ️ Yordam')
    dp.message.register(lambda m: admin_panel(m), F.text == '🛠 ADMIN PANEL')
    # Stateful free-text handlers are deliberately last so they do not swallow menu buttons.
    dp.message.register(lambda m: admin_text(m, bot), F.from_user.id.in_(ADMINS) & F.text)
    dp.message.register(lambda m: help_message(m, bot), ~F.from_user.id.in_(ADMINS))

    app = web.Application()
    async def health(_request):
        return web.Response(text='Bot is running', status=200)
    app.router.add_get('/', health)
    SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET).register(app, path=WEBHOOK_PATH)
    setup_application(app, dp, bot=bot)
    logging.info('HTTP server starting on %s:%s', HOST, PORT)
    web.run_app(app, host=HOST, port=PORT)


async def admin_panel(m: Message):
    if m.from_user.id in ADMINS:
        await m.answer('🛠 <b>ADMIN PANEL</b>\nBo‘limni tanlang:', reply_markup=admin_kb())


if __name__ == '__main__':
    asyncio.run(main())
