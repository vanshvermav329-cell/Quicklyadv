"""
Quickly Selling bot: buyers pay (Telegram Stars) to get an ad posted or pinned
in your OTC groups, or buy a 7-day posting bundle across many OTCs in one click.

Setup:
  pip install "aiogram>=3.4"
  export BOT_TOKEN=123:abc
  export ADMIN_IDS=11111111,22222222      # your Telegram user id(s)
  python bot.py
Add the bot as admin (post + pin messages) in every OTC group, then use /addgroup.
"""
import asyncio, html, json, logging, math, os, sqlite3, time

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, FSInputFile, InputMediaPhoto, InlineKeyboardButton as Btn,
                           InlineKeyboardMarkup as Kb, LabeledPrice, Message,
                           PreCheckoutQuery)
from aiogram.utils.keyboard import InlineKeyboardBuilder

logging.basicConfig(level=logging.INFO)
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMINS = {int(x) for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}
BUNDLE_DAYS = 7
MAX_PER_DAY = 10
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
def cap(t):
    """Clean uppercase button labels."""
    return str(t).upper()


def fancy(t):
    """Bold-italic sans-serif Unicode letters (same style as the title)."""
    out = []
    for ch in str(t):
        if "A" <= ch <= "Z":
            out.append(chr(0x1D63C + ord(ch) - 65))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D656 + ord(ch) - 97))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + ord(ch) - 48))
        else:
            out.append(ch)
    return "".join(out)


STAR_ID = "5391165622795132751"
STAR = f'<tg-emoji emoji-id="{STAR_ID}">⭐</tg-emoji>'

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

# ---------------------------------------------------------------- database
db = sqlite3.connect(os.environ.get("DB_PATH", "bot.db"), check_same_thread=False)
db.row_factory = sqlite3.Row
db.executescript("""
CREATE TABLE IF NOT EXISTS groups(
  id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER UNIQUE,
  title TEXT, link TEXT, post_price INTEGER DEFAULT 50);
CREATE TABLE IF NOT EXISTS pins(
  group_id INTEGER, hours INTEGER, price INTEGER, PRIMARY KEY(group_id, hours));
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, kind TEXT, groups TEXT,
  hours INTEGER, src_chat INTEGER, src_msg INTEGER, price INTEGER, status TEXT);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_at INTEGER, action TEXT,
  chat_id INTEGER, src_chat INTEGER, src_msg INTEGER, msg_id INTEGER, hours INTEGER);
""")


def q(sql, *a):
    cur = db.execute(sql, a)
    db.commit()
    return cur


def get_setting(k, default):
    r = q("SELECT v FROM settings WHERE k=?", k).fetchone()
    return r["v"] if r else default


for _sql in ("ALTER TABLE groups ADD COLUMN emoji TEXT",
             "ALTER TABLE orders ADD COLUMN per_day INTEGER DEFAULT 1"):
    try:  # older databases: add new columns
        db.execute(_sql)
        db.commit()
    except sqlite3.OperationalError:
        pass

DEFAULT_ICONS = {"post": "5902163196537474955", "pin": "6089019283508040459",
                 "week": "5249461981546567129", "communities": "5363817109300200686"}


def icon(key):
    return get_setting("icon_" + key, DEFAULT_ICONS.get(key, "")) or None


def groups():
    return q("SELECT * FROM groups ORDER BY title").fetchall()


def pin_options(gid):
    return q("SELECT hours, price FROM pins WHERE group_id=? ORDER BY hours", gid).fetchall()


def price_for(kind, gids, hours, per_day=1):
    rows = [q("SELECT * FROM groups WHERE id=?", g).fetchone() for g in gids]
    if kind == "post":
        return sum(r["post_price"] for r in rows)
    if kind == "pin":
        r = q("SELECT price FROM pins WHERE group_id=? AND hours=?", gids[0], hours).fetchone()
        return r["price"]
    total = sum(r["post_price"] for r in rows) * BUNDLE_DAYS * per_day
    disc = int(get_setting("week_discount", "20"))
    return max(1, math.ceil(total * (100 - disc) / 100))


# ---------------------------------------------------------------- UI helpers
def main_menu():
    b = InlineKeyboardBuilder()
    b.button(text=cap("Post an ad"), callback_data="buy:post",
             icon_custom_emoji_id=icon("post"))
    b.button(text=cap("Buy a pin"), callback_data="buy:pin", icon_custom_emoji_id=icon("pin"))
    b.button(text=cap("Weekly bundle"), callback_data="buy:week",
             icon_custom_emoji_id=icon("week"))
    b.button(text=cap("Communities"), callback_data="communities",
             icon_custom_emoji_id=icon("communities"))
    b.adjust(1, 2, 1)
    return b.as_markup()


WELCOME = (
    '<tg-emoji emoji-id="6300772282281240689">🛍</tg-emoji> '
    "<b><i>𝙌𝙪𝙞𝙘𝙠𝙡𝙮 𝙎𝙚𝙡𝙡𝙞𝙣𝙜</i></b>\n\n"
    "<b>Your ads. The right audience.</b>\n"
    "<i>Post, pin or go weekly across top OTC groups.</i>\n\n"
    f"{STAR} <b>Pay with Telegram Stars</b> · <i>we post it for you.</i>"
)


class Buy(StatesGroup):
    ad = State()
    custom = State()


def group_picker(sel, kind, prices=True):
    b = InlineKeyboardBuilder()
    for g in groups():
        if kind == "pin":
            b.button(text=cap(g["title"]), callback_data=f"pg:{g['id']}",
                     icon_custom_emoji_id=g["emoji"])
        else:
            mark = "✅ " if g["id"] in sel else ""
            label = f"{mark}{cap(g['title'])}"
            if prices:
                label += f" · {cap(g['post_price'])} ⭐"
            ico = g["emoji"]
            b.button(text=label, callback_data=f"t:{g['id']}", icon_custom_emoji_id=ico)
    b.adjust(1)
    if kind != "pin":
        b.row(Btn(text=cap("Select all"), callback_data="all"),
              Btn(text=cap("Continue ›"), callback_data="go"))
    b.row(Btn(text=cap("‹ Menu"), callback_data="menu"))
    return b.as_markup()


# ---------------------------------------------------------------- user flow
@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    await state.clear()
    img = img_media("banner.png")
    if not img:
        return await m.answer(WELCOME, reply_markup=main_menu(), parse_mode="HTML")
    media, key = img
    sent = await m.answer_photo(media, caption=WELCOME, reply_markup=main_menu(),
                                parse_mode="HTML")
    remember(media, key, sent)


def img_media(name):
    """(file, cache_key) for an image sitting next to bot.py, or None."""
    path = os.path.join(BASE_DIR, name)
    if not os.path.exists(path):
        return None
    key = f"img_{name}_{int(os.path.getmtime(path))}"
    return (get_setting(key, "") or FSInputFile(path)), key


def remember(media, key, sent):
    """Cache Telegram's file_id so the image is only uploaded once."""
    if isinstance(media, FSInputFile) and isinstance(sent, Message) and sent.photo:
        q("INSERT OR REPLACE INTO settings VALUES(?,?)", key, sent.photo[-1].file_id)


async def show(msg, text, img=None, **kw):
    """Edit a screen; with img, also swap the banner picture."""
    try:
        if msg.photo:
            pic = img_media(img) if img else None
            if pic:
                media, key = pic
                try:
                    res = await msg.edit_media(
                        InputMediaPhoto(media=media, caption=text,
                                        parse_mode=kw.get("parse_mode")),
                        reply_markup=kw.get("reply_markup"))
                    remember(media, key, res)
                    return
                except TelegramBadRequest:
                    pass  # same picture already shown: just update the caption
            await msg.edit_caption(caption=text, **kw)
        else:
            await msg.edit_text(text, **kw)
    except TelegramBadRequest:
        pass


@dp.callback_query(F.data == "menu")
async def menu(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(c.message, WELCOME, img="banner.png", reply_markup=main_menu(),
               parse_mode="HTML")


@dp.callback_query(F.data == "communities")
async def communities(c: CallbackQuery):
    b = InlineKeyboardBuilder()
    for g in groups():
        if g["link"]:
            b.button(text=cap(g["title"]), url=g["link"], icon_custom_emoji_id=g["emoji"])
    b.adjust(2)
    b.row(Btn(text=cap("‹ Menu"), callback_data="menu"))
    await show(c.message, "<b>Active communities</b>\nTap one to open it.", img="banner.png",
                              reply_markup=b.as_markup(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("buy:"))
async def buy(c: CallbackQuery, state: FSMContext):
    kind = c.data.split(":")[1]
    if not groups():
        return await c.answer("No groups available yet.", show_alert=True)
    await state.update_data(kind=kind, sel=[], hours=0)
    text = {"post": "Select the OTCs you want to be posted in:",
            "pin": "Which group do you want to pin in?",
            "week": f"Select OTCs. You'll be posted once a day for {BUNDLE_DAYS} days "
                    f"({get_setting('week_discount', '20')}% bundle discount):"}[kind]
    await show(c.message, text, img="book.png",
               reply_markup=group_picker([], kind, kind != "week"),
                              parse_mode="HTML")


@dp.callback_query(F.data.startswith("t:"))
async def toggle(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    sel = d.get("sel", [])
    gid = int(c.data.split(":")[1])
    sel.remove(gid) if gid in sel else sel.append(gid)
    await state.update_data(sel=sel)
    await c.message.edit_reply_markup(
        reply_markup=group_picker(sel, d["kind"], d["kind"] != "week"))


@dp.callback_query(F.data == "all")
async def select_all(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    sel = [g["id"] for g in groups()]
    await state.update_data(sel=sel)
    await c.message.edit_reply_markup(
        reply_markup=group_picker(sel, d["kind"], d["kind"] != "week"))


@dp.callback_query(F.data == "go")
async def go(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    if not d.get("sel"):
        return await c.answer("Select at least one group.", show_alert=True)
    if d["kind"] == "week":
        base = sum(q("SELECT post_price FROM groups WHERE id=?", g).fetchone()[0]
                   for g in d["sel"])
        disc = int(get_setting("week_discount", "20"))
        b = InlineKeyboardBuilder()
        lines = []
        for n in (1, 2, 3):
            lines.append(f"{n} post{'s' if n > 1 else ''}/day · "
                         f"<b>{price_for('week', d['sel'], 0, n)}</b> {STAR}")
            b.button(text=cap(f"{n}/day · {price_for('week', d['sel'], 0, n)}"),
                     callback_data=f"pd:{n}", icon_custom_emoji_id=STAR_ID)
        b.button(text=cap("Custom"), callback_data="pd:custom")
        b.adjust(2)
        b.row(Btn(text=cap("‹ Back"), callback_data="buy:week"))
        note = f"{base} {STAR} per post × {BUNDLE_DAYS} days × posts/day"
        if disc:
            note += f", −{disc}% bundle discount"
        return await show(
            c.message, f"<b>Posts per day</b>\n\nPrices for {BUNDLE_DAYS} days:\n"
            "<blockquote>" + "\n".join(lines) + f"</blockquote>\n<i>{note}</i>",
            img="book.png", reply_markup=b.as_markup(), parse_mode="HTML")
    price = price_for(d["kind"], d["sel"], 0)
    await state.set_state(Buy.ad)
    await show(c.message, f"<b>Send your ad</b>\n\n<b>Total:</b> {price} {STAR}\n\n"
               f"{AD_RULES}", img="book.png", reply_markup=back_kb(), parse_mode="HTML")


async def ask_ad(msg, state, n, edit):
    await state.update_data(per_day=n)
    d = await state.get_data()
    price = price_for("week", d["sel"], 0, n)
    await state.set_state(Buy.ad)
    text = (f"<b>Send your ad</b>\n\n<b>{BUNDLE_DAYS} days · {n} post"
            f"{'s' if n > 1 else ''} a day</b>\n<b>Total:</b> {price} {STAR}\n\n{AD_RULES}")
    if edit:
        await show(msg, text, img="book.png", reply_markup=back_kb(), parse_mode="HTML")
    else:
        await msg.answer(text, reply_markup=back_kb(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("pd:"))
async def per_day(c: CallbackQuery, state: FSMContext):
    v = c.data.split(":")[1]
    if v == "custom":
        await state.set_state(Buy.custom)
        return await show(c.message, "<b>Custom posts per day</b>\n\nSend a number from "
                          f"1 to {MAX_PER_DAY}.", img="book.png", reply_markup=back_kb(),
                          parse_mode="HTML")
    await ask_ad(c.message, state, int(v), edit=True)


@dp.message(Buy.custom)
async def custom_per_day(m: Message, state: FSMContext):
    txt = (m.text or "").strip()
    if not txt.isdigit() or not 1 <= int(txt) <= MAX_PER_DAY:
        return await m.answer(f"Please send a number from 1 to {MAX_PER_DAY}.")
    await ask_ad(m, state, int(txt), edit=False)


@dp.callback_query(F.data.startswith("pg:"))
async def pin_group(c: CallbackQuery, state: FSMContext):
    gid = int(c.data.split(":")[1])
    opts = pin_options(gid)
    if not opts:
        return await c.answer("Pins aren't available for this group.", show_alert=True)
    await state.update_data(sel=[gid])
    b = InlineKeyboardBuilder()
    for o in opts:
        b.button(text=cap(f"{o['hours']}h · {o['price']}") + " ⭐",
                 callback_data=f"dur:{o['hours']}", icon_custom_emoji_id=icon("pin"))
    b.adjust(2)
    b.row(Btn(text=cap("‹ Back"), callback_data="buy:pin"))
    await show(c.message, "Choose pin duration:", img="book.png", reply_markup=b.as_markup())


@dp.callback_query(F.data.startswith("dur:"))
async def pin_duration(c: CallbackQuery, state: FSMContext):
    d = await state.get_data()
    hours = int(c.data.split(":")[1])
    await state.update_data(hours=hours)
    price = price_for("pin", d["sel"], hours)
    await state.set_state(Buy.ad)
    await show(c.message, f"<b>Send the message to pin</b>\n\n<b>{hours}h pin · {price} "
               f"{STAR}</b>\n\n{AD_RULES}", img="book.png", reply_markup=back_kb(),
               parse_mode="HTML")


AD_ID = "5384202205203033318"
AD_RULES = ("• One message: text, photo, video or GIF\n"
            "• Formatting and emoji stay as you send them")


def back_kb():
    return Kb(inline_keyboard=[[Btn(text=cap("‹ Back"), callback_data="menu")]])


def what_label(d):
    return {"post": "Ad post", "pin": f"Pinned ad · {d['hours']}h",
            "week": f"{BUNDLE_DAYS}-day bundle · {d.get('per_day', 1)}/day"}[d["kind"]]


def invoice_text(d):
    return "✨ " + fancy("Secure checkout")


@dp.message(Buy.ad)
async def got_ad(m: Message, state: FSMContext):
    d = await state.get_data()
    per_day = d.get("per_day", 1)
    price = price_for(d["kind"], d["sel"], d["hours"], per_day)
    oid = q("INSERT INTO orders(user_id,kind,groups,hours,src_chat,src_msg,price,status,per_day)"
            " VALUES(?,?,?,?,?,?,?,'pending',?)", m.from_user.id, d["kind"],
            json.dumps(d["sel"]), d["hours"], m.chat.id, m.message_id, price,
            per_day).lastrowid
    await state.clear()
    await m.answer(
        f'<tg-emoji emoji-id="{AD_ID}">📣</tg-emoji> <b><i>{what_label(d)}</i></b>\n'
        f"{STAR} <b><i>Pay with Telegram Stars</i></b>", parse_mode="HTML")
    await m.answer_invoice(
        title="🛍 " + fancy("Quickly Selling Order"), description=invoice_text(d),
        payload=str(oid), currency="XTR", provider_token="",
        prices=[LabeledPrice(label="Total", amount=price)])


@dp.pre_checkout_query()
async def pre_checkout(p: PreCheckoutQuery):
    await p.answer(ok=True)


@dp.message(F.successful_payment)
async def paid(m: Message):
    oid = int(m.successful_payment.invoice_payload)
    o = q("SELECT * FROM orders WHERE id=?", oid).fetchone()
    if not o or o["status"] != "pending":
        return
    q("UPDATE orders SET status='paid' WHERE id=?", oid)
    now = int(time.time())
    for gid in json.loads(o["groups"]):
        chat_id = q("SELECT chat_id FROM groups WHERE id=?", gid).fetchone()["chat_id"]
        if o["kind"] == "week":
            n = o["per_day"] or 1
            for i in range(BUNDLE_DAYS):
                for k in range(n):  # spread the day's posts evenly over 24h
                    add_job(now + i * 86400 + k * 86400 // n, "post", chat_id, o)
        else:
            add_job(now, o["kind"], chat_id, o)
    label = what_label({"kind": o["kind"], "hours": o["hours"],
                        "per_day": o["per_day"] or 1})
    await m.answer(
        f'<tg-emoji emoji-id="{AD_ID}">📣</tg-emoji> <b>Payment received</b>\n\n'
        "<i>Thank you! Your ad is scheduled and will go live shortly.</i>\n\n"
        f"<blockquote>Order #{oid} · {label} · {o['price']} {STAR}</blockquote>",
        parse_mode="HTML")
    for a in ADMINS:
        await bot.send_message(a, f"💰 Order #{oid} paid: {o['kind']} · {o['price']}⭐")


def add_job(run_at, action, chat_id, o):
    q("INSERT INTO jobs(run_at,action,chat_id,src_chat,src_msg,hours) VALUES(?,?,?,?,?,?)",
      run_at, action, chat_id, o["src_chat"], o["src_msg"], o["hours"])


# ---------------------------------------------------------------- scheduler
async def worker():
    while True:
        due = q("SELECT * FROM jobs WHERE run_at<=? ORDER BY run_at", int(time.time())).fetchall()
        for j in due:
            q("DELETE FROM jobs WHERE id=?", j["id"])
            try:
                if j["action"] in ("post", "pin"):
                    sent = await bot.copy_message(j["chat_id"], j["src_chat"], j["src_msg"])
                    if j["action"] == "pin":
                        await bot.pin_chat_message(j["chat_id"], sent.message_id,
                                                   disable_notification=False)
                        q("INSERT INTO jobs(run_at,action,chat_id,msg_id) VALUES(?,?,?,?)",
                          int(time.time()) + j["hours"] * 3600, "unpin",
                          j["chat_id"], sent.message_id)
                elif j["action"] == "unpin":
                    await bot.unpin_chat_message(j["chat_id"], j["msg_id"])
            except Exception as e:
                logging.exception("job failed")
                for a in ADMINS:
                    await bot.send_message(a, f"⚠️ Job {j['action']} failed in {j['chat_id']}: {e}")
        await asyncio.sleep(20)


# ---------------------------------------------------------------- admin
def admin_only(fn):
    async def wrap(m: Message):
        if m.from_user.id in ADMINS:
            try:
                await fn(m, m.text.split()[1:])
            except Exception as e:
                await m.answer(f"Error: {e}\nUsage: {fn.__doc__}")
    return wrap


@dp.message(Command("addgroup"))
@admin_only
async def addgroup(m, a):
    """/addgroup <chat_id> <post_price> <invite_link>"""
    chat = await bot.get_chat(int(a[0]))
    q("INSERT OR REPLACE INTO groups(chat_id,title,link,post_price) VALUES(?,?,?,?)",
      chat.id, chat.title, a[2] if len(a) > 2 else None, int(a[1]))
    await m.answer(f"Added {chat.title}")


@dp.message(Command("groups"))
@admin_only
async def list_groups(m, a):
    """/groups"""
    lines = []
    for g in groups():
        pins = ", ".join(f"{p['hours']}h={p['price']}" for p in pin_options(g["id"])) or "none"
        lines.append(f"#{g['id']} {g['title']}{' ✨' if g['emoji'] else ''} · post {g['post_price']}⭐ · pins: {pins}")
    await m.answer("\n".join(lines) or "No groups")


@dp.message(Command("setpost"))
@admin_only
async def setpost(m, a):
    """/setpost <group_id> <price>"""
    q("UPDATE groups SET post_price=? WHERE id=?", int(a[1]), int(a[0]))
    await m.answer("Updated")


@dp.message(Command("setpin"))
@admin_only
async def setpin(m, a):
    """/setpin <group_id> <hours> <price>"""
    q("INSERT OR REPLACE INTO pins VALUES(?,?,?)", int(a[0]), int(a[1]), int(a[2]))
    await m.answer("Updated")


@dp.message(Command("delpin"))
@admin_only
async def delpin(m, a):
    """/delpin <group_id> <hours>"""
    q("DELETE FROM pins WHERE group_id=? AND hours=?", int(a[0]), int(a[1]))
    await m.answer("Removed")


@dp.message(Command("setdiscount"))
@admin_only
async def setdiscount(m, a):
    """/setdiscount <percent for the weekly bundle>"""
    q("INSERT OR REPLACE INTO settings VALUES(?,?)", "week_discount", str(int(a[0])))
    await m.answer("Updated")


@dp.message(Command("delgroup"))
@admin_only
async def delgroup(m, a):
    """/delgroup <group_id>"""
    q("DELETE FROM groups WHERE id=?", int(a[0]))
    q("DELETE FROM pins WHERE group_id=?", int(a[0]))
    await m.answer("Removed")


@dp.message(Command("setemoji"))
@admin_only
async def setemoji(m, a):
    """/setemoji <group_id> <premium_emoji_id | none>"""
    val = None if a[1].lower() == "none" else a[1]
    if val and not val.isdigit():
        raise ValueError("emoji id must be a number")
    q("UPDATE groups SET emoji=? WHERE id=?", val, int(a[0]))
    await m.answer("Emoji updated" if val else "Emoji removed")


@dp.message(Command("seticon"))
@admin_only
async def seticon(m, a):
    """/seticon <post|pin|week|communities> <premium_emoji_id | none>"""
    if a[0] not in DEFAULT_ICONS:
        raise ValueError("key must be post, pin, week or communities")
    val = "" if a[1].lower() == "none" else a[1]
    if val and not val.isdigit():
        raise ValueError("emoji id must be a number")
    q("INSERT OR REPLACE INTO settings VALUES(?,?)", "icon_" + a[0], val)
    await m.answer("Menu icon updated")


@dp.message(Command("stats"))
@admin_only
async def stats(m, a):
    """/stats"""
    r = q("SELECT COUNT(*) n, COALESCE(SUM(price),0) s FROM orders WHERE status='paid'").fetchone()
    text = f"Paid orders: {r['n']}\nRevenue: {r['s']}⭐"
    try:  # live balance from Telegram (needs a recent aiogram)
        bal = await bot.get_my_star_balance()
        text += f"\nBot Stars balance: {bal.amount}⭐"
    except Exception:
        pass
    await m.answer(text)


async def main():
    asyncio.create_task(worker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
