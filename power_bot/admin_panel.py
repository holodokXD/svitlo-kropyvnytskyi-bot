"""Панель власника бота «Світло Кропивницький».

Власник керує ботом прямо з Telegram:
- статистика та список підписників, видалення окремих підписок;
- розсилка всім підписникам;
- власні команди /команда -> відповідь;
- ручне оновлення графіка з джерела;
- журнал змін графіка;
- керування власниками (додати/зняти);
- повне очищення підписок.

Головний власник задається в .env (ADMIN_ID). Додаткових можна додати з панелі.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import re
from pathlib import Path
from typing import Any

from aiogram import Bot, F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .config import ADMIN_ID, CITY_OPERATOR_ID, CUSTOM_CMDS_PATH, DATA_DIR
from .storage import Storage

log = logging.getLogger("power_bot.admin")

router = Router(name="admin_panel")

_storage: Storage | None = None
_service: Any = None

USERS_PER_PAGE = 8


def set_storage(storage: Storage) -> None:
    global _storage
    _storage = storage


def set_service(service: Any) -> None:
    """Сервіс графіків (ScheduleService) для ручного оновлення та статусу."""

    global _service
    _service = service


class AdminFlow(StatesGroup):
    broadcast = State()
    add_cmd = State()
    add_owner = State()


# ---------------------------------------------------------------------------
# допоміжне
# ---------------------------------------------------------------------------
def _db() -> Storage:
    if _storage is None:
        raise RuntimeError("Сховище ще не підключене")
    return _storage


def _is_owner(user_id: int | None) -> bool:
    return _storage is not None and _storage.is_owner(user_id)


def _owner_only(handler):
    @functools.wraps(handler)
    async def wrapper(message: Message, *args: Any, **kwargs: Any):
        if not _is_owner(message.from_user.id if message.from_user else None):
            await message.answer("⛔ Ця команда лише для власника бота.")
            return
        return await handler(message, *args, **kwargs)

    return wrapper


async def _cb_owner(callback: CallbackQuery) -> bool:
    if _is_owner(callback.from_user.id):
        return True
    log.info(
        "admin callback denied: id=%s username=%s data=%s",
        callback.from_user.id,
        callback.from_user.username,
        callback.data,
    )
    await callback.answer("⛔ Немає доступу", show_alert=True)
    return False


def _esc(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# ---------------------------------------------------------------------------
# власні команди
# ---------------------------------------------------------------------------
def _load_custom_cmds() -> dict[str, str]:
    if not CUSTOM_CMDS_PATH.exists():
        return {}
    try:
        data = json.loads(CUSTOM_CMDS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except (json.JSONDecodeError, OSError):
        pass
    return {}


def _save_custom_cmds(cmds: dict[str, str]) -> None:
    CUSTOM_CMDS_PATH.parent.mkdir(parents=True, exist_ok=True)
    CUSTOM_CMDS_PATH.write_text(
        json.dumps(cmds, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _cmd_name(raw: str) -> str | None:
    name = raw.lstrip("/").split("@")[0].strip().lower()
    if not re.fullmatch(r"[a-zа-яіїєґ0-9_]{1,32}", name):
        return None
    return name


# ---------------------------------------------------------------------------
# клавіатури
# ---------------------------------------------------------------------------
def admin_menu_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
        InlineKeyboardButton(text="👥 Підписники", callback_data="adm:users:0"),
    )
    kb.row(
        InlineKeyboardButton(text="📢 Розсилка", callback_data="adm:broadcast"),
        InlineKeyboardButton(text="🧩 Мої команди", callback_data="adm:cmds"),
    )
    kb.row(
        InlineKeyboardButton(text="🔄 Оновити графік", callback_data="adm:refresh"),
        InlineKeyboardButton(text="📜 Журнал", callback_data="adm:log"),
    )
    kb.row(
        InlineKeyboardButton(text="👑 Власники", callback_data="adm:owners"),
        InlineKeyboardButton(text="🧹 Очистити", callback_data="adm:wipe"),
    )
    kb.row(InlineKeyboardButton(text="✖️ Закрити", callback_data="adm:close"))
    return kb.as_markup()


def _back_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="⬅️ У меню", callback_data="adm:menu"))
    return kb.as_markup()


def _cancel_kb() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.row(InlineKeyboardButton(text="✖️ Скасувати", callback_data="adm:cancel"))
    return kb.as_markup()


async def _edit(message: Message | None, text: str, kb: InlineKeyboardMarkup) -> None:
    if message is None:
        return
    try:
        await message.edit_text(text, reply_markup=kb)
    except Exception as exc:
        if "message is not modified" in str(exc):
            return
        with contextlib.suppress(Exception):
            await message.answer(text, reply_markup=kb)


# ---------------------------------------------------------------------------
# екрани
# ---------------------------------------------------------------------------
def _menu_text() -> str:
    return (
        "👑 <b>Панель власника</b>\n\n"
        "Ти керуєш ботом «Світло Кропивницький». Обери дію:\n\n"
        "<i>Підписники — перегляд і видалення. Розсилка — повідомлення всім. "
        "Очистити — видалити всі підписки.</i>"
    )


async def _render_users(message: Message, page: int) -> None:
    subs = _db().all_subscriptions()
    if not subs:
        await _edit(message, "👥 <b>Підписники</b>\n\nПідписок ще немає.", _back_kb())
        return

    pages = max(1, (len(subs) + USERS_PER_PAGE - 1) // USERS_PER_PAGE)
    page = max(0, min(page, pages - 1))
    page_subs = subs[page * USERS_PER_PAGE : (page + 1) * USERS_PER_PAGE]

    lines = [
        "👥 <b>Підписники</b>",
        "",
        f"Усього: <b>{len(subs)}</b>. Натисни на підписника, щоб видалити.",
        "",
    ]
    for sub in page_subs:
        created = sub.created
        when = f" · з {created:%d.%m}" if created else ""
        lines.append(f"• <code>{sub.chat_id}</code> · черга {_esc(sub.group)}{when}")

    kb = InlineKeyboardBuilder()
    for sub in page_subs:
        kb.row(
            InlineKeyboardButton(
                text=f"❌ {sub.chat_id} · черга {sub.group}",
                callback_data=f"adm:deluser:{sub.chat_id}:{page}",
            )
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"adm:users:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="adm:noop"))
    if page + 1 < pages:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"adm:users:{page + 1}"))
    kb.row(*nav)
    kb.row(InlineKeyboardButton(text="⬅️ У меню", callback_data="adm:menu"))
    await _edit(message, "\n".join(lines), kb.as_markup())


async def _render_cmds(message: Message) -> None:
    cmds = _load_custom_cmds()
    kb = InlineKeyboardBuilder()
    for name in cmds:
        kb.row(
            InlineKeyboardButton(
                text=f"🗑 /{name}", callback_data=f"adm:delcmd:{name}"
            )
        )
    kb.row(InlineKeyboardButton(text="➕ Додати команду", callback_data="adm:addcmd"))
    kb.row(InlineKeyboardButton(text="⬅️ У меню", callback_data="adm:menu"))

    if cmds:
        lines = ["🧩 <b>Мої команди</b>\n"]
        for name, response in cmds.items():
            preview = response.replace("\n", " ")[:60]
            lines.append(f"• /{name} — {_esc(preview)}")
    else:
        lines = [
            "🧩 <b>Мої команди</b>\n",
            "Поки порожньо. Натисни «Додати команду».",
        ]
    await _edit(message, "\n".join(lines), kb.as_markup())


async def _render_owners(message: Message) -> None:
    owners = _db().owners()
    kb = InlineKeyboardBuilder()
    for owner in owners:
        if ADMIN_ID and owner == ADMIN_ID:
            continue
        kb.row(
            InlineKeyboardButton(
                text=f"🗑 {owner}", callback_data=f"adm:delowner:{owner}"
            )
        )
    kb.row(InlineKeyboardButton(text="➕ Додати власника", callback_data="adm:addowner"))
    kb.row(InlineKeyboardButton(text="⬅️ У меню", callback_data="adm:menu"))

    lines = ["👑 <b>Власники бота</b>\n"]
    for owner in owners:
        mark = " (головний)" if ADMIN_ID and owner == ADMIN_ID else ""
        lines.append(f"• <code>{owner}</code>{mark}")
    lines.append("")
    lines.append(
        "Головний власник задається в <code>.env</code> (ADMIN_ID). "
        "Інших можна додати тут — вони бачитимуть цю панель."
    )
    await _edit(message, "\n".join(lines), kb.as_markup())


# ---------------------------------------------------------------------------
# вхід у панель
# ---------------------------------------------------------------------------
@router.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    user = message.from_user
    uid = user.id if user else None
    ok = _is_owner(uid)
    log.info(
        "admin request: id=%s username=%s owner=%s",
        uid,
        user.username if user else None,
        ok,
    )
    if not ok:
        await message.answer("⛔ Ця команда лише для власника бота.")
        return
    await message.answer(_menu_text(), reply_markup=admin_menu_kb())


@router.callback_query(F.data == "admin:menu")
async def cb_admin_menu(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    await callback.answer()
    await _edit(callback.message, _menu_text(), admin_menu_kb())


@router.callback_query(F.data == "adm:menu")
async def cb_back_menu(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    await callback.answer()
    await _edit(callback.message, _menu_text(), admin_menu_kb())


@router.callback_query(F.data == "adm:noop")
async def cb_admin_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data == "adm:close")
async def cb_admin_close(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    await callback.answer()
    with contextlib.suppress(Exception):
        if callback.message is not None:
            await callback.message.delete()


# ---------------------------------------------------------------------------
# статистика
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:stats")
async def cb_admin_stats(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    subs = _db().all_subscriptions()
    groups: dict[str, int] = {}
    for sub in subs:
        groups[sub.group] = groups.get(sub.group, 0) + 1

    lines = [
        "📊 <b>Статистика</b>",
        "",
        f"👥 Підписників: <b>{len(subs)}</b>",
        f"👑 Власників: <b>{len(_db().owners())}</b>",
        f"📨 Подій у пам'яті: <b>{_db().count_sent_events()}</b>",
    ]
    if groups:
        lines.append("")
        lines.append("<b>По чергах:</b>")
        for group, count in sorted(groups.items()):
            lines.append(f"  • черга {group}: {count}")
    else:
        lines.append("")
        lines.append("Підписок ще немає.")

    source = fetched_at = error = None
    op = _city_operator()
    if _service is not None and op is not None:
        with contextlib.suppress(Exception):
            source, fetched_at, error = _service.hub.status(op)
    lines.append("")
    lines.append("<b>Джерело:</b>")
    lines.append(f"  • {_esc(source) if source else 'ще не завантажено'}")
    if fetched_at is not None:
        lines.append(f"  • оновлено: {fetched_at:%d.%m %H:%M}")
    if error:
        lines.append(f"  • ⚠️ {_esc(str(error)[:200])}")

    await _edit(callback.message, "\n".join(lines), admin_menu_kb())
    await callback.answer()


def _city_operator():
    from .ua_outages import operator  # локальний імпорт, щоб не плодити цикли

    return operator(CITY_OPERATOR_ID)


# ---------------------------------------------------------------------------
# підписники
# ---------------------------------------------------------------------------
@router.callback_query(F.data.startswith("adm:users:"))
async def cb_admin_users(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    try:
        page = max(0, int((callback.data or "").split(":")[2]))
    except (ValueError, IndexError):
        page = 0
    await _render_users(callback.message, page)
    await callback.answer()


@router.callback_query(F.data.startswith("adm:deluser:"))
async def cb_admin_deluser(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    parts = (callback.data or "").split(":")
    try:
        chat_id = int(parts[2])
        page = int(parts[3]) if len(parts) > 3 else 0
    except (ValueError, IndexError):
        await callback.answer("Некоректні дані", show_alert=True)
        return
    removed = _db().delete_subscription(chat_id)
    await callback.answer("✅ Підписку видалено" if removed else "Уже не підписаний")
    await _render_users(callback.message, page)


# ---------------------------------------------------------------------------
# розсилка
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _cb_owner(callback):
        return
    await state.set_state(AdminFlow.broadcast)
    await callback.answer()
    await _edit(
        callback.message,
        "📢 <b>Розсилка</b>\n\n"
        "Напиши текст — я надішлю його всім підписникам.\n\n"
        "Або натисни «Скасувати».",
        _cancel_kb(),
    )


@router.callback_query(F.data == "adm:cancel")
async def cb_admin_cancel(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _cb_owner(callback):
        return
    await state.clear()
    await callback.answer("Скасовано")
    await _edit(callback.message, _menu_text(), admin_menu_kb())


@router.message(AdminFlow.broadcast)
async def on_broadcast_text(message: Message, state: FSMContext, bot: Bot) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    if (message.text or "").startswith("/"):
        await state.clear()
        await message.answer("Скасовано. /menu — меню, /admin — панель.")
        return
    text = (message.text or "").strip()
    if not text:
        await message.answer("Порожнє повідомлення. Напиши текст або /cancel.")
        return
    await state.clear()

    subs = _db().all_subscriptions()
    if not subs:
        await message.answer("Підписників немає — надсилати нікому.")
        return

    status = await message.answer(f"📢 Надсилаю {len(subs)} підписникам…")
    sent = failed = 0
    for sub in subs:
        try:
            # parse_mode=None: текст власника не має ламати HTML-розмітку бота
            await bot.send_message(sub.chat_id, text, parse_mode=None)
            sent += 1
        except Exception as exc:  # заблоковані/видалені чати не мають валити розсилку
            failed += 1
            log.warning("Розсилка %s: %s", sub.chat_id, exc)
    with contextlib.suppress(Exception):
        await status.edit_text(
            "📢 <b>Розсилку завершено</b>\n\n"
            f"✅ Доставлено: <b>{sent}</b>\n"
            f"❌ Помилок: <b>{failed}</b>",
            reply_markup=admin_menu_kb(),
        )


# ---------------------------------------------------------------------------
# власні команди
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:cmds")
async def cb_admin_cmds(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    await _render_cmds(callback.message)
    await callback.answer()


@router.callback_query(F.data == "adm:addcmd")
async def cb_admin_addcmd(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _cb_owner(callback):
        return
    await state.set_state(AdminFlow.add_cmd)
    await callback.answer()
    await _edit(
        callback.message,
        "➕ <b>Нова команда</b>\n\n"
        "Напиши одним повідомленням: <code>назва текст відповіді</code>\n\n"
        "Наприклад: <code>графік Ось твій графік 👇</code>",
        _cancel_kb(),
    )


@router.message(AdminFlow.add_cmd)
async def on_addcmd_text(message: Message, state: FSMContext) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    if (message.text or "").startswith("/"):
        await state.clear()
        await message.answer("Скасовано. /admin — панель.")
        return
    parts = (message.text or "").strip().split(maxsplit=1)
    if len(parts) < 2 or (name := _cmd_name(parts[0])) is None:
        await message.answer(
            "Не зрозумів. Формат: <code>назва текст</code>. Спробуй ще раз або /cancel."
        )
        return
    cmds = _load_custom_cmds()
    cmds[name] = parts[1].strip()
    _save_custom_cmds(cmds)
    await state.clear()
    await message.answer(
        f"✅ Команду <code>/{name}</code> додано.",
        reply_markup=admin_menu_kb(),
    )


@router.callback_query(F.data.startswith("adm:delcmd:"))
async def cb_admin_delcmd(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    name = (callback.data or "").split(":", 2)[2]
    cmds = _load_custom_cmds()
    if name in cmds:
        del cmds[name]
        _save_custom_cmds(cmds)
        await callback.answer(f"/{name} видалено")
    else:
        await callback.answer("Команди вже немає", show_alert=True)
    await _render_cmds(callback.message)


# ---------------------------------------------------------------------------
# оновлення графіка та журнал
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:refresh")
async def cb_admin_refresh(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    if _service is None:
        await callback.answer("Сервіс ще не готовий", show_alert=True)
        return
    await callback.answer("Оновлюю…")
    await _edit(callback.message, "🔄 Оновлюю графік з джерела…", _back_kb())
    try:
        schedules = await _service.refresh_operator(CITY_OPERATOR_ID, force=True)
        source = _service.hub.cached_source(CITY_OPERATOR_ID)
        fetched_at = _service.hub.cached_at(CITY_OPERATOR_ID)
        days = ", ".join(f"{day:%d.%m}" for day in sorted(schedules)) or "—"
        lines = [
            "🔄 <b>Графік оновлено</b>",
            "",
            f"📅 Дні: <b>{days}</b>",
            f"🌐 Джерело: {_esc(source or '—')}",
        ]
        if fetched_at is not None:
            lines.append(f"🕒 {fetched_at:%d.%m %H:%M}")
        text = "\n".join(lines)
    except Exception as exc:
        text = f"⚠️ Не вдалося оновити:\n<code>{_esc(str(exc)[:300])}</code>"
    await _edit(callback.message, text, admin_menu_kb())


@router.callback_query(F.data == "adm:log")
async def cb_admin_log(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    path: Path = DATA_DIR / "changes.log"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()[-15:]
    except OSError:
        lines = []
    if not lines:
        text = "📜 Журнал порожній — змін графіка ще не було."
    else:
        text = "📜 <b>Останні зміни</b>\n\n" + "\n".join(
            f"<code>{_esc(line[:180])}</code>" for line in reversed(lines)
        )
    await _edit(callback.message, text, _back_kb())
    await callback.answer()


# ---------------------------------------------------------------------------
# власники
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:owners")
async def cb_admin_owners(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    await _render_owners(callback.message)
    await callback.answer()


@router.callback_query(F.data == "adm:addowner")
async def cb_admin_addowner(callback: CallbackQuery, state: FSMContext) -> None:
    if not await _cb_owner(callback):
        return
    await state.set_state(AdminFlow.add_owner)
    await callback.answer()
    await _edit(
        callback.message,
        "➕ <b>Новий власник</b>\n\n"
        "Надішли числовий Telegram ID (наприклад, <code>123456789</code>).\n"
        "Свій ID людина дізнається командою /myid.",
        _cancel_kb(),
    )


@router.message(AdminFlow.add_owner)
async def on_addowner_text(message: Message, state: FSMContext) -> None:
    if not _is_owner(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    raw = (message.text or "").strip()
    if raw.startswith("/"):
        await state.clear()
        await message.answer("Скасовано. /admin — панель.")
        return
    if not raw.isdigit() or not (1 <= int(raw) <= 10**13):
        await message.answer("Це не схоже на Telegram ID. Спробуй ще раз або /cancel.")
        return
    _db().add_owner(
        int(raw), added_by=message.from_user.id if message.from_user else None
    )
    await state.clear()
    await message.answer(
        f"✅ <code>{raw}</code> тепер власник бота.",
        reply_markup=admin_menu_kb(),
    )


@router.callback_query(F.data.startswith("adm:delowner:"))
async def cb_admin_delowner(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    try:
        owner = int((callback.data or "").split(":", 2)[2])
    except ValueError:
        await callback.answer("Некоректний ID", show_alert=True)
        return
    if _db().remove_owner(owner):
        await callback.answer("Власника знято")
    else:
        await callback.answer("Головного власника зняти не можна", show_alert=True)
    await _render_owners(callback.message)


# ---------------------------------------------------------------------------
# очищення
# ---------------------------------------------------------------------------
@router.callback_query(F.data == "adm:wipe")
async def cb_admin_wipe(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    count = _db().count_subscriptions()
    kb = InlineKeyboardBuilder()
    kb.row(
        InlineKeyboardButton(
            text=f"🗑 Так, видалити {count}", callback_data="adm:wipe_yes"
        ),
        InlineKeyboardButton(text="↩️ Ні", callback_data="adm:menu"),
    )
    await _edit(
        callback.message,
        "🧹 <b>Очистити все?</b>\n\n"
        f"Буде видалено підписок: <b>{count}</b>.\n"
        "Сам графік і налаштування бота залишаться.\n\n"
        "Цю дію не можна скасувати.",
        kb.as_markup(),
    )
    await callback.answer()


@router.callback_query(F.data == "adm:wipe_yes")
async def cb_admin_wipe_yes(callback: CallbackQuery) -> None:
    if not await _cb_owner(callback):
        return
    removed = _db().clear_subscriptions()
    await callback.answer("Готово")
    await _edit(
        callback.message,
        f"🧹 Видалено підписок: <b>{removed}</b>.",
        admin_menu_kb(),
    )


# ---------------------------------------------------------------------------
# команди власника
# ---------------------------------------------------------------------------
@router.message(Command("myid"))
async def cmd_myid(message: Message) -> None:
    user = message.from_user
    if user is None:
        return
    is_owner = _is_owner(user.id)
    log.info(
        "myid request: id=%s username=%s owner=%s",
        user.id,
        user.username,
        is_owner,
    )
    owner = "так 👑" if is_owner else "ні"
    name = " ".join(part for part in (user.first_name, user.last_name) if part)
    await message.answer(
        f"🪪 Твій Telegram ID: <code>{user.id}</code>\n"
        f"👤 {_esc(name) or '—'}\n"
        f"Власник бота: <b>{owner}</b>"
    )


@router.message(Command("addcmd"))
@_owner_only
async def cmd_addcmd(message: Message, command: CommandObject) -> None:
    """Додати свою команду: /addcmd привіт Привіт! Я твій бот."""
    if not command.args:
        await message.answer(
            "✍️ Використання: <code>/addcmd назва текст відповіді</code>\n"
            "Приклад: <code>/addcmd привіт Привіт! Я твій бот.</code>"
        )
        return
    parts = command.args.split(maxsplit=1)
    if len(parts) < 2 or (name := _cmd_name(parts[0])) is None:
        await message.answer("⛔ Потрібні назва і текст відповіді.")
        return
    cmds = _load_custom_cmds()
    cmds[name] = parts[1].strip()
    _save_custom_cmds(cmds)
    await message.answer(f"✅ Команду <code>/{name}</code> додано.")


@router.message(Command("delcmd"))
@_owner_only
async def cmd_delcmd(message: Message, command: CommandObject) -> None:
    """Видалити свою команду: /delcmd привіт"""
    name = _cmd_name(command.args or "")
    if name is None:
        await message.answer("✍️ Використання: <code>/delcmd назва</code>")
        return
    cmds = _load_custom_cmds()
    if name not in cmds:
        await message.answer(f"⚠️ Команди <code>/{name}</code> немає.")
        return
    del cmds[name]
    _save_custom_cmds(cmds)
    await message.answer(f"🗑 Команду <code>/{name}</code> видалено.")


@router.message(Command("listcmd"))
@_owner_only
async def cmd_listcmd(message: Message) -> None:
    cmds = _load_custom_cmds()
    if not cmds:
        await message.answer("🧩 Своїх команд ще немає.")
        return
    lines = ["🧩 <b>Мої команди:</b>\n"]
    for name, response in cmds.items():
        lines.append(f"• /{name} — {_esc(response[:120])}")
    await message.answer("\n".join(lines))


@router.message(Command("broadcast"))
@_owner_only
async def cmd_broadcast(message: Message, command: CommandObject, bot: Bot) -> None:
    """Розсилка: /broadcast Текст повідомлення"""
    text = (command.args or "").strip()
    if not text:
        await message.answer("✍️ Використання: <code>/broadcast текст</code>")
        return
    subs = _db().all_subscriptions()
    sent = failed = 0
    for sub in subs:
        try:
            await bot.send_message(sub.chat_id, text, parse_mode=None)
            sent += 1
        except Exception as exc:
            failed += 1
            log.warning("Розсилка %s: %s", sub.chat_id, exc)
    await message.answer(
        "📢 <b>Розсилку завершено</b>\n\n"
        f"✅ Доставлено: <b>{sent}</b>\n"
        f"❌ Помилок: <b>{failed}</b>"
    )


@router.message(Command("reload"))
@_owner_only
async def cmd_reload(message: Message) -> None:
    await message.answer(
        "🔄 Налаштування перечитано.\n"
        f"Своїх команд: <b>{len(_load_custom_cmds())}</b>"
    )


# ---------------------------------------------------------------------------
# власні команди (останній обробник: усе інше — далі по ланцюжку)
# ---------------------------------------------------------------------------
@router.message(F.text.startswith("/"))
async def on_custom_command(message: Message) -> None:
    parts = (message.text or "").strip().split(maxsplit=1)
    if not parts:
        raise SkipHandler
    name = parts[0][1:].split("@")[0].lower()
    cmds = _load_custom_cmds()
    if name not in cmds:
        raise SkipHandler
    await message.answer(cmds[name])
