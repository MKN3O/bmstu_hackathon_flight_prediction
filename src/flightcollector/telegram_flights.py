"""Telegram-бот, часть для пассажира: ближайшие рейсы с риском и подписка на рейс.

Бот читает (только на чтение) таблицу `flight_score_flight`, которую пишет модель:
    scored_at, origin_icao, carrier, flight_number, dest, sched_dep_utc, dep_local,
    p_disrupt (отмена или задержка вылета >= 15 мин), p_cancel, weeks_seen, details.
В ней только последний расчёт: вылеты из наших аэропортов на сутки вперёд по типичному расписанию.

Команды: /start, /flights [аэропорт], /sub <рейс> [аэропорт], /my, /unsub <рейс>, /help.
Номер рейса или код аэропорта можно прислать и просто текстом: «DL1234», «JFK».
Подписки хранятся в bot_state.db. Алерт — когда p_disrupt рейса не меньше `flight_threshold`;
«риск снизился» — когда ниже порога минус `flight_clear_margin`; после вылета подписка удаляется.
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

import httpx

from .config import AlertsConfig
from .timeutil import iso, parse_iso

log = logging.getLogger(__name__)

SUB_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscription (
    chat_id       TEXT NOT NULL,
    origin_icao   TEXT NOT NULL,
    carrier       TEXT NOT NULL,
    flight_number TEXT NOT NULL,
    sched_dep_utc TEXT NOT NULL,
    dest          TEXT,
    dep_local     TEXT,
    created_at    TEXT NOT NULL,
    alerted       INTEGER NOT NULL DEFAULT 0,
    last_p        REAL,
    PRIMARY KEY (chat_id, origin_icao, carrier, flight_number, sched_dep_utc)
);
"""

COMMANDS = [
    {"command": "flights", "description": "Ближайшие рейсы из аэропорта"},
    {"command": "my", "description": "Мои подписки"},
    {"command": "sub", "description": "Подписаться на рейс: /sub DL1234"},
    {"command": "unsub", "description": "Отписаться: /unsub DL1234"},
    {"command": "help", "description": "Как пользоваться"},
]

FLIGHT_RE = re.compile(r"^([A-Z]{2}|[A-Z][0-9]|[0-9][A-Z])\s*-?\s*0*([0-9]{1,4})$")
TABLE = "flight_score_flight"


class TelegramError(RuntimeError):
    pass


class Api(Protocol):
    def send(self, chat_id: str, text: str, keyboard: list | None = None) -> None: ...
    def edit(self, chat_id: str, message_id: int, text: str, keyboard: list | None = None) -> None: ...
    def answer(self, callback_id: str, text: str | None = None) -> None: ...


class TelegramApi:
    """Минимальный клиент Bot API. В тексте ошибок нет URL: в нём лежит токен."""

    def __init__(self, token: str, client: httpx.Client | None = None):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._client = client or httpx.Client(timeout=40)

    def call(self, method: str, **params: Any) -> Any:
        try:
            r = self._client.post(self._base + method, json=params)
        except httpx.HTTPError as e:
            raise TelegramError(f"Сеть: {type(e).__name__}") from None
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code != 200 or not data.get("ok"):
            raise TelegramError(f"Telegram {method} вернул {r.status_code}: {data.get('description', '')}")
        return data["result"]

    def send(self, chat_id: str, text: str, keyboard: list | None = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if keyboard:
            params["reply_markup"] = {"inline_keyboard": keyboard}
        self.call("sendMessage", **params)

    def edit(self, chat_id: str, message_id: int, text: str, keyboard: list | None = None) -> None:
        params: dict[str, Any] = {"chat_id": chat_id, "message_id": message_id, "text": text,
                                  "reply_markup": {"inline_keyboard": keyboard or []}}
        try:
            self.call("editMessageText", **params)
        except TelegramError as e:
            if "not modified" not in str(e):
                raise

    def answer(self, callback_id: str, text: str | None = None) -> None:
        self.call("answerCallbackQuery", callback_query_id=callback_id, **({"text": text} if text else {}))

    def updates(self, offset: int | None, timeout: int) -> list[dict]:
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        return self.call("getUpdates", **params)


# ---------------- данные ----------------

def iata(icao: str) -> str:
    return icao[1:] if len(icao) == 4 and icao.startswith("K") else icao


def fmt_local(dep_local: str | None) -> str:
    """'2026-12-19 14:05' -> '19.12 14:05'."""
    if not dep_local or len(dep_local) < 16:
        return dep_local or "?"
    return f"{dep_local[8:10]}.{dep_local[5:7]} {dep_local[11:16]}"


def mark(p: float | None) -> str:
    if p is None:
        return "⚪"
    return "🔴" if p >= 0.5 else "🟡" if p >= 0.3 else "🟢"


def flight_key(r: sqlite3.Row | dict) -> str:
    """Короткий ключ рейса для кнопок (callback_data не длиннее 64 байт)."""
    t = r["sched_dep_utc"]
    return f"{r['origin_icao']}:{r['carrier']}:{r['flight_number']}:{t[0:4]}{t[5:7]}{t[8:10]}{t[11:13]}{t[14:16]}"


def parse_key(key: str) -> tuple[str, str, str, str] | None:
    parts = key.split(":")
    if len(parts) != 4 or len(parts[3]) != 12:
        return None
    o, c, n, t = parts
    return o, c, n, f"{t[0:4]}-{t[4:6]}-{t[6:8]}T{t[8:10]}:{t[10:12]}:00Z"


def parse_flight(text: str) -> tuple[str, str] | None:
    m = FLIGHT_RE.match(text.strip().upper())
    return (m.group(1), m.group(2)) if m else None


def find_flight_in_words(words: list[str]) -> tuple[str, str] | None:
    """Номер рейса среди слов: «DL1234» или «DL 1234»."""
    for i, w in enumerate(words):
        if f := parse_flight(w):
            return f
        if i + 1 < len(words) and (f := parse_flight(w + words[i + 1])):
            return f
    return None


def parse_airport(text: str, airports: list[str]) -> str | None:
    t = text.strip().upper()
    if t in airports:
        return t
    if len(t) == 3 and "K" + t in airports:
        return "K" + t
    return None


def scores_fresh(db: sqlite3.Connection, now: datetime, cfg: AlertsConfig) -> bool:
    try:
        row = db.execute(f"SELECT MAX(scored_at) FROM {TABLE}").fetchone()
    except sqlite3.OperationalError:
        return False
    t = parse_iso(row[0]) if row and row[0] else None
    return t is not None and now - t <= timedelta(minutes=cfg.score_max_age_min)


def departures(db: sqlite3.Connection, icao: str, now: datetime, offset: int = 0, limit: int = 8) -> tuple[list, bool]:
    rows = db.execute(
        f"SELECT * FROM {TABLE} WHERE origin_icao = ? AND sched_dep_utc > ? ORDER BY sched_dep_utc, carrier, flight_number "
        "LIMIT ? OFFSET ?", (icao, iso(now), limit + 1, offset)).fetchall()
    return rows[:limit], len(rows) > limit


def find_flight(db: sqlite3.Connection, carrier: str, number: str, now: datetime, origin: str | None = None) -> list:
    sql = f"SELECT * FROM {TABLE} WHERE carrier = ? AND flight_number = ? AND sched_dep_utc > ?"
    params: list = [carrier, number, iso(now)]
    if origin:
        sql += " AND origin_icao = ?"
        params.append(origin)
    return db.execute(sql + " ORDER BY sched_dep_utc", params).fetchall()


def flight_row(db: sqlite3.Connection, origin: str, carrier: str, number: str, dep_utc: str) -> sqlite3.Row | None:
    try:
        return db.execute(
            f"SELECT * FROM {TABLE} WHERE origin_icao = ? AND carrier = ? AND flight_number = ? AND sched_dep_utc = ?",
            (origin, carrier, number, dep_utc)).fetchone()
    except sqlite3.OperationalError:
        return None


# ---------------- тексты и кнопки ----------------

HELP = (
    "Я оцениваю риск отмены или задержки вылета (≥ 15 мин) по погоде и статусам FAA "
    "для рейсов из 20 крупных аэропортов США на сутки вперёд.\n\n"
    "• Выберите аэропорт ниже — покажу ближайшие вылеты, нажмите на рейс, чтобы подписаться.\n"
    "• Или пришлите номер рейса: DL1234 (можно с аэропортом: DL1234 JFK).\n"
    "• /my — ваши подписки. Напишу, если риск по рейсу вырастет.\n\n"
    "🟢 до 30%   🟡 30–50%   🔴 от 50%\n"
    "Расписание типичное (по прошлым неделям): реальное время вылета может отличаться."
)


def airports_keyboard(airports: list[str]) -> list:
    buttons = [{"text": iata(a), "callback_data": f"ap:{a}:0"} for a in airports]
    return [buttons[i:i + 5] for i in range(0, len(buttons), 5)]


def flight_card(r: sqlite3.Row, cfg: AlertsConfig) -> str:
    p = r["p_disrupt"]
    lines = [f"{mark(p)} {r['carrier']} {r['flight_number']}  {iata(r['origin_icao'])} → {r['dest'] or '?'}",
             f"Вылет: {fmt_local(r['dep_local'])} (местное время {iata(r['origin_icao'])})",
             f"Риск отмены или задержки ≥ 15 мин: {p:.0%}"]
    if r["p_cancel"] is not None:
        lines.append(f"Вероятность отмены: {r['p_cancel']:.0%}")
    if r["details"]:
        lines.append(f"Причины: {r['details']}")
    return "\n".join(lines)


def departures_view(db: sqlite3.Connection, icao: str, now: datetime, offset: int, cfg: AlertsConfig) -> tuple[str, list]:
    rows, more = departures(db, icao, now, offset, cfg.flights_page)
    nav = []
    if offset > 0:
        nav.append({"text": "◀ Раньше", "callback_data": f"ap:{icao}:{max(0, offset - cfg.flights_page)}"})
    nav.append({"text": "Аэропорты", "callback_data": "apl"})
    if more:
        nav.append({"text": "Позже ▶", "callback_data": f"ap:{icao}:{offset + cfg.flights_page}"})
    if not rows:
        return f"Из {iata(icao)} в ближайшие сутки рейсов не нашлось.", [nav]
    head = f"✈ Вылеты из {iata(icao)} (местное время), риск отмены или задержки ≥ 15 мин:\n"
    body = [f"{mark(r['p_disrupt'])} {fmt_local(r['dep_local'])[6:]}  {r['carrier']} {r['flight_number']} → "
            f"{r['dest'] or '?'}  {r['p_disrupt']:.0%}" for r in rows]
    if rows[0]["dep_local"][:10] != rows[-1]["dep_local"][:10]:
        body = [f"{mark(r['p_disrupt'])} {fmt_local(r['dep_local'])}  {r['carrier']} {r['flight_number']} → "
                f"{r['dest'] or '?'}  {r['p_disrupt']:.0%}" for r in rows]
    buttons = [{"text": f"🔔 {r['carrier']}{r['flight_number']} {fmt_local(r['dep_local'])[6:]}",
                "callback_data": f"sub:{flight_key(r)}"} for r in rows]
    kb = [buttons[i:i + 2] for i in range(0, len(buttons), 2)] + [nav]
    return head + "\n".join(body) + "\n\nНажмите на рейс, чтобы подписаться.", kb


# ---------------- подписки ----------------

def subscribe(state: sqlite3.Connection, chat_id: str, r: sqlite3.Row, cfg: AlertsConfig, now: datetime) -> str:
    high = r["p_disrupt"] >= cfg.flight_threshold
    with state:
        state.execute(
            "INSERT OR REPLACE INTO subscription VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, r["origin_icao"], r["carrier"], r["flight_number"], r["sched_dep_utc"], r["dest"],
             r["dep_local"], iso(now), int(high), r["p_disrupt"]))
    tail = (f"\n\n⚠ Риск уже высокий (порог {cfg.flight_threshold:.0%}). Напишу, если он снизится или вырастет ещё."
            if high else f"\n\nНапишу, если риск поднимется до {cfg.flight_threshold:.0%}.")
    return "🔔 Подписка оформлена\n\n" + flight_card(r, cfg) + tail


def unsubscribe(state: sqlite3.Connection, chat_id: str, carrier: str, number: str, key: str | None = None) -> int:
    with state:
        if key and (k := parse_key(key)):
            cur = state.execute("DELETE FROM subscription WHERE chat_id = ? AND origin_icao = ? AND carrier = ? "
                                "AND flight_number = ? AND sched_dep_utc = ?", (chat_id, *k))
        else:
            cur = state.execute("DELETE FROM subscription WHERE chat_id = ? AND carrier = ? AND flight_number = ?",
                                (chat_id, carrier, number))
    return cur.rowcount


def my_view(state: sqlite3.Connection, db: sqlite3.Connection | None, chat_id: str, cfg: AlertsConfig) -> tuple[str, list]:
    subs = state.execute("SELECT * FROM subscription WHERE chat_id = ? ORDER BY sched_dep_utc", (chat_id,)).fetchall()
    if not subs:
        return "Подписок нет. Нажмите /flights или пришлите номер рейса, например DL1234.", []
    lines, kb = ["Ваши подписки:"], []
    for s in subs:
        r = flight_row(db, s["origin_icao"], s["carrier"], s["flight_number"], s["sched_dep_utc"]) if db else None
        p = r["p_disrupt"] if r else s["last_p"]
        risk = f"{p:.0%}" if p is not None else "нет данных"
        lines.append(f"{mark(p)} {s['carrier']} {s['flight_number']} {iata(s['origin_icao'])} → {s['dest'] or '?'}, "
                     f"{fmt_local(s['dep_local'])} — риск {risk}")
        kb.append([{"text": f"✖ Отписаться от {s['carrier']}{s['flight_number']}",
                    "callback_data": f"uns:{flight_key(s)}"}])
    return "\n".join(lines), kb


def check_subscriptions(db: sqlite3.Connection, state: sqlite3.Connection, cfg: AlertsConfig, now: datetime,
                        send: Callable[[str, str], None]) -> int:
    """Алерты по подпискам. Возвращает число отправленных сообщений. send(chat_id, text)."""
    if not scores_fresh(db, now, cfg):
        return 0
    sent = 0
    for s in state.execute("SELECT * FROM subscription").fetchall():
        k = (s["chat_id"], s["origin_icao"], s["carrier"], s["flight_number"], s["sched_dep_utc"])
        name = f"{s['carrier']} {s['flight_number']} {iata(s['origin_icao'])} → {s['dest'] or '?'}"
        dep = parse_iso(s["sched_dep_utc"])
        if dep is not None and dep <= now:
            send(s["chat_id"], f"✈ {name}: время вылета по расписанию ({fmt_local(s['dep_local'])}). Подписка завершена.")
            sent += 1
            with state:
                state.execute("DELETE FROM subscription WHERE chat_id = ? AND origin_icao = ? AND carrier = ? "
                              "AND flight_number = ? AND sched_dep_utc = ?", k)
            continue
        r = flight_row(db, s["origin_icao"], s["carrier"], s["flight_number"], s["sched_dep_utc"])
        if r is None:
            continue
        p, alerted = r["p_disrupt"], bool(s["alerted"])
        if not alerted and p >= cfg.flight_threshold:
            send(s["chat_id"], "ALERT ⚠ Риск по вашему рейсу вырос\n\n" + flight_card(r, cfg))
            alerted, sent = True, sent + 1
        elif alerted and p < cfg.flight_threshold - cfg.flight_clear_margin:
            send(s["chat_id"], f"✅ {name}: риск снизился до {p:.0%}")
            alerted, sent = False, sent + 1
        with state:
            state.execute("UPDATE subscription SET alerted = ?, last_p = ? WHERE chat_id = ? AND origin_icao = ? "
                          "AND carrier = ? AND flight_number = ? AND sched_dep_utc = ?", (int(alerted), p, *k))
    return sent


# ---------------- обработка сообщений ----------------

class FlightBot:
    def __init__(self, db_path: Path | str, state: sqlite3.Connection, airports: list[str], cfg: AlertsConfig, api: Api,
                 open_db: Callable[[Path | str], sqlite3.Connection]):
        self.db_path = db_path
        self.state = state
        self.airports = airports
        self.cfg = cfg
        self.api = api
        self._open_db = open_db
        state.executescript(SUB_SCHEMA)

    def _db(self) -> sqlite3.Connection | None:
        try:
            return self._open_db(self.db_path)
        except (OSError, sqlite3.Error):
            return None

    def handle(self, update: dict, now: datetime) -> None:
        if cb := update.get("callback_query"):
            self._callback(cb, now)
        elif (msg := update.get("message")) and msg.get("text"):
            self._message(str(msg["chat"]["id"]), msg["text"], now)

    def _no_scores(self, chat_id: str, db: sqlite3.Connection | None, now: datetime) -> bool:
        if db is None or not scores_fresh(db, now, self.cfg):
            self.api.send(chat_id, "Скоры по рейсам пока не посчитаны или устарели: сборщик с моделью должен быть запущен.")
            return True
        return False

    def _message(self, chat_id: str, text: str, now: datetime) -> None:
        words = text.strip().split()
        cmd = words[0].split("@")[0].lower() if words[0].startswith("/") else None
        args = words[1:] if cmd else words
        if cmd in ("/start", "/help"):
            self.api.send(chat_id, HELP, airports_keyboard(self.airports))
            return
        if cmd == "/my":
            db = self._db()
            try:
                self.api.send(chat_id, *my_view(self.state, db, chat_id, self.cfg))
            finally:
                if db:
                    db.close()
            return
        if cmd == "/unsub":
            f = find_flight_in_words(args)
            if not f:
                self.api.send(chat_id, "Укажите рейс: /unsub DL1234")
                return
            n = unsubscribe(self.state, chat_id, *f)
            self.api.send(chat_id, f"Подписка на {f[0]}{f[1]} удалена." if n else f"Подписки на {f[0]}{f[1]} нет.")
            return
        if cmd == "/flights" or (cmd is None and len(args) == 1 and parse_airport(args[0], self.airports)):
            icao = parse_airport(args[0], self.airports) if args else None
            if not icao:
                self.api.send(chat_id, "Выберите аэропорт:", airports_keyboard(self.airports))
                return
            db = self._db()
            try:
                if not self._no_scores(chat_id, db, now):
                    self.api.send(chat_id, *departures_view(db, icao, now, 0, self.cfg))
            finally:
                if db:
                    db.close()
            return
        if cmd in ("/sub", None):
            self._sub_by_number(chat_id, args, now, direct=cmd == "/sub")
            return
        self.api.send(chat_id, "Не знаю такой команды.\n\n" + HELP, airports_keyboard(self.airports))

    def _sub_by_number(self, chat_id: str, args: list[str], now: datetime, direct: bool) -> None:
        # «DL1234», «DL 1234», «DL1234 JFK»
        f, origin = find_flight_in_words(args), None
        if f:
            origin = next((a for a in (parse_airport(x, self.airports) for x in args) if a), None)
        if not f:
            self.api.send(chat_id, "Не понял. Пришлите номер рейса (DL1234) или код аэропорта (JFK).\n\n" + HELP,
                          airports_keyboard(self.airports))
            return
        db = self._db()
        try:
            if self._no_scores(chat_id, db, now):
                return
            rows = find_flight(db, f[0], f[1], now, origin)
            if not rows:
                where = f"из {iata(origin)}" if origin else "из наших аэропортов"
                self.api.send(chat_id, f"Рейс {f[0]}{f[1]} {where} в ближайшие сутки не найден в расписании.")
                return
            if direct and len(rows) == 1:
                self.api.send(chat_id, subscribe(self.state, chat_id, rows[0], self.cfg, now))
                return
            for r in rows[:3]:
                self.api.send(chat_id, flight_card(r, self.cfg),
                              [[{"text": "🔔 Подписаться", "callback_data": f"sub:{flight_key(r)}"}]])
        finally:
            if db:
                db.close()

    def _callback(self, cb: dict, now: datetime) -> None:
        data = cb.get("data") or ""
        msg = cb.get("message") or {}
        chat_id = str((msg.get("chat") or {}).get("id") or cb["from"]["id"])
        message_id = msg.get("message_id")
        note = None
        db = self._db()
        try:
            if data == "apl":
                self.api.edit(chat_id, message_id, "Выберите аэропорт:", airports_keyboard(self.airports))
            elif data.startswith("ap:"):
                _, icao, off = (data.split(":") + ["0"])[:3]
                if self._no_scores(chat_id, db, now):
                    pass
                elif icao in self.airports:
                    self.api.edit(chat_id, message_id, *departures_view(db, icao, now, int(off or 0), self.cfg))
            elif data.startswith("sub:"):
                k = parse_key(data[4:])
                r = flight_row(db, *k) if k and db else None
                if r is None:
                    note = "Рейс уже вылетел или пропал из расписания"
                else:
                    self.api.send(chat_id, subscribe(self.state, chat_id, r, self.cfg, now))
                    note = "Подписка оформлена"
            elif data.startswith("uns:"):
                k = parse_key(data[4:])
                if k:
                    unsubscribe(self.state, chat_id, k[1], k[2], data[4:])
                    self.api.edit(chat_id, message_id, *my_view(self.state, db, chat_id, self.cfg))
                    note = "Подписка удалена"
        finally:
            if db:
                db.close()
            self.api.answer(cb["id"], note)
