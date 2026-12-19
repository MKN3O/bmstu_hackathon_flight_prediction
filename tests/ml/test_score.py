import json
import sqlite3

import pandas as pd
import pytest

from flightml.score import (_is_full_closure, build_details, crosswind_kt, iso_z, live_forecast_features,
                            upcoming_flights)

RUNWAYS_JFK = json.dumps([{"id": "04L/22R", "alignment": 31}, {"id": "13L/31R", "alignment": 121}])
NO_NAS = pd.DataFrame(columns=["icao", "category", "reason", "delay_avg_min", "delay_min_min", "delay_max_min"])


def test_iso_z_format():
    assert iso_z(pd.Timestamp("2026-12-19 12:00:00.7", tz="UTC").floor("s")) == "2026-12-19T12:00:00Z"
    assert iso_z(pd.Timestamp("2026-12-19 07:00", tz="America/New_York")) == "2026-12-19T12:00:00Z"


def test_crosswind_picks_best_runway():
    # ветер 76° (между полосами 31° и 121°): 45° к обеим, 30 уз -> ~21 уз сбоку
    assert crosswind_kt(76, 30, RUNWAYS_JFK) == pytest.approx(21.2, abs=0.1)
    # ветер вдоль полосы 31° -> бокового нет
    assert crosswind_kt(211, 30, RUNWAYS_JFK) == pytest.approx(0, abs=1e-6)
    assert crosswind_kt(None, 30, RUNWAYS_JFK) is None
    assert crosswind_kt(76, 30, None) is None


def test_details_text():
    nas = pd.DataFrame([
        {"icao": "KJFK", "category": "ground_stop", "reason": "thunderstorms", "delay_avg_min": None,
         "delay_min_min": None, "delay_max_min": None},
        {"icao": "KJFK", "category": "closure", "reason": "!JFK AD AP CLSD TO NON SKED TRANSIENT GA ACFT",
         "delay_avg_min": None, "delay_min_min": None, "delay_max_min": None},
    ])
    d = build_details("KJFK", "KJFK 191051Z 07630G38KT 1/2SM +TSRA BKN004CB 20/19 A2990", RUNWAYS_JFK, None, nas, 0.12)
    assert d.startswith("ground stop FAA (thunderstorms)")
    assert "гроза" in d and "LIFR" in d and "сильный боковой ветер" in d and "вероятность отмены ~12%" in d
    assert "закрыт" not in d  # закрытие только для частной авиации пассажиру неинтересно
    assert build_details("KJFK", "KJFK 191051Z 21010KT 10SM CLR 10/00 A3000", RUNWAYS_JFK, None, NO_NAS, 0.01) is None
    fc = pd.Series({"snow_sum_w": 2.5, "cape_max_w": 0.0, "gust_max_w": 20.0})
    assert build_details("KJFK", None, None, fc, NO_NAS, None) == "по прогнозу снег"


def test_full_closure_filter():
    assert _is_full_closure("!SNA 12/045 SNA AD AP CLSD 2612190700-2612191415")
    assert not _is_full_closure("!LAS 10/160 LAS AD AP CLSD TO NON SKED TRANSIENT GA ACFT EXC 24HR PPR")


def test_upcoming_flights_crosses_local_midnight():
    sched = pd.DataFrame([
        # пятница 23:30 и суббота 00:30 по Нью-Йорку, плюс рейс вне окна
        {"origin_icao": "KJFK", "dest_icao": "KORD", "origin": "JFK", "dest": "ORD", "carrier": "AA", "flight_number": 1,
         "distance_mi": 740.0, "crs_elapsed_min": 150.0, "local_dow": 4, "local_minute": 23 * 60 + 30},
        {"origin_icao": "KJFK", "dest_icao": "KORD", "origin": "JFK", "dest": "ORD", "carrier": "AA", "flight_number": 2,
         "distance_mi": 740.0, "crs_elapsed_min": 150.0, "local_dow": 5, "local_minute": 30},
        {"origin_icao": "KJFK", "dest_icao": "KORD", "origin": "JFK", "dest": "ORD", "carrier": "AA", "flight_number": 3,
         "distance_mi": 740.0, "crs_elapsed_min": 150.0, "local_dow": 5, "local_minute": 12 * 60},
    ])
    now = pd.Timestamp("2026-12-18 22:00", tz="America/New_York").tz_convert("UTC")  # пятница
    q = upcoming_flights(sched, 4, now, 6, {"KJFK": "America/New_York"})
    assert sorted(q["flight_number"]) == [1, 2]
    assert q["horizon_h"].between(0, 6).all() and (q["weight"] == 0.25).all()
    assert str(q.loc[q.flight_number == 2, "T"].iloc[0]) == "2026-12-19 05:30:00+00:00"


def test_live_forecast_prefers_day_ahead_fetch():
    conn = sqlite3.connect(":memory:")
    cols = ["temperature_2m", "dew_point_2m", "precipitation", "showers", "snowfall", "weather_code", "pressure_msl",
            "cloud_cover", "wind_speed_10m", "wind_gusts_10m", "cape", "lifted_index"]
    conn.execute(f"CREATE TABLE openmeteo_hourly (icao, valid_time, fetched_at, {', '.join(cols)})")
    now = pd.Timestamp("2026-12-19 12:00", tz="UTC")
    V = now + pd.Timedelta(hours=2)
    rows = [  # три сбора на один и тот же час V
        ("KJFK", iso_z(V), iso_z(V - pd.Timedelta(hours=30)), *[10.0] * 12),  # за сутки, старый
        ("KJFK", iso_z(V), iso_z(V - pd.Timedelta(hours=25)), *[20.0] * 12),  # за сутки, свежий -> его
        ("KJFK", iso_z(V), iso_z(V - pd.Timedelta(hours=3)), *[30.0] * 12),   # слишком свежий
    ]
    conn.executemany(f"INSERT INTO openmeteo_hourly VALUES ({', '.join('?' * 15)})", rows)
    fc = live_forecast_features(conn, ["KJFK"], now, 6)
    assert fc.loc[fc["valid_time"] == V, "wind_gusts_10m"].iloc[0] == 20.0


def test_upcoming_flights_night_fallback():
    sched = pd.DataFrame([
        {"origin_icao": "KJFK", "dest_icao": "KORD", "origin": "JFK", "dest": "ORD", "carrier": "AA", "flight_number": n,
         "distance_mi": 740.0, "crs_elapsed_min": 150.0, "local_dow": 5, "local_minute": 9 * 60 + n}
        for n in range(15)
    ])
    now = pd.Timestamp("2026-12-19 00:30", tz="America/New_York").tz_convert("UTC")  # суббота, ночь
    q = upcoming_flights(sched, 4, now, 6, {"KJFK": "America/New_York"}, fallback_n=10)
    assert sorted(q["flight_number"]) == list(range(10))  # в окне 6 ч пусто -> 10 ближайших утренних
