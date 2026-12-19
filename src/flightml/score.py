"""Живой расчёт риска по аэропортам -> таблица flight_score (для Telegram-бота).

flight_score(icao, scored_at, score, details):
  icao      — ICAO-код аэропорта из config.yaml;
  scored_at — время расчёта, UTC, 'YYYY-MM-DDTHH:MM:SSZ';
  score     — 0..1: средняя по рейсам, вылетающим в ближайшие horizon_h часов, вероятность
              отмены или задержки вылета >= 15 мин (модель disrupt_live);
  details   — короткое пояснение для сообщения (может быть NULL).

Живого расписания нет, поэтому рейсы «ближайших часов» берутся из типичного расписания BTS:
те же день недели и местное время за последние schedule_weeks недель истории (вес 1/число недель).
Признаки считаются той же функцией assemble_features, что и при обучении, по живым данным сборщика.
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import math
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

from .common import DATA, HISTORY, ROOT, airport_reference, config_airports
from .features import assemble_features, forecast_window_features, metar_history_features, parse_metars
from .metar import parse

log = logging.getLogger(__name__)

MODELS = ROOT / "models"
TABLE_SQL = """
CREATE TABLE IF NOT EXISTS flight_score (
    icao      TEXT NOT NULL,
    scored_at TEXT NOT NULL,
    score     REAL NOT NULL,
    details   TEXT,
    PRIMARY KEY (icao, scored_at)
)
"""
FLIGHT_PREDICTIONS_SQL = """
CREATE TABLE IF NOT EXISTS flight_predictions (
    origin_icao TEXT NOT NULL,
    dest_icao TEXT NOT NULL,
    carrier TEXT NOT NULL,
    flight_number TEXT NOT NULL,
    scheduled_departure_utc TEXT NOT NULL,
    scheduled_arrival_utc TEXT,
    scored_at TEXT NOT NULL,
    disruption_probability REAL NOT NULL,
    cancellation_probability REAL,
    origin_factors TEXT,
    destination_factors TEXT,
    schedule_source TEXT NOT NULL,
    PRIMARY KEY (origin_icao, dest_icao, carrier, flight_number, scheduled_departure_utc, scored_at)
)
"""
# Скоры по рейсам на ближайшие сутки: бот показывает ближайшие вылеты и шлёт алерты по подписке.
# Хранится только последний расчёт (старые строки удаляются в той же транзакции).
FLIGHT_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS flight_score_flight (
    scored_at     TEXT NOT NULL,     -- время расчёта, UTC
    origin_icao   TEXT NOT NULL,
    carrier       TEXT NOT NULL,     -- код авиакомпании IATA (DL, AA, B6...)
    flight_number TEXT NOT NULL,
    dest          TEXT,              -- аэропорт назначения, IATA
    sched_dep_utc TEXT NOT NULL,     -- вылет по типичному расписанию, UTC
    dep_local     TEXT NOT NULL,     -- он же по местному времени аэропорта вылета, 'YYYY-MM-DD HH:MM'
    p_disrupt     REAL NOT NULL,     -- вероятность отмены или задержки вылета >= 15 мин
    p_cancel      REAL,              -- вероятность отмены
    weeks_seen    INTEGER NOT NULL,  -- в скольких из последних недель рейс был в расписании
    details       TEXT,
    PRIMARY KEY (scored_at, origin_icao, carrier, flight_number, sched_dep_utc)
)
"""
FCST_COLS = ["temperature_2m", "dew_point_2m", "precipitation", "showers", "snowfall", "weather_code",
             "pressure_msl", "cloud_cover", "wind_speed_10m", "wind_gusts_10m", "cape", "lifted_index"]


def iso_z(ts: pd.Timestamp | datetime) -> str:
    return pd.Timestamp(ts).tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------- модели ----------------

class LoadedModel:
    def __init__(self, name: str):
        self.booster = lgb.Booster(model_file=str(MODELS / f"{name}.txt"))
        meta = joblib.load(MODELS / f"{name}_meta.joblib")
        self.calibrator = meta["calibrator"]
        self.features: list[str] = meta["features"]
        self.categories: dict[str, list] = meta["categories"]
        self.airports: list[str] | None = meta.get("airports")

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        X = X.reindex(columns=self.features).copy()
        for c, cats in self.categories.items():
            X[c] = pd.Categorical(X[c].astype("object"), categories=cats)
        return self.calibrator.predict(self.booster.predict(X))


def models_available(name: str) -> bool:
    return (MODELS / f"{name}.txt").exists() and (MODELS / f"{name}_meta.joblib").exists()


# ---------------- типичное расписание ----------------

def load_proxy_schedule(icaos: list[str], ref, weeks: int) -> tuple[pd.DataFrame, int]:
    files = sorted(glob.glob(str(HISTORY / "bts" / "*.parquet")))[-3:]
    if not files:
        raise FileNotFoundError("нет data/history/bts/*.parquet для типичного расписания")
    df = pd.concat((pd.read_parquet(f) for f in files), ignore_index=True)
    to_icao = {k: v.icao for k, v in ref.items() if v.icao}
    df["origin_icao"] = df["origin"].map(to_icao)
    df["dest_icao"] = df["dest"].map(to_icao)
    df = df[df["origin_icao"].isin(set(icaos))]
    last = df["sched_dep_utc"].max()
    df = df[df["sched_dep_utc"] > last - pd.Timedelta(weeks=weeks)].copy()
    tz = {v.icao: v.tz for v in ref.values() if v.icao in icaos}
    dow = np.empty(len(df), dtype=int)
    minute = np.empty(len(df), dtype=int)
    for icao, idx in df.groupby("origin_icao").indices.items():
        lt = df["sched_dep_utc"].iloc[idx].dt.tz_convert(tz[icao])
        dow[idx] = lt.dt.day_of_week.to_numpy()
        minute[idx] = (lt.dt.hour * 60 + lt.dt.minute).to_numpy()
    df["local_dow"], df["local_minute"] = dow, minute
    cols = ["origin_icao", "dest_icao", "origin", "dest", "carrier", "flight_number", "distance_mi",
            "crs_elapsed_min", "local_dow", "local_minute"]
    log.info("Типичное расписание: %d рейсов за %d нед. до %s", len(df), weeks, last.date())
    return df[cols].reset_index(drop=True), weeks


def upcoming_flights(sched: pd.DataFrame, weeks: int, now: pd.Timestamp, horizon_h: float,
                     tz_by_icao: dict[str, str], fallback_n: int = 10) -> pd.DataFrame:
    """Рейсы из типичного расписания с вылетом в (now, now + horizon_h]. Если в окне у аэропорта
    рейсов нет (ночь), берём его fallback_n ближайших рейсов в пределах суток — скор пишется всегда,
    и бот не принимает молчание модели за устаревший скор."""
    out = []
    end = now + pd.Timedelta(hours=horizon_h)
    look = now + pd.Timedelta(hours=24)
    for icao, g in sched.groupby("origin_icao"):
        tz = tz_by_icao[icao]
        days = pd.date_range(now.tz_convert(tz).normalize(), look.tz_convert(tz).normalize(), freq="D")
        cand = []
        for day in days:
            sel = g[g["local_dow"] == day.day_of_week]
            if sel.empty:
                continue
            naive = day.tz_localize(None) + pd.to_timedelta(sel["local_minute"], unit="min")
            T = naive.dt.tz_localize(tz, ambiguous=np.zeros(len(sel), dtype=bool),
                                     nonexistent=pd.Timedelta(hours=1)).dt.tz_convert("UTC")
            cand.append(sel.assign(T=T.to_numpy()))
        if not cand:
            continue
        c = pd.concat(cand, ignore_index=True)
        c = c[(c["T"] > now) & (c["T"] <= look)].sort_values("T")
        in_window = c[c["T"] <= end]
        if in_window.empty:
            # fallback_n ближайших «уникальных» вылетов: в истории каждый рейс встречается ~weeks раз
            first = c.drop_duplicates(["carrier", "flight_number", "local_minute"]).head(fallback_n)
            in_window = c[c["T"] <= first["T"].max()] if len(first) else first
        out.append(in_window)
    if not out:
        return pd.DataFrame()
    q = pd.concat(out, ignore_index=True)
    q["weight"] = 1.0 / weeks
    q["t0"] = now
    q["horizon_h"] = (q["T"] - now).dt.total_seconds() / 3600
    q["sched_arr_utc"] = q["T"] + pd.to_timedelta(q["crs_elapsed_min"], unit="min")
    q["_rid"] = np.arange(len(q))
    return q


def merge_time_variants(f: pd.DataFrame, gap_min: float = 90) -> pd.DataFrame:
    """Один рейс в разные недели мог вылетать в чуть разное время (08:15 и 08:20): такие варианты
    (тот же аэропорт, авиакомпания и номер, разница меньше gap_min) склеиваем — оставляем самый частый,
    недели складываем."""
    f = f.sort_values(["origin_icao", "carrier", "flight_number", "T"]).reset_index(drop=True)
    key = f[["origin_icao", "carrier", "flight_number"]]
    new_flight = (key != key.shift()).any(axis=1)
    gap = f["T"].diff().dt.total_seconds().fillna(0) / 60 > gap_min
    f["_cl"] = (new_flight | gap).cumsum()
    total = f.groupby("_cl")["n"].transform("sum")
    best = f.sort_values(["_cl", "n", "T"], ascending=[True, False, True]).drop_duplicates("_cl")
    best = best.assign(n=total.loc[best.index]).drop(columns="_cl")
    return best.sort_values("T").reset_index(drop=True)


# ---------------- живые данные сборщика ----------------

def live_metar_features(conn: sqlite3.Connection, icaos: list[str], now: pd.Timestamp) -> pd.DataFrame:
    since = iso_z(now - pd.Timedelta(hours=12))
    raw = pd.read_sql_query(
        f"SELECT icao, obs_time, raw_text FROM metar WHERE obs_time >= ? AND obs_time <= ? "
        f"AND icao IN ({','.join('?' * len(icaos))})", conn, params=[since, iso_z(now), *icaos])
    if raw.empty:
        return pd.DataFrame(columns=["icao", "obs_time"])
    raw["obs_time"] = pd.to_datetime(raw["obs_time"], utc=True)
    parsed = parse_metars(raw)
    return pd.concat([metar_history_features(g) for _, g in parsed.groupby("icao")], ignore_index=True)


def live_forecast_features(conn: sqlite3.Connection, icaos: list[str], now: pd.Timestamp, horizon_h: float) -> pd.DataFrame:
    """Прогноз на каждый час в духе обучения («за сутки»): для часа V — последний сбор, сделанный не позже
    V - 24 ч. Если такого ещё нет (сборщик работает меньше суток), берём самый ранний доступный сбор."""
    lo, hi = iso_z(now - pd.Timedelta(hours=6)), iso_z(now + pd.Timedelta(hours=horizon_h + 30))
    fc = pd.read_sql_query(
        f"SELECT icao, valid_time, fetched_at, {', '.join(FCST_COLS)} FROM openmeteo_hourly "
        f"WHERE valid_time >= ? AND valid_time <= ? AND fetched_at <= ? AND icao IN ({','.join('?' * len(icaos))})",
        conn, params=[lo, hi, iso_z(now), *icaos])
    if fc.empty:
        return pd.DataFrame(columns=["icao", "valid_time"])
    fc["valid_time"] = pd.to_datetime(fc["valid_time"], utc=True)
    fc["fetched_at"] = pd.to_datetime(fc["fetched_at"], utc=True)
    fc["lead_h"] = (fc["valid_time"] - fc["fetched_at"]).dt.total_seconds() / 3600
    day1 = fc[fc["lead_h"] >= 24].sort_values("fetched_at").groupby(["icao", "valid_time"]).tail(1)
    fallback = fc.sort_values("fetched_at").groupby(["icao", "valid_time"]).head(1)
    best = pd.concat([day1, fallback]).drop_duplicates(["icao", "valid_time"], keep="first")
    share = len(day1) / max(1, best[["icao", "valid_time"]].drop_duplicates().shape[0])
    if share < 0.9:
        log.info("Прогноз «за сутки» есть для %.0f%% часов, для остальных взят самый ранний сбор", 100 * share)
    return forecast_window_features(best[["icao", "valid_time"] + FCST_COLS])


def live_nas(conn: sqlite3.Connection, now: pd.Timestamp) -> pd.DataFrame:
    row = conn.execute("SELECT MAX(update_time) FROM nas_snapshot").fetchone()
    if not row or not row[0] or pd.Timestamp(row[0]) < now - pd.Timedelta(minutes=30):
        return pd.DataFrame(columns=["icao", "category", "reason", "delay_avg_min", "delay_min_min", "delay_max_min"])
    return pd.read_sql_query(
        "SELECT icao, category, reason, delay_avg_min, delay_min_min, delay_max_min FROM nas_event WHERE update_time = ?",
        conn, params=[row[0]])


# ---------------- пояснения ----------------

def crosswind_kt(wdir: float | None, speed: float | None, runways_json: str | None) -> float | None:
    """Боковая составляющая на самой удобной ВПП (минимум по полосам). Курс ВПП и ветер METAR — истинные."""
    if wdir is None or speed is None or not runways_json or (isinstance(wdir, float) and math.isnan(wdir)):
        return None
    headings = [r.get("alignment") for r in json.loads(runways_json) if isinstance(r.get("alignment"), (int, float))]
    if not headings:
        return None
    return min(abs(speed * math.sin(math.radians(wdir - h))) for h in headings)


def _is_full_closure(reason: str | None) -> bool:
    r = (reason or "").upper()
    return "AD AP CLSD" in r and not any(k in r for k in (" CLSD TO ", " EXC ", "PPR"))


def build_details(icao: str, metar_raw: str | None, runways_json: str | None, fc_row: pd.Series | None,
                  nas: pd.DataFrame, p_cancel: float | None) -> str | None:
    items: list[str] = []
    for e in nas[nas["icao"] == icao].itertuples():
        if e.category == "ground_stop":
            items.append(f"ground stop FAA ({e.reason})" if e.reason else "ground stop FAA")
        elif e.category == "ground_delay":
            items.append(f"программа задержек FAA, в среднем {e.delay_avg_min:.0f} мин" if pd.notna(e.delay_avg_min)
                         else "программа задержек FAA")
        elif e.category == "arr_dep_delay":
            items.append(f"задержки {e.delay_min_min:.0f}–{e.delay_max_min:.0f} мин (FAA)"
                         if pd.notna(e.delay_min_min) and pd.notna(e.delay_max_min) else "задержки по данным FAA")
        elif e.category == "closure" and _is_full_closure(e.reason):
            items.append("аэропорт закрыт (NOTAM)")
    if metar_raw:
        m = parse(metar_raw)
        if m.has("TS"):
            items.append("гроза")
        if m.has("FZ"):
            items.append("ледяной дождь / обледенение")
        if m.has("SN", "SG"):
            items.append("сильный снег" if any(w.startswith("+") and "SN" in w for w in m.wx) else "снег")
        if m.has("PL", "GR", "GS"):
            items.append("ледяная крупа / град")
        if m.flight_category in ("IFR", "LIFR"):
            items.append(f"низкая облачность или видимость ({m.flight_category})")
        xw = crosswind_kt(m.wdir_deg, m.wgst_kt or m.wspd_kt, runways_json)
        if xw is not None and xw >= 20:
            items.append(f"сильный боковой ветер ({xw:.0f} уз)")
        elif (m.wgst_kt or 0) >= 35:
            items.append(f"порывы до {m.wgst_kt:.0f} уз")
    if fc_row is not None:
        fc_row = fc_row.fillna(0)
        if (fc_row.get("snow_sum_w") or 0) >= 1 and not any("снег" in i for i in items):
            items.append("по прогнозу снег")
        if (fc_row.get("cape_max_w") or 0) >= 1000 and "гроза" not in items:
            items.append("по прогнозу возможны грозы")
        if (fc_row.get("gust_max_w") or 0) >= 35 and not any("ветер" in i or "порыв" in i for i in items):
            items.append(f"по прогнозу порывы до {fc_row['gust_max_w']:.0f} уз")
    if p_cancel is not None and p_cancel >= 0.05:
        items.append(f"вероятность отмены ~{100 * p_cancel:.0f}%")
    text = "; ".join(dict.fromkeys(items))
    return text[:200] or None


def store_flight_predictions(conn: sqlite3.Connection, q: pd.DataFrame, scored_at: str,
                             airport_factors: dict[str, str | None]) -> int:
    """Store scores by proxy flight; repeated historical examples are averaged, not duplicated."""
    conn.execute(FLIGHT_PREDICTIONS_SQL)
    keys = ["origin_icao", "dest_icao", "carrier", "flight_number", "T"]
    usable = q.dropna(subset=keys + ["p"])
    rows = []
    for (origin, destination, carrier, number, departure), group in usable.groupby(keys, sort=False):
        weights = group["weight"].to_numpy(dtype=float)
        probability = float(np.average(group["p"], weights=weights))
        cancel = group["p_cancel"].notna()
        cancel_probability = float(np.average(group.loc[cancel, "p_cancel"], weights=group.loc[cancel, "weight"])) if cancel.any() else None
        arrival = group["sched_arr_utc"].dropna()
        rows.append((str(origin), str(destination), str(carrier), str(int(number)), iso_z(departure),
                     iso_z(arrival.iloc[0]) if not arrival.empty else None, scored_at, probability,
                     cancel_probability, airport_factors.get(origin), airport_factors.get(destination), 'bts_typical'))
    conn.executemany("""INSERT OR REPLACE INTO flight_predictions VALUES
        (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", rows)
    return len(rows)


# ---------------- основной расчёт ----------------

class Scorer:
    def __init__(self, db_path: Path, icaos: list[str] | None = None, horizon_h: float = 6.0, schedule_weeks: int = 4,
                 model: str = "disrupt_live", cancel_model: str = "cancel_live", flights_horizon_h: float = 24.0):
        self.db_path = db_path
        self.flights_horizon_h = flights_horizon_h
        self.last_flights = 0
        self.icaos = icaos or config_airports()
        self.horizon_h = horizon_h
        self.ref = airport_reference()
        self.model = LoadedModel(model)
        if self.model.airports:
            skipped = sorted(set(self.icaos) - set(self.model.airports))
            if skipped:
                log.warning("Модель не обучалась на %s: скоры для них не считаются", skipped)
            self.icaos = [i for i in self.icaos if i in self.model.airports]
        self.tz = {v.icao: v.tz for v in self.ref.values() if v.icao in self.icaos}
        self.cancel_model = LoadedModel(cancel_model) if models_available(cancel_model) else None
        self.schedule, self.weeks = load_proxy_schedule(self.icaos, self.ref, schedule_weeks)

    def score(self, now: pd.Timestamp | None = None) -> pd.DataFrame:
        now = (now or pd.Timestamp.now(tz="UTC")).tz_convert("UTC").floor("s")
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(TABLE_SQL)
            conn.execute(FLIGHT_TABLE_SQL)
            q = upcoming_flights(self.schedule, self.weeks, now, self.horizon_h, self.tz)
            if q.empty:
                log.warning("Нет рейсов в ближайшие %.0f ч ни в одном аэропорту", self.horizon_h)
                return pd.DataFrame()
            metar = live_metar_features(conn, self.icaos, now)
            fc = live_forecast_features(conn, self.icaos, now, max(self.horizon_h, self.flights_horizon_h))
            X = assemble_features(q, metar, fc, self.icaos, self.tz, flights=None)
            q["p"] = self.model.predict(X)
            q["p_cancel"] = self.cancel_model.predict(X) if self.cancel_model else np.nan

            nas = live_nas(conn, now)
            airports = {r[0]: r[1] for r in conn.execute("SELECT icao, runways_json FROM airports")}
            last_metar = dict(conn.execute(
                "SELECT icao, raw_text FROM metar m WHERE obs_time = (SELECT MAX(obs_time) FROM metar WHERE icao = m.icao "
                "AND obs_time <= ?)", (iso_z(now),)).fetchall())
            fc_now = fc.set_index(["icao", "valid_time"]) if not fc.empty else None
            stale = set(self.icaos) - set(metar["icao"]) if not metar.empty else set(self.icaos)
            if stale:
                log.warning("Нет свежего METAR (12 ч) для %s: скор посчитан без погоды", sorted(stale))

            rows = []
            scored_at = iso_z(now)
            for icao, g in q.groupby("origin_icao"):
                w = g["weight"].to_numpy()
                score = float(np.average(g["p"], weights=w))
                p_cancel = float(np.average(g["p_cancel"], weights=w)) if self.cancel_model else None
                fc_row = None
                if fc_now is not None:
                    try:
                        fc_row = fc_now.loc[(icao, now.floor("h") + pd.Timedelta(hours=1))]
                    except KeyError:
                        pass
                rows.append({"icao": icao, "scored_at": scored_at, "score": round(score, 4),
                             "details": build_details(icao, last_metar.get(icao), airports.get(icao), fc_row, nas, p_cancel)})
            out = pd.DataFrame(rows)
            with conn:
                factors = {}
                for icao in self.icaos:
                    fc_row = None
                    if fc_now is not None:
                        try:
                            fc_row = fc_now.loc[(icao, now.floor('h') + pd.Timedelta(hours=1))]
                        except KeyError:
                            pass
                    factors[icao] = build_details(icao, last_metar.get(icao), airports.get(icao), fc_row, nas, None)
                store_flight_predictions(conn, q, scored_at, factors)
                conn.executemany("INSERT OR REPLACE INTO flight_score (icao, scored_at, score, details) VALUES (?, ?, ?, ?)",
                                 out[["icao", "scored_at", "score", "details"]].itertuples(index=False, name=None))
            if self.flights_horizon_h > 0:
                self.last_flights = self._score_flights(conn, now, metar, fc, fc_now, nas, airports, last_metar)
            missing = set(self.icaos) - set(out["icao"])
            if missing:
                log.info("Без рейсов в ближайшие %.0f ч (скор не записан): %s", self.horizon_h, sorted(missing))
            return out
        finally:
            conn.close()


    def _score_flights(self, conn, now, metar, fc, fc_now, nas, airports, last_metar) -> int:
        """Скоры по каждому рейсу на flights_horizon_h часов вперёд -> flight_score_flight."""
        q = upcoming_flights(self.schedule, self.weeks, now, self.flights_horizon_h, self.tz)
        if q.empty:
            return 0
        X = assemble_features(q, metar, fc, self.icaos, self.tz, flights=None)
        q["p"] = self.model.predict(X)
        q["p_cancel"] = self.cancel_model.predict(X) if self.cancel_model else np.nan
        f = (q.astype({"flight_number": "Int64"}).astype({"flight_number": str, "carrier": str})
             .groupby(["origin_icao", "carrier", "flight_number", "T"], as_index=False)
             .agg(dest=("dest", "first"), p=("p", "mean"), p_cancel=("p_cancel", "mean"), n=("p", "size")))
        f = merge_time_variants(f)
        f = f[f["n"] >= min(2, self.weeks)]  # разовые рейсы из истории не показываем
        if f.empty:
            return 0
        f["dep_local"] = ""
        for icao, idx in f.groupby("origin_icao").indices.items():
            f.iloc[idx, f.columns.get_loc("dep_local")] = (
                f["T"].iloc[idx].dt.tz_convert(self.tz[icao]).dt.strftime("%Y-%m-%d %H:%M").to_numpy())

        # пояснения: текущая погода и FAA — только для вылетов в ближайшие 3 ч, прогноз — на час вылета
        no_nas = nas.iloc[0:0]
        f["hour"] = f["T"].dt.floor("h")
        f["near"] = f["T"] <= now + pd.Timedelta(hours=3)
        details = {}
        for (icao, hour, near), _ in f.groupby(["origin_icao", "hour", "near"]):
            fc_row = None
            if fc_now is not None:
                try:
                    fc_row = fc_now.loc[(icao, hour + pd.Timedelta(hours=1))]
                except KeyError:
                    pass
            details[(icao, hour, near)] = build_details(
                icao, last_metar.get(icao) if near else None, airports.get(icao), fc_row, nas if near else no_nas, None)
        f["details"] = [details[k] for k in zip(f["origin_icao"], f["hour"], f["near"])]

        scored_at = iso_z(now)
        rows = [(scored_at, r.origin_icao, r.carrier, r.flight_number, r.dest, iso_z(r.T), r.dep_local,
                 round(float(r.p), 4), None if pd.isna(r.p_cancel) else round(float(r.p_cancel), 4), int(r.n), r.details)
                for r in f.itertuples()]
        with conn:
            conn.execute("DELETE FROM flight_score_flight")
            conn.executemany("INSERT OR REPLACE INTO flight_score_flight VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        return len(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flightml.score")
    ap.add_argument("--db", default=str(DATA / "flight.db"))
    ap.add_argument("--horizon-h", type=float, default=6.0)
    args = ap.parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(message)s")
    out = Scorer(Path(args.db), horizon_h=args.horizon_h).score()
    if not out.empty:
        print(out.sort_values("score", ascending=False).to_string(index=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
