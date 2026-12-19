import pandas as pd

from flightml.common import AirportRef
from flightml.history.bts import local_to_utc, transform

REF = {
    "JFK": AirportRef("JFK", "KJFK", "America/New_York", 40.64, -73.78),
    "LAX": AirportRef("LAX", "KLAX", "America/Los_Angeles", 33.94, -118.41),
    "ORD": AirportRef("ORD", "KORD", "America/Chicago", 41.98, -87.90),
}


def test_local_to_utc_dst_midnight_and_ambiguous():
    dates = pd.Series(["2025-01-15", "2025-07-15", "2025-01-15", "2025-03-09", "2025-11-02"])
    hhmm = pd.Series([659, 659, 2400, 230, 130])
    tz = pd.Series(["America/New_York"] * 5)
    got = local_to_utc(dates, hhmm, tz).dt.strftime("%Y-%m-%d %H:%M").tolist()
    assert got == [
        "2025-01-15 11:59",  # EST = UTC-5
        "2025-07-15 10:59",  # EDT = UTC-4
        "2025-01-16 05:00",  # 2400 = полночь следующего дня
        "2025-03-09 07:30",  # 02:30 не существует (перевод вперёд) -> 03:30 EDT
        "2025-11-02 06:30",  # 01:30 повторяется -> берём зимнее время
    ]


def _raw(**kw):
    base = {
        "FlightDate": "2025-01-15", "Reporting_Airline": "AA", "Tail_Number": "N1", "Flight_Number_Reporting_Airline": 1,
        "Origin": "JFK", "Dest": "LAX", "CRSDepTime": 700, "DepDelay": 5.0, "CRSArrTime": 1020, "ArrDelay": 0.0,
        "Cancelled": 0.0, "CancellationCode": None, "Diverted": 0.0, "CRSElapsedTime": 380.0, "Distance": 2475.0,
        "CarrierDelay": None, "WeatherDelay": None, "NASDelay": None, "SecurityDelay": None, "LateAircraftDelay": None,
    }
    return base | kw


def test_transform_filters_and_converts():
    raw = pd.DataFrame([
        _raw(),
        _raw(Origin="BIH", Dest="LAX", CRSDepTime=2330, CRSArrTime=40, CRSElapsedTime=70.0,
             Cancelled=1.0, CancellationCode="B", DepDelay=None),
        _raw(Origin="SEA", Dest="PDX"),  # не наш аэропорт ни с одной стороны
    ])
    df = transform(raw, {"JFK", "LAX"}, REF)
    assert len(df) == 2
    jfk = df.iloc[0]
    assert str(jfk.sched_dep_utc) == "2025-01-15 12:00:00+00:00"
    assert str(jfk.sched_arr_utc) == "2025-01-15 18:20:00+00:00"
    assert not jfk.cancelled and pd.isna(jfk.cancel_code)
    bih = df.iloc[1]  # пояса BIH нет в справочнике: считаем от прилёта в LAX 00:40 следующего дня
    assert str(bih.sched_arr_utc) == "2025-01-16 08:40:00+00:00"
    assert str(bih.sched_dep_utc) == "2025-01-16 07:30:00+00:00"
    assert bih.cancelled and bih.cancel_code == "B"
