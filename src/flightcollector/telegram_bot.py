"""Telegram-бот: раз в минуту читает скор из таблицы `flight_score` и шлёт алерты.

Из базы бот берёт только `flight_score` (пишет её модель) и только на чтение:
    icao TEXT, scored_at TEXT (UTC, 2026-12-19T12:00:00Z), score REAL (0..1), details TEXT (необязательно).
По каждому аэропорту берётся строка с самым поздним `scored_at`.

Правила:
- алерт, когда скор не меньше `score_threshold`; пока скор держится, повторов нет;
- «СНЯТО», когда скор упал ниже порога минус `score_clear_margin`;
- скор старше `score_max_age_min` не учитывается и условие не считается снятым;
- какие алерты уже отправлены, хранится в отдельном файле `bot_state.db`, база сборщика не меняется.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from .config import AlertsConfig, Config
from .timeutil import iso, parse_iso, utcnow

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/sendMessage"

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS active_alert (
    icao    TEXT PRIMARY KEY,
    message TEXT NOT NULL,
    since   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);
"""

LATEST_SCORES_SQL = """
SELECT s.icao, s.scored_at, s.score, s.details
FROM flight_score s
JOIN (SELECT icao, MAX(scored_at) AS t FROM flight_score GROUP BY icao) x
  ON x.icao = s.icao AND x.t = s.scored_at
ORDER BY s.icao
"""


class TelegramError(RuntimeError):
    pass


def open_readonly(path: Path | str) -> sqlite3.Connection:
    """Открывает базу сборщика только на чтение."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"База не найдена: {p}")
    conn = sqlite3.connect(f"file:{p.resolve().as_posix()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def open_state(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(STATE_SCHEMA)
    return conn


def read_scores(db: sqlite3.Connection, airports: list[str], cfg: AlertsConfig, now: datetime) -> dict[str, sqlite3.Row]:
    """Свежие скоры по нужным аэропортам: {icao: строка}. Устаревшие и чужие аэропорты пропускаются."""
    try:
        rows = db.execute(LATEST_SCORES_SQL).fetchall()
    except sqlite3.OperationalError as e:
        log.warning("Не удалось прочитать flight_score: %s", e)
        return {}
    out: dict[str, sqlite3.Row] = {}
    for r in rows:
        scored = parse_iso(r["scored_at"])
        if r["icao"] not in airports or scored is None:
            continue
        if now - scored > timedelta(minutes=cfg.score_max_age_min):
            continue
        out[r["icao"]] = r
    return out


def alert_text(row: sqlite3.Row, cfg: AlertsConfig) -> str:
    text = f"{row['icao']}: высокий риск задержек и отмен, скор {row['score']:.2f} (порог {cfg.score_threshold:.2f})"
    if row["details"]:
        text += f"\n{row['details']}"
    return text


def sync(
    db: sqlite3.Connection,
    state: sqlite3.Connection,
    airports: list[str],
    cfg: AlertsConfig,
    now: datetime,
    send: Callable[[str], None],
) -> tuple[int, int]:
    """Один цикл. Возвращает (новых алертов, снятых). Состояние обновляется после успешной отправки."""
    saved = {r["icao"]: r["message"] for r in state.execute("SELECT icao, message FROM active_alert")}
    scores = read_scores(db, airports, cfg, now)

    current: dict[str, str] = {}
    cleared: list[str] = []
    for icao, row in scores.items():
        # для уже активного алерта порог ниже на запас, чтобы он не мигал около границы
        limit = cfg.score_threshold - (cfg.score_clear_margin if icao in saved else 0.0)
        if row["score"] >= limit:
            current[icao] = alert_text(row, cfg)
        elif icao in saved:
            cleared.append(icao)

    new = {i: t for i, t in current.items() if i not in saved}
    first_run = state.execute("SELECT 1 FROM meta WHERE k = 'initialized'").fetchone() is None

    parts: list[str] = []
    if first_run:
        parts.append("Бот запущен. " + (f"Активных алертов: {len(new)}" if new else "Активных алертов нет"))
    parts += [f"ALERT {t}" for t in new.values()]
    if cfg.notify_resolved:
        parts += [f"СНЯТО {saved[i].splitlines()[0]}" for i in cleared]
    for chunk in _chunks(parts):
        send(chunk)

    with state:
        for icao in cleared:
            state.execute("DELETE FROM active_alert WHERE icao = ?", (icao,))
        for icao, text in current.items():
            if icao in new:
                state.execute("INSERT OR REPLACE INTO active_alert VALUES (?, ?, ?)", (icao, text, iso(now)))
            elif saved.get(icao) != text:  # скор изменился, текст обновляем без повторной отправки
                state.execute("UPDATE active_alert SET message = ? WHERE icao = ?", (text, icao))
        if first_run:
            state.execute("INSERT OR REPLACE INTO meta VALUES ('initialized', ?)", (iso(now),))
    return len(new), len(cleared)


def _chunks(parts: list[str], limit: int = 3500) -> list[str]:
    """Склеивает сообщения в пачки до лимита Telegram (4096 символов)."""
    chunks: list[str] = []
    cur = ""
    for p in parts:
        if cur and len(cur) + len(p) + 2 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)
    return chunks


class TelegramSender:
    def __init__(self, token: str, chat_ids: list[str], client: httpx.Client | None = None):
        self._url = API.format(token=token)
        self._chat_ids = chat_ids
        self._client = client or httpx.Client(timeout=15)

    def __call__(self, text: str) -> None:
        for chat_id in self._chat_ids:
            # в тексте ошибок нет URL: в нём лежит токен
            try:
                r = self._client.post(self._url, json={"chat_id": chat_id, "text": text})
            except httpx.HTTPError as e:
                raise TelegramError(f"Сеть: {type(e).__name__}") from None
            if r.status_code != 200:
                try:
                    desc = r.json().get("description", "")
                except ValueError:
                    desc = ""
                raise TelegramError(f"Telegram вернул {r.status_code}: {desc}")


def run(cfg: Config, once: bool = False, dry_run: bool = False) -> int:
    """Цикл бота. Раз в check_interval_s — алерты по аэропортам (получатели из TELEGRAM_CHAT_ID) и по подпискам
    на рейсы. В промежутках — длинный опрос getUpdates: команды пассажиров (ближайшие рейсы, подписка)."""
    from .telegram_flights import COMMANDS, SUB_SCHEMA, FlightBot, TelegramApi, check_subscriptions
    from .telegram_flights import TelegramError as ApiError

    api = None
    if dry_run:
        def send(text: str) -> None:
            print(text + "\n" + "-" * 40)

        def send_to(chat_id: str, text: str) -> None:
            print(f"[{chat_id}] {text}\n" + "-" * 40)
    else:
        if not cfg.telegram_bot_token or not cfg.telegram_chat_ids:
            log.error("Нужны TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID в .env")
            return 2
        send = TelegramSender(cfg.telegram_bot_token, cfg.telegram_chat_ids)
        api = TelegramApi(cfg.telegram_bot_token)
        send_to = api.send

    state = open_state(cfg.bot_state_path)
    state.executescript(SUB_SCHEMA)
    bot = FlightBot(cfg.sqlite_path, state, cfg.airports, cfg.alerts, api, open_readonly) if api else None
    interactive = bool(bot) and cfg.alerts.interactive and not once
    if interactive:
        try:
            api.call("setMyCommands", commands=COMMANDS)
        except ApiError as e:
            log.warning("Не удалось задать меню команд: %s", e)
    row = state.execute("SELECT v FROM meta WHERE k = 'tg_offset'").fetchone()
    offset = int(row["v"]) if row else None
    next_sync = 0.0
    try:
        while True:
            if time.monotonic() >= next_sync:
                next_sync = time.monotonic() + cfg.alerts.check_interval_s
                try:
                    db = open_readonly(cfg.sqlite_path)
                    try:
                        now = utcnow()
                        new, gone = sync(db, state, cfg.airports, cfg.alerts, now, send)
                        flights = check_subscriptions(db, state, cfg.alerts, now, send_to) if (bot or dry_run) else 0
                    finally:
                        db.close()
                    log.info("Цикл завершён: новых %d, снятых %d, сообщений по подпискам %d", new, gone, flights)
                except (OSError, TelegramError, ApiError) as e:
                    log.error("Цикл не удался: %s", e)
                    if once:
                        return 1
                except Exception:
                    log.exception("Неожиданная ошибка в цикле")
                    if once:
                        return 1
                if once:
                    return 0
            wait = max(1, int(next_sync - time.monotonic()))
            if not interactive:
                time.sleep(wait)
                continue
            try:
                updates = api.updates(offset, timeout=min(wait, 25))
            except ApiError as e:
                log.error("getUpdates: %s", e)
                time.sleep(5)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    bot.handle(u, utcnow())
                except ApiError as e:
                    log.error("Ответ пользователю не отправлен: %s", e)
                except Exception:
                    log.exception("Ошибка при обработке сообщения")
            if updates:
                with state:
                    state.execute("INSERT OR REPLACE INTO meta VALUES ('tg_offset', ?)", (str(offset),))
    finally:
        state.close()
