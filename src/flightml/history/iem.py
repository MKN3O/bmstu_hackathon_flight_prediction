"""Архив METAR от Iowa Environmental Mesonet (mesonet.agron.iastate.edu): сырые сводки ASOS за любые годы.

Код станции у IEM — FAA-идентификатор (JFK, ORD), т.е. ICAO без 'K' для континентальных США.
Сохраняем только сырой текст + время: разбираем тем же парсером, что и живые данные AWC,
чтобы признаки на обучении и в работе считались одинаково.
"""

from __future__ import annotations

import io
import logging
import time
from pathlib import Path

import httpx
import pandas as pd

from ..common import HISTORY, USER_AGENT

log = logging.getLogger(__name__)

URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
OUT_DIR = HISTORY / "metar"


def fetch_station_year(icao: str, year: int, pause_s: float = 2.0) -> Path:
    out = OUT_DIR / f"{icao}_{year}.parquet"
    if out.exists():
        return out
    station = icao[1:] if icao.startswith("K") and len(icao) == 4 else icao
    params = {
        "station": station, "data": "metar", "tz": "Etc/UTC", "format": "onlycomma", "latlon": "no",
        "missing": "null", "trace": "T", "direct": "no",
        "year1": year, "month1": 1, "day1": 1, "year2": year + 1, "month2": 1, "day2": 1,
        "report_type": [3, 4],  # 3 — плановые, 4 — SPECI
    }
    for attempt in range(5):
        try:
            r = httpx.get(URL, params=params, timeout=300, headers={"User-Agent": USER_AGENT})
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
            r.raise_for_status()
            break
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if attempt == 4:
                raise
            log.warning("IEM %s %d: %s, повтор", icao, year, exc)
            time.sleep(10 * 2**attempt)
    df = pd.read_csv(io.StringIO(r.text), dtype=str)
    if df.empty or "metar" not in df.columns:
        raise ValueError(f"IEM {icao} {year}: пустой ответ")
    df = df.rename(columns={"valid": "obs_time"})
    df["obs_time"] = pd.to_datetime(df["obs_time"]).dt.tz_localize("UTC")
    # строки с пометкой IEM_GHCNH восстановлены из другого архива и не являются настоящим METAR
    df = df[df["metar"].notna() & ~df["metar"].str.contains("IEM_GHCNH", regex=False)]
    df = pd.DataFrame({"icao": icao, "obs_time": df["obs_time"], "raw_text": df["metar"].str.strip()})
    df = df.drop_duplicates(["obs_time", "raw_text"]).sort_values("obs_time")
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    log.info("IEM %s %d: %d сводок", icao, year, len(df))
    time.sleep(pause_s)  # IEM просит не долбить сервис параллельными запросами
    return out
