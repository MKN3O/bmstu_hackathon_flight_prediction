"""Open-Meteo Previous Runs API: прогнозы, выпущенные за сутки до момента, на который они сделаны.

`<var>_previous_day1` — значение на час X из прогона модели примерно на 24–48 ч раньше X. Это честный
прогноз «из прошлого»: для предсказания за h <= 24 ч до вылета такой прогноз уже существовал.
Обычный архив (historical forecast) склеен из самых коротких заблаговременностей и почти равен
факту: для обучения это утечка. Данные есть примерно с февраля 2024; видимости и облаков нижнего
яруса в этом архиве нет.
"""

from __future__ import annotations

import logging
import time
from datetime import date
from pathlib import Path

import httpx
import pandas as pd

from ..common import HISTORY, USER_AGENT, AirportRef

log = logging.getLogger(__name__)

URL = "https://previous-runs-api.open-meteo.com/v1/forecast"
OUT_DIR = HISTORY / "openmeteo_prev"

VARS = (
    "temperature_2m", "dew_point_2m", "precipitation", "showers", "snowfall", "weather_code",
    "pressure_msl", "cloud_cover", "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m",
    "cape", "lifted_index",
)


def fetch_airport(icao: str, ap: AirportRef, start: date, end: date, chunk_days: int = 120) -> Path:
    out = OUT_DIR / f"{icao}_{start:%Y%m%d}_{end:%Y%m%d}.parquet"
    if out.exists():
        return out
    parts = []
    for s in pd.date_range(start, end, freq=f"{chunk_days}D"):
        e = min(s + pd.Timedelta(days=chunk_days - 1), pd.Timestamp(end))
        params = {
            "latitude": ap.lat, "longitude": ap.lon,
            "start_date": f"{s:%Y-%m-%d}", "end_date": f"{e:%Y-%m-%d}",
            "hourly": ",".join(f"{v}_previous_day1" for v in VARS),
            "wind_speed_unit": "kn", "timezone": "UTC",
        }
        for attempt in range(5):
            try:
                r = httpx.get(URL, params=params, timeout=120, headers={"User-Agent": USER_AGENT})
                if r.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                break
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt == 4:
                    raise
                log.warning("Open-Meteo %s: %s, повтор", icao, exc)
                time.sleep(15 * 2**attempt)
        h = r.json()["hourly"]
        df = pd.DataFrame({"valid_time": pd.to_datetime(h["time"]).tz_localize("UTC")})
        for v in VARS:
            df[v] = h.get(f"{v}_previous_day1")
        parts.append(df)
        time.sleep(1)
    df = pd.concat(parts, ignore_index=True)
    df.insert(0, "icao", icao)
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    log.info("Open-Meteo %s: %d часов, пропусков gusts %.1f%%", icao, len(df), 100 * df["wind_gusts_10m"].isna().mean())
    return out
