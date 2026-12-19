"""BTS Reporting Carrier On-Time Performance: все рейсы крупных авиакомпаний США с отменами и причинами.

Источник: transtats.bts.gov/PREZIP, один zip (~30 МБ, CSV ~250 МБ) на месяц. Время в CSV местное
(аэропорта вылета/прилёта), переводим в UTC по IANA-поясу аэропорта.
CancellationCode: A — авиакомпания, B — погода, C — NAS (УВД), D — безопасность.
"""

from __future__ import annotations

import logging
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd

from ..common import HISTORY, AirportRef, download

log = logging.getLogger(__name__)

URL = "https://transtats.bts.gov/PREZIP/On_Time_Reporting_Carrier_On_Time_Performance_1987_present_{year}_{month}.zip"
OUT_DIR = HISTORY / "bts"

COLUMNS = {
    "FlightDate": "flight_date",
    "Reporting_Airline": "carrier",
    "Tail_Number": "tail",
    "Flight_Number_Reporting_Airline": "flight_number",
    "Origin": "origin",
    "Dest": "dest",
    "CRSDepTime": "crs_dep_hhmm",
    "DepDelay": "dep_delay_min",
    "CRSArrTime": "crs_arr_hhmm",
    "ArrDelay": "arr_delay_min",
    "Cancelled": "cancelled",
    "CancellationCode": "cancel_code",
    "Diverted": "diverted",
    "CRSElapsedTime": "crs_elapsed_min",
    "Distance": "distance_mi",
    "CarrierDelay": "carrier_delay_min",
    "WeatherDelay": "weather_delay_min",
    "NASDelay": "nas_delay_min",
    "SecurityDelay": "security_delay_min",
    "LateAircraftDelay": "late_aircraft_delay_min",
}


def local_to_utc(dates: pd.Series, hhmm: pd.Series, tz: pd.Series) -> pd.Series:
    """Дата + время 'hhmm' (2400 = полночь следующего дня) в поясе tz -> UTC.

    Переход на летнее время: несуществующее время (02:30 в ночь перевода) сдвигаем на час вперёд, неоднозначное
    (час повторяется осенью) считаем зимним временем.
    """
    hhmm = pd.to_numeric(hhmm, errors="coerce")
    naive = (pd.to_datetime(dates)
             + pd.to_timedelta(hhmm // 100, unit="h")
             + pd.to_timedelta(hhmm % 100, unit="min"))
    out = pd.Series(pd.NaT, index=dates.index, dtype="datetime64[ns, UTC]")
    for zone, idx in tz.groupby(tz).groups.items():
        part = naive.loc[idx]
        out.loc[idx] = (part.dt.tz_localize(zone, ambiguous=np.zeros(len(part), dtype=bool), nonexistent=pd.Timedelta(hours=1))
                        .dt.tz_convert("UTC"))
    return out


def transform(raw: pd.DataFrame, our_iata: set[str], ref: dict[str, AirportRef]) -> pd.DataFrame:
    df = raw.rename(columns=COLUMNS)[list(COLUMNS.values())]
    df = df[df["origin"].isin(our_iata) | df["dest"].isin(our_iata)].copy()
    tzmap = {k: v.tz for k, v in ref.items()}
    tz_o, tz_d = df["origin"].map(tzmap), df["dest"].map(tzmap)
    elapsed = pd.to_timedelta(df["crs_elapsed_min"], unit="min")

    df["sched_dep_utc"] = pd.Series(pd.NaT, index=df.index, dtype="datetime64[ns, UTC]")
    by_origin = tz_o.notna()
    df.loc[by_origin, "sched_dep_utc"] = local_to_utc(df.loc[by_origin, "flight_date"], df.loc[by_origin, "crs_dep_hhmm"],
                                                      tz_o[by_origin])
    # нет пояса у аэропорта вылета (мелкие аэропорты): считаем от прилёта в наш аэропорт.
    # Если время прилёта меньше времени вылета, прилёт на следующий день.
    by_dest = ~by_origin & tz_d.notna()
    if by_dest.any():
        d = df[by_dest]
        arr_date = pd.to_datetime(d["flight_date"]) + pd.to_timedelta((d["crs_arr_hhmm"] < d["crs_dep_hhmm"]).astype(int), unit="D")
        arr_utc = local_to_utc(arr_date.dt.strftime("%Y-%m-%d"), d["crs_arr_hhmm"], tz_d[by_dest])
        df.loc[by_dest, "sched_dep_utc"] = arr_utc - elapsed[by_dest]
    lost = df["sched_dep_utc"].isna()
    if lost.any():
        log.warning("BTS: без времени вылета (нет пояса или длительности) %d строк, отброшены", int(lost.sum()))
    df = df[~lost]
    df["sched_arr_utc"] = df["sched_dep_utc"] + elapsed[~lost]
    df["flight_date"] = pd.to_datetime(df["flight_date"]).dt.date
    df["cancelled"] = df["cancelled"].fillna(0).astype(bool)
    df["diverted"] = df["diverted"].fillna(0).astype(bool)
    df["cancel_code"] = df["cancel_code"].where(df["cancelled"], None)
    df["flight_number"] = pd.to_numeric(df["flight_number"], errors="coerce").astype("Int32")
    for c in ("carrier", "tail", "origin", "dest"):
        df[c] = df[c].astype("string")
    return df.drop(columns=["crs_dep_hhmm", "crs_arr_hhmm"]).reset_index(drop=True)


def fetch_month(year: int, month: int, our_iata: set[str], ref: dict[str, AirportRef], keep_zip: bool = False) -> Path:
    out = OUT_DIR / f"{year}-{month:02d}.parquet"
    if out.exists():
        return out
    zpath = download(URL.format(year=year, month=month), HISTORY / "_cache" / f"bts_{year}_{month}.zip")
    with zipfile.ZipFile(zpath) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        with z.open(name) as f:
            raw = pd.read_csv(f, usecols=list(COLUMNS), dtype={"Tail_Number": "string", "CancellationCode": "string"},
                              low_memory=False)
    df = transform(raw, our_iata, ref)
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    log.info("BTS %d-%02d: %d рейсов, отменено %d (%.2f%%)", year, month, len(df), df["cancelled"].sum(),
             100 * df["cancelled"].mean())
    if not keep_zip:
        zpath.unlink()
    return out
