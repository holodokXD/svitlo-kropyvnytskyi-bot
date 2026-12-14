"""Отримання графіків з відкритих джерел обленерго (через бібліотеку ua_outages)."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime

from .ua_outages import (
    AddressSource,
    DaySchedule,
    FetchError,
    Fetcher,
    Operator,
    now_kyiv,
    trim_schedules,
)
from .ua_outages.http import new_session, redact, ssl_context

log = logging.getLogger(__name__)

#: Один запит до джерела не має висіти вічно.
SOURCE_TIMEOUT = 75
#: Найменший інтервал між запитами до одного оператора, навіть якщо джерело дозволяє частіше.
MIN_CACHE_SECONDS = 60


@dataclass(slots=True)
class CacheEntry:
    at: float
    schedules: dict[date, DaySchedule]
    source: str
    fetched_at: datetime
    #: Адреса джерела, щоб у повідомленні було видно, звідки саме взято графік.
    source_link: str | None = None


class SourceHub:
    """Одне завантаження на оператора, спільне для всіх підписників."""

    def __init__(self) -> None:
        self._session = None
        self._cache: dict[str, CacheEntry] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_error: dict[str, str] = {}
        self._last_attempt: dict[str, datetime] = {}

    async def start(self) -> None:
        if self._session is None:
            # Прогріваємо SSL-контекст до першого запиту.
            ssl_context()
            self._session = new_session()

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def cached(self, operator_id: str) -> dict[date, DaySchedule] | None:
        entry = self._cache.get(operator_id)
        return entry.schedules if entry else None

    def cached_source(self, operator_id: str) -> str | None:
        entry = self._cache.get(operator_id)
        return entry.source if entry else None

    def cached_at(self, operator_id: str) -> datetime | None:
        entry = self._cache.get(operator_id)
        return entry.fetched_at if entry else None

    def cached_source_link(self, operator_id: str) -> str | None:
        entry = self._cache.get(operator_id)
        return entry.source_link if entry else None

    def last_error(self, operator_id: str) -> str | None:
        return self._last_error.get(operator_id)

    def seconds_since_fetch(self, operator_id: str) -> float | None:
        entry = self._cache.get(operator_id)
        return None if entry is None else time.monotonic() - entry.at

    async def fetch(
        self, op: Operator, *, force: bool = False
    ) -> dict[date, DaySchedule]:
        """Графік оператора з першого джерела, що відповів.

        Кеш спільний: поки дані свіжі, повторний запит не йде на сайт.
        """

        if not op.sources:
            raise FetchError(op.note or "Оператор не публікує графіків.")

        if self._session is None:
            await self.start()
        assert self._session is not None

        ttl = max(op.poll_interval, MIN_CACHE_SECONDS)
        async with self._locks[op.id]:
            cached = self._cache.get(op.id)
            if cached is not None:
                age = time.monotonic() - cached.at
                if not force and age < ttl:
                    return cached.schedules
                # Два "Оновити" поспіль не мають смикати сайт двічі.
                if force and age < 3:
                    return cached.schedules

            self._last_attempt[op.id] = now_kyiv()
            errors: list[str] = []
            for source in op.sources:
                if isinstance(source, AddressSource):
                    errors.append(f"{source.name}: потрібна адреса")
                    continue
                started = time.monotonic()
                try:
                    http = Fetcher(self._session, source.hosts, tls=ssl_context())
                    async with asyncio.timeout(SOURCE_TIMEOUT):
                        fresh = await source.fetch(http, now_kyiv())
                    fresh = trim_schedules(
                        fresh, today=now_kyiv().date(), groups=op.groups
                    )
                except Exception as error:  # джерело може кинути будь-що
                    message = redact(str(error))[:300]
                    errors.append(f"{source.name}: {message}")
                    log.warning(
                        "%s: джерело %s не відповіло за %.1f с: %s",
                        op.id,
                        source.name,
                        time.monotonic() - started,
                        message,
                    )
                    continue

                entry = CacheEntry(
                    at=time.monotonic(),
                    schedules=fresh,
                    source=source.name,
                    fetched_at=now_kyiv(),
                    source_link=source.link,
                )
                self._cache[op.id] = entry
                self._last_error.pop(op.id, None)
                log.info(
                    "%s: отримано %d дн. з %s", op.id, len(fresh), source.name
                )
                return fresh

            message = "; ".join(errors)[:500] or "Немає доступних джерел."
            self._last_error[op.id] = message
            raise FetchError(message)

    def status(self, op: Operator) -> tuple[str | None, datetime | None, str | None]:
        entry = self._cache.get(op.id)
        return (
            entry.source if entry else None,
            entry.fetched_at if entry else None,
            self._last_error.get(op.id),
        )
