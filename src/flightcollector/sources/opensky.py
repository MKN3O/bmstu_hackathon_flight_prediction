"""OpenSky Network REST API: позиции самолётов (ADS-B state vectors) и рейсы (flights).

Авторизация: только OAuth2 client credentials (Basic auth больше не принимается). Токен живёт 30 минут.
Лимиты: отдельные дневные «кредиты» на states и на flights (аноним 400, с аккаунтом 4000).
  - /states/all стоит 1..4 кредита в зависимости от площади bbox (см. states_cost);
  - /flights/* стоит 30 кредитов за запрос в пределах 1–2 суточных партиций.
Остаток приходит в заголовке X-Rate-Limit-Remaining; при исчерпании 429 + X-Rate-Limit-Retry-After-Seconds.
Условия: только исследовательское/некоммерческое использование.

Отмен в OpenSky нет: только то, что борт реально летал.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from ..http import RETRY_STATUSES, FetchError, HttpClient
from ..timeutil import from_epoch, iso, parse_iso

log = logging.getLogger(__name__)

API_URL = "https://opensky-network.org/api"
TOKEN_URL = "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
FLIGHTS_MAX_WINDOW_S = 7200  # /flights/all: не больше 2 часов за запрос
FLIGHTS_COST = 30

# 429 не ретраим вслепую: OpenSky говорит, сколько ждать (бывает часы), это решает задача
_RETRY = RETRY_STATUSES - {429}


class RateLimited(Exception):
    def __init__(self, retry_after_s: float):
        super().__init__(f"кредиты OpenSky исчерпаны, ждать {retry_after_s:.0f} с")
        self.retry_after_s = retry_after_s


def states_cost(lamin: float, lomin: float, lamax: float, lomax: float) -> int:
    """Стоимость /states/all в кредитах по площади bbox в квадратных градусах."""
    area = abs(lamax - lamin) * abs(lomax - lomin)
    if area <= 25:
        return 1
    if area <= 100:
        return 2
    if area <= 400:
        return 3
    return 4


# ---------- клиент ----------

class OpenSkyClient:
    def __init__(self, http: HttpClient, client_id: str | None = None, client_secret: str | None = None):
        self.http = http
        self._cid = client_id or None
        self._secret = client_secret or None
        self._token: str | None = None
        self._token_exp = 0.0
        self._token_lock = asyncio.Lock()  # задачи идут параллельно: токен запрашиваем один раз
        self.remaining: dict[str, int] = {}  # 'states' | 'flights' -> остаток кредитов из последнего ответа

    @property
    def authenticated(self) -> bool:
        return bool(self._cid and self._secret)

    async def _get_token(self, force: bool = False) -> str:
        stale = self._token
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_exp - 60 and not (force and self._token == stale):
                return self._token
            return await self._fetch_token()

    async def _fetch_token(self) -> str:
        resp = await self.http.request(
            "POST", TOKEN_URL,
            data={"grant_type": "client_credentials", "client_id": self._cid, "client_secret": self._secret},
        )
        body = resp.json()
        self._token = body["access_token"]
        self._token_exp = time.monotonic() + float(body.get("expires_in", 1800))
        log.info("OpenSky: получен токен на %s с", body.get("expires_in", 1800))
        return self._token

    async def get(self, path: str, params: dict[str, Any], bucket: str) -> Any:
        """GET к API. 404 означает «нет данных» и возвращает None. 401 даёт одно обновление токена."""
        for attempt in (0, 1):
            headers = {}
            if self.authenticated:
                headers["Authorization"] = f"Bearer {await self._get_token(force=attempt > 0)}"
            try:
                resp = await self.http.get(f"{API_URL}{path}", params=params, headers=headers, retry_statuses=_RETRY)
            except FetchError as exc:
                if exc.status_code == 401 and self.authenticated and attempt == 0:
                    log.info("OpenSky: 401, обновляю токен")
                    continue
                if exc.status_code == 404:
                    return None
                if exc.status_code == 429:
                    h = exc.response.headers
                    raise RateLimited(float(h.get("X-Rate-Limit-Retry-After-Seconds") or h.get("Retry-After") or 3600))
                raise
            if (rem := resp.headers.get("X-Rate-Limit-Remaining")) is not None:
                self.remaining[bucket] = int(rem)
            return resp.json()
        raise AssertionError("unreachable")

    async def states(self, bbox: Sequence[float]) -> dict | None:
        lamin, lomin, lamax, lomax = bbox
        return await self.get(
            "/states/all",
            {"lamin": lamin, "lomin": lomin, "lamax": lamax, "lomax": lomax, "extended": 1},
            bucket="states",
        )

    async def flights_all(self, begin: int, end: int) -> list[dict]:
        if end - begin > FLIGHTS_MAX_WINDOW_S:
            raise ValueError("окно /flights/all не больше 2 часов")
        return await self.get("/flights/all", {"begin": begin, "end": end}, bucket="flights") or []


# ---------- геометрия ----------

@dataclass(frozen=True)
class AirportPoint:
    icao: str
    lat: float
    lon: float


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def nearest_airport(lat: float, lon: float, airports: Sequence[AirportPoint], radius_km: float) -> tuple[str, float] | None:
    best: tuple[str, float] | None = None
    for ap in airports:
        # быстрый отсев по широте/долготе до точного расчёта
        if abs(ap.lat - lat) * 111 > radius_km:
            continue
        d = haversine_km(lat, lon, ap.lat, ap.lon)
        if d <= radius_km and (best is None or d < best[1]):
            best = (ap.icao, d)
    return best


def bbox_around(airports: Sequence[AirportPoint], margin_deg: float) -> tuple[float, float, float, float]:
    return (
        round(max(-90.0, min(a.lat for a in airports) - margin_deg), 2),
        round(max(-180.0, min(a.lon for a in airports) - margin_deg), 2),
        round(min(90.0, max(a.lat for a in airports) + margin_deg), 2),
        round(min(180.0, max(a.lon for a in airports) + margin_deg), 2),
    )


# ---------- разбор ----------

def parse_states(
    data: dict,
    airports: Sequence[AirportPoint],
    radius_km: float,
) -> tuple[str, list[dict]]:
    """State vectors -> (snapshot_time, строки). Ближайший аэропорт из списка в радиусе radius_km."""
    snapshot = iso(from_epoch(data.get("time"))) or ""
    rows = []
    for s in data.get("states") or []:
        lon, lat = s[5], s[6]
        near = nearest_airport(lat, lon, airports, radius_km) if lat is not None and lon is not None else None
        rows.append({
            "snapshot_time": snapshot,
            "icao24": s[0],
            "callsign": (s[1] or "").strip() or None,
            "origin_country": s[2],
            "time_position": iso(from_epoch(s[3])),
            "last_contact": iso(from_epoch(s[4])),
            "lon": lon,
            "lat": lat,
            "baro_alt_m": s[7],
            "on_ground": int(bool(s[8])),
            "velocity_ms": s[9],
            "true_track": s[10],
            "vertical_rate": s[11],
            "geo_alt_m": s[13],
            "squawk": s[14],
            "spi": int(bool(s[15])),
            "position_source": s[16],
            "category": s[17] if len(s) > 17 else None,
            "near_icao": near[0] if near else None,
            "near_dist_km": round(near[1], 2) if near else None,
        })
    return snapshot, rows


def airport_load(snapshot: str, rows: Iterable[dict], icaos: Iterable[str], low_alt_m: float) -> list[dict]:
    """Сколько бортов у каждого аэропорта: на земле, в воздухе в радиусе, в воздухе низко (заход/вылет)."""
    agg = {icao: {"snapshot_time": snapshot, "icao": icao, "n_ground": 0, "n_air": 0, "n_air_low": 0} for icao in icaos}
    for r in rows:
        a = agg.get(r["near_icao"])
        if a is None:
            continue
        if r["on_ground"]:
            a["n_ground"] += 1
        else:
            a["n_air"] += 1
            if r["baro_alt_m"] is not None and r["baro_alt_m"] < low_alt_m:
                a["n_air_low"] += 1
    return list(agg.values())


class MovementDetector:
    """Взлёты и посадки по смене on_ground между соседними снимками у наших аэропортов.

    Точность ограничена интервалом опроса: событие лежит между time_from и time_to.
    Если борт пропадал дольше max_gap_s, переход не засчитываем (непонятно, что было между).
    """

    def __init__(self, max_gap_s: float = 600):
        self.max_gap_s = max_gap_s
        self._prev: dict[str, tuple[bool, str, str | None]] = {}  # icao24 -> (on_ground, last_contact, near_icao)

    def seed(self, rows: Iterable[dict]) -> None:
        for r in rows:
            if r["last_contact"]:
                self._prev[r["icao24"]] = (bool(r["on_ground"]), r["last_contact"], r["near_icao"])

    def update(self, rows: Iterable[dict]) -> list[dict]:
        events = []
        for r in rows:
            cur_t = r["last_contact"]
            if not cur_t:
                continue
            prev = self._prev.get(r["icao24"])
            on_ground = bool(r["on_ground"])
            self._prev[r["icao24"]] = (on_ground, cur_t, r["near_icao"])
            if prev is None or prev[0] == on_ground:
                continue
            gap = (parse_iso(cur_t) - parse_iso(prev[1])).total_seconds()
            if gap <= 0 or gap > self.max_gap_s:
                continue
            # взлёт привязываем к аэропорту, где борт стоял; посадку — к тому, где он сел
            airport = prev[2] if prev[0] else r["near_icao"]
            if airport is None:
                continue
            events.append({
                "icao": airport,
                "icao24": r["icao24"],
                "event": "takeoff" if prev[0] else "landing",
                "time_from": prev[1],
                "time_to": cur_t,
                "callsign": r["callsign"],
            })
        return events

    def forget_older_than(self, cutoff_iso: str) -> None:
        self._prev = {k: v for k, v in self._prev.items() if v[1] >= cutoff_iso}


def parse_flight(item: dict, fetched_at: str) -> dict | None:
    if not item.get("icao24") or item.get("firstSeen") is None:
        return None
    return {
        "icao24": item["icao24"],
        "first_seen": iso(from_epoch(item["firstSeen"])),
        "last_seen": iso(from_epoch(item.get("lastSeen"))),
        "callsign": (item.get("callsign") or "").strip() or None,
        "est_dep_airport": item.get("estDepartureAirport"),
        "est_arr_airport": item.get("estArrivalAirport"),
        "dep_horiz_dist_m": item.get("estDepartureAirportHorizDistance"),
        "dep_vert_dist_m": item.get("estDepartureAirportVertDistance"),
        "arr_horiz_dist_m": item.get("estArrivalAirportHorizDistance"),
        "arr_vert_dist_m": item.get("estArrivalAirportVertDistance"),
        "dep_candidates": item.get("departureAirportCandidatesCount"),
        "arr_candidates": item.get("arrivalAirportCandidatesCount"),
        "fetched_at": fetched_at,
    }


def flight_windows(day_start_epoch: int, days: int = 1) -> list[tuple[int, int]]:
    """Сутки, нарезанные на 2-часовые окна для /flights/all."""
    return [(t, t + FLIGHTS_MAX_WINDOW_S) for t in range(day_start_epoch, day_start_epoch + days * 86400, FLIGHTS_MAX_WINDOW_S)]
