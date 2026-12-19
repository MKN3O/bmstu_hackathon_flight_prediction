"""Общее для ML-части: пути, список аэропортов, загрузка файлов, справочник часовых поясов."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
import pandas as pd
import yaml

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data"
HISTORY = DATA / "history"
REF = DATA / "ref"
USER_AGENT = "flight-weather-collector/0.1"

OPENFLIGHTS_URL = "https://raw.githubusercontent.com/jpatokal/openflights/master/data/airports.dat"


def config_airports(path: Path = ROOT / "config.yaml") -> list[str]:
    """ICAO-коды из config.yaml. Переменная FLIGHT_AIRPORTS здесь намеренно не учитывается:
    обучающая выборка не должна зависеть от того, что выставлено для живого сборщика."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return sorted({str(a).strip().upper() for a in raw.get("airports") or []})


def download(url: str, dest: Path, params: dict | None = None, retries: int = 4, timeout: float = 300) -> Path:
    """Скачивание с ретраями в файл (атомарно через .part). Уже скачанный файл не трогаем."""
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(retries + 1):
        try:
            with httpx.stream("GET", url, params=params, timeout=timeout, follow_redirects=True,
                              headers={"User-Agent": USER_AGENT}) as r:
                if r.status_code in (429, 500, 502, 503, 504):
                    raise httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                r.raise_for_status()
                with tmp.open("wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
            tmp.replace(dest)
            return dest
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status is not None and status < 500 and status != 429:
                raise
            if attempt == retries:
                raise
            wait = 5 * 2**attempt
            log.warning("%s: %s, повтор через %d с", url, exc, wait)
            time.sleep(wait)
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class AirportRef:
    iata: str
    icao: str
    tz: str
    lat: float
    lon: float


def airport_reference() -> dict[str, AirportRef]:
    """IATA -> (ICAO, IANA-пояс, координаты) по базе OpenFlights (лицензия ODbL)."""
    path = download(OPENFLIGHTS_URL, REF / "openflights_airports.dat")
    cols = ["id", "name", "city", "country", "iata", "icao", "lat", "lon", "alt", "utc_offset", "dst", "tz", "type", "source"]
    df = pd.read_csv(path, header=None, names=cols, na_values=["\\N"], keep_default_na=False)
    df = df[df["iata"].str.len() == 3]
    df = df[df["tz"].notna() & (df["tz"] != "")]
    out: dict[str, AirportRef] = {}
    for r in df.itertuples():
        out.setdefault(r.iata, AirportRef(r.iata, r.icao if isinstance(r.icao, str) else "", r.tz, float(r.lat), float(r.lon)))
    return out


def icao_to_iata(icaos: list[str], ref: dict[str, AirportRef]) -> dict[str, str]:
    by_icao = {a.icao: a.iata for a in ref.values() if a.icao}
    missing = [i for i in icaos if i not in by_icao]
    if missing:
        raise ValueError(f"Нет в справочнике OpenFlights: {missing}")
    return {i: by_icao[i] for i in icaos}


def months(start: str, end: str) -> list[tuple[int, int]]:
    """'2024-03', '2024-05' -> [(2024, 3), (2024, 4), (2024, 5)]."""
    p = pd.period_range(start, end, freq="M")
    return [(x.year, x.month) for x in p]
