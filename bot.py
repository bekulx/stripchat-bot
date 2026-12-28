import asyncio, logging, os, random, sqlite3
from datetime import datetime, timedelta, timezone
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, LabeledPrice, PreCheckoutQuery, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from aiohttp import web

TOKEN=os.getenv('BOT_TOKEN','').strip(); ADMINS={int(x) for x in os.getenv('ADMIN_IDS','').split(',') if x.strip().isdigit()}
REQ_CHANNEL=os.getenv('REQUIRED_CHANNEL_ID','').strip(); VIP_CHANNEL=os.getenv('VIP_CHANNEL_ID','').strip(); VIP_STARS=int(os.getenv('VIP_PRICE_STARS','0'))
DB=os.getenv('DB_PATH','bot.sqlite3'); TZ=timezone(timedelta(hours=5)); REF=1000
HOST=os.getenv('HOST','0.0.0.0').strip()
PORT=int(os.getenv('PORT','10000'))
WEBHOOK_PATH=os.getenv('WEBHOOK_PATH','/webhook/bot').strip() or '/webhook/bot'
if not WEBHOOK_PATH.startswith('/'): WEBHOOK_PATH='/'+WEBHOOK_PATH
WEBHOOK_BASE=os.getenv('WEBHOOK_URL','').strip().rstrip('/') or os.getenv('RENDER_EXTERNAL_URL','').strip().rstrip('/')
WEBHOOK_SECRET=os.getenv('WEBHOOK_SECRET_TOKEN','').strip() or None
LEVELS=[('Bronze',0,0),('Silver',5,2000),('Gold',15,5000),('Platinum',30,10000),('Diamond',50,20000)]
SPIN=[(500,40),(1000,25),(1500,15),(2500,10),(3500,7),(5000,3)]; BOX=[(5000,40),(7000,25),(10000,15),(15000,10),(20000,7),(30000,3)]
logging.basicConfig(level=logging.INFO)
def now(): return datetime.now(TZ)
def ts(): return now().isoformat()
def db():
 c=sqlite3.connect(DB); c.row_factory=sqlite3.Row; return c
def init():
 with db() as c: c.executescript('''CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,username TEXT,name TEXT,referrer INTEGER,balance INTEGER DEFAULT 0,refs INTEGER DEFAULT 0,level TEXT DEFAULT 'Bronze',streak INTEGER DEFAULT 0,daily TEXT,spin TEXT,box TEXT,vip_until TEXT,grace TEXT,vip TEXT DEFAULT 'inactive');
 CREATE TABLE IF NOT EXISTS rewards(id INTEGER PRIMARY KEY,user_id INTEGER,amount INTEGER,kind TEXT,note TEXT,at TEXT);
 CREATE TABLE IF NOT EXISTS referrals(new_id INTEGER PRIMARY KEY,referrer INTEGER,at TEXT);
 CREATE TABLE IF NOT EXISTS level_awards(user_id INTEGER,level TEXT,PRIMARY KEY(user_id,level));
 CREATE TABLE IF NOT EXISTS tasks(id INTEGER PRIMARY KEY,title TEXT,description TEXT,reward INTEGER,active INTEGER DEFAULT 1);
 CREATE TABLE IF NOT EXISTS pending(user_id INTEGER PRIMARY KEY,task_id INTEGER);
 CREATE TABLE IF NOT EXISTS submissions(task_id INTEGER,user_id INTEGER,proof TEXT,status TEXT DEFAULT 'pending',PRIMARY KEY(task_id,user_id));
 CREATE TABLE IF NOT EXISTS admin_log(id INTEGER PRIMARY KEY,admin INTEGER,user_id INTEGER,delta INTEGER,before INTEGER,after INTEGER,reason TEXT,at TEXT);
 CREATE TABLE IF NOT EXISTS weekly(week TEXT PRIMARY KEY,user_id INTEGER,amount INTEGER);
 CREATE TABLE IF NOT EXISTS payments(charge TEXT PRIMARY KEY,user_id INTEGER,stars INTEGER,expires TEXT);''')
def user(uid):
 with db() as c:return c.execute('SELECT * FROM users WHERE id=?',(uid,)).fetchone()
def award(uid,n,kind,note=''):
 with db() as c:
  c.execute('UPDATE users SET balance=balance+? WHERE id=?',(n,uid)); c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(uid,n,kind,note,ts()))
def choose(items): return random.choices([x[0] for x in items],weights=[x[1] for x in items])[0]
def level(n): return [x for x in LEVELS if n>=x[1]][-1]
def keyboard():
 return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text='👤 Profil'),KeyboardButton(text='💰 Balans')],[KeyboardButton(text='🎁 Kunlik bonus'),KeyboardButton(text='🎡 Omad g‘ildiragi')],[KeyboardButton(text='🎁 Sirli quti'),KeyboardButton(text='📋 Vazifalar')],[KeyboardButton(text='🏆 Haftalik TOP'),KeyboardButton(text='🌟 Umumiy TOP')],[KeyboardButton(text='⭐ VIP obuna'),KeyboardButton(text='📊 Statistika')],[KeyboardButton(text='🔗 Referal havola'),KeyboardButton(text='ℹ️ Yordam')]],resize_keyboard=True)
async def is_member(bot,uid):
 if not REQ_CHANNEL:return True
 try:return (await bot.get_chat_member(REQ_CHANNEL,uid)).status in ('member','administrator','creator')
 except Exception:return False
async def level_up(bot,uid):
 with db() as c:
  u=c.execute('SELECT refs,level FROM users WHERE id=?',(uid,)).fetchone()
  if not u:return
  old=next(i for i,x in enumerate(LEVELS) if x[0]==u['level']); new=level(u['refs']); ni=next(i for i,x in enumerate(LEVELS) if x[0]==new[0])
  if ni<=old:return
  c.execute('UPDATE users SET level=? WHERE id=?',(new[0],uid))
  for lv,_,bonus in LEVELS[old+1:ni+1]:
   if bonus and not c.execute('SELECT 1 FROM level_awards WHERE user_id=? AND level=?',(uid,lv)).fetchone():
    c.execute('INSERT INTO level_awards VALUES(?,?)',(uid,lv)); c.execute('UPDATE users SET balance=balance+? WHERE id=?',(bonus,uid)); c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(uid,bonus,'level',lv,ts()))
 try: await bot.send_message(uid,f'🏅 Yangi daraja: {new[0]}! Daraja bonusi balansga qo‘shildi.')
 except Exception: pass
async def verify_ref(bot,uid):
 if not await is_member(bot,uid):return
 with db() as c:
  u=c.execute('SELECT referrer FROM users WHERE id=?',(uid,)).fetchone()
  if not u or not u['referrer'] or c.execute('SELECT 1 FROM referrals WHERE new_id=?',(uid,)).fetchone():return
  ref=u['referrer']; c.execute('INSERT INTO referrals VALUES(?,?,?)',(uid,ref,ts()))
  for target in (uid,ref):c.execute('UPDATE users SET balance=balance+? WHERE id=?',(REF,target)); c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(target,REF,'referral',str(uid),ts()))
  c.execute('UPDATE users SET refs=refs+1 WHERE id=?',(ref,))
 await level_up(bot,ref)
 for target in (uid,ref):
  try:await bot.send_message(target,'🎉 Referal mukofoti: +1 000 so‘m')
  except Exception:pass
async def start(m:Message,bot:Bot):
 ref=None
 if len(m.text.split())>1 and m.text.split()[1].startswith('ref_'):
  try:ref=int(m.text.split()[1][4:])
  except ValueError:pass
 if ref==m.from_user.id:ref=None
 with db() as c:
  if not c.execute('SELECT 1 FROM users WHERE id=?',(m.from_user.id,)).fetchone():
   if ref and not c.execute('SELECT 1 FROM users WHERE id=?',(ref,)).fetchone():ref=None
   c.execute('INSERT INTO users(id,username,name,referrer) VALUES(?,?,?,?)',(m.from_user.id,m.from_user.username,m.from_user.first_name,ref))
 if await is_member(bot,m.from_user.id):await verify_ref(bot,m.from_user.id);await m.answer('Xush kelibsiz!',reply_markup=keyboard())
 else:
  kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='📢 Kanalga obuna bo‘lish',url=('https://t.me/'+REQ_CHANNEL.lstrip('@')) if REQ_CHANNEL.startswith('@') else 'https://t.me/')],[InlineKeyboardButton(text='✅ Obunani tekshirish',callback_data='check')]])
  await m.answer('Avval majburiy kanalga obuna bo‘ling.',reply_markup=kb)

async def check_subscription(q:CallbackQuery,bot:Bot):
 if await is_member(bot,q.from_user.id):
  await verify_ref(bot,q.from_user.id); await q.message.answer('Obuna tasdiqlandi!',reply_markup=keyboard()); await q.answer('Tasdiqlandi')
 else: await q.answer('Hali kanalga obuna bo‘lmagansiz.',show_alert=True)
async def weekly_award(bot):
 key=now().strftime('%G-W%V'); monday=(now().date()-timedelta(days=now().weekday())).isoformat()
 with db() as c:
  if c.execute('SELECT 1 FROM weekly WHERE week=?',(key,)).fetchone():return
  r=c.execute('SELECT referrer,COUNT(*) n FROM referrals WHERE substr(at,1,10)>=? GROUP BY referrer ORDER BY n DESC LIMIT 1',(monday,)).fetchone()
  if not r or r['n']<10:return
  c.execute('UPDATE users SET balance=balance+10000 WHERE id=?',(r['referrer'],)); c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(r['referrer'],10000,'weekly_top1',key,ts())); c.execute('INSERT INTO weekly VALUES(?,?,?)',(key,r['referrer'],10000))
 try: await bot.send_message(r['referrer'],'🏆 Haftalik TOP-1! Sizga 10 000 so‘m mukofot berildi.')
 except Exception:pass
async def weekly_worker(bot):
 while True:
  try:
   if now().weekday()==6 and now().hour==23 and now().minute>=59: await weekly_award(bot)
  except Exception:logging.exception('Weekly award error')
  await asyncio.sleep(30)

async def profile(m):
 u=user(m.from_user.id); nxt=next((x for x in LEVELS if x[1]>u['refs']),None)
 await m.answer(f"👤 Profil\nID: {u['id']}\nDaraja: {u['level']}\nReferallar: {u['refs']}\nBalans: {u['balance']:,} so‘m\n"+(f'Keyingi daraja: {nxt[0]}, yana {nxt[1]-u["refs"]} ta' if nxt else 'Eng yuqori daraja!'))
async def daily(m):
 u=user(m.from_user.id); last=datetime.fromisoformat(u['daily']) if u['daily'] else None
 if last and last.date()==now().date():return await m.answer('Bugungi bonusni oldingiz.')
 streak=u['streak']+1 if last and last.date()==now().date()-timedelta(days=1) else 1; n=500*streak+(2000 if streak%7==0 else 0)
 with db() as c:c.execute('UPDATE users SET streak=?,daily=?,balance=balance+? WHERE id=?',(streak,ts(),n,m.from_user.id));c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(m.from_user.id,n,'daily',str(streak),ts()))
 await m.answer(f'🎁 {streak}-kunlik bonus: +{n:,} so‘m')
async def game(m,kind):
 u=user(m.from_user.id); col='spin' if kind=='spin' else 'box'; wait=timedelta(hours=24) if col=='spin' else timedelta(days=7); last=datetime.fromisoformat(u[col]) if u[col] else None
 if last and now()-last<wait:return await m.answer('⏳ Hali vaqti kelmadi.')
 n=choose(SPIN if col=='spin' else BOX)
 with db() as c:c.execute(f'UPDATE users SET {col}=?,balance=balance+? WHERE id=?',(ts(),n,m.from_user.id));c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(m.from_user.id,n,col,'',ts()))
 await m.answer(f'🎉 Siz {n:,} so‘m yutdingiz!')
async def ref_link(m,bot):
 me=await bot.get_me();await m.answer(f'https://t.me/{me.username}?start=ref_{m.from_user.id}\nHar tasdiqlangan taklif uchun sizga va do‘stingizga 1 000 so‘m.')
async def board(m,weekly=False):
 with db() as c:
  if weekly:
   monday=(now().date()-timedelta(days=now().weekday())).isoformat();rows=c.execute('SELECT u.name,COUNT(*) n FROM referrals r JOIN users u ON u.id=r.referrer WHERE substr(r.at,1,10)>=? GROUP BY u.id ORDER BY n DESC LIMIT 10',(monday,)).fetchall()
  else:rows=c.execute('SELECT name,refs n FROM users ORDER BY refs DESC LIMIT 10').fetchall()
 await m.answer(('🏆 Haftalik TOP-10\n' if weekly else '🌟 Umumiy TOP-10\n')+('\n'.join(f"{i}. {r['name'] or 'User'} — {r['n']}" for i,r in enumerate(rows,1)) or 'Hozircha bo‘sh.'))
async def balance(m):
 u=user(m.from_user.id);await m.answer(f"Mukofot balansi: {u['balance']:,} so‘m. VIP raqamli obunasi faqat Telegram Stars orqali to‘lanadi.")
async def stats(m):
 with db() as c:r=c.execute('SELECT COALESCE(SUM(amount),0) n FROM rewards WHERE user_id=?',(m.from_user.id,)).fetchone()
 await m.answer(f"📊 Jami ishlangan mukofot: {r['n']:,} so‘m")
async def tasks(m):
 with db() as c:rows=c.execute('SELECT * FROM tasks WHERE active=1').fetchall()
 if not rows:return await m.answer('Faol vazifalar yo‘q.')
 for r in rows:await m.answer(f"📋 {r['title']}\n{r['description']}\nMukofot: {r['reward']} so‘m",reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Dalil yuborish',callback_data=f"task:{r['id']}")]]))
async def task_start(q):
 tid=int(q.data.split(':')[1])
 with db() as c:c.execute('INSERT OR REPLACE INTO pending VALUES(?,?)',(q.from_user.id,tid))
 await q.message.answer('Vazifa dalilini keyingi xabarda yuboring.');await q.answer()
async def proof(m,bot):
 # Dalil matn, rasm, video yoki hujjat bo‘lishi mumkin.
 with db() as c:
  pending=c.execute('SELECT task_id FROM pending WHERE user_id=?',(m.from_user.id,)).fetchone()
  if not pending:return False
  tid=int(pending['task_id'])
  if m.text and m.text.startswith('/'):
   await m.answer('Avval vazifa dalilini yuboring yoki /cancel bilan bekor qiling.')
   return True
  if m.photo: proof_value='photo:'+m.photo[-1].file_id
  elif m.video: proof_value='video:'+m.video.file_id
  elif m.document: proof_value='document:'+m.document.file_id
  elif m.text: proof_value='text:'+m.text
  else:
   await m.answer('Dalil sifatida matn, rasm, video yoki fayl yuboring.')
   return True
  try:
   c.execute('INSERT INTO submissions(task_id,user_id,proof) VALUES(?,?,?)',(tid,m.from_user.id,proof_value))
  except sqlite3.IntegrityError:
   await m.answer('Bu vazifa uchun dalil avval yuborilgan.')
   c.execute('DELETE FROM pending WHERE user_id=?',(m.from_user.id,))
   return True
  c.execute('DELETE FROM pending WHERE user_id=?',(m.from_user.id,))
 for admin_id in ADMINS:
  markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Tasdiqlash',callback_data=f'approve:{tid}:{m.from_user.id}'),InlineKeyboardButton(text='Rad etish',callback_data=f'reject:{tid}:{m.from_user.id}')]])
  caption=f'Vazifa dalili: user {m.from_user.id}, task {tid}'
  try:
   if m.photo or m.video or m.document:
    await bot.copy_message(admin_id,m.chat.id,m.message_id,caption=caption,reply_markup=markup)
   else:
    await bot.send_message(admin_id,caption+'\n'+m.text,reply_markup=markup)
  except Exception:
   logging.exception('Task proof admin delivery failed: %s',admin_id)
 await m.answer('✅ Dalil adminga yuborildi. Tekshiruv natijasi sizga xabar qilinadi.')
 return True
async def review(q):
 if q.from_user.id not in ADMINS:return await q.answer('Ruxsat yo‘q',show_alert=True)
 action,tid,uid=q.data.split(':');tid=int(tid);uid=int(uid)
 with db() as c:
  s=c.execute('SELECT status FROM submissions WHERE task_id=? AND user_id=?',(tid,uid)).fetchone()
  if not s or s['status']!='pending':return await q.answer('Allaqachon ko‘rilgan.')
  if action=='approve':
   t=c.execute('SELECT reward FROM tasks WHERE id=?',(tid,)).fetchone()
   if t:c.execute('UPDATE users SET balance=balance+? WHERE id=?',(t['reward'],uid));c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(uid,t['reward'],'task',str(tid),ts()))
  c.execute('UPDATE submissions SET status=? WHERE task_id=? AND user_id=?',('approved' if action=='approve' else 'rejected',tid,uid))
 await q.answer('Saqlandi')
 try:await q.bot.send_message(uid,'Vazifa tasdiqlandi!' if action=='approve' else 'Vazifa rad etildi.')
 except Exception:pass
async def vip(m,bot):
 if not VIP_CHANNEL or VIP_STARS<=0:return await m.answer('VIP_PRICE_STARS va VIP_CHANNEL_ID sozlamalarini kiriting.')
 await bot.send_invoice(m.chat.id,'VIP kanal — 30 kun','30 kunlik VIP obuna. Telegram Stars orqali.',f'vip:{m.from_user.id}','', 'XTR',[LabeledPrice(label='VIP 30 kun',amount=VIP_STARS)],subscription_period=2592000)
async def checkout(q):await q.answer(ok=q.invoice_payload==f'vip:{q.from_user.id}',error_message='To‘lov ma’lumoti xato.')
async def paid(m,bot):
 p=m.successful_payment
 if p.invoice_payload!=f'vip:{m.from_user.id}':return
 exp=getattr(p,'subscription_expiration_date',None);until=datetime.fromtimestamp(exp,TZ) if exp else now()+timedelta(days=30)
 with db() as c:c.execute("UPDATE users SET vip_until=?,grace=NULL,vip='active' WHERE id=?",(until.isoformat(),m.from_user.id));c.execute('INSERT OR IGNORE INTO payments VALUES(?,?,?,?)',(p.telegram_payment_charge_id,m.from_user.id,p.total_amount,until.isoformat()))
 try:
  link=await bot.create_chat_invite_link(VIP_CHANNEL,member_limit=1,expire_date=int((now()+timedelta(hours=1)).timestamp()));await m.answer('To‘lov qabul qilindi! VIP havola: '+link.invite_link)
 except Exception:await m.answer('To‘lov qabul qilindi, lekin havola yaratilmadi. Admin bilan bog‘laning.')
async def admin(m):
 if m.from_user.id in ADMINS:await m.answer('Buyruqlar: /balance USER_ID +1000 sabab\n/addtask Sarlavha | Tavsif | 1000\n/report')
async def adjust(m):
 if m.from_user.id not in ADMINS:return
 try:_,uid,delta,*reason=m.text.split();uid=int(uid);delta=int(delta);reason=' '.join(reason) or 'Admin'
 except Exception:return await m.answer('Format: /balance USER_ID +1000 sabab')
 with db() as c:
  u=c.execute('SELECT balance FROM users WHERE id=?',(uid,)).fetchone()
  if not u:return await m.answer('Foydalanuvchi topilmadi.')
  before=u['balance'];after=before+delta
  if after<0:return await m.answer('Balans manfiy bo‘la olmaydi.')
  c.execute('UPDATE users SET balance=? WHERE id=?',(after,uid));c.execute('INSERT INTO admin_log(admin,user_id,delta,before,after,reason,at) VALUES(?,?,?,?,?,?,?)',(m.from_user.id,uid,delta,before,after,reason,ts()))
  if delta>0:c.execute('INSERT INTO rewards(user_id,amount,kind,note,at) VALUES(?,?,?,?,?)',(uid,delta,'admin',reason,ts()))
 await m.answer(f'Balans yangilandi: {before} → {after}')
async def addtask(m):
 if m.from_user.id not in ADMINS:return
 try:title,desc,n=m.text.split(maxsplit=1)[1].split('|');n=int(n.strip())
 except Exception:return await m.answer('Format: /addtask Sarlavha | Tavsif | 1000')
 with db() as c:c.execute('INSERT INTO tasks(title,description,reward) VALUES(?,?,?)',(title.strip(),desc.strip(),n))
 await m.answer('Vazifa qo‘shildi.')
async def report(m):
 if m.from_user.id not in ADMINS:return
 with db() as c:n=c.execute('SELECT COUNT(*) n FROM users').fetchone()['n'];b=c.execute('SELECT COALESCE(SUM(balance),0) n FROM users').fetchone()['n']
 await m.answer(f'Foydalanuvchilar: {n}\nMukofot balansi: {b:,} so‘m')
async def expiry(bot):
 while True:
  try:
   with db() as c:rows=c.execute('SELECT id,vip_until,grace,vip FROM users WHERE vip_until IS NOT NULL').fetchall()
   for u in rows:
    end=datetime.fromisoformat(u['vip_until']);gr=datetime.fromisoformat(u['grace']) if u['grace'] else None
    if now()>=end and not gr and u['vip']=='active':
     gr=now()+timedelta(hours=24)
     with db() as c:c.execute("UPDATE users SET vip='grace',grace=? WHERE id=?",(gr.isoformat(),u['id']))
     try:await bot.send_message(u['id'],'VIP muddati tugadi. 24 soat ichida Stars orqali yangilang.')
     except Exception:pass
    elif gr and now()>=gr:
     try:await bot.ban_chat_member(VIP_CHANNEL,u['id']);await bot.unban_chat_member(VIP_CHANNEL,u['id'],only_if_banned=True)
     except Exception as e:logging.warning('VIP remove: %s',e)
     with db() as c:c.execute("UPDATE users SET vip='expired',grace=NULL WHERE id=?",(u['id'],))
  except Exception:logging.exception('Expiry task')
  await asyncio.sleep(300)
async def cancel_user_flow(m):
 with db() as c:c.execute('DELETE FROM pending WHERE user_id=?',(m.from_user.id,))
 await m.answer('Joriy amal bekor qilindi.',reply_markup=keyboard())

async def spin_button(m): await game(m,'spin')
async def box_button(m): await game(m,'box')
async def weekly_button(m): await board(m,True)
async def alltime_button(m): await board(m,False)
async def referral_button(m,bot): await ref_link(m,bot)
async def vip_button(m,bot): await vip(m,bot)
async def help_button(m):
 await m.answer('Yordam: kerakli bo‘limni menyudan tanlang.\nVazifa dalilini yuborishni bekor qilish: /cancel\nMuammo bo‘lsa admin bilan bog‘laning.')

def main():
 if not TOKEN:raise RuntimeError('BOT_TOKEN Environment Variable kiritilmagan')
 if not WEBHOOK_BASE:raise RuntimeError('WEBHOOK_URL yoki Render tomonidan beriladigan RENDER_EXTERNAL_URL kerak')
 init();bot=Bot(TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML));dp=Dispatcher()
 background_tasks=set()
 async def on_startup():
  # This handler runs inside aiohttp/aiogram's active event loop.
  for worker in (expiry(bot), weekly_worker(bot)):
   task=asyncio.create_task(worker)
   background_tasks.add(task)
   task.add_done_callback(background_tasks.discard)
  webhook_url=WEBHOOK_BASE if WEBHOOK_BASE.endswith(WEBHOOK_PATH) else WEBHOOK_BASE+WEBHOOK_PATH
  await bot.set_webhook(url=webhook_url, secret_token=WEBHOOK_SECRET, drop_pending_updates=False)
  logging.info('Webhook o‘rnatildi: %s', webhook_url)
 async def on_shutdown():
  for task in tuple(background_tasks): task.cancel()
  if background_tasks: await asyncio.gather(*background_tasks, return_exceptions=True)
  await bot.session.close()
 dp.startup.register(on_startup)
 dp.shutdown.register(on_shutdown)
 dp.message.register(start,CommandStart())
 dp.message.register(cancel_user_flow,Command('cancel'))
 dp.callback_query.register(lambda q:check_subscription(q,bot),F.data=='check')
 dp.callback_query.register(task_start,F.data.startswith('task:'))
 dp.callback_query.register(review,F.data.startswith(('approve:','reject:')))
 dp.pre_checkout_query.register(checkout);dp.message.register(paid,F.successful_payment)
 dp.message.register(admin,Command('admin'));dp.message.register(adjust,Command('balance'));dp.message.register(addtask,Command('addtask'));dp.message.register(report,Command('report'))
 dp.message.register(profile,F.text=='👤 Profil')
 dp.message.register(balance,F.text=='💰 Balans')
 dp.message.register(daily,F.text=='🎁 Kunlik bonus')
 dp.message.register(spin_button,F.text=='🎡 Omad g‘ildiragi')
 dp.message.register(box_button,F.text=='🎁 Sirli quti')
 dp.message.register(tasks,F.text=='📋 Vazifalar')
 dp.message.register(weekly_button,F.text=='🏆 Haftalik TOP')
 dp.message.register(alltime_button,F.text=='🌟 Umumiy TOP')
 dp.message.register(referral_button,F.text=='🔗 Referal havola')
 dp.message.register(stats,F.text=='📊 Statistika')
 dp.message.register(vip_button,F.text=='⭐ VIP obuna')
 dp.message.register(help_button,F.text=='ℹ️ Yordam')
 # Kutayotgan vazifa dalili: matn ham, media ham qabul qilinadi.
 dp.message.register(lambda m:proof(m,bot),F.text | F.photo | F.video | F.document)
 async def unknown_callback(q): await q.answer('Bu tugma eskirgan yoki mavjud emas. Menyudan qayta tanlang.',show_alert=True)
 dp.callback_query.register(unknown_callback)
 app=web.Application()
 async def health(_request): return web.Response(text='Bot is running',status=200)
 app.router.add_get('/',health)
 SimpleRequestHandler(dispatcher=dp,bot=bot,secret_token=WEBHOOK_SECRET).register(app,path=WEBHOOK_PATH)
 setup_application(app,dp,bot=bot)
 logging.info('HTTP server %s:%s da ishga tushmoqda',HOST,PORT)
 web.run_app(app,host=HOST,port=PORT)
if __name__=='__main__':main()
