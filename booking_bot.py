#!/usr/bin/env python3
"""
Telegram-бот для запису на послуги (демо для салону, майстра, репетитора).

Клієнт:  обирає послугу → день → вільний час → залишає ім'я й телефон → підтверджує.
         Бачить свої записи, може скасувати, отримує нагадування за 2 години.
Власник: одразу отримує сповіщення про нові записи й скасування,
         дивиться розклад на сьогодні й на тиждень, може скасувати запис.

Запуск:
  1. pip install -r requirements.txt
  2. Перший запуск створить файл config.txt — впишіть туди токен від @BotFather.
  3. py booking_bot.py
  4. Щоб стати власником, надішліть боту: /admin <секретне слово з config.txt>
"""

import asyncio
import html
import logging
import os
import sqlite3
import sys
from contextlib import closing
from datetime import date, datetime, time as dtime, timedelta

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup,
                      Update, BotCommand)
from telegram.constants import ParseMode
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler,
                          filters)

try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo("Europe/Kyiv")
except Exception:  # на Windows без пакета tzdata — беремо час комп'ютера
    TZ = None

# ======================= НАЛАШТУВАННЯ =======================
BUSINESS_NAME = "Студія краси «Demo»"
ADDRESS = "вул. Прикладна, 1 (демо-адреса)"
WORK_HOURS_TEXT = "Пн–Сб 10:00–19:00, неділя — вихідний"

SERVICES = [            # назва, ціна в грн (0 — безкоштовно)
    ("Стрижка", 400),
    ("Манікюр", 600),
    ("Масаж спини", 700),
    ("Консультація", 0),
]
WORK_START = dtime(10, 0)   # перший запис
WORK_END = dtime(19, 0)     # кінець робочого дня
SLOT_MINUTES = 60           # тривалість одного запису
DAYS_OFF = {6}              # вихідні: 0 — понеділок … 6 — неділя
DAYS_AHEAD = 7              # на скільки днів уперед можна записатися
MIN_LEAD_MINUTES = 30       # не пропонувати час, до якого лишилось менше
REMIND_BEFORE_MIN = 120     # за скільки хвилин нагадати клієнту

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.path.join(BASE_DIR, "bookings.db")
CONFIG_FILE = os.path.join(BASE_DIR, "config.txt")
# ============================================================

BTN_BOOK, BTN_MY, BTN_INFO, BTN_OWNER = "📅 Записатися", "🗂 Мої записи", "ℹ️ Контакти", "👀 Як це бачить власник"
BTN_TODAY, BTN_WEEK, BTN_CANCEL = "📋 Записи на сьогодні", "📆 Записи на тиждень", "Скасувати"
WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]

logging.basicConfig(format="[%(asctime)s] %(message)s", datefmt="%H:%M:%S", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")


# ------------------------------- конфіг -------------------------------

CONFIG_TEMPLATE = """# Токен від @BotFather (довгий рядок на зразок 123456789:AAE...)
BOT_TOKEN=ВСТАВТЕ_СЮДИ_ТОКЕН

# Секретне слово власника. Щоб отримувати сповіщення про записи, надішліть боту: /admin це_слово
ADMIN_CODE=змініть_це_слово
"""


def load_config():
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    cfg[k.strip().upper()] = v.strip().strip('"').strip("'")
    else:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            f.write(CONFIG_TEMPLATE)
    token = os.environ.get("BOT_TOKEN") or cfg.get("BOT_TOKEN", "")
    admin_code = os.environ.get("ADMIN_CODE") or cfg.get("ADMIN_CODE", "")
    if not token or token.startswith("ВСТАВТЕ") or ":" not in token:
        print(f"Відкрийте файл {CONFIG_FILE} у Блокноті, вставте токен від @BotFather після BOT_TOKEN=,")
        print("придумайте своє слово після ADMIN_CODE=, збережіть файл і запустіть бота ще раз.")
        sys.exit(1)
    if admin_code.startswith("змініть"):
        admin_code = ""
        print("Порада: впишіть своє слово в ADMIN_CODE у config.txt, щоб отримувати сповіщення про записи.")
    return token, admin_code


# ------------------------------- база -------------------------------

def db():
    con = sqlite3.connect(DB_FILE)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with closing(db()) as con, con:
        con.execute("""CREATE TABLE IF NOT EXISTS bookings(
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, username TEXT, name TEXT, phone TEXT,
            service TEXT, price INTEGER, day TEXT, slot TEXT, created TEXT,
            status TEXT DEFAULT 'active', reminded INTEGER DEFAULT 0)""")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS one_per_slot ON bookings(day, slot) WHERE status='active'")
        con.execute("CREATE TABLE IF NOT EXISTS admins(chat_id INTEGER PRIMARY KEY)")


def query(sql, args=()):
    with closing(db()) as con:
        return con.execute(sql, args).fetchall()


def execute(sql, args=()):
    with closing(db()) as con, con:
        return con.execute(sql, args).lastrowid


def admin_ids():
    return [r["chat_id"] for r in query("SELECT chat_id FROM admins")]


def is_admin(user_id):
    return user_id in admin_ids()


# ------------------------------- час і слоти -------------------------------

def now():
    return datetime.now(TZ).replace(tzinfo=None) if TZ else datetime.now()


def day_label(d):
    return f"{WEEKDAYS[d.weekday()]} {d.strftime('%d.%m')}"


def price_label(p):
    return "безкоштовно" if not p else f"{p} грн"


def all_slots():
    t = datetime.combine(date.today(), WORK_START)
    end = datetime.combine(date.today(), WORK_END)
    out = []
    while t + timedelta(minutes=SLOT_MINUTES) <= end:
        out.append(t.strftime("%H:%M"))
        t += timedelta(minutes=SLOT_MINUTES)
    return out


def free_slots(day_str):
    d = date.fromisoformat(day_str)
    if d.weekday() in DAYS_OFF:
        return []
    taken = {r["slot"] for r in query("SELECT slot FROM bookings WHERE day=? AND status='active'", (day_str,))}
    earliest = now() + timedelta(minutes=MIN_LEAD_MINUTES)
    return [s for s in all_slots()
            if s not in taken and datetime.combine(d, dtime.fromisoformat(s)) > earliest]


def bookable_days():
    today = now().date()
    days = [today + timedelta(days=i) for i in range(DAYS_AHEAD)]
    return [d for d in days if free_slots(d.isoformat())]


def booking_start(row):
    return datetime.combine(date.fromisoformat(row["day"]), dtime.fromisoformat(row["slot"]))


def booking_text(row, with_contacts=False):
    d = date.fromisoformat(row["day"])
    text = f"{day_label(d)} о {row['slot']} — {html.escape(row['service'])} ({price_label(row['price'])})"
    if with_contacts:
        user = f" @{html.escape(row['username'])}" if row["username"] else ""
        text += f"\n   👤 {html.escape(row['name'])}, 📞 {html.escape(row['phone'])}{user}"
    return text


# ------------------------------- клавіатури -------------------------------

def main_menu(user_id):
    rows = [[BTN_BOOK], [BTN_MY, BTN_INFO], [BTN_OWNER]]
    if is_admin(user_id):
        rows.append([BTN_TODAY, BTN_WEEK])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


def services_kb():
    rows = [[InlineKeyboardButton(f"{name} · {price_label(p)}", callback_data=f"svc:{i}")]
            for i, (name, p) in enumerate(SERVICES)]
    return InlineKeyboardMarkup(rows)


def days_kb(svc):
    days = bookable_days()
    buttons = [InlineKeyboardButton(day_label(d), callback_data=f"day:{svc}:{d.isoformat()}") for d in days]
    rows = [buttons[i:i + 3] for i in range(0, len(buttons), 3)]
    rows.append([InlineKeyboardButton("⬅️ Назад", callback_data="back:svc")])
    return InlineKeyboardMarkup(rows), bool(days)


def slots_kb(svc, day_str):
    slots = free_slots(day_str)
    buttons = [InlineKeyboardButton(s, callback_data=f"slot:{svc}:{day_str}:{s}") for s in slots]
    rows = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
    rows.append([InlineKeyboardButton("⬅️ Інший день", callback_data=f"svc:{svc}")])
    return InlineKeyboardMarkup(rows), bool(slots)


# ------------------------------- клієнт -------------------------------

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    user = update.effective_user
    await update.effective_message.reply_text(
        f"Вітаю, {html.escape(user.first_name or 'друже')}! 👋\n"
        f"Це бот для запису в <b>{BUSINESS_NAME}</b>.\n\n"
        "Оберіть послугу, день і зручний час — і ми чекатимемо на вас. "
        "За 2 години до візиту я нагадаю.",
        parse_mode=ParseMode.HTML, reply_markup=main_menu(user.id))


async def book(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.effective_message.reply_text("Оберіть послугу:", reply_markup=services_kb())


async def info(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = "\n".join(f"• {name} — {price_label(p)}" for name, p in SERVICES)
    await update.effective_message.reply_text(
        f"<b>{BUSINESS_NAME}</b>\n📍 {ADDRESS}\n🕙 {WORK_HOURS_TEXT}\n\n<b>Послуги:</b>\n{lines}",
        parse_mode=ParseMode.HTML)


async def my_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    rows = [r for r in query("SELECT * FROM bookings WHERE user_id=? AND status='active' ORDER BY day, slot",
                             (user_id,)) if booking_start(r) > now()]
    if not rows:
        await update.effective_message.reply_text("У вас немає майбутніх записів.\nНатисніть «📅 Записатися».")
        return
    text = "<b>Ваші записи:</b>\n" + "\n".join(f"• {booking_text(r)}" for r in rows)
    kb = [[InlineKeyboardButton(f"❌ Скасувати {day_label(date.fromisoformat(r['day']))} {r['slot']}",
                                callback_data=f"mycancel:{r['id']}")] for r in rows]
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))


async def owner_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    last = query("SELECT * FROM bookings WHERE user_id=? ORDER BY id DESC LIMIT 1", (user_id,))
    if last:
        sample = "🆕 <b>Новий запис</b>\n" + booking_text(last[0], with_contacts=True)
    else:
        sample = ("🆕 <b>Новий запис</b>\nПт 12.12 о 15:00 — Манікюр (600 грн)\n"
                  "   👤 Олена, 📞 +380 67 123 45 67 @olena")
    await update.effective_message.reply_text(
        "Так виглядає бот для власника:\n\n"
        "1️⃣ Щойно клієнт записується, власник отримує повідомлення:\n\n"
        f"{sample}\n\n"
        "2️⃣ Кнопки «📋 Записи на сьогодні» і «📆 Записи на тиждень» показують розклад з іменами й телефонами.\n"
        "3️⃣ Будь-який запис можна скасувати однією кнопкою — клієнт отримає повідомлення.\n"
        "4️⃣ Про скасування клієнтом власник теж дізнається одразу.\n\n"
        "Послуги, ціни, робочі години й вихідні налаштовуються під ваш бізнес. "
        "Можна додати оплату, кількох майстрів, Google Таблицю з записами тощо.",
        parse_mode=ParseMode.HTML)


async def ask_name(message, context, first_name):
    context.user_data["step"] = "name"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"✅ {first_name}", callback_data="name:tg")]]) if first_name else None
    await message.reply_text("Як до вас звертатися? Напишіть ім'я" + (" або натисніть кнопку." if kb else "."),
                             reply_markup=kb)


async def ask_phone(message, context):
    context.user_data["step"] = "phone"
    kb = ReplyKeyboardMarkup([[KeyboardButton("📱 Надіслати мій номер", request_contact=True)], [BTN_CANCEL]],
                             resize_keyboard=True, one_time_keyboard=True)
    await message.reply_text("Залиште номер телефону: натисніть кнопку нижче або напишіть його.", reply_markup=kb)


async def show_confirm(message, context, user_id):
    p = context.user_data["pending"]
    context.user_data["step"] = "confirm"
    await message.reply_text("Дякую! 🙌", reply_markup=main_menu(user_id))
    d = date.fromisoformat(p["day"])
    await message.reply_text(
        "<b>Перевірте запис:</b>\n"
        f"💇 {html.escape(p['service'])} ({price_label(p['price'])})\n"
        f"📅 {day_label(d)} о {p['slot']}\n"
        f"👤 {html.escape(p['name'])}\n📞 {html.escape(p['phone'])}",
        parse_mode=ParseMode.HTML,
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Підтвердити", callback_data="ok"),
                                            InlineKeyboardButton("❌ Скасувати", callback_data="abort")]]))


def clean_phone(text):
    digits = "".join(ch for ch in text if ch.isdigit())
    if not 10 <= len(digits) <= 15:
        return None
    return ("+" if text.strip().startswith("+") or len(digits) > 10 else "") + digits


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    user = update.effective_user
    menu = {BTN_BOOK: book, BTN_MY: my_bookings, BTN_INFO: info, BTN_OWNER: owner_view,
            BTN_TODAY: admin_today, BTN_WEEK: admin_week}
    if text in menu:
        context.user_data.pop("step", None)
        await menu[text](update, context)
        return
    if text == BTN_CANCEL:
        context.user_data.clear()
        await update.message.reply_text("Запис скасовано.", reply_markup=main_menu(user.id))
        return
    step = context.user_data.get("step")
    if step == "name":
        if not 2 <= len(text) <= 40:
            await update.message.reply_text("Напишіть, будь ласка, ім'я (від 2 до 40 символів).")
            return
        context.user_data["pending"]["name"] = text
        await ask_phone(update.message, context)
    elif step == "phone":
        phone = clean_phone(text)
        if not phone:
            await update.message.reply_text("Схоже, це не номер телефону. Приклад: +380671234567")
            return
        context.user_data["pending"]["phone"] = phone
        await show_confirm(update.message, context, user.id)
    else:
        await update.message.reply_text("Оберіть дію в меню нижче 👇", reply_markup=main_menu(user.id))


async def on_contact(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("step") != "phone":
        return
    phone = update.message.contact.phone_number
    context.user_data["pending"]["phone"] = phone if phone.startswith("+") else "+" + phone
    await show_confirm(update.message, context, update.effective_user.id)


# ------------------------------- кнопки -------------------------------

async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    user = update.effective_user
    await q.answer()

    if data == "back:svc":
        await q.edit_message_text("Оберіть послугу:", reply_markup=services_kb())

    elif data.startswith("svc:"):
        svc = int(data.split(":")[1])
        kb, any_days = days_kb(svc)
        name, price = SERVICES[svc]
        text = (f"<b>{html.escape(name)}</b> · {price_label(price)}\nОберіть день:" if any_days
                else "На найближчий тиждень вільного часу немає 😔 Спробуйте пізніше.")
        await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb)

    elif data.startswith("day:"):
        _, svc, day_str = data.split(":")
        kb, any_slots = slots_kb(int(svc), day_str)
        d = date.fromisoformat(day_str)
        text = f"{day_label(d)} — оберіть час:" if any_slots else f"{day_label(d)} вже все зайнято. Оберіть інший день."
        await q.edit_message_text(text, reply_markup=kb)

    elif data.startswith("slot:"):
        _, svc, day_str, hh, mm = data.split(":")
        slot = f"{hh}:{mm}"
        if slot not in free_slots(day_str):
            kb, _ = slots_kb(int(svc), day_str)
            await q.edit_message_text("Цей час щойно зайняли 😔 Оберіть інший:", reply_markup=kb)
            return
        name, price = SERVICES[int(svc)]
        context.user_data["pending"] = {"service": name, "price": price, "day": day_str, "slot": slot}
        await q.edit_message_text(f"✅ {html.escape(name)}, {day_label(date.fromisoformat(day_str))} о {slot}",
                                  parse_mode=ParseMode.HTML)
        await ask_name(q.message, context, user.first_name)

    elif data == "name:tg":
        if context.user_data.get("step") != "name":
            return
        context.user_data["pending"]["name"] = user.first_name
        await q.edit_message_reply_markup(None)
        await ask_phone(q.message, context)

    elif data == "ok":
        p = context.user_data.get("pending")
        if context.user_data.get("step") != "confirm" or not p:
            await q.edit_message_text("Цей запис уже неактуальний. Натисніть «📅 Записатися», щоб почати знову.")
            return
        if p["slot"] not in free_slots(p["day"]):
            context.user_data.clear()
            await q.edit_message_text("На жаль, цей час щойно зайняли 😔 Натисніть «📅 Записатися» і оберіть інший.")
            return
        try:
            start_at = datetime.combine(date.fromisoformat(p["day"]), dtime.fromisoformat(p["slot"]))
            soon = int(start_at - now() <= timedelta(minutes=REMIND_BEFORE_MIN))  # записалися впритул — не нагадуємо
            bid = execute("INSERT INTO bookings(user_id, username, name, phone, service, price, day, slot, created, "
                          "reminded) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (user.id, user.username, p["name"], p["phone"], p["service"], p["price"],
                           p["day"], p["slot"], now().isoformat(timespec="seconds"), soon))
        except sqlite3.IntegrityError:
            context.user_data.clear()
            await q.edit_message_text("На жаль, цей час щойно зайняли 😔 Натисніть «📅 Записатися» і оберіть інший.")
            return
        context.user_data.clear()
        row = query("SELECT * FROM bookings WHERE id=?", (bid,))[0]
        await q.edit_message_text(f"🎉 <b>Ви записані!</b>\n{booking_text(row)}\n📍 {ADDRESS}\n\n"
                                  "Я нагадаю за 2 години. Скасувати можна в «🗂 Мої записи».",
                                  parse_mode=ParseMode.HTML)
        log.info("Новий запис #%s: %s %s %s", bid, p["day"], p["slot"], p["service"])
        await notify_admins(context, "🆕 <b>Новий запис</b>\n" + booking_text(row, with_contacts=True))

    elif data == "abort":
        context.user_data.clear()
        await q.edit_message_text("Запис скасовано. Коли будете готові — натисніть «📅 Записатися».")

    elif data.startswith("mycancel:"):
        bid = int(data.split(":")[1])
        rows = query("SELECT * FROM bookings WHERE id=? AND user_id=? AND status='active'", (bid, user.id))
        if not rows:
            await q.edit_message_text("Цей запис уже скасовано.")
            return
        execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
        await q.edit_message_text(f"Запис скасовано:\n{booking_text(rows[0])}", parse_mode=ParseMode.HTML)
        log.info("Клієнт скасував запис #%s", bid)
        await notify_admins(context, "🚫 <b>Клієнт скасував запис</b>\n" + booking_text(rows[0], with_contacts=True))

    elif data.startswith("admcancel:"):
        if not is_admin(user.id):
            return
        bid = int(data.split(":")[1])
        rows = query("SELECT * FROM bookings WHERE id=? AND status='active'", (bid,))
        if not rows:
            await q.edit_message_text("Цей запис уже скасовано.")
            return
        execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
        await q.edit_message_text(f"Скасовано:\n{booking_text(rows[0], with_contacts=True)}", parse_mode=ParseMode.HTML)
        log.info("Власник скасував запис #%s", bid)
        try:
            await context.bot.send_message(rows[0]["user_id"],
                                           f"😔 Ваш запис скасовано адміністратором:\n{booking_text(rows[0])}\n"
                                           "Оберіть інший час у «📅 Записатися».", parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("Не вдалося повідомити клієнта: %s", e)


# ------------------------------- власник -------------------------------

async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code = context.bot_data.get("admin_code")
    user_id = update.effective_user.id
    if not code:
        await update.message.reply_text("Режим власника вимкнено: у config.txt не вказано ADMIN_CODE.")
        return
    if " ".join(context.args).strip() != code:
        await update.message.reply_text("Невірне слово.")
        return
    execute("INSERT OR IGNORE INTO admins(chat_id) VALUES(?)", (user_id,))
    log.info("Новий власник: %s", user_id)
    await update.message.reply_text("✅ Готово! Тепер ви отримуватимете сповіщення про записи й скасування.",
                                    reply_markup=main_menu(user_id))


async def show_schedule(update, title, rows):
    if not rows:
        await update.effective_message.reply_text(f"{title}: записів немає.")
        return
    text = f"<b>{title}</b>\n" + "\n".join(f"• {booking_text(r, with_contacts=True)}" for r in rows)
    kb = [[InlineKeyboardButton(f"❌ {day_label(date.fromisoformat(r['day']))} {r['slot']} {r['name'][:15]}",
                                callback_data=f"admcancel:{r['id']}")] for r in rows[:30]]
    await update.effective_message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=InlineKeyboardMarkup(kb))


async def admin_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    rows = query("SELECT * FROM bookings WHERE day=? AND status='active' ORDER BY slot", (now().date().isoformat(),))
    await show_schedule(update, "Записи на сьогодні", rows)


async def admin_week(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    today = now().date()
    rows = query("SELECT * FROM bookings WHERE day>=? AND day<? AND status='active' ORDER BY day, slot",
                 (today.isoformat(), (today + timedelta(days=DAYS_AHEAD)).isoformat()))
    await show_schedule(update, "Записи на тиждень", rows)


async def notify_admins(context, text):
    for chat_id in admin_ids():
        try:
            await context.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        except Exception as e:
            log.warning("Не вдалося надіслати власнику %s: %s", chat_id, e)


# ------------------------------- нагадування -------------------------------

async def send_reminders(bot):
    n = now()
    for r in query("SELECT * FROM bookings WHERE status='active' AND reminded=0"):
        start_at = booking_start(r)
        if start_at <= n:
            execute("UPDATE bookings SET reminded=1 WHERE id=?", (r["id"],))
        elif start_at <= n + timedelta(minutes=REMIND_BEFORE_MIN):
            try:
                await bot.send_message(r["user_id"], f"⏰ Нагадування: сьогодні о {r['slot']} — "
                                                     f"{html.escape(r['service'])}.\n📍 {ADDRESS}\nЧекаємо на вас!")
            except Exception as e:
                log.warning("Не вдалося надіслати нагадування: %s", e)
            execute("UPDATE bookings SET reminded=1 WHERE id=?", (r["id"],))


async def reminder_loop(app: Application):
    while True:
        try:
            await send_reminders(app.bot)
        except Exception as e:
            log.warning("Помилка нагадувань: %s", e)
        await asyncio.sleep(60)


async def post_init(app: Application):
    await app.bot.set_my_commands([BotCommand("start", "Головне меню"), BotCommand("book", "Записатися"),
                                   BotCommand("my", "Мої записи"), BotCommand("info", "Контакти й ціни")])
    app.bot_data["reminder_task"] = asyncio.create_task(reminder_loop(app))
    me = await app.bot.get_me()
    log.info("Бот @%s запущено. Зупинити: Ctrl+C", me.username)


async def post_shutdown(app: Application):
    task = app.bot_data.get("reminder_task")
    if task:
        task.cancel()


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.warning("Помилка: %s", context.error)


def build_app(token, admin_code):
    app = Application.builder().token(token).post_init(post_init).post_shutdown(post_shutdown).build()
    app.bot_data["admin_code"] = admin_code
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("book", book))
    app.add_handler(CommandHandler("my", my_bookings))
    app.add_handler(CommandHandler("info", info))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.CONTACT, on_contact))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def main():
    token, admin_code = load_config()
    init_db()
    build_app(token, admin_code).run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
