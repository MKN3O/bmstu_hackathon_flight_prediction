"""Сборка обучающего датасета: python -m flightml.dataset [--neg-frac 0.1]."""

from __future__ import annotations

import argparse
import glob
import logging
import sys
from pathlib import Path

import pandas as pd

from .common import DATA, HISTORY, airport_reference, config_airports
from .features import build_dataset, forecast_window_features, metar_history_features, parse_metars

log = logging.getLogger(__name__)
OUT = DATA / "features" / "dataset.parquet"
FLIGHT_COLS = ["flight_date", "carrier", "flight_number", "origin", "dest", "sched_dep_utc", "sched_arr_utc",
               "dep_delay_min", "cancelled", "cancel_code", "crs_elapsed_min", "distance_mi"]


def load_flights(ref) -> pd.DataFrame:
    files = sorted(glob.glob(str(HISTORY / "bts" / "*.parquet")))
    if not files:
        raise FileNotFoundError("нет data/history/bts/*.parquet: сначала python -m flightml.history")
    df = pd.concat((pd.read_parquet(f, columns=FLIGHT_COLS) for f in files), ignore_index=True)
    to_icao = {k: v.icao for k, v in ref.items() if v.icao}
    df["origin_icao"] = df["origin"].map(to_icao)
    df["dest_icao"] = df["dest"].map(to_icao)
    for c in ("carrier", "origin", "dest", "origin_icao", "dest_icao", "cancel_code"):
        df[c] = df[c].astype("category")  # 15 млн строк: категории экономят гигабайты
    log.info("Рейсов: %d за %s .. %s", len(df), df["flight_date"].min(), df["flight_date"].max())
    return df


def load_metar_features(icaos: list[str]) -> pd.DataFrame:
    parts = []
    for icao in icaos:
        files = sorted(glob.glob(str(HISTORY / "metar" / f"{icao}_*.parquet")))
        if not files:
            log.warning("нет METAR для %s", icao)
            continue
        raw = pd.concat((pd.read_parquet(f) for f in files), ignore_index=True)
        parts.append(metar_history_features(parse_metars(raw)))
        log.info("METAR %s: %d сводок", icao, len(raw))
    return pd.concat(parts, ignore_index=True)


def load_forecast_features(icaos: list[str]) -> pd.DataFrame:
    files = [f for icao in icaos for f in glob.glob(str(HISTORY / "openmeteo_prev" / f"{icao}_*.parquet"))]
    return forecast_window_features(pd.concat((pd.read_parquet(f) for f in files), ignore_index=True))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="flightml.dataset")
    p.add_argument("--neg-frac", type=float, default=0.1, help="доля неотменённых рейсов в выборке")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--airports", help="ICAO через запятую; по умолчанию из config.yaml, у которых скачаны прогнозы")
    args = p.parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(message)s")

    if args.airports:
        icaos = sorted(a.strip().upper() for a in args.airports.split(","))
    else:
        have = {Path(f).name.split("_")[0] for f in glob.glob(str(HISTORY / "openmeteo_prev" / "*.parquet"))}
        icaos = [i for i in config_airports() if i in have]
        skipped = sorted(set(config_airports()) - set(icaos))
        if skipped:
            log.warning("Нет прогнозов Open-Meteo, аэропорты пропущены: %s", skipped)
    log.info("Аэропорты (%d): %s", len(icaos), icaos)
    ref = airport_reference()
    tz_by_icao = {v.icao: v.tz for v in ref.values() if v.icao in icaos}
    flights = load_flights(ref)
    metar = load_metar_features(icaos)
    fc = load_forecast_features(icaos)
    df = build_dataset(flights, metar, fc, icaos, tz_by_icao, neg_frac=args.neg_frac, seed=args.seed)
    num = df.select_dtypes("float64").columns
    df[num] = df[num].astype("float32")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(OUT, index=False)
    log.info("Датасет: %s, %d строк, %d колонок", OUT, len(df), df.shape[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
