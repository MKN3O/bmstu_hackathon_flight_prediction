"""Признаки для модели отмен рейса без утечки будущего.

Строка выборки: рейс с вылетом по расписанию в момент T из одного из наших аэропортов, момент
предсказания t0 = T - h (h — горизонт в часах). Любой признак обязан опираться только на данные,
известные к t0:

- METAR: только сводки с obs_time <= t0, окна смотрят назад от t0;
- прогноз Open-Meteo «previous_day1» на часы V <= T: выпущен не позже V - 24 ч <= T - 24 ч <= t0
  при h <= 24;
- операционная обстановка: отмены рейсов с вылетом по расписанию в (t0 - w, t0] (отмена известна не
  позже времени вылета), задержки только по фактически вылетевшим к t0 рейсам;
- расписание (сколько рейсов около T) известно заранее.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

import numpy as np
import pandas as pd

from .metar import parse

log = logging.getLogger(__name__)

HORIZONS_H = (2, 6, 12, 24)
# операционные признаки (обстановка в аэропорту по рейсам BTS): в реальном времени источника нет,
# поэтому «живая» модель обучается без них
OPS_PREFIXES = ("oops_", "dops_")
CATEGORY_ORD = {"VFR": 0, "MVFR": 1, "IFR": 2, "LIFR": 3}

METAR_NUM = ["wspd_kt", "wgst_kt", "visib_sm", "ceiling_ft", "lowest_cloud_ft", "temp_c", "dewp_c", "altim_hpa"]
METAR_FLAGS = ["wx_ts", "wx_fz", "wx_sn", "wx_pl", "wx_ra", "wx_fg", "wx_br", "wx_bl", "wx_heavy", "wx_sq", "cb_tcu"]
FCST_VARS = ["temperature_2m", "dew_point_2m", "precipitation", "showers", "snowfall", "weather_code",
             "pressure_msl", "cloud_cover", "wind_speed_10m", "wind_gusts_10m", "cape", "lifted_index"]


TS = "datetime64[ns, UTC]"


def _ts(s: pd.Series) -> pd.Series:
    """Единый тип времени: разные источники дают ns/us, а merge_asof требует совпадения."""
    return pd.to_datetime(s, utc=True).astype(TS)


# ---------------- METAR ----------------

def parse_metars(raw: pd.DataFrame) -> pd.DataFrame:
    """raw: icao, obs_time, raw_text -> разобранные поля, по одной строке на сводку (поздняя побеждает)."""
    parsed = pd.DataFrame([parse(t).features() for t in raw["raw_text"]], index=raw.index)
    out = pd.concat([raw[["icao"]], _ts(raw["obs_time"]), parsed[METAR_NUM + METAR_FLAGS + ["flight_category"]]], axis=1)
    out["cat_ord"] = out["flight_category"].map(CATEGORY_ORD).astype("float32")
    out = out.drop(columns="flight_category")
    # без облаков BKN/OVC нижней границы нет: кодируем как «очень высоко», чтобы отличать от пропуска
    out["ceiling_ft"] = out["ceiling_ft"].astype("float64").fillna(30000.0)
    out["visib_sm"] = out["visib_sm"].astype("float64").clip(upper=10)
    out["wgst_kt"] = out["wgst_kt"].astype("float64").fillna(out["wspd_kt"].astype("float64"))
    out["dewp_spread"] = out["temp_c"].astype("float64") - out["dewp_c"].astype("float64")
    for f in METAR_FLAGS:
        out[f] = out[f].astype("float32")
    return out.sort_values(["icao", "obs_time"]).drop_duplicates(["icao", "obs_time"], keep="last").reset_index(drop=True)


def metar_history_features(m: pd.DataFrame) -> pd.DataFrame:
    """К каждой сводке добавляет окна «назад» (включая её саму) и изменения за 1/3/6 ч. По одному аэропорту."""
    m = m.assign(obs_time=_ts(m["obs_time"])).sort_values("obs_time").set_index("obs_time")
    out = m.copy()
    r6 = m.rolling("6h", closed="both")
    out["gust_max_6h"] = r6["wgst_kt"].max()
    out["vis_min_6h"] = r6["visib_sm"].min()
    out["ceil_min_6h"] = r6["ceiling_ft"].min()
    out["cat_max_6h"] = r6["cat_ord"].max()
    for f in ("wx_ts", "wx_fz", "wx_sn", "wx_pl", "wx_heavy"):
        out[f"{f}_frac_6h"] = r6[f].mean()
    out["n_obs_6h"] = r6["wspd_kt"].count()  # много SPECI = быстро меняющаяся погода
    out = out.reset_index()
    for lag in (1, 3, 6):
        past = m[["visib_sm", "ceiling_ft", "altim_hpa", "wspd_kt", "temp_c"]].reset_index()
        past["obs_time"] = past["obs_time"] + pd.Timedelta(hours=lag)
        past = past.rename(columns={c: f"_p{c}" for c in past.columns if c != "obs_time"})
        j = pd.merge_asof(out[["obs_time"]], past, on="obs_time", direction="backward",
                          tolerance=pd.Timedelta(minutes=90))
        for c in ("visib_sm", "ceiling_ft", "altim_hpa", "wspd_kt", "temp_c"):
            out[f"d_{c}_{lag}h"] = out[c].to_numpy() - j[f"_p{c}"].to_numpy()
    return out


def join_metar(queries: pd.DataFrame, metar_feats: pd.DataFrame, airport_col: str, prefix: str,
               max_age: pd.Timedelta = pd.Timedelta(hours=3)) -> pd.DataFrame:
    """Для каждой строки берёт последнюю сводку аэропорта airport_col с obs_time <= t0."""
    q = queries[["_rid", "t0", airport_col]].rename(columns={airport_col: "icao"})
    q = q.assign(t0=_ts(q["t0"]), icao=q["icao"].astype(object)).sort_values("t0")
    if metar_feats.empty:
        return pd.DataFrame({"_rid": queries["_rid"].to_numpy()})
    # ключи by= должны быть одного типа: из Parquet приходит строковый тип pandas, из выборки — object
    f = metar_feats.assign(obs_time=_ts(metar_feats["obs_time"]), icao=metar_feats["icao"].astype(object)).sort_values("obs_time")
    j = pd.merge_asof(q, f, left_on="t0", right_on="obs_time", by="icao", direction="backward", tolerance=max_age)
    j["age_min"] = (j["t0"] - j["obs_time"]).dt.total_seconds() / 60
    cols = [c for c in j.columns if c not in ("_rid", "t0", "icao", "obs_time")]
    return j[["_rid"] + cols].rename(columns={c: f"{prefix}{c}" for c in cols})


# ---------------- прогноз ----------------

def forecast_window_features(fc: pd.DataFrame) -> pd.DataFrame:
    """fc: icao, valid_time, переменные прогноза. Добавляет окно [V-3ч, V] для каждого часа V."""
    parts = []
    if fc.empty:
        return pd.DataFrame(columns=["icao", "valid_time"])
    fc = fc.assign(valid_time=_ts(fc["valid_time"]))
    for icao, g in fc.groupby("icao"):
        g = g.sort_values("valid_time").set_index("valid_time")
        out = g[FCST_VARS].copy()
        r = g.rolling("4h", closed="both")  # 4 часовые точки: V-3, V-2, V-1, V
        out["gust_max_w"] = r["wind_gusts_10m"].max()
        out["snow_sum_w"] = r["snowfall"].sum()
        out["precip_sum_w"] = r["precipitation"].sum()
        out["cape_max_w"] = r["cape"].max()
        out["li_min_w"] = r["lifted_index"].min()
        out["wcode_max_w"] = r["weather_code"].max()
        out["icao"] = icao
        parts.append(out.reset_index())
    return pd.concat(parts, ignore_index=True)


def join_forecast(queries: pd.DataFrame, fc_feats: pd.DataFrame, airport_col: str, time_col: str, prefix: str) -> pd.DataFrame:
    q = queries[["_rid", airport_col, time_col]].rename(columns={airport_col: "icao"})
    q["valid_time"] = _ts(q[time_col]).dt.floor("h")
    if fc_feats.empty:
        return pd.DataFrame({"_rid": queries["_rid"].to_numpy()})
    q["icao"] = q["icao"].astype(object)
    j = q.merge(fc_feats.assign(valid_time=_ts(fc_feats["valid_time"]), icao=fc_feats["icao"].astype(object)),
                on=["icao", "valid_time"], how="left")
    cols = [c for c in fc_feats.columns if c not in ("icao", "valid_time")]
    return j[["_rid"] + cols].rename(columns={c: f"{prefix}{c}" for c in cols})


# ---------------- операционная обстановка ----------------

def _window_count(times_sorted: np.ndarray, t_from: np.ndarray, t_to: np.ndarray) -> np.ndarray:
    """Число событий в (t_from, t_to]."""
    return np.searchsorted(times_sorted, t_to, side="right") - np.searchsorted(times_sorted, t_from, side="right")


def _window_mean(times_sorted: np.ndarray, values_sorted: np.ndarray, t_from: np.ndarray, t_to: np.ndarray) -> np.ndarray:
    cs = np.concatenate([[0.0], np.cumsum(values_sorted)])
    hi = np.searchsorted(times_sorted, t_to, side="right")
    lo = np.searchsorted(times_sorted, t_from, side="right")
    n = hi - lo
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(n > 0, (cs[hi] - cs[lo]) / np.maximum(n, 1), np.nan)


def ops_features(queries: pd.DataFrame, flights: pd.DataFrame, airport_col: str, prefix: str,
                 window_h: float = 3.0) -> pd.DataFrame:
    """Обстановка в аэропорту airport_col на момент t0 по всем рейсам (вылеты и прилёты)."""
    w = pd.Timedelta(hours=window_h)
    out = pd.DataFrame({"_rid": queries["_rid"].to_numpy()})
    res = {k: np.full(len(queries), np.nan) for k in
           ("dep_cancel_n", "dep_sched_n", "arr_cancel_n", "arr_sched_n", "dep_delay_mean", "dep_delay15_frac",
            "sched_dep_around_T", "sched_arr_around_T")}
    t0 = queries["t0"].to_numpy("datetime64[ns]")
    T = queries["T"].to_numpy("datetime64[ns]")
    ap = queries[airport_col].to_numpy()
    for code in pd.unique(ap):
        idx = np.flatnonzero(ap == code)
        if not isinstance(code, str):
            continue
        dep = flights[flights["origin_icao"] == code]
        arr = flights[flights["dest_icao"] == code]
        a, b = t0[idx] - w.to_timedelta64(), t0[idx]

        dep_s = np.sort(dep["sched_dep_utc"].to_numpy("datetime64[ns]"))
        dep_c = np.sort(dep.loc[dep["cancelled"], "sched_dep_utc"].to_numpy("datetime64[ns]"))
        arr_s = np.sort(arr["sched_arr_utc"].dropna().to_numpy("datetime64[ns]"))
        arr_c = np.sort(arr.loc[arr["cancelled"], "sched_arr_utc"].dropna().to_numpy("datetime64[ns]"))
        res["dep_sched_n"][idx] = _window_count(dep_s, a, b)
        res["dep_cancel_n"][idx] = _window_count(dep_c, a, b)
        res["arr_sched_n"][idx] = _window_count(arr_s, a, b)
        res["arr_cancel_n"][idx] = _window_count(arr_c, a, b)

        # задержка известна только у уже вылетевших: фактический вылет <= t0
        flown = dep[~dep["cancelled"] & dep["dep_delay_min"].notna()]
        act = flown["sched_dep_utc"] + pd.to_timedelta(flown["dep_delay_min"], unit="min")
        order = np.argsort(act.to_numpy("datetime64[ns]"))
        act_s = act.to_numpy("datetime64[ns]")[order]
        dly = flown["dep_delay_min"].to_numpy(float)[order]
        res["dep_delay_mean"][idx] = _window_mean(act_s, dly, a, b)
        res["dep_delay15_frac"][idx] = _window_mean(act_s, (dly >= 15).astype(float), a, b)

        # плановая загрузка около T (расписание известно заранее)
        hr = pd.Timedelta(hours=1).to_timedelta64()
        res["sched_dep_around_T"][idx] = _window_count(dep_s, T[idx] - hr, T[idx] + hr)
        res["sched_arr_around_T"][idx] = _window_count(arr_s, T[idx] - hr, T[idx] + hr)
    for k, v in res.items():
        out[f"{prefix}{k}"] = v
    out[f"{prefix}dep_cancel_rate"] = out[f"{prefix}dep_cancel_n"] / out[f"{prefix}dep_sched_n"].where(out[f"{prefix}dep_sched_n"] > 0)
    return out


# ---------------- сборка ----------------

def make_queries(flights: pd.DataFrame, our_icao: Iterable[str], neg_frac: float, seed: int = 0) -> pd.DataFrame:
    """Строки выборки: вылеты из наших аэропортов. Отмены берём все, остальные — долю neg_frac
    (вес строки = 1/neg_frac, чтобы вероятности оставались честными). Горизонт h — случайно из HORIZONS_H."""
    rng = np.random.default_rng(seed)
    dep = flights[flights["origin_icao"].isin(set(our_icao))]
    keep = dep["cancelled"].to_numpy() | (rng.random(len(dep)) < neg_frac)
    q = dep[keep].copy()
    for c in ("carrier", "origin", "dest", "origin_icao", "dest_icao", "cancel_code"):
        if c in q and isinstance(q[c].dtype, pd.CategoricalDtype):
            q[c] = q[c].astype(object).where(q[c].notna(), None)  # категории ломают merge_asof(by=) и groupby
    q["weight"] = np.where(q["cancelled"], 1.0, 1.0 / neg_frac)
    q["horizon_h"] = rng.choice(HORIZONS_H, size=len(q))
    q["T"] = _ts(q["sched_dep_utc"])
    q["t0"] = q["T"] - pd.to_timedelta(q["horizon_h"], unit="h")
    q["_rid"] = np.arange(len(q))
    return q.reset_index(drop=True)


def calendar_features(q: pd.DataFrame, tz_by_icao: dict[str, str]) -> pd.DataFrame:
    out = pd.DataFrame({"_rid": q["_rid"]})
    local_hour = np.full(len(q), np.nan)
    dow = np.full(len(q), np.nan)
    for icao, idx in q.groupby("origin_icao").indices.items():
        lt = q["T"].iloc[idx].dt.tz_convert(tz_by_icao[icao])
        local_hour[idx] = (lt.dt.hour + lt.dt.minute / 60).to_numpy()
        dow[idx] = lt.dt.day_of_week.to_numpy()
    out["dep_local_hour"] = local_hour
    out["dow"] = dow
    doy = q["T"].dt.day_of_year.to_numpy()
    out["doy_sin"] = np.sin(2 * np.pi * doy / 365.25)
    out["doy_cos"] = np.cos(2 * np.pi * doy / 365.25)
    out["month"] = q["T"].dt.month.to_numpy()
    return out


BASE_COLS = ["horizon_h", "carrier", "origin", "dest", "distance_mi", "crs_elapsed_min"]


def assemble_features(q: pd.DataFrame, metar_feats: pd.DataFrame, fc_feats: pd.DataFrame, our_icao: list[str],
                      tz_by_icao: dict[str, str], flights: pd.DataFrame | None = None) -> pd.DataFrame:
    """Признаки для строк q (нужны _rid, T, t0, horizon_h, origin/dest, *_icao, sched_arr_utc, ...).
    Одна функция и для обучения, и для живого скоринга. flights=None — без операционных признаков."""
    df = q[["_rid"] + BASE_COLS].copy()
    df["dest_is_hub"] = q["dest_icao"].isin(set(our_icao)).astype("float32").to_numpy()
    parts = [
        calendar_features(q, tz_by_icao),
        join_metar(q, metar_feats, "origin_icao", "o_"),
        join_metar(q, metar_feats, "dest_icao", "d_"),
        join_forecast(q, fc_feats, "origin_icao", "T", "of_"),
        # прогноз на прилёт: час прибытия, но не позже t0 + 24 ч — иначе при h = 24 и долгом перелёте
        # «прогноз за сутки» на этот час был бы выпущен уже после t0
        join_forecast(q.assign(T_arr=q["sched_arr_utc"].fillna(q["T"]).clip(upper=q["t0"] + pd.Timedelta(hours=24))),
                      fc_feats, "dest_icao", "T_arr", "df_"),
    ]
    if flights is not None:
        parts += [ops_features(q, flights, "origin_icao", "oops_"), ops_features(q, flights, "dest_icao", "dops_")]
    for p in parts:
        df = df.merge(p, on="_rid", how="left", validate="one_to_one")
    return df


def build_dataset(flights: pd.DataFrame, metar_feats: pd.DataFrame, fc_feats: pd.DataFrame,
                  our_icao: list[str], tz_by_icao: dict[str, str], neg_frac: float = 0.2, seed: int = 0) -> pd.DataFrame:
    q = make_queries(flights, our_icao, neg_frac, seed)
    log.info("Строк: %d (отмен %d)", len(q), int(q["cancelled"].sum()))
    meta = q[["_rid", "T", "t0", "weight", "cancelled", "cancel_code", "dep_delay_min", "origin_icao", "dest_icao",
              "flight_date"]]
    df = meta.merge(assemble_features(q, metar_feats, fc_feats, our_icao, tz_by_icao, flights), on="_rid",
                    validate="one_to_one")
    return df.sort_values("T").reset_index(drop=True)
