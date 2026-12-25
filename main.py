import os
import math
import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request, HTTPException
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    PreCheckoutQueryHandler, ContextTypes, filters
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("metro-shop")

BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7605322816"))
DATABASE_URL = os.environ["DATABASE_URL"]
RENDER_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]

PRODUCTS = [
    (1_000_000, 15),
    (2_000_000, 30),
    (5_000_000, 75),
    (10_000_000, 150),
    (20_000_000, 300),
]

# Temporary conversation state; durable orders and payments are in PostgreSQL.
user_state = {}

def db():
    return psycopg.connect(DATABASE_URL, sslmode="require")

def init_db():
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id BIGSERIAL PRIMARY KEY,
                telegram_user_id BIGINT NOT NULL,
                username TEXT,
                game_id TEXT NOT NULL,
                metro_amount BIGINT NOT NULL,
                stars INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'awaiting_payment',
                telegram_payment_charge_id TEXT UNIQUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                paid_at TIMESTAMPTZ,
                completed_at TIMESTAMPTZ
            )
        """)

def create_order(user_id, username, game_id, amount, stars):
    with db() as conn:
        row = conn.execute(
            """INSERT INTO orders
               (telegram_user_id, username, game_id, metro_amount, stars)
               VALUES (%s, %s, %s, %s, %s) RETURNING id""",
            (user_id, username, game_id, amount, stars)
        ).fetchone()
        return row[0]

def mark_paid(order_id, charge_id):
    with db() as conn:
        conn.execute(
            """UPDATE orders SET status='paid', telegram_payment_charge_id=%s,
               paid_at=NOW() WHERE id=%s AND status='awaiting_payment'""",
            (charge_id, order_id)
        )

def get_order(order_id):
    with db() as conn:
        return conn.execute(
            """SELECT id, telegram_user_id, username, game_id, metro_amount,
                      stars, status, created_at
               FROM orders WHERE id=%s""", (order_id,)
        ).fetchone()

def list_orders(limit=15):
    with db() as conn:
        return conn.execute(
            """SELECT id, telegram_user_id, game_id, metro_amount, stars, status
               FROM orders ORDER BY id DESC LIMIT %s""", (limit,)
        ).fetchall()

def complete_order(order_id):
    with db() as conn:
        cur = conn.execute(
            """UPDATE orders SET status='completed', completed_at=NOW()
               WHERE id=%s AND status='paid' RETURNING id""", (order_id,)
        )
        return cur.fetchone() is not None

def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛒 Купить Metro", callback_data="catalog")],
        [InlineKeyboardButton("📦 Мои заказы", callback_data="myorders")],
        [InlineKeyboardButton("🆘 Поддержка", url="https://t.me/")],
    ])

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
                    "Выбери пакет Metro. Минимальный заказ — 1 000 000.\nЦена — 15 ⭐ за каждый миллион.",
        reply_markup=main_menu()
    )

async def show_catalog(query):
    rows = []
    for amount, stars in PRODUCTS:
        rows.append([InlineKeyboardButton(
            f"{amount:,} Metro — {stars} ⭐".replace(",", " "),
            callback_data=f"buy:{amount}"
        )])
    rows.append([InlineKeyboardButton("✨ Своя сумма", callback_data="custom")])
    await query.edit_message_text(
        "🛒 Каталог PUBG METRO SHOP Выбери пакет:",
        reply_markup=InlineKeyboardMarkup(rows)
    )

async def callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data == "catalog":
        await show_catalog(q)
        return

    if data.startswith("buy:"):
        amount = int(data.split(":")[1])
        user_state[q.from_user.id] = {"amount": amount}
        await q.edit_message_text(
            f"🛒 PUBG METRO SHOP"
            f"🔥 Отличный выбор!"
            f"📦 Твой заказ: {amount:,} Metro"
            f"🆔 Введи свой PUBG Mobile ID ниже."
          f"👥 Ожидайте добавления в друзья!".replace(",", " "),
                        reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад в каталог", callback_data="catalog")]
            ])
        )
        return
    if data == "custom":
        user_state[q.from_user.id] = {"awaiting_amount": True}
        await q.edit_message_text(
            "✨ Введи нужное количество Metro цифрами.\n"
            "Минимум — 1 000 000 Metro.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Назад в каталог", callback_data="catalog")]
            ])
        )
        return

    if data == "myorders":
        with db() as conn:
            rows = conn.execute(
                """SELECT id, metro_amount, stars, status FROM orders
                   WHERE telegram_user_id=%s ORDER BY id DESC LIMIT 10""",
                (q.from_user.id,)
            ).fetchall()
        if not rows:
            await q.edit_message_text("У тебя пока нет заказов.", reply_markup=main_menu())
        else:
            lines = ["📦 Твои последние заказы:"]
            for r in rows:
                lines.append(f"#{r[0]} · {r[1]:,} Metro · {r[2]} ⭐ · {r[3]}".replace(",", " "))
            await q.edit_message_text("\\n".join(lines), reply_markup=main_menu())
        return

    if data.startswith("done:"):
        if q.from_user.id != ADMIN_ID:
            await q.answer("Нет доступа", show_alert=True)
            return
        order_id = int(data.split(":")[1])
        if complete_order(order_id):
            order = get_order(order_id)
            await q.edit_message_text(f"✅ Заказ #{order_id} отмечен как выполненный.")
            try:
                await context.bot.send_message(
                    chat_id=order[1],
                    text=f"✅ Твой заказ #{order_id} выполнен. Спасибо за покупку!"
                )
            except Exception:
                log.exception("Could not notify customer")
        else:
            await q.answer("Заказ не найден или уже обработан", show_alert=True)

async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    state = user_state.get(uid)
    if not state:
        await update.message.reply_text("Нажми «Купить Metro», чтобы начать.", reply_markup=main_menu())
        return

    value = update.message.text.strip()

    if state.get("awaiting_amount"):
        if not value.isdigit():
            await update.message.reply_text("Введи количество только цифрами.")
            return
        amount = int(value)
        if amount < 1_000_000:
            await update.message.reply_text("Минимальный заказ — 1 000 000 Metro. Попробуй ещё раз.")
            return
        if amount > 1_000_000_000_000:
            await update.message.reply_text("Слишком большое количество. Обратись в поддержку.")
            return
        state.clear()
        state["amount"] = amount
        await update.message.reply_text("Теперь отправь свой PUBG Mobile ID цифрами.")
        return

    if "amount" in state and "game_id" not in state:
        if not value.isdigit() or not (5 <= len(value) <= 15):
            await update.message.reply_text(
                "Проверь ID: он должен содержать от 5 до 15 цифр. Отправь ID ещё раз."
            )
            return

        amount = state["amount"]
        stars = math.ceil(amount / 1_000_000 * 15)
        game_id = value
         

        order_id = create_order(
            uid, update.effective_user.username, game_id, amount, stars
        )

        state.clear()

        confirm_text = (
            "🛒 ПРОВЕРКА ЗАКАЗА\n\n"
            f"🎮 PUBG ID: {game_id}\n"
            f"📦 Количество: {amount:,} Metro\n"
            f"⭐ Стоимость: {stars} Telegram Stars\n\n"
            "━━━━━━━━━━━━━━━\n"
            "✅ Формат PUBG ID проверен.\n\n"
            "⚠️ Пожалуйста, проверь PUBG ID "
            "перед оплатой. Автоматическая проверка "
            "существования игрового аккаунта недоступна.\n\n"
            "Готов оформить заказ?"
        )

        await update.message.reply_text(
            confirm_text,
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(
                    "Оплатить ⭐",
                    callback_data=f"invoice:{order_id}"
                )],
                [InlineKeyboardButton(
                    "Отмена",
                    callback_data="catalog"
                )]
            ])
        )
        return

    await update.message.reply_text("Начни с кнопки «Купить Metro».", reply_markup=main_menu())

async def invoice_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    if not q.data.startswith("invoice:"):
        return
    order_id = int(q.data.split(":")[1])
    order = get_order(order_id)
    if not order or order[1] != q.from_user.id or order[6] != "awaiting_payment":
        await q.edit_message_text("Заказ недоступен. Начни оформление заново.")
        return
    await context.bot.send_invoice(
        chat_id=q.from_user.id,
        title="PUBG METRO SHOP",
        description=f"{order[4]:,} Metro для PUBG Mobile".replace(",", " "),
        payload=f"metro-order:{order_id}",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice("Metro", order[5])]
    )
    await q.edit_message_text("Счёт Telegram Stars отправлен. Оплати его, чтобы подтвердить заказ.")

async def precheckout(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.pre_checkout_query
    try:
        order_id = int(q.invoice_payload.split(":")[1])
        order = get_order(order_id)
        valid = (
            order and order[1] == q.from_user.id and
            order[6] == "awaiting_payment" and
            order[5] == q.total_amount and q.currency == "XTR"
        )
    except Exception:
        valid = False
    await q.answer(ok=bool(valid), error_message=None if valid else "Заказ недействителен. Создай новый заказ.")

async def successful_payment(update: Update, context: ContextTypes.DEFAULT_TYPE):
    payment = update.message.successful_payment
    try:
        order_id = int(payment.invoice_payload.split(":")[1])
        order = get_order(order_id)
        if not order or order[1] != update.effective_user.id or order[5] != payment.total_amount:
            log.error("Payment/order mismatch: %s", order_id)
            return
        mark_paid(order_id, payment.telegram_payment_charge_id)
        await update.message.reply_text(
            f"✅ Оплата получена! Заказ #{order_id} передан администратору. "
            "Выдача Metro выполняется вручную."
        )
        admin_text = (
            f"💰 НОВАЯ ОПЛАТА · Заказ #{order_id}\\n\\n"
            f"PUBG ID: {order[3]}\\n"
            f"Metro: {order[4]:,}\\n"
            f"Оплата: {order[5]} ⭐\\n"
            f"Покупатель: {order[1]} (@{order[2] or 'без username'})"
        ).replace(",", " ")
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=admin_text,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Отметить выполненным", callback_data=f"done:{order_id}")
            ]])
        )
    except Exception:
        log.exception("Payment processing failed")


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_ID:
        await update.message.reply_text("⛔ Нет доступа.")
        return

    rows = list_orders()

    if not rows:
        await update.message.reply_text("📭 Заказов пока нет.")
        return

        lines = [
        "👑 PUBG METRO SHOP",
        "━━━━━━━━━━━━━━",
        "📂 ПОСЛЕДНИЕ ЗАКАЗЫ",
        ""
    ]

        keyboard = []

    for r in rows:
        status_value = str(r[5]) if len(r) > 5 else "awaiting_payment"

        status = {
            "awaiting_payment": "⏳ Ожидает оплаты",
            "paid": "💰 Оплачен",
            "completed": "✅ Выполнен"
        }.get(status_value, status_value)

        lines.append(
            f"🧾 ЗАКАЗ №{r[0]}\n"
            f"🎮 PUBG ID: {r[2]}\n"
            f"📦 Metro: {r[3]}\n"
            f"⭐ Цена: {r[4]} Stars\n"
            f"📌 Статус: {status}\n"
            "━━━━━━━━━━━━━━"
        )

        if status_value == "paid":
            keyboard.append([
                InlineKeyboardButton(
                    f"✅ Выполнить заказ №{r[0]}",
                    callback_data=f"done:{r[0]}"
                )
            ])

        await update.message.reply_text(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None
    )
    )
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None
    )

telegram_app = Application.builder().token(BOT_TOKEN).build()
telegram_app.add_handler(CommandHandler("start", start))
telegram_app.add_handler(CommandHandler("admin", admin))
telegram_app.add_handler(CallbackQueryHandler(invoice_callback, pattern=r"^invoice:"))
telegram_app.add_handler(CallbackQueryHandler(callback))
telegram_app.add_handler(PreCheckoutQueryHandler(precheckout))
telegram_app.add_handler(MessageHandler(filters.SUCCESSFUL_PAYMENT, successful_payment))
telegram_app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    await telegram_app.initialize()
    await telegram_app.start()
    if RENDER_URL:
        await telegram_app.bot.set_webhook(
            url=f"{RENDER_URL}/telegram",
            secret_token=WEBHOOK_SECRET,
            allowed_updates=Update.ALL_TYPES
        )
        log.info("Webhook configured")
    yield
    await telegram_app.stop()
    await telegram_app.shutdown()

api = FastAPI(lifespan=lifespan)

@api.get("/")
async def health():
    return {"ok": True, "service": "PUBG METRO SHOP"}

@api.post("/telegram")
async def telegram_webhook(request: Request):
    if request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    data = await request.json()
    update = Update.de_json(data, telegram_app.bot)
    await telegram_app.process_update(update)

    return {"ok": True}
