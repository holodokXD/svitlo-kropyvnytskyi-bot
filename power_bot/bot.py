"""Світло Кропивницький — Telegram-бот з графіком відключень світла.

Запуск:
    python -m power_bot.bot

Перевірка без токена:
    python -m power_bot.bot --test 1.1
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import html as html_module
import logging
import re
import signal
import sys
import time as time_module
from collections import defaultdict
from datetime import date, datetime, timedelta

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import __version__
from .config import (
    ADMIN_ID,
    CITY_CHANNEL,
    CITY_OPERATOR_ID,
    DATA_DIR,
    DB_PATH,
    TOKEN_RE,
    ensure_data_dir,
    listen_port,
    load_token,
    public_base_url,
    save_token,
    webhook_secret,
)
from .data_source import SourceHub
from .formatting import (
    ChangeInfo,
    change_headline,
    change_summary,
    change_text,
    clip,
    esc,
    fmt_stamp,
    help_text,
    main_text,
    notification_text,
    schedule_text,
    settings_text,
    status_text,
    welcome_text,
)
from .storage import Storage, Subscription
from .ua_outages import (
    DaySchedule,
    FetchError,
    Operator,
    Region,
    group_outages,
    merge_schedules,
    now_kyiv,
    operator,
    trim_schedules,
)
from .ua_outages.registry import REGIONS_BY_ID, OPERATORS_BY_ID
from . import admin_panel

try:
    from aiohttp import web
    from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
except ImportError:  # pragma: no cover
    web = None  # type: ignore[assignment]
    SimpleRequestHandler = None  # type: ignore[assignment]
    setup_application = None  # type: ignore[misc]

log = logging.getLogger("power_bot")

router = Router()
_service: "ScheduleService | None" = None
_last_refresh: dict[int, float] = defaultdict(float)

#: Скільки чекати після ручного "Оновити", щоб не довбати джерело.
REFRESH_COOLDOWN = 15
#: Подія вважається свіжою стільки хвилин після початку/кінця.
EVENT_GRACE = timedelta(minutes=10)
#: Новому підписнику не шлемо зміни/події перші дві хвилини.
NEW_SUB_QUIET = timedelta(minutes=2)
#: Скільки груп показувати на одній сторінці.
GROUPS_PER_PAGE = 12
#: Журнал змін графіка лежить поруч з базою (data/changes.log).
CHANGES_LOG_NAME = "changes.log"


class Setup(StatesGroup):
    waiting_group = State()


# ---------------------------------------------------------------------------
# допоміжні функції
# ---------------------------------------------------------------------------
def svc() -> "ScheduleService":
    if _service is None:
        raise RuntimeError("Сервіс ще не запущений")
    return _service


def city_op() -> Operator:
    op = operator(CITY_OPERATOR_ID)
    if op is None or not op.available:
        raise RuntimeError("Немає джерела графіка для Кропивницького")
    return op


def _city_sub(sub: Subscription | None) -> Subscription | None:
    if sub is None or sub.operator_id != CITY_OPERATOR_ID:
        return None
    return sub


def _is_owner_chat(chat_id: int | None) -> bool:
    """Чи має цей чат права власника (головний ADMIN_ID або доданий у панелі)."""

    if _service is None or not chat_id:
        return False
    try:
        return _service.storage.is_owner(chat_id)
    except Exception:
        return False


def _region_ops(region: Region) -> list[Operator]:
    return [OPERATORS_BY_ID[oid] for oid in region.operators if oid in OPERATORS_BY_ID]


def _usable_ops(region: Region) -> list[Operator]:
    return [op for op in _region_ops(region) if op.available and not op.by_address]


def _region_mark(region: Region) -> str:
    ops = _region_ops(region)
    if any(op.available and not op.by_address for op in ops):
        return "✅"
    if any(op.available for op in ops):
        return "📍"
    return "⛔"


def _region_name(op: Operator) -> str:
    region = REGIONS_BY_ID.get(op.region)
    return region.name if region else op.region


def _op_line(op: Operator) -> str:
    if not op.available:
        return f"⛔ {op.name}"
    if op.by_address:
        return f"📍 {op.name}"
    return f"✅ {op.name}"


def _group_examples(op: Operator) -> str:
    examples = list(op.groups[:3])
    return ", ".join(examples) if examples else "1.1"


def _group_acc(op: Operator) -> str:
    """Знахідний відмінок: «обери свою групу/чергу»."""
    return {"група": "групу", "черга": "чергу"}.get(op.group_label, op.group_label)


def _group_gen(op: Operator) -> str:
    """Родовий відмінок: «номер групи/черги»."""
    return {"група": "групи", "черга": "черги"}.get(op.group_label, op.group_label)


def _normalize_group(text: str, op: Operator) -> str | None:
    raw = text.strip().lower()
    raw = re.sub(r"(черга|група|группа|gpv|№|#)", " ", raw)
    raw = raw.replace(",", ".").strip().replace(" ", "")
    match = re.fullmatch(r"\d{1,3}(?:\.\d{1,3})?", raw)
    if not match:
        return None
    value = match.group(0)
    if value in op.groups:
        return value
    if "." not in value:
        matches = [group for group in op.groups if group.startswith(value + ".")]
        if len(matches) == 1:
            return matches[0]
    return None


async def _answer(callback: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
    with contextlib.suppress(Exception):
        await callback.answer(text, show_alert=alert)


def _cb_chat_id(callback: CallbackQuery) -> int:
    """Підписка прив'язана до чату, а не до користувача (працює і в групах)."""
    if callback.message is not None:
        return callback.message.chat.id
    return callback.from_user.id


async def _safe_edit(
    message: Message | None,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    *,
    chat_id: int | None = None,
) -> None:
    text = clip(text)
    if message is not None:
        try:
            await message.edit_text(text, reply_markup=keyboard)
            return
        except TelegramBadRequest as error:
            if "message is not modified" in str(error):
                return
            log.debug("edit_text не вдався: %s", error)
        except Exception:
            log.exception("edit_text не вдався")
    if chat_id is not None:
        with contextlib.suppress(Exception):
            await svc().bot.send_message(chat_id, text, reply_markup=keyboard)


def _plain(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html_module.unescape(text)


def _is_recent(sub: Subscription, now: datetime, window: timedelta) -> bool:
    created = sub.created
    return created is not None and now - created < window


# ---------------------------------------------------------------------------
# клавіатури
# ---------------------------------------------------------------------------
def _help_and_close_rows(kb: InlineKeyboardBuilder, has_sub: bool) -> None:
    if has_sub:
        kb.row(
            InlineKeyboardButton(text="🏠 Меню", callback_data="menu"),
            InlineKeyboardButton(text="ℹ️ Довідка", callback_data="help"),
        )
    else:
        kb.row(InlineKeyboardButton(text="ℹ️ Довідка", callback_data="help"))
    kb.row(InlineKeyboardButton(text="✖️ Закрити", callback_data="close"))


def groups_kb(op: Operator, offset: int, selected: str | None = None, *, has_sub: bool = False) -> InlineKeyboardMarkup:
    total = len(op.groups)
    offset = max(0, min(offset, max(0, total - 1)))
    offset = (offset // GROUPS_PER_PAGE) * GROUPS_PER_PAGE
    page_items = op.groups[offset : offset + GROUPS_PER_PAGE]

    kb = InlineKeyboardBuilder()
    for group in page_items:
        mark = "✅ " if group == selected else ""
        kb.button(text=f"{mark}{group}", callback_data=f"grp:{op.id}:{group}")
    kb.adjust(3)

    pages = max(1, (total + GROUPS_PER_PAGE - 1) // GROUPS_PER_PAGE)
    page_number = offset // GROUPS_PER_PAGE + 1
    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅️", callback_data=f"gp:{op.id}:{max(0, offset - GROUPS_PER_PAGE)}"
            )
        )
    nav.append(InlineKeyboardButton(text=f"{page_number}/{pages}", callback_data="noop"))
    if offset + GROUPS_PER_PAGE < total:
        nav.append(
            InlineKeyboardButton(
                text="➡️", callback_data=f"gp:{op.id}:{offset + GROUPS_PER_PAGE}"
            )
        )
    if nav:
        kb.row(*nav)

    kb.row(InlineKeyboardButton(text="✍️ Ввести вручну", callback_data=f"man:{op.id}"))
    if has_sub:
        kb.row(InlineKeyboardButton(text="🏠 Меню", callback_data="menu"))
    else:
        kb.row(InlineKeyboardButton(text="ℹ️ Довідка", callback_data="help"))
    return kb.as_markup()


def _site_button(op: Operator) -> InlineKeyboardButton | None:
    return InlineKeyboardButton(
        text="📢 Канал Світло Кропивницький",
        url=f"https://t.me/{CITY_CHANNEL}",
    )


def main_kb(op: Operator, *, owner: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📅 Графік", callback_data="schedule"),
        InlineKeyboardButton(text="🔄 Оновити", callback_data="refresh"),
    )
    kb.row(
        InlineKeyboardButton(text="⚙️ Налаштування", callback_data="settings"),
        InlineKeyboardButton(text="ℹ️ Довідка", callback_data="help"),
    )
    kb.row(InlineKeyboardButton(text="🗑 Відписатися", callback_data="stop"))
    if owner:
        kb.row(
            InlineKeyboardButton(text="👑 Панель власника", callback_data="admin:menu")
        )
    site = _site_button(op)
    if site is not None:
        kb.row(site)
    return kb.as_markup()


def settings_kb(sub: Subscription) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for minutes in (0, 5, 10, 15, 30, 60):
        mark = "✅ " if sub.notify_before == minutes else ""
        label = "вимк." if minutes == 0 else f"{minutes} хв"
        kb.button(text=f"{mark}⏰ {label}", callback_data=f"set:before:{minutes}")
    kb.adjust(3, 3)

    def toggle_label(icon: str, name: str, value: bool) -> str:
        return f"{icon} {name}: {'✅' if value else '❌'}"

    kb.row(
        InlineKeyboardButton(
            text=toggle_label("🔔", "Старт", sub.notify_start),
            callback_data="set:toggle:start",
        ),
        InlineKeyboardButton(
            text=toggle_label("🟢", "Кінець", sub.notify_end),
            callback_data="set:toggle:end",
        ),
    )
    kb.row(
        InlineKeyboardButton(
            text=toggle_label("🔄", "Зміни", sub.notify_changes),
            callback_data="set:toggle:changes",
        ),
        InlineKeyboardButton(
            text=toggle_label("🟡", "Можливі", sub.notify_possible),
            callback_data="set:toggle:possible",
        ),
    )
    kb.row(InlineKeyboardButton(text="🔢 Змінити чергу", callback_data="change"))
    kb.row(
        InlineKeyboardButton(text="📅 Графік", callback_data="schedule"),
        InlineKeyboardButton(text="🏠 Меню", callback_data="menu"),
    )
    return kb.as_markup()


def stop_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="✅ Так, відписатися", callback_data="stop_yes"),
        InlineKeyboardButton(text="↩️ Ні, залишити", callback_data="menu"),
    )
    return kb.as_markup()


def back_pick_kb(has_sub: bool = False) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⬅️ До черг", callback_data="change"))
    _help_and_close_rows(kb, has_sub)
    return kb.as_markup()


def start_over_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="🚀 Обрати чергу", callback_data="change"))
    return kb.as_markup()


def event_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📅 Графік", callback_data="schedule"),
        InlineKeyboardButton(text="⚙️ Налаштування", callback_data="settings"),
    )
    return kb.as_markup()


# ---------------------------------------------------------------------------
# показ екранів
# ---------------------------------------------------------------------------
async def _fetch_if_needed(op: Operator, *, force: bool = False) -> dict[date, DaySchedule]:
    service = svc()
    schedules = service.schedules_for(op.id)
    if schedules is not None and not force:
        return schedules
    return await service.refresh_operator(op.id, force=force)


async def show_main(
    chat_id: int,
    sub: Subscription,
    *,
    message: Message | None = None,
    force: bool = False,
) -> None:
    op = operator(sub.operator_id)
    if op is None:
        svc().storage.delete_subscription(chat_id)
        await _safe_edit(
            message,
            "⚠️ Ця черга більше не підтримується. Обери заново.",
            start_over_kb(),
            chat_id=chat_id,
        )
        return

    schedules = svc().schedules_for(op.id)
    error = svc().hub.last_error(op.id)
    if schedules is None:
        try:
            schedules = await _fetch_if_needed(op, force=force)
            error = None
        except FetchError as exc:
            schedules = {}
            error = str(exc)

    text = main_text(
        sub,
        op,
        _region_name(op),
        schedules,
        svc().hub.cached_source(op.id),
        svc().hub.cached_at(op.id),
        error=error,
    )
    await _safe_edit(message, text, main_kb(op, owner=_is_owner_chat(chat_id)), chat_id=chat_id)


async def show_schedule(
    chat_id: int,
    sub: Subscription,
    *,
    message: Message | None = None,
    force: bool = False,
) -> None:
    op = operator(sub.operator_id)
    if op is None:
        await _safe_edit(
            message,
            "⚠️ Ця черга більше не підтримується. Обери заново.",
            start_over_kb(),
            chat_id=chat_id,
        )
        return

    schedules = svc().schedules_for(op.id)
    if schedules is None or force:
        try:
            schedules = await _fetch_if_needed(op, force=force)
        except FetchError as exc:
            schedules = schedules or {}
            await _safe_edit(
                message,
                "⚠️ Не вдалося оновити графік.\n"
                f"<code>{esc(str(exc)[:300])}</code>\n\n"
                "Спробуй /refresh трохи пізніше.",
                main_kb(op, owner=_is_owner_chat(chat_id)),
                chat_id=chat_id,
            )
            return

    text = schedule_text(
        sub,
        op,
        _region_name(op),
        schedules,
        svc().hub.cached_source(op.id),
        svc().hub.cached_at(op.id),
    )
    await _safe_edit(message, text, main_kb(op, owner=_is_owner_chat(chat_id)), chat_id=chat_id)


async def show_settings(
    chat_id: int, sub: Subscription, *, message: Message | None = None
) -> None:
    op = operator(sub.operator_id)
    if op is None:
        await _safe_edit(message, "⚠️ Обери чергу заново.", start_over_kb(), chat_id=chat_id)
        return
    await _safe_edit(
        message,
        settings_text(sub, op, _region_name(op)),
        settings_kb(sub),
        chat_id=chat_id,
    )


async def show_status(
    chat_id: int, sub: Subscription, *, message: Message | None = None
) -> None:
    op = operator(sub.operator_id)
    if op is None:
        await _safe_edit(message, "⚠️ Обери чергу заново.", start_over_kb(), chat_id=chat_id)
        return
    schedules = svc().schedules_for(op.id) or {}
    await _safe_edit(
        message,
        status_text(
            sub,
            op,
            _region_name(op),
            schedules,
            svc().hub.cached_source(op.id),
            svc().hub.cached_at(op.id),
            svc().hub.last_error(op.id),
            source_link=svc().hub.cached_source_link(op.id),
        ),
        main_kb(op, owner=_is_owner_chat(chat_id)),
        chat_id=chat_id,
    )


async def show_pick_group(
    chat_id: int, *, message: Message | None = None, heading: str | None = None
) -> None:
    op = city_op()
    sub = _city_sub(svc().storage.get_subscription(chat_id))
    text = heading or welcome_text()
    await _safe_edit(
        message,
        text,
        groups_kb(op, 0, sub.group if sub else None, has_sub=sub is not None),
        chat_id=chat_id,
    )


async def _send_or_edit(
    message: Message | None,
    chat_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
) -> None:
    if message is not None:
        await _safe_edit(message, text, keyboard)
    else:
        with contextlib.suppress(Exception):
            await svc().bot.send_message(chat_id, text, reply_markup=keyboard)


# ---------------------------------------------------------------------------
# команди
# ---------------------------------------------------------------------------
@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext) -> None:
    await state.clear()
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is not None:
        await show_main(message.chat.id, sub)
    else:
        await message.answer(
            welcome_text(),
            reply_markup=groups_kb(city_op(), 0),
            disable_web_page_preview=True,
        )


@router.message(Command("menu"))
async def cmd_menu(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer(
            welcome_text(),
            reply_markup=groups_kb(city_op(), 0),
            disable_web_page_preview=True,
        )
        return
    await show_main(message.chat.id, sub)


@router.message(Command("schedule"))
async def cmd_schedule(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer(
            welcome_text(),
            reply_markup=groups_kb(city_op(), 0),
            disable_web_page_preview=True,
        )
        return
    await show_schedule(message.chat.id, sub)


@router.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer(
            welcome_text(),
            reply_markup=groups_kb(city_op(), 0),
            disable_web_page_preview=True,
        )
        return
    await show_settings(message.chat.id, sub)


@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer("Спочатку /start — обери чергу.")
        return
    await show_status(message.chat.id, sub)


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    has_sub = _city_sub(svc().storage.get_subscription(message.chat.id)) is not None
    await message.answer(
        help_text(), reply_markup=back_pick_kb(has_sub), disable_web_page_preview=True
    )


@router.message(Command("stop"))
async def cmd_stop(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer("Ти ще не підписаний. /start — обрати чергу.")
        return
    await message.answer(
        "🗑 <b>Відписатися?</b>\n\n"
        "Я перестану писати про відключення та зміни графіка. "
        "Підписатися знову можна командою /start.",
        reply_markup=stop_kb(),
    )


@router.message(Command("refresh"))
async def cmd_refresh(message: Message) -> None:
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer("Спочатку /start — обери чергу.")
        return
    now = time_module.monotonic()
    if now - _last_refresh[message.chat.id] < REFRESH_COOLDOWN:
        await message.answer("⏳ Зачекай кілька секунд перед наступним оновленням.")
        return
    _last_refresh[message.chat.id] = now
    op = operator(sub.operator_id)
    if op is None:
        await message.answer("⚠️ Обери чергу заново /start.")
        return
    status = await message.answer("🔄 Оновлюю графік…")
    try:
        await svc().refresh_operator(op.id, force=True)
    except FetchError as exc:
        await status.edit_text(
            "⚠️ Не вдалося оновити.\n"
            f"<code>{esc(str(exc)[:300])}</code>\n\n"
            "Спробуй пізніше.",
            reply_markup=main_kb(op, owner=_is_owner_chat(message.chat.id)),
        )
        return
    await show_schedule(message.chat.id, sub, message=status)


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Ок, скасовано. /menu — повернутися.")


# ---------------------------------------------------------------------------
# вибір області / оператора / черги
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "noop")
async def on_noop(callback: CallbackQuery) -> None:
    await _answer(callback)


@router.callback_query(F.data == "close")
async def on_close(callback: CallbackQuery) -> None:
    await _answer(callback)
    if callback.message is not None:
        with contextlib.suppress(Exception):
            await callback.message.delete()


@router.callback_query(F.data == "back:regions")
async def on_back_regions(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await _answer(callback)
    await show_pick_group(_cb_chat_id(callback), message=callback.message)


@router.callback_query(F.data.startswith("op:"))
async def on_operator(callback: CallbackQuery) -> None:
    await _answer(callback)
    await _show_groups(callback, city_op(), 0)


async def _show_groups(callback: CallbackQuery, op: Operator, offset: int) -> None:
    chat_id = _cb_chat_id(callback)
    sub = svc().storage.get_subscription(chat_id)
    selected = sub.group if sub and sub.operator_id == op.id else None
    text = (
        "⚡ <b>Світло Кропивницький</b>\n"
        "📍 Кропивницький\n\n"
        f"Обери свою {esc(_group_acc(op))}:"
    )
    if op.note:
        text += f"\n\n📝 <i>{esc(op.note[:400])}</i>"
    has_sub = _city_sub(sub) is not None
    await _safe_edit(
        callback.message,
        text,
        groups_kb(op, offset, selected, has_sub=has_sub),
        chat_id=chat_id,
    )


@router.callback_query(F.data.startswith("gp:"))
async def on_group_page(callback: CallbackQuery) -> None:
    parts = (callback.data or "").split(":")
    if len(parts) != 3:
        await _answer(callback)
        return
    try:
        offset = int(parts[2])
    except ValueError:
        offset = 0
    await _answer(callback)
    await _show_groups(callback, city_op(), offset)


@router.callback_query(F.data.startswith("grp:"))
async def on_group_selected(callback: CallbackQuery, state: FSMContext) -> None:
    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3:
        await _answer(callback)
        return
    op = city_op()
    group = parts[2]
    if group not in op.groups:
        await _answer(callback, "Такої черги немає", alert=True)
        return

    chat_id = _cb_chat_id(callback)
    existing = svc().storage.get_subscription(chat_id)
    if existing is None:
        sub = Subscription(
            chat_id=chat_id,
            region_id=op.region,
            operator_id=op.id,
            group=group,
            created_at=now_kyiv().isoformat(),
        )
    else:
        sub = existing
        sub.region_id = op.region
        sub.operator_id = op.id
        sub.group = group
    svc().storage.save_subscription(sub)
    await state.clear()
    await _answer(callback, "Готово")
    await show_main(chat_id, sub, message=callback.message)


@router.callback_query(F.data.startswith("man:"))
async def on_manual_group(callback: CallbackQuery, state: FSMContext) -> None:
    op = city_op()
    if op is None:
        await _answer(callback, "Невідомий оператор", alert=True)
        return
    await state.set_state(Setup.waiting_group)
    await state.update_data(op_id=op.id)
    await _answer(callback)
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⬅️ До списку", callback_data=f"op:{op.id}"))
    await _safe_edit(
        callback.message,
        f"✍️ Напиши номер {esc(_group_gen(op))} цифрами.\n"
        f"Наприклад: <code>{esc(_group_examples(op))}</code>\n\n"
        "Або натисни /cancel.",
        kb.as_markup(),
    )


@router.message(Setup.waiting_group)
async def on_manual_group_text(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    op = operator(str(data.get("op_id", "")))
    if op is None:
        await state.clear()
        await message.answer("Щось пішло не так. /start — почати заново.")
        return
    group = _normalize_group(message.text or "", op)
    if group is None:
        await message.answer(
            f"Не знайшов таку {esc(_group_acc(op))}. "
            f"Приклади: <code>{esc(_group_examples(op))}</code>.\n"
            "Спробуй ще раз або /cancel."
        )
        return

    existing = svc().storage.get_subscription(message.chat.id)
    if existing is None:
        sub = Subscription(
            chat_id=message.chat.id,
            region_id=op.region,
            operator_id=op.id,
            group=group,
            created_at=now_kyiv().isoformat(),
        )
    else:
        sub = existing
        sub.region_id = op.region
        sub.operator_id = op.id
        sub.group = group
    svc().storage.save_subscription(sub)
    await state.clear()
    await show_main(message.chat.id, sub)


# ---------------------------------------------------------------------------
# меню, графік, налаштування
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "menu")
async def on_menu(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback)
        await show_pick_group(_cb_chat_id(callback), message=callback.message)
        return
    await _answer(callback)
    await show_main(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "schedule")
async def on_schedule(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback)
        await show_pick_group(_cb_chat_id(callback), message=callback.message)
        return
    await _answer(callback)
    await show_schedule(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "settings")
async def on_settings(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Спочатку /start", alert=True)
        return
    await _answer(callback)
    await show_settings(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "status")
async def on_status(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Спочатку /start", alert=True)
        return
    await _answer(callback)
    await show_status(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "help")
async def on_help(callback: CallbackQuery) -> None:
    await _answer(callback)
    has_sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback))) is not None
    await _safe_edit(callback.message, help_text(), back_pick_kb(has_sub))


@router.callback_query(F.data == "refresh")
async def on_refresh(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Спочатку /start", alert=True)
        return
    now = time_module.monotonic()
    chat_id = _cb_chat_id(callback)
    if now - _last_refresh[chat_id] < REFRESH_COOLDOWN:
        await _answer(callback, "Зачекай кілька секунд", alert=False)
        return
    _last_refresh[chat_id] = now
    await _answer(callback, "Оновлюю…")
    op = operator(sub.operator_id)
    if op is None:
        await _answer(callback, "Обери чергу заново /start", alert=True)
        return
    try:
        await svc().refresh_operator(op.id, force=True)
    except FetchError as exc:
        await _safe_edit(
            callback.message,
            "⚠️ Не вдалося оновити.\n"
            f"<code>{esc(str(exc)[:300])}</code>\n\n"
            "Спробуй /refresh трохи пізніше.",
            main_kb(op, owner=_is_owner_chat(sub.chat_id)),
            chat_id=sub.chat_id,
        )
        return
    await show_schedule(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "change")
async def on_change(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    await _answer(callback)
    await show_pick_group(
        _cb_chat_id(callback),
        message=callback.message,
        heading=(
            "🔢 <b>Обери нову чергу</b>\n\n"
            "Поточна підписка збережеться, поки ти не вибереш нову чергу."
        ),
    )


@router.callback_query(F.data.startswith("set:before:"))
async def on_set_before(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Спочатку /start", alert=True)
        return
    try:
        minutes = int((callback.data or "").split(":")[2])
    except (ValueError, IndexError):
        await _answer(callback)
        return
    if minutes not in (0, 5, 10, 15, 30, 60):
        await _answer(callback, "Непідтримуване значення", alert=True)
        return
    sub.notify_before = minutes
    svc().storage.save_subscription(sub)
    await _answer(callback, "Збережено")
    await show_settings(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data.startswith("set:toggle:"))
async def on_set_toggle(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Спочатку /start", alert=True)
        return
    key = (callback.data or "").split(":")[2] if (callback.data or "").count(":") >= 2 else ""
    attribute = {
        "start": "notify_start",
        "end": "notify_end",
        "changes": "notify_changes",
        "possible": "notify_possible",
    }.get(key)
    if attribute is None:
        await _answer(callback)
        return
    setattr(sub, attribute, not getattr(sub, attribute))
    svc().storage.save_subscription(sub)
    await _answer(callback, "Збережено")
    await show_settings(sub.chat_id, sub, message=callback.message)


@router.callback_query(F.data == "stop")
async def on_stop(callback: CallbackQuery) -> None:
    sub = _city_sub(svc().storage.get_subscription(_cb_chat_id(callback)))
    if sub is None:
        await _answer(callback, "Ти не підписаний", alert=True)
        return
    await _answer(callback)
    await _safe_edit(
        callback.message,
        "🗑 <b>Відписатися?</b>\n\n"
        "Я перестану писати про відключення та зміни графіка. "
        "Підписатися знову можна командою /start.",
        stop_kb(),
    )


@router.callback_query(F.data == "stop_yes")
async def on_stop_yes(callback: CallbackQuery, state: FSMContext) -> None:
    await state.clear()
    svc().storage.delete_subscription(_cb_chat_id(callback))
    await _answer(callback, "Готово")
    await _safe_edit(
        callback.message,
        "✅ Готово, відписався.\n\n"
        "Якщо захочеш знову — натисни «Почати» або /start.",
        start_over_kb(),
    )


@router.message()
async def on_unknown(message: Message, state: FSMContext) -> None:
    if await state.get_state() is not None:
        return
    sub = _city_sub(svc().storage.get_subscription(message.chat.id))
    if sub is None:
        await message.answer("Натисни /start, щоб вибрати чергу.")
    else:
        await message.answer("Не зрозумів. Натисни /menu або /help.")


# ---------------------------------------------------------------------------
# фонова робота: опитування джерел, зміни, події
# ---------------------------------------------------------------------------
class ScheduleService:
    def __init__(self, bot: Bot, storage: Storage, hub: SourceHub) -> None:
        self.bot = bot
        self.storage = storage
        self.hub = hub
        self._schedules: dict[str, dict[date, DaySchedule]] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_fetch: dict[str, float] = {}
        #: Ключі змін, уже записаних у журнал, щоб не дублювати рядки на кожного підписника.
        self._logged: set[str] = set()
        self._stop = asyncio.Event()
        self._semaphore = asyncio.Semaphore(3)

    def stop(self) -> None:
        self._stop.set()

    def schedules_for(self, operator_id: str) -> dict[date, DaySchedule] | None:
        schedules = self._schedules.get(operator_id)
        if schedules is None:
            schedules = self.hub.cached(operator_id)
            if schedules is not None:
                self._schedules[operator_id] = schedules
        return schedules

    async def run(self) -> None:
        self.storage.cleanup_sent(14)
        await self._initial_load()
        while not self._stop.is_set():
            try:
                await self._poll_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Помилка циклу опитування")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=30)

    async def events(self) -> None:
        while not self._stop.is_set():
            try:
                await self._check_events()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Помилка циклу подій")
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=20)

    async def _initial_load(self) -> None:
        operator_ids = [
            oid
            for oid in self.storage.operator_ids_with_subscriptions()
            if oid == CITY_OPERATOR_ID
        ]
        if CITY_OPERATOR_ID not in operator_ids:
            operator_ids.append(CITY_OPERATOR_ID)
        for operator_id in operator_ids:
            loaded = self.storage.load_operator_schedules(operator_id)
            if loaded:
                self._schedules[operator_id] = loaded
        if operator_ids:
            await self._refresh_many(operator_ids)

    async def _refresh_many(self, operator_ids: list[str]) -> None:
        async def one(operator_id: str) -> None:
            async with self._semaphore:
                try:
                    await self.refresh_operator(operator_id)
                except FetchError as exc:
                    log.warning("%s: не оновився: %s", operator_id, exc)
                except Exception:
                    log.exception("%s: несподівана помилка", operator_id)

        await asyncio.gather(*(one(operator_id) for operator_id in operator_ids))

    async def _poll_due(self) -> None:
        now = time_module.monotonic()
        due: list[str] = []
        for operator_id in self.storage.operator_ids_with_subscriptions():
            if operator_id != CITY_OPERATOR_ID:
                continue
            op = operator(operator_id)
            if op is None or not op.available:
                continue
            last = self._last_fetch.get(operator_id)
            interval = max(op.poll_interval, 60)
            if last is None or now - last >= interval:
                due.append(operator_id)
        if due:
            await self._refresh_many(due)

    async def refresh_operator(
        self, operator_id: str, *, force: bool = False
    ) -> dict[date, DaySchedule]:
        op = operator(operator_id)
        if op is None or not op.available:
            raise FetchError("Оператор недоступний")

        async with self._locks[operator_id]:
            had_previous = operator_id in self._schedules
            old = self._schedules.get(operator_id)
            if old is None:
                old = self.storage.load_operator_schedules(operator_id)
                had_previous = bool(old)
                self._schedules[operator_id] = old

            try:
                fresh = await self.hub.fetch(op, force=force)
            except FetchError as exc:
                self.storage.set_operator_error(operator_id, str(exc))
                raise

            today = now_kyiv().date()
            merged = merge_schedules(old, fresh, since=today)
            merged = trim_schedules(merged, today=today, groups=op.groups)
            self._schedules[operator_id] = merged
            self._last_fetch[operator_id] = time_module.monotonic()
            self.storage.save_operator_schedules(
                operator_id,
                merged,
                source=self.hub.cached_source(operator_id),
            )

            if had_previous:
                try:
                    await self._notify_changes(operator_id, old, merged)
                except Exception:
                    log.exception("%s: не вдалося надіслати зміни", operator_id)
            return merged

    async def _notify_changes(
        self,
        operator_id: str,
        old: dict[date, DaySchedule],
        new: dict[date, DaySchedule],
    ) -> None:
        subs = [
            sub
            for sub in self.storage.all_subscriptions(operator_id)
            if sub.notify_changes
        ]
        if not subs:
            return

        now = now_kyiv()
        op = operator(operator_id)
        if op is None:
            return

        for sub in subs:
            if _is_recent(sub, now, NEW_SUB_QUIET):
                continue
            changes: list[ChangeInfo] = []
            for day in sorted(new):
                old_schedule = old.get(day)
                new_schedule = new[day]
                old_outages = old_schedule.outages(sub.group) if old_schedule else ()
                new_outages = new_schedule.outages(sub.group)
                old_unknown = old_schedule.unknown.get(sub.group) if old_schedule else None
                new_unknown = new_schedule.unknown.get(sub.group)
                old_notes = old_schedule.notes if old_schedule else ()
                new_notes = new_schedule.notes
                old_mentioned = old_schedule.mentions(sub.group) if old_schedule else False
                new_mentioned = new_schedule.mentions(sub.group)

                if old_schedule is None:
                    if not new_mentioned:
                        continue
                    changes.append(
                        ChangeInfo(
                            day,
                            None,
                            new_schedule,
                            (),
                            new_outages,
                            None,
                            new_unknown,
                            (),
                            new_notes,
                            False,
                            new_mentioned,
                        )
                    )
                    continue

                state_changed = (
                    old_outages != new_outages
                    or old_unknown != new_unknown
                    or old_mentioned != new_mentioned
                )
                notes_changed = old_notes != new_notes
                if not state_changed and not notes_changed:
                    continue
                if not state_changed and notes_changed and not _important_notes(new_notes):
                    continue
                changes.append(
                    ChangeInfo(
                        day,
                        old_schedule,
                        new_schedule,
                        old_outages,
                        new_outages,
                        old_unknown,
                        new_unknown,
                        old_notes,
                        new_notes,
                        old_mentioned,
                        new_mentioned,
                    )
                )

            if not changes:
                continue
            source = self.hub.cached_source(operator_id)
            source_link = self.hub.cached_source_link(operator_id)
            self._log_changes(operator_id, sub.group, changes, source, source_link)
            text = change_text(
                sub,
                op,
                _region_name(op),
                changes,
                source,
                self.hub.cached_at(operator_id),
                source_link=source_link,
            )
            try:
                await self.bot.send_message(
                    sub.chat_id,
                    text,
                    reply_markup=main_kb(
                        op, owner=self.storage.is_owner(sub.chat_id)
                    ),
                )
            except TelegramForbiddenError:
                log.info("Користувач %s заблокував бота — видаляю підписку", sub.chat_id)
                self.storage.delete_subscription(sub.chat_id)
            except Exception:
                log.exception("Не вдалося надіслати зміну %s", sub.chat_id)

    def _log_changes(
        self,
        operator_id: str,
        group: str,
        changes: list[ChangeInfo],
        source: str | None,
        source_link: str | None,
    ) -> None:
        """Дописати зміни в data/changes.log: що змінилося і звідки взято графік.

        Один рядок на (оператор, черга, день, вміст зміни) — без chat_id,
        бо журнал спільний для всіх підписників.
        """

        path = DATA_DIR / CHANGES_LOG_NAME
        origin = " ".join(part for part in (source, source_link) if part) or "джерело невідоме"
        for change in changes:
            key = f"{operator_id}|{group}|{change.day}|{change_summary(change)}|{change.new_notes}"
            if key in self._logged:
                continue
            self._logged.add(key)
            line = " | ".join(
                (
                    now_kyiv().strftime("%d.%m.%Y %H:%M"),
                    operator_id,
                    group,
                    f"{change.day:%d.%m.%Y}",
                    change_headline(change),
                    change_summary(change),
                    origin,
                )
            )
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                log.exception("Не вдалося записати зміну в %s", path)

    async def _check_events(self) -> None:
        now = now_kyiv()
        for sub in self.storage.all_subscriptions():
            if sub.operator_id != CITY_OPERATOR_ID:
                continue
            if _is_recent(sub, now, NEW_SUB_QUIET):
                continue
            op = operator(sub.operator_id)
            if op is None:
                continue
            schedules = self.schedules_for(op.id)
            if not schedules:
                continue
            outages = group_outages(
                schedules.values(), sub.group, possible=sub.notify_possible
            )
            for outage in outages:
                if (
                    sub.notify_before > 0
                    and outage.start - timedelta(minutes=sub.notify_before)
                    <= now
                    < outage.start
                ):
                    await self._send_event(sub, op, outage, "before", now)
                if sub.notify_start and outage.start <= now < outage.start + EVENT_GRACE:
                    await self._send_event(sub, op, outage, "start", now)
                if sub.notify_end and outage.end <= now < outage.end + EVENT_GRACE:
                    await self._send_event(sub, op, outage, "end", now)

    async def _send_event(
        self,
        sub: Subscription,
        op: Operator,
        outage,
        kind: str,
        now: datetime,
    ) -> None:
        key = (
            f"{sub.operator_id}:{sub.group}:{kind}:"
            f"{outage.start.isoformat()}:{outage.end.isoformat()}"
        )
        if self.storage.was_sent(sub.chat_id, key):
            return
        text = notification_text(
            kind, sub, op, _region_name(op), outage, now=now
        )
        try:
            await self.bot.send_message(sub.chat_id, text, reply_markup=event_kb())
        except TelegramForbiddenError:
            log.info("Користувач %s заблокував бота — видаляю підписку", sub.chat_id)
            self.storage.delete_subscription(sub.chat_id)
            return
        except Exception:
            log.exception("Не вдалося надіслати подію %s", sub.chat_id)
            return
        self.storage.mark_sent(sub.chat_id, key)


def _important_notes(notes: tuple[str, ...]) -> bool:
    if not notes:
        return False
    text = " ".join(notes).lower()
    return any(
        word in text
        for word in ("аварі", "гав", "скас", "перенес", "змін", "відмін", "обмеж")
    )


# ---------------------------------------------------------------------------
# CLI: тест без токена
# ---------------------------------------------------------------------------
async def run_test(group: str) -> int:
    op = city_op()
    hub = SourceHub()
    await hub.start()
    try:
        schedules = await hub.fetch(op, force=True)
    except FetchError as exc:
        print(f"Не вдалося отримати графік: {exc}")
        return 1
    finally:
        await hub.close()

    sub = Subscription(
        chat_id=0,
        region_id=op.region,
        operator_id=op.id,
        group=group,
        created_at=now_kyiv().isoformat(),
    )
    text = schedule_text(
        sub,
        op,
        _region_name(op),
        schedules,
        hub.cached_source(op.id),
        hub.cached_at(op.id),
    )
    print(f"Кропивницький · черга {group}")
    print(f"Джерело: {hub.cached_source(op.id)}")
    print(f"Дні: {', '.join(day.isoformat() for day in sorted(schedules)) or '—'}")
    print("-" * 62)
    print(_plain(text))
    return 0


def obtain_token() -> str:
    token = load_token()
    if token is not None:
        return token

    if not sys.stdin.isatty():
        raise SystemExit(
            "Токен не знайдено. Створи power_bot/.env з рядком:\n"
            "POWER_BOT_TOKEN=123456789:AA...\n"
            "Токен береться у @BotFather → /newbot."
        )

    print()
    print("=" * 62)
    print("  ПОТРІБЕН ТОКЕН TELEGRAM-БОТА")
    print("=" * 62)
    print("  1) Відкрий @BotFather у Telegram")
    print("  2) /newbot → назва → юзернейм")
    print("  3) Скопіюй токен виду 123456789:AA...")
    print("=" * 62)
    while True:
        try:
            raw = input("Встав токен: ").strip().strip("\"'")
        except (EOFError, KeyboardInterrupt):
            raise SystemExit(
                "\n[!] Токен не введено. Створи power_bot/.env з рядком:\n"
                "POWER_BOT_TOKEN=123456789:AA...\n"
                "і запусти START_POWER_BOT.bat знову."
            ) from None
        match = re.search(r"\d{5,12}:[A-Za-z0-9_-]{30,}", raw)
        if match:
            token = match.group(0)
            save_token(token)
            print(f"[+] Токен збережено у {DB_PATH.parent / '.env'}")
            return token
        print("[x] Це не схоже на токен. Спробуй ще раз.")


# ---------------------------------------------------------------------------
# запуск
# ---------------------------------------------------------------------------
WEBHOOK_PATH = "/tg/webhook"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Світло Кропивницький — графік відключень")
    parser.add_argument(
        "--test",
        nargs="?",
        const="1.1",
        metavar="GROUP",
        help="отримати графік без Telegram, напр. --test 1.1",
    )
    parser.add_argument("--version", action="version", version=__version__)
    return parser.parse_args()


async def _health(_request: object) -> object:
    return web.Response(text="svitlo kropyvnytskyi ok")


async def _start_http(app: "web.Application", port: int) -> "web.AppRunner":
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner


async def _wait_until_stop() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop() -> None:
        stop.set()

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, _request_stop)
    except NotImplementedError:
        pass
    await stop.wait()


async def main() -> int:
    args = parse_args()
    if args.test:
        return await run_test(args.test)

    token = obtain_token()
    ensure_data_dir()
    storage = Storage(DB_PATH)
    hub = SourceHub()
    await hub.start()

    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    try:
        me = await bot.get_me()
    except TelegramUnauthorizedError:
        print("[x] Telegram не прийняв токен. Перевір його у @BotFather.")
        await hub.close()
        storage.close()
        return 1
    except Exception as exc:
        print(f"[x] Не вдалося підключитися до Telegram: {exc}")
        await hub.close()
        storage.close()
        return 1

    global _service
    _service = ScheduleService(bot, storage, hub)

    dp = Dispatcher(storage=MemoryStorage())
    # Панель власника — першою: інакше загальний обробник тексту в router її з'їдає.
    dp.include_router(admin_panel.router)
    dp.include_router(router)
    admin_panel.set_storage(storage)
    admin_panel.set_service(_service)

    commands = [
        BotCommand(command="start", description="Вибрати чергу"),
        BotCommand(command="schedule", description="Графік на сьогодні й завтра"),
        BotCommand(command="settings", description="Нагадування та сповіщення"),
        BotCommand(command="refresh", description="Оновити дані"),
        BotCommand(command="status", description="Стан джерела"),
        BotCommand(command="help", description="Довідка"),
        BotCommand(command="stop", description="Відписатися"),
        BotCommand(command="myid", description="Мій Telegram ID"),
    ]
    if ADMIN_ID or storage.owners():
        commands.append(BotCommand(command="admin", description="Панель власника"))

    await bot.set_my_commands(commands)
    with contextlib.suppress(Exception):
        await bot.set_my_name("Світло Кропивницький")
    with contextlib.suppress(Exception):
        await bot.set_my_description(
            "Графік відключень світла в Кропивницькому. Обери чергу — "
            "я нагадаю до відключення і коли світло має повернутися."
        )
    with contextlib.suppress(Exception):
        await bot.set_my_short_description("Графік світла в Кропивницькому")

    webhook_base = public_base_url()
    port = listen_port()
    secret = webhook_secret()
    http_runner: web.AppRunner | None = None

    tasks = [
        asyncio.create_task(_service.run(), name="poll-sources"),
        asyncio.create_task(_service.events(), name="events"),
    ]
    log.info("Бот @%s запущений", me.username)
    print(f"Бот @{me.username} запущений. Відкрий Telegram і натисни /start.")

    try:
        if webhook_base and port and web is not None and SimpleRequestHandler is not None:
            app = web.Application()
            app.router.add_get("/", _health)
            app.router.add_get("/health", _health)
            SimpleRequestHandler(
                dispatcher=dp, bot=bot, secret_token=secret
            ).register(app, path=WEBHOOK_PATH)
            setup_application(app, dp, bot=bot)
            await bot.set_webhook(
                webhook_base.rstrip("/") + WEBHOOK_PATH,
                secret_token=secret,
                drop_pending_updates=True,
                allowed_updates=dp.resolve_used_update_types(),
            )
            http_runner = await _start_http(app, port)
            log.info("Webhook %s%s", webhook_base, WEBHOOK_PATH)
            print(f"Webhook: {webhook_base}{WEBHOOK_PATH}")
            await _wait_until_stop()
        else:
            with contextlib.suppress(Exception):
                await bot.delete_webhook(drop_pending_updates=True)
            if port and web is not None:
                app = web.Application()
                app.router.add_get("/", _health)
                app.router.add_get("/health", _health)
                http_runner = await _start_http(app, port)
                log.info("Health-check на порту %s, режим polling", port)
            await dp.start_polling(
                bot, allowed_updates=dp.resolve_used_update_types()
            )
    except TelegramConflictError:
        print(
            "[x] Цей бот уже запущений в іншому вікні. "
            "Закрий інший екземпляр і спробуй знову."
        )
        return 1
    except asyncio.CancelledError:
        raise
    finally:
        _service.stop()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if http_runner is not None:
            await http_runner.cleanup()
        with contextlib.suppress(Exception):
            if webhook_base:
                await bot.delete_webhook()
        await hub.close()
        await bot.session.close()
        storage.close()
    return 0


def entrypoint() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.reconfigure(encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nЗупинено.")


if __name__ == "__main__":
    entrypoint()
