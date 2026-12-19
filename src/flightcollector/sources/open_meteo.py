"""Open-Meteo Forecast API (api.open-meteo.com): почасовая модельная погода по координатам аэропортов.

Ключ не нужен (бесплатный тариф — только некоммерческое использование). Несколько точек в одном
запросе: координаты через запятую, ответ — список. Сохраняем каждый сбор отдельно (fetch_slot),
чтобы при обучении брать только тот прогноз, который был доступен на момент предсказания.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..http import HttpClient
from ..timeutil import iso, parse_iso

URL = "https://api.open-meteo.com/v1/forecast"
CHUNK = 50

HOURLY_VARS = (
    "temperature_2m",
    "dew_point_2m",
    "relative_humidity_2m",
    "precipitation",
    "rain",
    "showers",
    "snowfall",
    "snow_depth",
    "weather_code",
    "pressure_msl",
    "cloud_cover",
    "cloud_cover_low",
    "visibility",
    "wind_speed_10m",
    "wind_direction_10m",
    "wind_gusts_10m",
    "cape",
    "freezing_level_height",
    "lifted_index",
)


async def fetch_hourly(
    http: HttpClient,
    points: Sequence[tuple[str, float, float]],
    past_hours: int,
    forecast_hours: int,
) -> list[tuple[str, dict]]:
    """points: [(icao, lat, lon)]. Возвращает [(icao, ответ по точке)] в том же порядке."""
    out: list[tuple[str, dict]] = []
    for i in range(0, len(points), CHUNK):
        chunk = points[i : i + CHUNK]
        params = {
            "latitude": ",".join(f"{p[1]:.4f}" for p in chunk),
            "longitude": ",".join(f"{p[2]:.4f}" for p in chunk),
            "hourly": ",".join(HOURLY_VARS),
            "past_hours": past_hours,
            "forecast_hours": forecast_hours,
            "wind_speed_unit": "kn",
            "timezone": "UTC",
        }
        resp = await http.get(URL, params=params)
        data: Any = resp.json()
        if isinstance(data, dict):
            data = [data]
        if len(data) != len(chunk):
            raise ValueError(f"Open-Meteo вернул {len(data)} точек вместо {len(chunk)}")
        out += [(p[0], d) for p, d in zip(chunk, data)]
    return out


def parse_hourly(icao: str, data: dict, fetched_at: datetime, fetch_slot: str) -> list[dict]:
    hourly = data.get("hourly") or {}
    times = hourly.get("time") or []
    rows = []
    for i, t in enumerate(times):
        valid = parse_iso(t)
        row: dict[str, Any] = {
            "icao": icao,
            "valid_time": iso(valid),
            "fetch_slot": fetch_slot,
            "fetched_at": iso(fetched_at),
            "lead_hours": round((valid - fetched_at).total_seconds() / 3600, 3),
        }
        for var in HOURLY_VARS:
            values = hourly.get(var)
            row[var] = values[i] if values is not None and i < len(values) else None
        rows.append(row)
    return rows
