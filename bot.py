from __future__ import annotations

import asyncio
import logging
import os
import sys
import uuid
from datetime import datetime
from html import escape
from typing import Any

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config import (
    AUTO_APPROVE,
    BASE_DIR,
    CHECK_INTERVAL_MINUTES,
    DB_PATH,
    LOW_STOCK_THRESHOLD,
    OWNER_ID,
    BOT_TOKEN,
    TELEGRAM_API_BASE,
)
from db import Database
from parser import ProductSnapshot, SantechParser

_log_handlers: list[logging.Handler] = []
if sys.stderr is not None:
    _log_handlers.append(logging.StreamHandler())
if not os.getenv("DATA_DIR"):
    try:
        _log_handlers.append(
            logging.FileHandler(BASE_DIR / "bot.log", encoding="utf-8")
        )
    except OSError:
        pass
if not _log_handlers:
    _log_handlers.append(logging.NullHandler())
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=_log_handlers,
)
log = logging.getLogger("santech-bot")

db = Database()
parser = SantechParser()
dp = Dispatcher()

active_bot: Bot | None = None
scheduler: AsyncIOScheduler | None = None
pending_choices: dict[str, tuple[int, list[dict[str, Any]]]] = {}
pending_custom_interval: set[int] = set()
check_lock = asyncio.Lock()

ROLE_LABELS = {
    "owner": "владелец",
    "admin": "администратор",
    "user": "пользователь",
}
INTERVAL_PRESETS: list[tuple[int, str]] = [
    (15, "15 мин"),
    (30, "30 мин"),
    (60, "1 час"),
    (180, "3 часа"),
    (360, "6 часов"),
    (720, "12 часов"),
    (1440, "24 часа"),
]
MIN_INTERVAL_MINUTES = 1
MAX_INTERVAL_MINUTES = 43200  # 30 суток


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def fmt_money(value: float | None) -> str:
    if value is None:
        return "нет данных"
    return f"{value:,.2f} ₽".replace(",", " ").replace(".", ",")


def fmt_qty(value: float | None) -> str:
    if value is None:
        return "нет данных"
    if abs(value - round(value)) < 0.001:
        return str(int(round(value)))
    return f"{value:.2f}"


def short_title(title: str, length: int = 46) -> str:
    return title if len(title) <= length else title[: length - 1] + "…"


def role_label(role: str | None) -> str:
    return ROLE_LABELS.get(role or "user", "пользователь")


def account_line(user: dict[str, Any]) -> str:
    username = f"@{escape(user['username'])}" if user.get("username") else "без username"
    return (
        f"{escape(user.get('first_name') or '—')} ({username}) · "
        f"ID <code>{user['telegram_id']}</code>"
    )


async def ensure_allowed(message: types.Message) -> bool:
    uid = message.from_user.id
    user = await db.get_user(uid)
    if not user or not user["approved"] or user["blocked"]:
        await message.answer(
            "Вы не зарегистрированы или доступ заблокирован. Напишите /start."
        )
        return False
    return True


async def ensure_admin(message: types.Message) -> bool:
    if not await ensure_allowed(message):
        return False
    if not await db.is_admin(message.from_user.id):
        await message.answer("Команда доступна только администраторам.")
        return False
    return True


async def ensure_owner(message: types.Message) -> bool:
    if not await ensure_allowed(message):
        return False
    if not await db.is_owner(message.from_user.id):
        await message.answer("Команда доступна только владельцу бота.")
        return False
    return True


def product_card(product: dict[str, Any], *, with_link: bool = True) -> str:
    name = escape(short_title(product["title"]))
    qty = fmt_qty(product["quantity"])
    price = fmt_money(product["price"])
    threshold = fmt_qty(product["threshold"])
    link = (
        f' <a href="{escape(product["url"])}">🔗</a>'
        if with_link and product.get("url")
        else ""
    )
    return (
        f"<b>#{product['id']} · {product['article']}</b>{link}\n"
        f"{name}\n"
        f"Цена: <b>{price}</b> · Остаток: <b>{qty}</b> · Порог: {threshold}"
    )


async def save_product(target: types.Message, snapshot: ProductSnapshot, user_id: int) -> None:
    if not snapshot.article:
        await target.answer(
            "Не смог определить артикул на странице товара. "
            "Попробуйте прислать прямую ссылку на карточку товара."
        )
        return

    product_id, is_new, reactivated = await db.add_product(
        article=snapshot.article,
        url=snapshot.url,
        title=snapshot.title,
        owner_id=user_id,
        price=snapshot.price,
        quantity=snapshot.quantity,
        threshold=LOW_STOCK_THRESHOLD,
    )
    product = await db.get_product_by_id(product_id)
    if product is None:
        await target.answer("Не удалось сохранить товар, попробуйте ещё раз.")
        return
    if is_new:
        action = "✅ Добавлен товар"
    elif reactivated:
        action = "🔄 Слежение возобновлено"
    else:
        action = "ℹ️ Вы уже следите за товаром"
    card = product_card(product)
    interval = await get_user_interval(user_id)
    await target.answer(
        f"{action} <b>#{product_id}</b>\n\n{card}\n\n"
        f"👤 Аккаунт: ID <code>{user_id}</code>\n"
        f"⏱ Проверяю каждые <b>{interval} мин.</b> · Порог остатка: {fmt_qty(product['threshold'])}\n"
        "Изменить время проверки: /settings\n"
        "Изменить порог: /setthreshold артикул число"
    )


async def get_interval() -> int:
    value = await db.get_setting("check_interval", str(CHECK_INTERVAL_MINUTES))
    try:
        return max(1, int(value or CHECK_INTERVAL_MINUTES))
    except ValueError:
        return CHECK_INTERVAL_MINUTES


async def get_user_interval(telegram_id: int) -> int:
    user = await db.get_user(telegram_id)
    if user and user.get("check_interval"):
        try:
            return max(1, int(user["check_interval"]))
        except (TypeError, ValueError):
            pass
    return await get_interval()


async def notify_owner(owner_id: int, text: str) -> None:
    if active_bot is None:
        return
    if not await db.is_allowed(owner_id):
        return
    try:
        await active_bot.send_message(owner_id, text)
    except TelegramAPIError as exc:
        log.warning("Не удалось отправить уведомление %s: %s", owner_id, exc)


async def _check_products(bot: Bot | None, products: list[dict[str, Any]]) -> None:
    """Проверяет переданные товары и шлёт уведомления их владельцам."""
    global active_bot
    if bot is not None:
        active_bot = bot
    if not products:
        return
    log.info("Проверка %d товаров", len(products))

    for product in products:
        try:
            snap = await parser.parse_url(product["url"])
        except Exception as exc:  # noqa: BLE001 - один товар не должен ломать цикл
            log.warning("Ошибка проверки %s: %s", product["article"], exc)
            continue

        old_price = product["price"]
        new_price = snap.price
        if old_price is not None and new_price is not None:
            delta = new_price - old_price
            if abs(delta) >= 0.01:
                direction = "повысилась ↑" if delta > 0 else "понизилась ↓"
                percent = abs(delta) / old_price * 100 if old_price else 0
                sign = "+" if delta > 0 else "−"
                alert = (
                    f"💰 Цена {direction}\n"
                    f"<b>{escape(snap.title)}</b>\n"
                    f"Артикул: <code>{escape(snap.article or product['article'])}</code>\n"
                    f"Было: {fmt_money(old_price)} → Стало: <b>{fmt_money(new_price)}</b>\n"
                    f"Изменение: <b>{sign}{fmt_money(abs(delta))}</b> ({percent:.1f}%)\n"
                    f'<a href="{escape(snap.url)}">Открыть товар</a>'
                )
                await notify_owner(product["owner_id"], alert)

        qty = snap.quantity
        low_notified = int(product["low_notified"] or 0)
        if qty is not None and qty < product["threshold"] and not low_notified:
            low_notified = 1
            alert = (
                f"⚠️ Мало остатков\n"
                f"<b>{escape(snap.title)}</b>\n"
                f"Артикул: <code>{escape(snap.article or product['article'])}</code>\n"
                f"Сейчас: <b>{fmt_qty(qty)}{' ' + escape(snap.unit) if snap.unit else ''}</b> · "
                f"Порог: {fmt_qty(product['threshold'])}\n"
                f'<a href="{escape(snap.url)}">Открыть товар</a>'
            )
            await notify_owner(product["owner_id"], alert)
        elif qty is not None and qty >= product["threshold"]:
            low_notified = 0

        await db.update_snapshot(
            product["id"],
            price=new_price,
            quantity=qty,
            low_notified=low_notified,
        )


def _is_due(product: dict[str, Any], now_dt: datetime) -> bool:
    last = product.get("last_checked")
    if not last:
        return True
    try:
        last_dt = datetime.strptime(str(last), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return True
    try:
        interval = max(1, int(product.get("effective_interval") or CHECK_INTERVAL_MINUTES))
    except (TypeError, ValueError):
        interval = CHECK_INTERVAL_MINUTES
    return (now_dt - last_dt).total_seconds() >= interval * 60


async def check_due(bot: Bot | None = None) -> None:
    """Тик планировщика: проверяет товары, чьё время по интервалу аккаунта подошло."""
    if check_lock.locked():
        return
    async with check_lock:
        default_interval = await get_interval()
        products = await db.list_products_for_check(default_interval)
        now_dt = datetime.now()
        due = [p for p in products if _is_due(p, now_dt)]
        if not due:
            return
        log.info("Пора проверять: %d из %d товаров", len(due), len(products))
        await _check_products(bot, due)


async def check_user_products(telegram_id: int, bot: Bot | None = None) -> int:
    """Ручная проверка товаров конкретного аккаунта."""
    async with check_lock:
        products = await db.list_products_for_user(telegram_id)
        await _check_products(bot, products)
        return len(products)


async def reschedule(bot: Bot) -> None:
    global scheduler
    if scheduler is None:
        scheduler = AsyncIOScheduler(timezone="Europe/Moscow")
        scheduler.start()
    scheduler.add_job(
        check_due,
        trigger="interval",
        seconds=60,
        args=[bot],
        id="price-check-tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


@dp.message(Command("start"))
async def cmd_start(message: types.Message) -> None:
    user = message.from_user
    if user is None:
        return
    if OWNER_ID:
        is_owner = user.id == OWNER_ID
    else:
        # Если OWNER_ID не задан, владельцем становится первый, кто нажал /start.
        is_owner = not await db.has_owner()
    is_new, record = await db.register_user(
        user.id,
        user.username,
        user.first_name,
        approved=AUTO_APPROVE,
        is_owner=is_owner,
    )
    pending_custom_interval.discard(user.id)
    if record["blocked"]:
        await message.answer("Ваш доступ заблокирован администратором.")
        return
    if not record["approved"]:
        await message.answer(
            "Заявка принята. Ожидайте одобрения администратором.\n"
            f"Ваш Telegram ID: <code>{user.id}</code>"
        )
        return

    greeting = (
        "Привет! Я бот для слежения за ценами и остатками на santech.ru.\n\n"
        if is_new
        else "С возвращением!\n\n"
    )
    await message.answer(
        greeting
        + f"👤 Аккаунт: {account_line(record)}\n"
        f"🎭 Роль: <b>{role_label(record['role'])}</b>\n\n"
        "Что умею:\n"
        "• слежу за изменением цены (на сколько ₽ и % выросла/упала);\n"
        "• сообщаю, если остаток товара меньше порога;\n"
        "• добавляю товары по артикулу с сайта или по прямой ссылке;\n"
        "• всё строго привязано к аккаунту Telegram — у каждого свой список товаров и настроек.\n\n"
        "Начните с /add артикул — например: <code>/add 108-0473</code>\n"
        "Настройки времени проверки: /settings · Список команд: /help"
    )


@dp.message(Command("help"))
async def cmd_help(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    text = (
        "<b>Команды:</b>\n"
        "/start — регистрация по аккаунту Telegram\n"
        "/add артикул_или_ссылка — добавить товар\n"
        "/list — мои товары\n"
        "/remove артикул_или_id — убрать товар из слежения\n"
        "/setthreshold артикул_или_id число — порог остатка\n"
        "/settings — настройки: время проверки и аккаунт\n"
        "/check — проверить мои товары сейчас\n"
        "/status — интервал и статистика\n"
        "/setinterval минуты — интервал проверки для всех (владелец)\n"
        "/users — список пользователей (админ)\n"
        "/approve ID · /block ID · /unblock ID · /setadmin ID (владелец)\n"
        "/broadcast текст — рассылка (админ)\n\n"
        "Товары у каждого аккаунта свои — другие пользователи их не видят."
    )
    await message.answer(text)


@dp.message(Command("add"))
async def cmd_add(message: types.Message, command: CommandObject) -> None:
    if not await ensure_allowed(message):
        return
    argument = (command.args or "").strip()
    if len(argument) < 2:
        await message.answer(
            "Укажите артикул или ссылку:\n"
            "<code>/add 108-0473</code>\n"
            "<code>/add https://www.santech.ru/catalog/407/415/i85/v5/</code>"
        )
        return

    await message.answer("Ищу товар на сайте…")
    try:
        if argument.startswith("http://") or argument.startswith("https://"):
            snapshot = await parser.parse_url(argument)
            await save_product(message, snapshot, message.from_user.id)
            return

        results = await parser.resolve_article(argument)
    except Exception as exc:  # noqa: BLE001
        log.exception("Ошибка поиска товара")
        await message.answer(f"Не удалось получить данные с сайта: {exc}")
        return

    if not results:
        await message.answer(
            f"По артикулу <code>{escape(argument)}</code> ничего не найдено. "
            "Проверьте артикул или пришлите прямую ссылку на товар."
        )
        return

    if len(results) == 1:
        try:
            snapshot = await parser.parse_url(results[0]["url"])
            await save_product(message, snapshot, message.from_user.id)
        except Exception as exc:  # noqa: BLE001
            await message.answer(f"Не удалось открыть карточку товара: {exc}")
        return

    token = uuid.uuid4().hex[:10]
    pending_choices[token] = (message.from_user.id, results)
    keyboard = types.InlineKeyboardMarkup(
        inline_keyboard=[
            [
                types.InlineKeyboardButton(
                    text=f"{i + 1}. {short_title(item['title'], 38)} · {item['price_text']}",
                    callback_data=f"pick:{token}:{i}",
                )
            ]
            for i, item in enumerate(results)
        ]
    )
    await message.answer(
        f"Нашёл {len(results)} вариантов. Выберите нужный:", reply_markup=keyboard
    )


@dp.callback_query(F.data.startswith("pick:"))
async def callback_pick(callback: types.CallbackQuery) -> None:
    _, token, raw_index = callback.data.split(":")
    entry = pending_choices.get(token)
    if entry is None:
        await callback.answer("Выбор устарел", show_alert=True)
        return
    owner_id, results = entry
    if callback.from_user.id != owner_id:
        await callback.answer(
            "Этот выбор относится к другому аккаунту. Добавьте товар через /add.",
            show_alert=True,
        )
        return
    pending_choices.pop(token, None)
    index = int(raw_index)
    if index >= len(results):
        await callback.answer("Выбор устарел", show_alert=True)
        return
    if not await db.is_allowed(callback.from_user.id):
        await callback.answer("Нет доступа. Напишите /start.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text("Открываю выбранный товар…")
    try:
        snapshot = await parser.parse_url(results[index]["url"])
        await save_product(callback.message, snapshot, callback.from_user.id)
    except Exception as exc:  # noqa: BLE001
        await callback.message.answer(f"Не удалось добавить товар: {exc}")


@dp.message(Command("list"))
async def cmd_list(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    products = await db.list_products_for_user(message.from_user.id)
    if not products:
        await message.answer("Вы пока ни за чем не следите. Добавьте товар через /add.")
        return
    chunks: list[str] = []
    for product in products:
        card = product_card(product)
        if len("\n\n".join(chunks + [card])) > 3500:
            await message.answer("\n\n".join(chunks))
            chunks = []
        chunks.append(card)
    if chunks:
        await message.answer("\n\n".join(chunks))


@dp.message(Command("remove"))
async def cmd_remove(message: types.Message, command: CommandObject) -> None:
    if not await ensure_allowed(message):
        return
    key = (command.args or "").strip()
    product = await db.get_user_product(message.from_user.id, key) if key else None
    if not product:
        await message.answer(
            "У вас нет такого товара. Укажите артикул или id из /list. "
            "Пример: <code>/remove 108-0473</code>"
        )
        return
    await db.deactivate_product(product["id"])
    await message.answer(
        f"Товар <b>#{product['id']}</b> ({escape(product['article'])}) убран из вашего слежения."
    )


@dp.message(Command("follow"))
async def cmd_follow(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    await message.answer(
        "Товары теперь строго привязаны к аккаунту: у каждого пользователя свой список. "
        "Просто добавьте нужный товар через /add артикул."
    )


@dp.message(Command("setthreshold"))
async def cmd_setthreshold(message: types.Message, command: CommandObject) -> None:
    if not await ensure_allowed(message):
        return
    parts = (command.args or "").split()
    if len(parts) != 2:
        await message.answer("Формат: <code>/setthreshold артикул_или_id 10</code>")
        return
    product = await db.get_user_product(message.from_user.id, parts[0])
    if not product:
        await message.answer("У вас нет такого товара. Список ваших товаров: /list")
        return
    try:
        threshold = float(parts[1].replace(",", "."))
        if threshold <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Порог должен быть положительным числом.")
        return
    await db.set_threshold(product["id"], threshold)
    await message.answer(
        f"Для вашего товара <b>#{product['id']}</b> порог остатка установлен: <b>{fmt_qty(threshold)}</b>."
    )


async def render_settings(telegram_id: int) -> str:
    user = await db.get_user(telegram_id)
    if user is None:
        return "Аккаунт не найден. Напишите /start."
    interval = await get_user_interval(telegram_id)
    own_products = await db.list_products_for_user(telegram_id)
    lines = [
        "⚙️ <b>Настройки аккаунта</b>",
        "",
        f"👤 {account_line(user)}",
        f"🎭 Роль: <b>{role_label(user['role'])}</b>",
        f"📦 Моих товаров в слежении: <b>{len(own_products)}</b>",
        "",
        f"⏱ Проверка моих товаров: каждые <b>{interval} мин.</b>",
    ]
    if user["role"] in ("owner", "admin"):
        lines.append(
            f"🌐 Интервал для всех аккаунтов: <b>{await get_interval()} мин.</b>"
            + (" (менять: /setinterval)" if user["role"] == "owner" else "")
        )
    lines += [
        "",
        "Нажмите кнопку, чтобы изменить время проверки именно для своего аккаунта:",
    ]
    return "\n".join(lines)


def settings_keyboard() -> types.InlineKeyboardMarkup:
    buttons = [
        types.InlineKeyboardButton(text=label, callback_data=f"uinterval:{minutes}")
        for minutes, label in INTERVAL_PRESETS
    ]
    rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
    rows.append(
        [
            types.InlineKeyboardButton(
                text="✏️ Своё время (в минутах)", callback_data="uinterval:custom"
            )
        ]
    )
    return types.InlineKeyboardMarkup(inline_keyboard=rows)


@dp.message(Command("settings"))
@dp.message(Command("account"))
async def cmd_settings(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    pending_custom_interval.discard(message.from_user.id)
    await message.answer(
        await render_settings(message.from_user.id), reply_markup=settings_keyboard()
    )


@dp.callback_query(F.data.startswith("uinterval:"))
async def callback_user_interval(callback: types.CallbackQuery) -> None:
    uid = callback.from_user.id
    if not await db.is_allowed(uid):
        await callback.answer("Нет доступа. Напишите /start.", show_alert=True)
        return
    action = callback.data.split(":", 1)[1] if callback.data else ""
    if action == "custom":
        pending_custom_interval.add(uid)
        await callback.answer()
        if isinstance(callback.message, types.Message):
            await callback.message.answer(
                "✏️ Напишите, каждые сколько минут проверять ваши товары "
                f"(целое число от {MIN_INTERVAL_MINUTES} до {MAX_INTERVAL_MINUTES}).\n"
                "Например: <code>45</code>\n"
                "Отмена: /settings"
            )
        return
    try:
        minutes = int(action)
        if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
            raise ValueError
    except ValueError:
        await callback.answer("Неверное значение", show_alert=True)
        return
    await db.set_check_interval(uid, minutes)
    pending_custom_interval.discard(uid)
    await callback.answer(f"Сохранено: каждые {minutes} мин.")
    if isinstance(callback.message, types.Message):
        try:
            await callback.message.edit_text(
                await render_settings(uid), reply_markup=settings_keyboard()
            )
        except TelegramAPIError:
            pass


@dp.message(Command("check"))
async def cmd_check(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    own = await db.list_products_for_user(message.from_user.id)
    if not own:
        await message.answer("У вас пока нет товаров в слежении. Добавьте через /add.")
        return
    await message.answer(f"Проверяю ваши товары ({len(own)} шт.)…")
    await check_user_products(message.from_user.id, message.bot or active_bot)
    await message.answer("Проверка завершена. Изменения, если были, отправлены отдельно.")


@dp.message(Command("status"))
async def cmd_status(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    uid = message.from_user.id
    user = await db.get_user(uid)
    if user is None:
        return
    interval = await get_user_interval(uid)
    own = await db.list_products_for_user(uid)
    lines = [
        f"👤 Аккаунт: {account_line(user)}",
        f"⏱ Ваш интервал проверки: <b>{interval} мин.</b>",
        f"📦 Ваших товаров: <b>{len(own)}</b>",
        f"🔔 Порог остатка по умолчанию: <b>{fmt_qty(LOW_STOCK_THRESHOLD)}</b>",
    ]
    if await db.is_admin(uid):
        default_interval = await get_interval()
        products = await db.list_products_for_check(default_interval)
        users = await db.list_users()
        lines += [
            "",
            f"🌐 Интервал по умолчанию для всех: <b>{default_interval} мин.</b>",
            f"📊 Всего товаров в слежении: <b>{len(products)}</b>",
            f"👥 Зарегистрировано пользователей: <b>{len(users)}</b>",
        ]
    await message.answer("\n".join(lines))


@dp.message(Command("setinterval"))
async def cmd_setinterval(message: types.Message, command: CommandObject) -> None:
    if not await ensure_owner(message):
        return
    raw = (command.args or "").strip()
    try:
        minutes = int(raw)
        if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
            raise ValueError
    except ValueError:
        await message.answer(
            f"Укажите число минут от {MIN_INTERVAL_MINUTES} до {MAX_INTERVAL_MINUTES}: "
            "<code>/setinterval 30</code>"
        )
        return
    await db.set_setting("check_interval", str(minutes))
    await db.set_all_check_intervals(minutes)
    await message.answer(
        f"Интервал проверки для всех аккаунтов обновлён: <b>{minutes} мин.</b>\n"
        "Каждый пользователь может поменять его для себя в /settings."
    )


@dp.message(Command("users"))
async def cmd_users(message: types.Message) -> None:
    if not await ensure_admin(message):
        return
    users = await db.list_users()
    lines = [f"<b>Пользователей: {len(users)}</b>"]
    for user in users:
        flags = []
        if not user["approved"]:
            flags.append("не одобрен")
        if user["blocked"]:
            flags.append("заблокирован")
        flags_text = f" ({', '.join(flags)})" if flags else ""
        lines.append(
            f"• <code>{user['telegram_id']}</code> @{escape(user['username'] or '—')} "
            f"{escape(user['first_name'] or '')} — {user['role']}{flags_text}"
        )
    await message.answer("\n".join(lines))


@dp.message(Command("approve"))
async def cmd_approve(message: types.Message, command: CommandObject) -> None:
    if not await ensure_owner(message):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Формат: <code>/approve 123456789</code>")
        return
    ok = await db.set_approved(int(raw), True)
    await message.answer("Пользователь одобрен." if ok else "Пользователь не найден.")


@dp.message(Command("block"))
@dp.message(Command("unblock"))
async def cmd_block(message: types.Message, command: CommandObject) -> None:
    if not await ensure_admin(message):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Формат: <code>/block 123456789</code> или <code>/unblock 123456789</code>")
        return
    block = message.text.startswith("/block")
    ok = await db.set_blocked(int(raw), block)
    await message.answer(
        ("Заблокирован." if block else "Разблокирован.") if ok else "Пользователь не найден."
    )


@dp.message(Command("setadmin"))
async def cmd_setadmin(message: types.Message, command: CommandObject) -> None:
    if not await ensure_owner(message):
        return
    raw = (command.args or "").strip()
    if not raw.isdigit():
        await message.answer("Формат: <code>/setadmin 123456789</code>")
        return
    ok = await db.set_role(int(raw), "admin")
    await message.answer("Права администратора выданы." if ok else "Пользователь не найден.")


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: types.Message, command: CommandObject) -> None:
    if not await ensure_admin(message):
        return
    text = (command.args or "").strip()
    if not text:
        await message.answer("Формат: <code>/broadcast текст</code>")
        return
    recipients = await db.list_recipient_ids()
    sent = 0
    for chat_id in recipients:
        try:
            await message.bot.send_message(chat_id, text)
            sent += 1
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.05)
    await message.answer(f"Отправлено: {sent} из {len(recipients)}.")


@dp.message(F.text & ~F.text.startswith("/"))
async def fallback(message: types.Message) -> None:
    if not await ensure_allowed(message):
        return
    uid = message.from_user.id
    if uid in pending_custom_interval:
        raw = (message.text or "").strip()
        try:
            minutes = int(raw)
            if not (MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES):
                raise ValueError
        except ValueError:
            await message.answer(
                f"Нужно целое число минут от {MIN_INTERVAL_MINUTES} до {MAX_INTERVAL_MINUTES}. "
                "Попробуйте ещё раз или откройте /settings."
            )
            return
        pending_custom_interval.discard(uid)
        await db.set_check_interval(uid, minutes)
        await message.answer(
            f"✅ Сохранено: ваши товары будут проверяться каждые <b>{minutes} мин.</b>"
        )
        await message.answer(
            await render_settings(uid), reply_markup=settings_keyboard()
        )
        return
    await message.answer(
        "Я умею работать с командами. Напишите /help, чтобы увидеть список."
    )


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


async def main() -> None:
    global active_bot
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN не задан. Создай файл .env по образцу .env.example и впиши токен."
        )

    await db.init()
    log.info("База данных: %s", DB_PATH)
    await parser.start()

    if TELEGRAM_API_BASE:
        log.info("Использую релей Telegram API: %s", TELEGRAM_API_BASE)
        session = AiohttpSession(api=TelegramAPIServer.from_base(TELEGRAM_API_BASE))
    else:
        session = None
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    me = await bot.get_me()
    log.info("Подключились как @%s", me.username)
    active_bot = bot
    await reschedule(bot)
    log.info("Бот запущен. OWNER_ID=%s", OWNER_ID)

    try:
        await dp.start_polling(bot)
    finally:
        if scheduler:
            scheduler.shutdown(wait=False)
        await parser.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
