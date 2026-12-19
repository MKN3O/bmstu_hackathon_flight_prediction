"""Задачи сбора и планировщик: каждая задача крутится в своём asyncio-цикле со своим интервалом."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta

from .config import Config
from .http import HttpClient
from .sources import awc, faa_nas, open_meteo, opensky
from .storage import Storage
from .timeutil import floor_dt, from_epoch, iso, parse_iso, utcnow

log = logging.getLogger(__name__)

JobFn = Callable[[], Awaitable[int]]


class Collector:
    def __init__(self, cfg: Config, storage: Storage, http: HttpClient):
        self.cfg = cfg
        self.db = storage
        self.http = http
        self.jobs: dict[str, JobFn] = {
            "airports": self.job_airports,
            "metar": self.job_metar,
            "taf": self.job_taf,
            "nas_status": self.job_nas_status,
            "open_meteo": self.job_open_meteo,
            "opensky_states": self.job_opensky_states,
            "opensky_flights": self.job_opensky_flights,
            "flight_score": self.job_flight_score,
        }
        self._scorer = None  # flightml.score.Scorer, создаётся при первом запуске (тяжёлые зависимости)
        self.opensky = opensky.OpenSkyClient(http, cfg.opensky_client_id, cfg.opensky_client_secret)
        self.movements = opensky.MovementDetector()
        self._movements_seeded = False
        self._last_history: str | None = None
        self._next_delay: dict[str, float] = {}  # разовая пауза до следующего запуска (лимиты)

    def interval_for(self, name: str) -> float:
        jc = self.cfg.job(name)
        if name == "opensky_states" and not self.opensky.authenticated:
            return float(jc.options.get("anonymous_interval_s", 900))
        return jc.interval_s

    def _airport_points(self) -> list[opensky.AirportPoint]:
        airports = self.db.airports()
        return [opensky.AirportPoint(i, airports[i]["lat"], airports[i]["lon"])
                for i in self.cfg.airports if i in airports and airports[i]["lat"] is not None]

    # ---------- задачи; каждая возвращает число записанных строк ----------

    async def job_airports(self) -> int:
        now = iso(utcnow())
        rows = awc.parse_many(await awc.fetch_airports(self.http, self.cfg.airports), awc.parse_airport, now)
        missing = set(self.cfg.airports) - {r["icao"] for r in rows}
        if missing:
            log.warning("AWC не знает аэропорты: %s", sorted(missing))
        return self.db.insert("airports", rows, on_conflict="replace")

    async def job_metar(self) -> int:
        hours = self.cfg.job("metar").options.get("lookback_hours", 3)
        now = iso(utcnow())
        rows = awc.parse_many(await awc.fetch_metars(self.http, self.cfg.airports, hours), awc.parse_metar, now)
        return self.db.insert("metar", rows)

    async def job_taf(self) -> int:
        now = iso(utcnow())
        parsed = awc.parse_many(await awc.fetch_tafs(self.http, self.cfg.airports), awc.parse_taf, now)
        n = self.db.insert("taf", [t for t, _ in parsed])
        n += self.db.insert("taf_period", [p for _, periods in parsed for p in periods])
        return n

    async def job_nas_status(self) -> int:
        now = iso(utcnow())
        xml_text = await faa_nas.fetch_status_xml(self.http)
        update_time, events = faa_nas.parse_nas_xml(xml_text, now)
        faa_to_icao = {r["faa"]: icao for icao, r in self.db.airports().items() if r["faa"]}
        for e in events:
            # ICAO только из справочника: правило 'K' + FAA-код неверно для Аляски, Гавайев и территорий.
            # Для аэропортов вне справочника остаётся airport_faa.
            e["icao"] = faa_to_icao.get(e["airport_faa"]) if e["airport_faa"] else None
        n = self.db.insert("nas_snapshot", [{
            "update_time": update_time, "n_events": len(events), "raw_xml": xml_text, "fetched_at": now,
        }])
        n += self.db.insert("nas_event", events)
        ours = [e for e in events if e["icao"] in set(self.cfg.airports)]
        if ours:
            log.info("NAS: события по нашим аэропортам: %s",
                     ", ".join(f"{e['icao']}:{e['category']}" for e in ours))
        return n

    async def job_open_meteo(self) -> int:
        opts = self.cfg.job("open_meteo")
        airports = self.db.airports()
        points = [(icao, airports[icao]["lat"], airports[icao]["lon"])
                  for icao in self.cfg.airports
                  if icao in airports and airports[icao]["lat"] is not None]
        if not points:
            raise RuntimeError("Нет координат аэропортов: сначала должна отработать задача airports")
        fetched = utcnow()
        slot = iso(floor_dt(fetched, max(60, int(opts.interval_s))))
        results = await open_meteo.fetch_hourly(
            self.http, points,
            past_hours=int(opts.options.get("past_hours", 2)),
            forecast_hours=int(opts.options.get("forecast_hours", 24)),
        )
        rows = [r for icao, data in results for r in open_meteo.parse_hourly(icao, data, fetched, slot)]
        return self.db.insert("openmeteo_hourly", rows, on_conflict="replace")

    async def job_opensky_states(self) -> int:
        opts = self.cfg.job("opensky_states").options
        points = self._airport_points()
        if not points:
            raise RuntimeError("Нет координат аэропортов: сначала должна отработать задача airports")
        bbox = tuple(opts["bbox"]) if opts.get("bbox") else opensky.bbox_around(points, float(opts.get("bbox_margin_deg", 1.5)))
        cost = opensky.states_cost(*bbox)
        try:
            data = await self.opensky.states(bbox)
        except opensky.RateLimited as exc:
            self._next_delay["opensky_states"] = exc.retry_after_s
            raise
        if not data:
            return 0
        fetched = utcnow()
        snapshot, rows = opensky.parse_states(data, points, float(opts.get("near_radius_km", 50)))
        snap_dt = parse_iso(snapshot)

        if not self._movements_seeded:
            # после перезапуска продолжаем с последнего сохранённого снимка, если он свежий
            prev = [dict(r) for r in self.db.conn.execute("SELECT * FROM opensky_state_latest")]
            if prev and (snap_dt - parse_iso(prev[0]["snapshot_time"])).total_seconds() < self.movements.max_gap_s:
                self.movements.seed(prev)
            self._movements_seeded = True
        events = self.movements.update(rows)
        self.movements.forget_older_than(iso(snap_dt - timedelta(hours=1)))

        near = [r for r in rows if r["near_icao"]]
        n = self.db.replace_all("opensky_state_latest", rows)
        n += self.db.insert("opensky_snapshot", [{
            "snapshot_time": snapshot, "n_states": len(rows), "n_near": len(near), "bbox": ",".join(map(str, bbox)),
            "credits_remaining": self.opensky.remaining.get("states"), "fetched_at": iso(fetched),
        }])
        n += self.db.insert("opensky_airport_load",
                            opensky.airport_load(snapshot, rows, self.cfg.airports, float(opts.get("low_alt_m", 3000))))
        n += self.db.insert("opensky_movement", events)
        hist_every = float(opts.get("history_interval_s", 300))
        if self._last_history is None or (snap_dt - parse_iso(self._last_history)).total_seconds() >= hist_every - 1:
            n += self.db.insert("opensky_state", near)
            self._last_history = snapshot
        if events:
            log.info("OpenSky: %d взлётов, %d посадок",
                     sum(e["event"] == "takeoff" for e in events), sum(e["event"] == "landing" for e in events))
        self._pace_states(cost, float(opts.get("credit_reserve", 100)))
        return n

    def _pace_states(self, cost: int, reserve: float) -> None:
        """Растягиваем интервал, если оставшихся кредитов не хватит до конца суток (UTC) при текущем темпе."""
        remaining = self.opensky.remaining.get("states")
        if remaining is None:
            return
        now = utcnow()
        secs_left = 86400 - (int(now.timestamp()) % 86400)
        calls_left = int((remaining - reserve) // cost)
        interval = self.interval_for("opensky_states")
        needed = secs_left if calls_left <= 0 else secs_left / calls_left
        if needed > interval:
            self._next_delay["opensky_states"] = needed
            log.warning("OpenSky: осталось %d кредитов, следующий снимок через %.0f с", remaining, needed)

    async def job_opensky_flights(self) -> int:
        if not self.opensky.authenticated:
            log.info("opensky_flights: нужен ключ OpenSky (OPENSKY_CLIENT_ID/SECRET), пропускаю")
            return 0
        opts = self.cfg.job("opensky_flights").options
        lag = timedelta(hours=float(opts.get("lag_hours", 4)))
        backfill_days = int(opts.get("backfill_days", 1))
        max_requests = int(opts.get("max_requests_per_run", 24))
        now = utcnow()
        today0 = floor_dt(now, 86400)
        done = {r[0] for r in self.db.conn.execute("SELECT window_start FROM opensky_flight_window")}
        todo = []
        for d in range(1, backfill_days + 1):
            day0 = today0 - timedelta(days=d)
            if now < day0 + timedelta(days=1) + lag:
                continue  # OpenSky ещё не обработал эти сутки
            todo += [w for w in opensky.flight_windows(int(day0.timestamp())) if iso(from_epoch(w[0])) not in done]
        n = 0
        for begin, end in todo[:max_requests]:
            try:
                flights = await self.opensky.flights_all(begin, end)
            except opensky.RateLimited as exc:
                self._next_delay["opensky_flights"] = exc.retry_after_s
                raise
            fetched = iso(utcnow())
            n += self.db.insert("opensky_flight", awc.parse_many(flights, opensky.parse_flight, fetched), on_conflict="replace")
            self.db.insert("opensky_flight_window", [{
                "window_start": iso(from_epoch(begin)), "window_end": iso(from_epoch(end)),
                "n_flights": len(flights), "fetched_at": fetched,
            }])
            if not flights:
                log.warning("OpenSky: пустое окно рейсов %s", iso(from_epoch(begin)))
        if todo:
            log.info("opensky_flights: забрано окон %d из %d, кредитов осталось %s",
                     min(len(todo), max_requests), len(todo), self.opensky.remaining.get("flights"))
        return n

    async def job_flight_score(self) -> int:
        """Скоры риска по аэропортам для Telegram-бота (таблица flight_score). Нужны обученные модели."""
        opts = self.cfg.job("flight_score").options
        if self._scorer is None:
            try:
                from flightml.score import Scorer, models_available
            except ImportError as exc:
                raise RuntimeError("для flight_score нужны ML-зависимости: pip install -e .[ml]") from exc
            model = opts.get("model", "disrupt_live")
            if not models_available(model):
                raise RuntimeError(f"нет модели models/{model}.txt: обучите её (python -m flightml.train)")
            self._scorer = await asyncio.to_thread(
                Scorer, self.cfg.sqlite_path, self.cfg.airports,
                float(opts.get("horizon_h", 6)), int(opts.get("schedule_weeks", 4)), model,
                opts.get("cancel_model", "cancel_live"), float(opts.get("flights_horizon_h", 24)),
            )
        out = await asyncio.to_thread(self._scorer.score)
        if len(out):
            top = out.sort_values("score", ascending=False).head(3)
            log.info("flight_score: %s", ", ".join(f"{r.icao} {r.score:.2f}" for r in top.itertuples()))
            log.info("flight_score_flight: скоры по %d рейсам", self._scorer.last_flights)
        return len(out)

    # ---------- запуск ----------

    def enabled_jobs(self) -> list[str]:
        return [name for name in self.jobs if self.cfg.job(name).enabled]

    async def run_job(self, name: str) -> bool:
        started = utcnow()
        t0 = time.monotonic()
        try:
            rows = await self.jobs[name]()
        except Exception as exc:  # задача не должна ронять весь сборщик
            if isinstance(exc, opensky.RateLimited):
                log.warning("%s: %s", name, exc)
            else:
                log.exception("Задача %s упала", name)
            self.db.log_fetch(name, iso(started), iso(utcnow()), False, 0, f"{type(exc).__name__}: {exc}"[:1000])
            return False
        log.info("%s: записано строк %d за %.1f с", name, rows, time.monotonic() - t0)
        self.db.log_fetch(name, iso(started), iso(utcnow()), True, rows, None)
        return True

    async def run_once(self, names: list[str] | None = None) -> bool:
        names = names or self.enabled_jobs()
        unknown = set(names) - set(self.jobs)
        if unknown:
            raise ValueError(f"Неизвестные задачи: {sorted(unknown)}; есть: {list(self.jobs)}")
        # справочник нужен остальным задачам (координаты, FAA-коды), поэтому он первый
        if "airports" in names or not self.db.airports():
            ok = await self.run_job("airports")
            names = [n for n in names if n != "airports"]
        else:
            ok = True
        results = await asyncio.gather(*(self.run_job(n) for n in names))
        return ok and all(results)

    async def _loop(self, name: str, stop: asyncio.Event, skip_first: bool) -> None:
        first = True
        while not stop.is_set():
            t0 = time.monotonic()
            if not (first and skip_first):
                await self.run_job(name)
            first = False
            delay = self._next_delay.pop(name, None)
            if delay is None:
                delay = max(1.0, self.interval_for(name) - (time.monotonic() - t0))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def run_forever(self, stop: asyncio.Event | None = None, names: list[str] | None = None) -> None:
        stop = stop or asyncio.Event()
        names = list(dict.fromkeys(names or self.enabled_jobs()))
        unknown = set(names) - set(self.jobs)
        if unknown:
            raise ValueError(f"Unknown jobs: {sorted(unknown)}")
        log.info("Старт сборщика: аэропортов %d, задачи %s", len(self.cfg.airports), names)
        airports_done = False
        if "airports" in names or not self.db.airports():
            airports_done = await self.run_job("airports")
        await asyncio.gather(*(
            self._loop(n, stop, skip_first=(n == "airports" and airports_done)) for n in names
        ))
