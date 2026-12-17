"""Single time source so tests can freeze/advance time deterministically."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import settings


def _tz() -> timezone:
    sign = 1 if settings.tz_offset.startswith("+") else -1
    hh, mm = settings.tz_offset[1:].split(":")
    return timezone(sign * timedelta(hours=int(hh), minutes=int(mm)))


class Clock:
    def __init__(self) -> None:
        self._frozen: datetime | None = None
        self._offset = timedelta(0)

    def now(self) -> datetime:
        return self.instant().replace(microsecond=0)

    def instant(self) -> datetime:
        base = self._frozen or datetime.now(_tz())
        return (base + self._offset).astimezone(_tz())

    def iso(self, dt: datetime | None = None) -> str:
        return (dt or self.now()).isoformat()

    def freeze(self, at: datetime | None = None) -> None:
        self._frozen = at or datetime.now(_tz())
        self._offset = timedelta(0)

    def advance(self, **kwargs) -> None:
        self._offset += timedelta(**kwargs)

    def reset(self) -> None:
        self._frozen = None
        self._offset = timedelta(0)


clock = Clock()


def parse_time(value: str) -> datetime:
    """Parse an ISO-8601 timestamp. Contract times must carry a UTC offset."""
    if not isinstance(value, str):
        raise ValueError("time must be an ISO-8601 string")
    v = value.replace("Z", "+00:00")
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        raise ValueError("time must include a UTC offset")
    return dt
