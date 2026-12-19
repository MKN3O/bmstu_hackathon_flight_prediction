"""Загрузка истории: python -m flightml.history [--start 2024-03 --end 2026-10] [bts metar openmeteo]."""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date

import pandas as pd

from ..common import airport_reference, config_airports, icao_to_iata, months
from . import bts, iem, openmeteo_prev


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="flightml.history")
    p.add_argument("sources", nargs="*", default=["bts", "metar", "openmeteo"])
    p.add_argument("--start", default="2024-03", help="первый месяц, YYYY-MM")
    p.add_argument("--end", default="2026-10", help="последний месяц, YYYY-MM")
    p.add_argument("--airports", help="ICAO через запятую (по умолчанию из config.yaml)")
    p.add_argument("--keep-zip", action="store_true", help="не удалять скачанные архивы BTS")
    args = p.parse_args(argv)
    logging.basicConfig(level="INFO", format="%(asctime)s %(levelname)-7s %(message)s")
    logging.getLogger("httpx").setLevel("WARNING")

    icaos = sorted(a.strip().upper() for a in args.airports.split(",")) if args.airports else config_airports()
    ref = airport_reference()
    iata = icao_to_iata(icaos, ref)
    period = months(args.start, args.end)
    start = date(*period[0], 1)
    end = (pd.Timestamp(date(*period[-1], 1)) + pd.offsets.MonthEnd(0)).date()
    logging.info("Аэропорты: %d, период %s .. %s", len(icaos), start, end)

    failed = []
    if "bts" in args.sources:
        for y, m in period:
            try:
                bts.fetch_month(y, m, set(iata.values()), ref, keep_zip=args.keep_zip)
            except Exception as exc:
                logging.error("BTS %d-%02d: %s", y, m, exc)
                failed.append(f"bts {y}-{m:02d}")
    if "metar" in args.sources:
        for icao in icaos:
            for y in range(start.year, end.year + 1):
                try:
                    iem.fetch_station_year(icao, y)
                except Exception as exc:
                    logging.error("IEM %s %d: %s", icao, y, exc)
                    failed.append(f"metar {icao} {y}")
    if "openmeteo" in args.sources:
        for icao in icaos:
            try:
                openmeteo_prev.fetch_airport(icao, ref[iata[icao]], start, end)
            except Exception as exc:
                logging.error("Open-Meteo %s: %s", icao, exc)
                failed.append(f"openmeteo {icao}")
    if failed:
        logging.error("Не загружено (%d): %s. Повторный запуск докачает только их.", len(failed), ", ".join(failed))
        return 1
    logging.info("Готово")
    return 0


if __name__ == "__main__":
    sys.exit(main())
