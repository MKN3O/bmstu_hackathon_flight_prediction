"""CLI: python -m flightcollector {run|once|stats|bot}."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler

from .collector import Collector
from .config import Config, load_config
from .http import HttpClient
from .storage import Storage


def setup_logging(cfg: Config) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if cfg.log_file:
        cfg.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(RotatingFileHandler(cfg.log_file, maxBytes=10_000_000, backupCount=5, encoding="utf-8"))
    logging.basicConfig(
        level=cfg.log_level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _run(cfg: Config, mode: str, jobs: list[str] | None) -> int:
    storage = Storage(cfg.sqlite_path)
    try:
        async with HttpClient(cfg.http) as http:
            collector = Collector(cfg, storage, http)
            if mode == "once":
                return 0 if await collector.run_once(jobs) else 1
            await collector.run_forever(names=jobs)
            return 0
    finally:
        storage.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="flightcollector", description="Сборщик погоды и статусов аэропортов")
    parser.add_argument("-c", "--config", help="путь к config.yaml (по умолчанию $FLIGHT_CONFIG или ./config.yaml)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="собирать по расписанию до Ctrl+C")
    p_run.add_argument("jobs", nargs="*", help="jobs to run; default: enabled jobs from config")
    p_once = sub.add_parser("once", help="один проход всех (или указанных) задач")
    p_once.add_argument("jobs", nargs="*", help="airports metar taf nas_status open_meteo")
    sub.add_parser("stats", help="число строк в таблицах и последние запуски")
    p_bot = sub.add_parser("bot", help="Telegram-бот: читает flight_score и шлёт алерты")
    p_bot.add_argument("--once", action="store_true", help="один цикл и выход")
    p_bot.add_argument("--dry-run", action="store_true", help="печатать алерты в консоль, не отправлять в Telegram")
    args = parser.parse_args(argv)

    cfg = load_config(args.config)
    setup_logging(cfg)

    if args.cmd == "stats":
        storage = Storage(cfg.sqlite_path)
        print(f"База: {cfg.sqlite_path}")
        for table, n in storage.counts().items():
            print(f"  {table:<18} {n}")
        print("Последние запуски:")
        for r in storage.conn.execute(
            "SELECT job, MAX(finished_at) AS last, SUM(ok) AS ok, COUNT(*) - SUM(ok) AS failed, SUM(rows_written) AS rows "
            "FROM fetch_log GROUP BY job ORDER BY job"
        ):
            print(f"  {r['job']:<12} последний {r['last']}  успешно {r['ok']}  ошибок {r['failed']}  строк {r['rows']}")
        storage.close()
        return 0

    if args.cmd == "bot":
        from .telegram_bot import run as run_bot

        try:
            return run_bot(cfg, once=args.once, dry_run=args.dry_run)
        except KeyboardInterrupt:
            logging.getLogger(__name__).info("Бот остановлен пользователем")
            return 0

    try:
        return asyncio.run(_run(cfg, args.cmd, getattr(args, "jobs", None) or None))
    except KeyboardInterrupt:
        logging.getLogger(__name__).info("Остановлено пользователем")
        return 0


if __name__ == "__main__":
    sys.exit(main())
