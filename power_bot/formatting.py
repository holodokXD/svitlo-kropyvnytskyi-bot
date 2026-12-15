"""Тексти повідомлень бота. Усе динамічне екранується, бо parse_mode=HTML."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .storage import Subscription
from .ua_outages import (
    KYIV,
    DaySchedule,
    Operator,
    Outage,
    current_outage,
    next_outage,
)
from .ua_outages.models import at as kyiv_at

MAX_TEXT = 3900


def esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def clip(text: str, limit: int = MAX_TEXT) -> str:
    """Обрізати текст, не зламавши HTML-теги (інакше Telegram відхилить повідомлення)."""

    if len(text) <= limit:
        return text

    cut = text[: limit - 60]
    # Не ріжемо посеред тега або HTML-сутності.
    if cut.rfind("<") > cut.rfind(">"):
        cut = cut[: cut.rfind("<")]
    if cut.rfind("&") > cut.rfind(";"):
        cut = cut[: cut.rfind("&")]

    stack: list[str] = []
    for match in re.finditer(r"<(/?)([a-zA-Z0-9]+)(?:\s[^>]*)?>", cut):
        closing, tag = match.group(1), match.group(2).lower()
        if closing:
            if stack and stack[-1] == tag:
                stack.pop()
            elif tag in stack:
                stack.remove(tag)
        elif not match.group(0).endswith("/>"):
            stack.append(tag)

    closers = "".join(f"</{tag}>" for tag in reversed(stack))
    return cut.rstrip() + "\n\n<i>…повідомлення обрізано</i>" + closers


def fmt_stamp(moment: datetime | None) -> str:
    if moment is None:
        return "—"
    return moment.astimezone(KYIV).strftime("%d.%m %H:%M")


def fmt_day(day: date, now: datetime) -> str:
    today = now.astimezone(KYIV).date()
    if day == today:
        return f"Сьогодні, {day:%d.%m}"
    if day == today + timedelta(days=1):
        return f"Завтра, {day:%d.%m}"
    return f"{day:%d.%m}"


def fmt_range(outage: Outage) -> str:
    start = outage.start.astimezone(KYIV)
    end = outage.end.astimezone(KYIV)
    if start.date() == end.date():
        return f"{start:%H:%M}–{end:%H:%M}"
    if end.time() == time(0, 0) and end.date() == start.date() + timedelta(days=1):
        return f"{start:%H:%M}–00:00"
    return f"{start:%d.%m %H:%M}–{end:%d.%m %H:%M}"


def fmt_duration(delta: timedelta) -> str:
    total = max(0, int(delta.total_seconds()))
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours and minutes:
        return f"{hours} г {minutes} хв"
    if hours:
        return f"{hours} г"
    return f"{minutes} хв"


def fmt_remaining(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    if total <= 0:
        return "ось-ось"
    if total < 90:
        return "менше 2 хв"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} хв"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} г {minutes} хв" if minutes else f"{hours} г"
    days, hours = divmod(hours, 24)
    return f"{days} дн {hours} г" if hours else f"{days} дн"


@dataclass(slots=True)
class DaySegment:
    """Шматок дня з однаковим станом світла: on / off / maybe."""

    start: datetime
    end: datetime
    state: str


def day_segments(schedule: DaySchedule, group: str) -> list[DaySegment]:
    """Розбити добу черги на відрізки: 00:00–24:00, без дірок.

    Відключення за графіком — ``off`` (🔴), можливі — ``maybe`` (🟡),
    увесь інший час — ``on`` (🟢).
    """

    day_start = kyiv_at(schedule.day, 0)
    day_end = kyiv_at(schedule.day + timedelta(days=1), 0)
    clipped: list[tuple[datetime, datetime, bool]] = []
    for outage in schedule.outages(group):
        start = max(outage.start.astimezone(KYIV), day_start)
        end = min(outage.end.astimezone(KYIV), day_end)
        if end > start:
            clipped.append((start, end, outage.possible))
    clipped.sort(key=lambda item: (item[0], item[2]))

    segments: list[DaySegment] = []
    cursor = day_start
    for start, end, possible in clipped:
        if end <= cursor:
            continue
        if start > cursor:
            segments.append(DaySegment(cursor, start, "on"))
        seg_start = max(start, cursor)
        segments.append(DaySegment(seg_start, end, "maybe" if possible else "off"))
        cursor = end
    if cursor < day_end:
        segments.append(DaySegment(cursor, day_end, "on"))
    return segments


_SEGMENT_STYLE = {
    "on": ("🟢", "світло є"),
    "off": ("🔴", "вимкнено"),
    "maybe": ("🟡", "можливе відключення"),
}


def fmt_segment_line(segment: DaySegment, day: date, now: datetime) -> str:
    day_end = kyiv_at(day + timedelta(days=1), 0)
    start = segment.start.astimezone(KYIV)
    end = segment.end.astimezone(KYIV)
    end_label = "24:00" if end == day_end else f"{end:%H:%M}"
    icon, label = _SEGMENT_STYLE[segment.state]
    suffix = " <b>← зараз</b>" if segment.start <= now < segment.end else ""
    return f"{icon} <code>{start:%H:%M}–{end_label}</code> {label}{suffix}"


def fmt_outage_line(outage: Outage, *, now: datetime | None = None, current: Outage | None = None) -> str:
    icon = "🟡" if outage.possible else "🔴"
    suffix = ""
    if outage.possible:
        suffix = " <i>(можливе)</i>"
    if now is not None and current is not None and outage == current:
        suffix += " <b>← зараз</b>"
    return f"{icon} <code>{fmt_range(outage)}</code>{suffix}"


def _current_and_next(
    schedules: dict[date, DaySchedule], group: str, now: datetime
) -> tuple[Outage | None, Outage | None]:
    values = list(schedules.values())
    current = current_outage(values, group, now, possible=True)
    upcoming = next_outage(values, group, now, possible=True)
    return current, upcoming


def status_line(schedules: dict[date, DaySchedule], group: str, now: datetime) -> str:
    if not schedules:
        return "⏳ Графік ще не завантажено."
    current, upcoming = _current_and_next(schedules, group, now)
    lines: list[str] = []
    if current is not None:
        end = current.end.astimezone(KYIV)
        if current.possible:
            lines.append(f"🟡 Можливе відключення зараз, до <b>{end:%H:%M}</b>")
        else:
            lines.append(f"🔴 Зараз відключення, до <b>{end:%H:%M}</b>")
    else:
        lines.append("🟢 Зараз світло є.")
    if upcoming is not None:
        icon = "🟡" if upcoming.possible else "🔴"
        lines.append(
            f"🕗 Наступне: {icon} <code>{fmt_range(upcoming)}</code> "
            f"<i>(через {fmt_remaining(upcoming.start - now)})</i>"
        )
    return "\n".join(lines)


def main_text(
    sub: Subscription,
    op: Operator,
    region_name: str,
    schedules: dict[date, DaySchedule],
    source: str | None,
    fresh_at: datetime | None,
    *,
    error: str | None = None,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(KYIV)
    reminder = (
        f"за {sub.notify_before} хв" if sub.notify_before > 0 else "вимкнено"
    )
    lines = [
        "⚡ <b>Світло Кропивницький</b>",
        "",
        "📍 <b>Кропивницький</b>",
        f"🔢 {esc(op.group_label.capitalize())}: <b>{esc(sub.group)}</b>",
        "",
        status_line(schedules, sub.group, now),
    ]
    today_schedule = schedules.get(now.astimezone(KYIV).date())
    if today_schedule is not None and not today_schedule.unknown.get(sub.group):
        lines.extend(
            [
                "",
                f"<b>{esc(fmt_day(today_schedule.day, now))}</b>",
                _day_block(today_schedule, sub.group, now, include_notes=False),
            ]
        )
    lines.extend(
        [
            "",
            f"⏰ Нагадування: {esc(reminder)}",
        ]
    )
    if fresh_at is not None:
        lines.append(
            f"<i>Дані: {esc(source or '—')} · {esc(fmt_stamp(fresh_at))}</i>"
        )
    if error:
        lines.append(f"⚠️ <i>Останнє оновлення не вдалося: {esc(error[:180])}</i>")
    return clip("\n".join(lines))


def _day_block(
    schedule: DaySchedule, group: str, now: datetime, *, include_notes: bool = True
) -> str:
    unknown = schedule.unknown.get(group)
    if unknown:
        return f"⚠️ {esc(unknown)}"

    if schedule.mentions(group):
        lines = [
            fmt_segment_line(segment, schedule.day, now)
            for segment in day_segments(schedule, group)
        ]
        outages = schedule.outages(group)
        definite = sum(
            (outage.duration for outage in outages if not outage.possible),
            timedelta(),
        )
        possible = sum(
            (outage.duration for outage in outages if outage.possible),
            timedelta(),
        )
        if definite:
            lines.append(f"<i>Разом без світла: {fmt_duration(definite)}</i>")
        if possible:
            lines.append(f"<i>Можливо без світла: {fmt_duration(possible)}</i>")
    else:
        lines = ["ℹ️ Оператор не вказав цю чергу на цей день."]

    if include_notes and schedule.notes:
        notes = " ".join(note.strip() for note in schedule.notes if note.strip())
        if notes:
            lines.append(f"📝 <i>{esc(notes[:500])}</i>")
    return "\n".join(lines)


def schedule_text(
    sub: Subscription,
    op: Operator,
    region_name: str,
    schedules: dict[date, DaySchedule],
    source: str | None,
    fresh_at: datetime | None,
    *,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(KYIV)
    today = now.astimezone(KYIV).date()
    lines = [
        f"📅 <b>Графік · {esc(op.group_label)} {esc(sub.group)}</b>",
        "📍 Кропивницький",
        "",
    ]

    if not schedules:
        lines.append("⏳ Графік ще не опубліковано або джерело не відповіло.")
    else:
        for offset in (0, 1):
            day = today + timedelta(days=offset)
            schedule = schedules.get(day)
            heading = fmt_day(day, now)
            lines.append(f"<b>{esc(heading)}</b>")
            if schedule is None:
                lines.append(
                    "Графік на завтра ще не опубліковано."
                    if offset == 1
                    else "Графік на сьогодні не опубліковано."
                )
            else:
                lines.append(_day_block(schedule, sub.group, now))
            lines.append("")

    if schedules:
        lines.append(
            "<i>🔴 вимкнено · 🟢 світло є · 🟡 можливе відключення</i>"
        )
        lines.append("")

    if fresh_at is not None:
        lines.append(
            f"<i>Оновлено: {esc(fmt_stamp(fresh_at))} · {esc(source or '—')}</i>"
        )
    lines.append(
        "<i>Це офіційний графік, а не датчик. Аварійні відключення можуть бути поза ним.</i>"
    )
    return clip("\n".join(lines))


def welcome_text() -> str:
    return (
        "⚡ <b>Світло Кропивницький</b>\n\n"
        "Я слідкую за офіційним графіком відключень світла в Кропивницькому "
        "і пишу, коли:\n"
        "• скоро відключення;\n"
        "• світло мало б зникнути;\n"
        "• світло мало б повернутися;\n"
        "• графік змінився.\n\n"
        "Джерело: канал <a href=\"https://t.me/SvitloKropyvnytskyiMisto\">"
        "Світло Кропивницький</a>.\n\n"
        "Обери свою чергу 👇"
    )


def help_text() -> str:
    return (
        "ℹ️ <b>Як це працює</b>\n\n"
        "Бот лише для <b>Кропивницького</b>. Графік беру з офіційного каналу "
        "<a href=\"https://t.me/SvitloKropyvnytskyiMisto\">Світло Кропивницький</a> "
        "і оновлюю приблизно кожні 5 хвилин.\n\n"
        "<b>Команди</b>\n"
        "/start — вибрати чергу\n"
        "/schedule — графік на сьогодні й завтра\n"
        "/settings — нагадування та сповіщення\n"
        "/refresh — примусово оновити дані\n"
        "/status — стан джерела\n"
        "/stop — відписатися\n\n"
        "<b>Важливо</b>\n"
        "Я не датчик у твоєму домі. Я пишу за <i>плановим</i> графіком. "
        "Аварійні відключення, обриви та ремонти можуть бути поза графіком.\n\n"
        "Якщо джерело не відповідає — спробуй /refresh пізніше."
    )


def settings_text(sub: Subscription, op: Operator, region_name: str) -> str:
    def mark(value: bool) -> str:
        return "✅ увімкнено" if value else "❌ вимкнено"

    reminder = f"за {sub.notify_before} хв" if sub.notify_before > 0 else "вимкнено"
    return (
        "⚙️ <b>Налаштування</b>\n\n"
        f"📍 Кропивницький\n"
        f"🔢 {esc(op.group_label.capitalize())}: <b>{esc(sub.group)}</b>\n\n"
        f"⏰ Нагадування: <b>{esc(reminder)}</b>\n"
        f"🔔 Початок: {mark(sub.notify_start)}\n"
        f"🟢 Кінець: {mark(sub.notify_end)}\n"
        f"🔄 Зміни графіка: {mark(sub.notify_changes)}\n"
        f"🟡 Можливі відключення: {mark(sub.notify_possible)}\n\n"
        "<i>«Можливі» впливає лише на сповіщення. У графіку вони показані завжди.</i>"
    )


def source_html(source: str | None, source_link: str | None) -> str:
    """Назва джерела, а якщо є адреса — клікабельна, щоб було видно, звідки дані."""

    if not source:
        return ""
    if source_link:
        return f'<a href="{html.escape(source_link, quote=True)}">{esc(source)}</a>'
    return esc(source)


def status_text(
    sub: Subscription,
    op: Operator,
    region_name: str,
    schedules: dict[date, DaySchedule],
    source: str | None,
    fresh_at: datetime | None,
    error: str | None,
    *,
    source_link: str | None = None,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(KYIV)
    days = ", ".join(day.strftime("%d.%m") for day in sorted(schedules)) or "—"
    return (
        "📡 <b>Стан даних</b>\n\n"
        f"📍 Кропивницький\n"
        f"🔢 {esc(op.group_label.capitalize())}: <b>{esc(sub.group)}</b>\n\n"
        f"Джерело: <b>{source_html(source, source_link) or 'ще не було'}</b>\n"
        f"Оновлено: <b>{esc(fmt_stamp(fresh_at))}</b>\n"
        f"Дні: {esc(days)}\n"
        f"Статус: {status_line(schedules, sub.group, now)}\n"
        + (f"\n⚠️ Остання помилка: <code>{esc(error[:300])}</code>" if error else "")
    )


@dataclass(slots=True)
class ChangeInfo:
    day: date
    old_schedule: DaySchedule | None
    new_schedule: DaySchedule
    old_outages: tuple[Outage, ...]
    new_outages: tuple[Outage, ...]
    old_unknown: str | None
    new_unknown: str | None
    old_notes: tuple[str, ...]
    new_notes: tuple[str, ...]
    old_mentioned: bool
    new_mentioned: bool

    @property
    def only_notes(self) -> bool:
        return (
            self.old_schedule is not None
            and self.old_outages == self.new_outages
            and self.old_unknown == self.new_unknown
            and self.old_notes != self.new_notes
        )


def _changes_title(change: ChangeInfo, now: datetime) -> str:
    day = fmt_day(change.day, now)
    if change.old_schedule is None:
        return f"📅 <b>Опубліковано графік · {esc(day)}</b>"
    if change.only_notes:
        return f"📝 <b>Оператор оновив повідомлення · {esc(day)}</b>"
    if not change.old_outages and change.new_outages:
        return f"🔔 <b>З'явилися відключення · {esc(day)}</b>"
    if change.old_outages and not change.new_outages:
        return f"✅ <b>Відключення скасовано · {esc(day)}</b>"
    if not change.old_mentioned and change.new_mentioned:
        return f"ℹ️ <b>Чергу додано в графік · {esc(day)}</b>"
    return f"🔔 <b>Графік змінився · {esc(day)}</b>"


def change_headline(change: ChangeInfo, now: datetime | None = None) -> str:
    """Заголовок зміни без HTML — для журналу змін у файлі."""

    now = now or datetime.now(KYIV)
    return re.sub(r"<[^>]+>", "", _changes_title(change, now)).strip()


def change_summary(change: ChangeInfo) -> str:
    """Що саме змінилося, одним рядком (для журналу)."""

    old_set = set(change.old_outages)
    new_set = set(change.new_outages)
    parts = [f"+{fmt_range(outage)}" for outage in sorted(new_set - old_set)]
    parts += [f"-{fmt_range(outage)}" for outage in sorted(old_set - new_set)]
    if change.new_notes != change.old_notes and change.new_notes:
        parts.append("нотатка оператора")
    return ", ".join(parts) or "без зміни годин"


def _change_body(change: ChangeInfo, group: str, now: datetime) -> str:
    lines: list[str] = []
    old_set = set(change.old_outages)
    new_set = set(change.new_outages)
    removed = sorted(old_set - new_set)
    added = sorted(new_set - old_set)

    for outage in removed:
        icon = "🟡" if outage.possible else "➖"
        lines.append(f"{icon} Прибрано: <code>{fmt_range(outage)}</code>")
    for outage in added:
        icon = "🟡" if outage.possible else "➕"
        lines.append(f"{icon} Додано: <code>{fmt_range(outage)}</code>")

    if change.old_unknown != change.new_unknown:
        if change.new_unknown:
            lines.append(f"⚠️ {esc(change.new_unknown[:300])}")
        elif change.old_unknown:
            lines.append("✅ Оператор знову розпізнає цю чергу.")

    if (
        change.old_schedule is not None
        and not change.old_mentioned
        and change.new_mentioned
    ):
        lines.append("ℹ️ Цю чергу додано в графік на цей день.")

    notes_changed = change.old_notes != change.new_notes and bool(change.new_notes)
    if notes_changed:
        notes = " ".join(note.strip() for note in change.new_notes if note.strip())
        if notes:
            lines.append(f"📝 <i>{esc(notes[:500])}</i>")

    if not lines and change.only_notes and not change.new_notes:
        lines.append("ℹ️ Повідомлення оператора очищено.")

    lines.append("")
    lines.append(f"<b>Тепер:</b> {esc(fmt_day(change.day, now))}")
    lines.append(
        _day_block(
            change.new_schedule, group, now, include_notes=not notes_changed
        )
    )
    return "\n".join(lines)


def change_text(
    sub: Subscription,
    op: Operator,
    region_name: str,
    changes: list[ChangeInfo],
    source: str | None,
    fresh_at: datetime | None,
    *,
    source_link: str | None = None,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(KYIV)
    chunks: list[str] = []
    for change in changes:
        chunks.append(_changes_title(change, now) + "\n" + _change_body(change, sub.group, now))
    header = (
        f"📍 Кропивницький\n"
        f"🔢 {esc(op.group_label.capitalize())}: <b>{esc(sub.group)}</b>"
    )
    footer_parts = []
    if fresh_at is not None:
        footer_parts.append(f"Оновлено: {fmt_stamp(fresh_at)}")
    shown_source = source_html(source, source_link)
    if shown_source:
        footer_parts.append(shown_source)
    footer = f"\n\n<i>{' · '.join(footer_parts)}</i>" if footer_parts else ""
    return clip(header + "\n\n" + "\n\n———\n\n".join(chunks) + footer)


def notification_text(
    kind: str,
    sub: Subscription,
    op: Operator,
    region_name: str,
    outage: Outage,
    *,
    now: datetime | None = None,
) -> str:
    now = now or datetime.now(KYIV)
    possible = outage.possible
    range_text = fmt_range(outage)
    place = f"📍 Кропивницький · {esc(op.group_label)} {esc(sub.group)}"

    if kind == "before":
        minutes = max(1, round((outage.start - now).total_seconds() / 60))
        if possible:
            title = f"🟡 <b>Можливо, за ~{minutes} хв вимкнуть світло</b>"
        else:
            title = f"⏰ <b>Через ~{minutes} хв вимкнуть світло</b>"
        lines = [title, place, f"🔴 <code>{range_text}</code>"]
        if minutes >= 5:
            lines.append("<i>Заряди телефон і павербанк, дістань ліхтар.</i>")
        return "\n".join(lines)

    if kind == "start":
        if possible:
            title = "🟡 <b>Можливе відключення</b>"
        else:
            title = "🔴 <b>За графіком — відключення</b>"
        return (
            f"{title}\n{place}\n"
            f"🔴 <code>{range_text}</code>\n"
            "<i>Якщо світло є — можливо, у тебе інша черга або графік змінився.</i>"
        )

    if possible:
        title = "🟡 <b>Можливо, світло повернулося</b>"
    else:
        title = "🟢 <b>За графіком світло мало повернутися</b>"
    return (
        f"{title}\n{place}\n"
        f"🔴 <code>{range_text}</code>\n"
        "<i>Якщо світла досі немає — можливо, це аварія поза графіком.</i>"
    )
