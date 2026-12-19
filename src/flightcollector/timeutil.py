"""Работа со временем. Всё хранится в UTC в виде ISO-строк 'YYYY-MM-DDTHH:MM:SSZ' (сортируются как текст)."""

from __future__ import annotations

from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_epoch(value: float | int | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), UTC)


def parse_iso(value: str | None) -> datetime | None:
    """ISO-строка -> aware datetime в UTC. Строка без зоны считается UTC."""
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def floor_dt(dt: datetime, seconds: int) -> datetime:
    """Округление вниз до шага `seconds` (для слотов идемпотентной записи)."""
    ts = int(dt.timestamp())
    return datetime.fromtimestamp(ts - ts % seconds, UTC)
