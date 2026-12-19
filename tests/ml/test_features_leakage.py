"""Главный тест ML-части: признаки на момент t0 не зависят от данных после t0."""

import numpy as np
import pandas as pd
import pytest

from flightml.features import (build_dataset, forecast_window_features, metar_history_features, ops_features,
                               parse_metars)

UTC = "UTC"
OUR = ["KJFK", "KORD"]
TZ = {"KJFK": "America/New_York", "KORD": "America/Chicago"}
T_TARGET = pd.Timestamp("2025-01-10 18:00", tz=UTC)


def _flights(target_cancelled=False):
    """Рейсы каждые 20 минут JFK->ORD и ORD->JFK в течение 2 суток; целевой рейс JFK->ORD в T_TARGET."""
    rows = []
    times = pd.date_range("2025-01-09 00:00", "2025-01-11 00:00", freq="20min", tz=UTC)
    rng = np.random.default_rng(1)
    for i, t in enumerate(times):
        for o, d in (("JFK", "ORD"), ("ORD", "JFK")):
            canc = bool(rng.random() < 0.1)
            rows.append({
                "flight_date": t.date(), "carrier": "AA", "tail": f"N{i}{o}", "flight_number": i,
                "origin": o, "dest": d, "origin_icao": "K" + o, "dest_icao": "K" + d,
                "sched_dep_utc": t, "sched_arr_utc": t + pd.Timedelta(minutes=150),
                "dep_delay_min": None if canc else float(rng.integers(-5, 90)),
                "cancelled": canc, "cancel_code": "B" if canc else None, "diverted": False,
                "crs_elapsed_min": 150.0, "distance_mi": 740.0,
            })
    df = pd.DataFrame(rows)
    target = (df["origin"] == "JFK") & (df["sched_dep_utc"] == T_TARGET)
    df.loc[target, "cancelled"] = target_cancelled
    return df


def _metar_raw():
    times = pd.date_range("2025-01-09 00:51", "2025-01-11 00:51", freq="1h", tz=UTC)
    rows = []
    for icao in OUR:
        for t in times:
            rows.append({"icao": icao, "obs_time": t,
                         "raw_text": f"{icao} {t:%d%H%M}Z 27010KT 10SM FEW050 05/M02 A3001"})
    return pd.DataFrame(rows)


def _forecast():
    times = pd.date_range("2025-01-08 00:00", "2025-01-12 00:00", freq="1h", tz=UTC)
    rows = []
    for icao in OUR:
        for t in times:
            rows.append({"icao": icao, "valid_time": t, "temperature_2m": 1.0, "dew_point_2m": -3.0,
                         "precipitation": 0.0, "showers": 0.0, "snowfall": 0.0, "weather_code": 3,
                         "pressure_msl": 1015.0, "cloud_cover": 50.0, "wind_speed_10m": 10.0,
                         "wind_gusts_10m": 18.0, "cape": 0.0, "lifted_index": 5.0})
    return pd.DataFrame(rows)


def _build(flights, metar_raw, fc, seed=3):
    metar = pd.concat([metar_history_features(g) for _, g in parse_metars(metar_raw).groupby("icao")])
    return build_dataset(flights, metar, forecast_window_features(fc), OUR, TZ, neg_frac=1.0, seed=seed)


def _target_row(df):
    r = df[(df["origin"] == "JFK") & (df["T"] == T_TARGET)]
    assert len(r) == 1
    return r.iloc[0]


def _features_only(row):
    return row.drop(labels=["_rid", "cancelled", "cancel_code", "dep_delay_min", "weight"])


def test_features_do_not_see_future():
    flights, metar_raw, fc = _flights(), _metar_raw(), _forecast()
    base = _target_row(_build(flights, metar_raw, fc))
    t0 = base["t0"]

    # 1) будущее: отмены/задержки рейсов после t0 — меняем все
    f2 = flights.copy()
    future = f2["sched_dep_utc"] > t0
    f2.loc[future, "cancelled"] = ~f2.loc[future, "cancelled"]
    f2.loc[future, "dep_delay_min"] = 500.0
    # рейсы, вылетевшие фактически после t0, тоже «будущее» для задержек
    act = f2["sched_dep_utc"] + pd.to_timedelta(f2["dep_delay_min"].fillna(0), unit="min")
    f2.loc[(act > t0) & ~future, "dep_delay_min"] = 400.0
    # 2) METAR после t0 — гроза и туман
    m2 = metar_raw.copy()
    m2.loc[m2["obs_time"] > t0, "raw_text"] = "KXXX 010000Z 18045G70KT 1/4SM +TSRA FG VV001 20/20 A2900"
    # 3) прогноз на часы после T (и после t0 + 24 ч) — шторм
    fc2 = fc.copy()
    later = fc2["valid_time"] > max(T_TARGET, t0 + pd.Timedelta(hours=24))
    fc2.loc[later, ["wind_gusts_10m", "snowfall", "cape"]] = [90.0, 10.0, 3000.0]

    leaked = _target_row(_build(f2, m2, fc2))
    pd.testing.assert_series_equal(_features_only(base), _features_only(leaked), check_names=False)


def test_target_label_does_not_leak_into_features():
    a = _target_row(_build(_flights(target_cancelled=False), _metar_raw(), _forecast()))
    fb = _flights(target_cancelled=True)
    fb.loc[(fb["origin"] == "JFK") & (fb["sched_dep_utc"] == T_TARGET), "dep_delay_min"] = 300.0  # и своя задержка
    b = _target_row(_build(fb, _metar_raw(), _forecast()))
    assert a["cancelled"] != b["cancelled"]
    pd.testing.assert_series_equal(_features_only(a), _features_only(b), check_names=False)


def test_ops_window_boundaries():
    t0 = pd.Timestamp("2025-01-10 12:00", tz=UTC)
    q = pd.DataFrame({"_rid": [0], "t0": [t0], "T": [t0 + pd.Timedelta(hours=2)], "origin_icao": ["KJFK"]})
    mk = lambda dep, canc, delay=None: {"origin_icao": "KJFK", "dest_icao": "KORD", "sched_dep_utc": dep,
                                         "sched_arr_utc": dep + pd.Timedelta(hours=2), "cancelled": canc,
                                         "dep_delay_min": delay}
    fl = pd.DataFrame([
        mk(t0 - pd.Timedelta(hours=3), True),                    # ровно на границе окна: не входит
        mk(t0 - pd.Timedelta(hours=2), True),                    # входит
        mk(t0, True),                                            # t0 включительно: входит
        mk(t0 + pd.Timedelta(minutes=1), True),                  # будущее: не входит
        mk(t0 - pd.Timedelta(hours=1), False, 30.0),             # вылетел в t0-30мин: задержка известна
        mk(t0 - pd.Timedelta(minutes=10), False, 60.0),          # вылетит в t0+50мин: задержка неизвестна
    ])
    r = ops_features(q, fl, "origin_icao", "o_").iloc[0]
    assert r["o_dep_cancel_n"] == 2
    assert r["o_dep_sched_n"] == 4
    assert r["o_dep_delay_mean"] == pytest.approx(30.0)
    assert r["o_dep_delay15_frac"] == 1.0


def test_metar_join_uses_last_obs_before_t0():
    raw = _metar_raw()
    feats = pd.concat([metar_history_features(g) for _, g in parse_metars(raw).groupby("icao")])
    from flightml.features import join_metar
    t0 = pd.Timestamp("2025-01-10 12:50", tz=UTC)  # сводка 12:51 ещё не вышла
    j = join_metar(pd.DataFrame({"_rid": [0], "t0": [t0], "origin_icao": ["KJFK"]}), feats, "origin_icao", "o_")
    assert j.iloc[0]["o_age_min"] == pytest.approx(59.0)


def test_joins_accept_pandas_string_dtype():
    """Из Parquet коды аэропортов приходят строковым типом pandas, а в выборке — object: join не должен падать."""
    from flightml.features import join_forecast, join_metar
    raw = _metar_raw().astype({"icao": "string"})
    feats = pd.concat([metar_history_features(g) for _, g in parse_metars(raw).groupby("icao")])
    fc = forecast_window_features(_forecast().astype({"icao": "string"}))
    q = pd.DataFrame({"_rid": [0], "t0": [pd.Timestamp("2025-01-10 13:00", tz=UTC)],
                      "T": [pd.Timestamp("2025-01-10 15:00", tz=UTC)], "origin_icao": ["KJFK"]})
    assert join_metar(q, feats, "origin_icao", "o_").iloc[0]["o_wspd_kt"] == 10
    assert join_forecast(q, fc, "origin_icao", "T", "of_").iloc[0]["of_wind_gusts_10m"] == 18.0
