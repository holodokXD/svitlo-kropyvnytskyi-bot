"""SQLite-сховище: підписки, знімки графіків і вже надіслані події."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .config import ADMIN_ID
from .ua_outages import DaySchedule, now_kyiv

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS owners (
    chat_id   INTEGER PRIMARY KEY,
    added_at  TEXT    NOT NULL,
    added_by  INTEGER
);

CREATE TABLE IF NOT EXISTS subscriptions (
    chat_id          INTEGER PRIMARY KEY,
    region_id        TEXT    NOT NULL,
    operator_id      TEXT    NOT NULL,
    group_name       TEXT    NOT NULL,
    notify_before    INTEGER NOT NULL DEFAULT 10,
    notify_start     INTEGER NOT NULL DEFAULT 1,
    notify_end       INTEGER NOT NULL DEFAULT 1,
    notify_changes   INTEGER NOT NULL DEFAULT 1,
    notify_possible  INTEGER NOT NULL DEFAULT 0,
    created_at       TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subscriptions_operator
    ON subscriptions(operator_id, group_name);

CREATE TABLE IF NOT EXISTS sent_events (
    chat_id    INTEGER NOT NULL,
    event_key  TEXT    NOT NULL,
    sent_at    TEXT    NOT NULL,
    PRIMARY KEY (chat_id, event_key)
);

CREATE INDEX IF NOT EXISTS idx_sent_events_time
    ON sent_events(sent_at);

CREATE TABLE IF NOT EXISTS operator_schedules (
    operator_id TEXT NOT NULL,
    day         TEXT NOT NULL,
    payload     TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (operator_id, day)
);

CREATE TABLE IF NOT EXISTS operator_state (
    operator_id  TEXT PRIMARY KEY,
    last_success TEXT,
    last_error   TEXT,
    source       TEXT
);
"""


def _iso(moment: datetime | None = None) -> str:
    return (moment or now_kyiv()).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=now_kyiv().tzinfo)
    return parsed


@dataclass(slots=True)
class Subscription:
    chat_id: int
    region_id: str
    operator_id: str
    group: str
    notify_before: int = 10
    notify_start: bool = True
    notify_end: bool = True
    notify_changes: bool = True
    notify_possible: bool = False
    created_at: str = ""

    @property
    def created(self) -> datetime | None:
        return _parse_dt(self.created_at)


@dataclass(slots=True)
class OperatorState:
    operator_id: str
    last_success: str | None = None
    last_error: str | None = None
    source: str | None = None

    @property
    def success_at(self) -> datetime | None:
        return _parse_dt(self.last_success)


class Storage:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, timeout=30)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.executescript(SCHEMA)
            self._db.commit()
            self._migrate_default_before()

    def _migrate_default_before(self) -> None:
        """Одноразово: старий типовий нагадувач 15 хв → новий 10 хв."""

        with self._lock:
            done = self._db.execute(
                "SELECT 1 FROM meta WHERE key='default_before_10'"
            ).fetchone()
            if done is not None:
                return
            self._db.execute(
                "UPDATE subscriptions SET notify_before=10 WHERE notify_before=15"
            )
            self._db.execute(
                "INSERT INTO meta(key, value) VALUES ('default_before_10', '1')"
            )
            self._db.commit()

    # ---------- підписки ----------
    def save_subscription(self, sub: Subscription) -> None:
        if not sub.created_at:
            sub.created_at = _iso()
        with self._lock:
            self._db.execute(
                """
                INSERT INTO subscriptions (
                    chat_id, region_id, operator_id, group_name,
                    notify_before, notify_start, notify_end, notify_changes,
                    notify_possible, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    region_id=excluded.region_id,
                    operator_id=excluded.operator_id,
                    group_name=excluded.group_name,
                    notify_before=excluded.notify_before,
                    notify_start=excluded.notify_start,
                    notify_end=excluded.notify_end,
                    notify_changes=excluded.notify_changes,
                    notify_possible=excluded.notify_possible
                """,
                (
                    sub.chat_id,
                    sub.region_id,
                    sub.operator_id,
                    sub.group,
                    max(0, min(180, int(sub.notify_before))),
                    int(sub.notify_start),
                    int(sub.notify_end),
                    int(sub.notify_changes),
                    int(sub.notify_possible),
                    sub.created_at,
                ),
            )
            self._db.commit()

    def get_subscription(self, chat_id: int) -> Subscription | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM subscriptions WHERE chat_id=?", (chat_id,)
            ).fetchone()
        return self._row_to_sub(row) if row else None

    def all_subscriptions(self, operator_id: str | None = None) -> list[Subscription]:
        with self._lock:
            if operator_id is None:
                rows = self._db.execute(
                    "SELECT * FROM subscriptions ORDER BY created_at"
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM subscriptions WHERE operator_id=? ORDER BY created_at",
                    (operator_id,),
                ).fetchall()
        return [self._row_to_sub(row) for row in rows]

    def delete_subscription(self, chat_id: int) -> bool:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM subscriptions WHERE chat_id=?", (chat_id,)
            )
            self._db.commit()
        return cursor.rowcount > 0

    def count_subscriptions(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM subscriptions").fetchone()
        return int(row["n"]) if row else 0

    # ---------- власники ----------
    def owners(self) -> list[int]:
        """Усі власники: головний з налаштувань і додані через панель."""

        with self._lock:
            rows = self._db.execute(
                "SELECT chat_id FROM owners ORDER BY added_at"
            ).fetchall()
        result = {int(row["chat_id"]) for row in rows}
        if ADMIN_ID:
            result.add(ADMIN_ID)
        return sorted(result)

    def is_owner(self, chat_id: int | None) -> bool:
        if not chat_id:
            return False
        if ADMIN_ID and chat_id == ADMIN_ID:
            return True
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM owners WHERE chat_id=?", (chat_id,)
            ).fetchone()
        return row is not None

    def add_owner(self, chat_id: int, added_by: int | None = None) -> None:
        with self._lock:
            self._db.execute(
                """
                INSERT INTO owners(chat_id, added_at, added_by) VALUES (?, ?, ?)
                ON CONFLICT(chat_id) DO NOTHING
                """,
                (chat_id, _iso(), added_by),
            )
            self._db.commit()

    def remove_owner(self, chat_id: int) -> bool:
        """Зняти власника. Головного (ADMIN_ID) зняти не можна."""

        if ADMIN_ID and chat_id == ADMIN_ID:
            return False
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM owners WHERE chat_id=?", (chat_id,)
            )
            self._db.commit()
        return cursor.rowcount > 0

    # ---------- обслуговування ----------
    def clear_subscriptions(self) -> int:
        """Видалити всі підписки (для повного скидання через панель)."""

        with self._lock:
            with self._db:
                cursor = self._db.execute("DELETE FROM subscriptions")
                self._db.execute("DELETE FROM sent_events")
        return cursor.rowcount

    def count_sent_events(self) -> int:
        with self._lock:
            row = self._db.execute("SELECT COUNT(*) AS n FROM sent_events").fetchone()
        return int(row["n"]) if row else 0


    def operator_ids_with_subscriptions(self) -> list[str]:
        with self._lock:
            rows = self._db.execute(
                "SELECT DISTINCT operator_id FROM subscriptions ORDER BY operator_id"
            ).fetchall()
        return [str(row["operator_id"]) for row in rows]

    @staticmethod
    def _row_to_sub(row: sqlite3.Row) -> Subscription:
        return Subscription(
            chat_id=int(row["chat_id"]),
            region_id=str(row["region_id"]),
            operator_id=str(row["operator_id"]),
            group=str(row["group_name"]),
            notify_before=int(row["notify_before"]),
            notify_start=bool(row["notify_start"]),
            notify_end=bool(row["notify_end"]),
            notify_changes=bool(row["notify_changes"]),
            notify_possible=bool(row["notify_possible"]),
            created_at=str(row["created_at"]),
        )

    # ---------- знімки графіків ----------
    def save_operator_schedules(
        self,
        operator_id: str,
        schedules: dict[date, DaySchedule],
        *,
        source: str | None,
        error: str | None = None,
    ) -> None:
        stamp = _iso()
        with self._lock:
            with self._db:
                self._db.execute(
                    "DELETE FROM operator_schedules WHERE operator_id=?", (operator_id,)
                )
                self._db.executemany(
                    """
                    INSERT INTO operator_schedules(operator_id, day, payload, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (
                            operator_id,
                            day.isoformat(),
                            json.dumps(schedule.to_dict(), ensure_ascii=False),
                            stamp,
                        )
                        for day, schedule in sorted(schedules.items())
                    ],
                )
                self._db.execute(
                    """
                    INSERT INTO operator_state(operator_id, last_success, last_error, source)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(operator_id) DO UPDATE SET
                        last_success=excluded.last_success,
                        last_error=excluded.last_error,
                        source=excluded.source
                    """,
                    (operator_id, stamp, error, source),
                )

    def set_operator_error(self, operator_id: str, error: str) -> None:
        with self._lock:
            self._db.execute(
                """
                INSERT INTO operator_state(operator_id, last_error)
                VALUES (?, ?)
                ON CONFLICT(operator_id) DO UPDATE SET last_error=excluded.last_error
                """,
                (operator_id, error[:500]),
            )
            self._db.commit()

    def load_operator_schedules(self, operator_id: str) -> dict[date, DaySchedule]:
        with self._lock:
            rows = self._db.execute(
                "SELECT day, payload FROM operator_schedules WHERE operator_id=? ORDER BY day",
                (operator_id,),
            ).fetchall()
        result: dict[date, DaySchedule] = {}
        for row in rows:
            try:
                day = date.fromisoformat(str(row["day"]))
                payload = json.loads(str(row["payload"]))
                result[day] = DaySchedule.from_dict(payload)
            except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                continue
        return result

    def get_operator_state(self, operator_id: str) -> OperatorState | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM operator_state WHERE operator_id=?", (operator_id,)
            ).fetchone()
        if row is None:
            return None
        return OperatorState(
            operator_id=str(row["operator_id"]),
            last_success=row["last_success"],
            last_error=row["last_error"],
            source=row["source"],
        )

    # ---------- надіслані події ----------
    def was_sent(self, chat_id: int, event_key: str) -> bool:
        with self._lock:
            row = self._db.execute(
                "SELECT 1 FROM sent_events WHERE chat_id=? AND event_key=?",
                (chat_id, event_key),
            ).fetchone()
        return row is not None

    def mark_sent(self, chat_id: int, event_key: str) -> None:
        with self._lock:
            self._db.execute(
                """
                INSERT INTO sent_events(chat_id, event_key, sent_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id, event_key) DO NOTHING
                """,
                (chat_id, event_key, _iso()),
            )
            self._db.commit()

    def cleanup_sent(self, keep_days: int = 14) -> int:
        with self._lock:
            cursor = self._db.execute(
                "DELETE FROM sent_events WHERE sent_at < ?",
                (_iso(now_kyiv() - timedelta(days=keep_days)),),
            )
            self._db.commit()
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._db.close()
