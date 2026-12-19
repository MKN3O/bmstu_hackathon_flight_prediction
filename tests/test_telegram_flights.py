import sqlite3
from datetime import UTC, datetime

import pandas as pd

from flightcollector.config import AlertsConfig
from flightcollector.telegram_bot import open_state
from flightcollector.telegram_flights import (
    FlightBot, check_subscriptions, find_flight_in_words, flight_key, parse_airport, parse_flight, parse_key,
)

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
CFG = AlertsConfig()
AIRPORTS = ["KJFK", "KORD"]
COLS = "scored_at, origin_icao, carrier, flight_number, dest, sched_dep_utc, dep_local, p_disrupt, p_cancel, weeks_seen, details"


class FakeApi:
    def __init__(self):
        self.sent, self.edited, self.answered = [], [], []

    def send(self, chat_id, text, keyboard=None):
        self.sent.append((chat_id, text, keyboard))

    def edit(self, chat_id, message_id, text, keyboard=None):
        self.edited.append((chat_id, message_id, text, keyboard))

    def answer(self, callback_id, text=None):
        self.answered.append(text)


def make_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(f"CREATE TABLE flight_score_flight ({COLS})")
    return db


def add(db, carrier="DL", number="1234", dep="2026-12-19T15:05:00Z", local="2026-12-19 10:05", p=0.2,
        origin="KJFK", dest="LAX", details=None, scored="2026-12-19T11:55:00Z"):
    db.execute(f"INSERT INTO flight_score_flight ({COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
               (scored, origin, carrier, number, dest, dep, local, p, 0.01, 4, details))


class Unclosable:
    """Бот закрывает соединение после каждого сообщения; в тестах база общая."""

    def __init__(self, db):
        self._db = db

    def __getattr__(self, name):
        return getattr(self._db, name)

    def close(self):
        pass


def make_bot(db):
    api, state = FakeApi(), open_state(":memory:")
    return FlightBot("x", state, AIRPORTS, CFG, api, lambda _: Unclosable(db)), api, state


def msg(text, chat=7):
    return {"message": {"chat": {"id": chat}, "text": text}}


def cb(data, chat=7):
    return {"callback_query": {"id": "c1", "data": data, "from": {"id": chat},
                               "message": {"chat": {"id": chat}, "message_id": 5}}}


def test_parsers():
    assert parse_flight("dl1234") == ("DL", "1234")
    assert parse_flight("B6 0986") == ("B6", "986")
    assert parse_flight("JFK") is None
    assert find_flight_in_words(["AA", "1", "JFK"]) == ("AA", "1")
    assert parse_airport("jfk", AIRPORTS) == "KJFK" and parse_airport("LAX", AIRPORTS) is None
    r = {"origin_icao": "KJFK", "carrier": "DL", "flight_number": "1234", "sched_dep_utc": "2026-12-19T15:05:00Z"}
    assert parse_key(flight_key(r)) == ("KJFK", "DL", "1234", "2026-12-19T15:05:00Z")
    assert len(("sub:" + flight_key(r)).encode()) <= 64


def test_departures_list_sorted_with_subscribe_buttons():
    db = make_db()
    add(db, number="2", dep="2026-12-19T16:00:00Z", local="2026-12-19 11:00", p=0.6)
    add(db, number="1", dep="2026-12-19T13:00:00Z", local="2026-12-19 08:00", p=0.1)
    add(db, number="0", dep="2026-12-19T11:00:00Z", local="2026-12-19 06:00")  # уже вылетел
    bot, api, _ = make_bot(db)
    bot.handle(msg("JFK"), NOW)
    _, text, kb = api.sent[-1]
    assert text.index("DL 1 ") < text.index("DL 2 ") and "DL 0 " not in text
    assert "🔴" in text and "60%" in text
    assert kb[0][0]["callback_data"].startswith("sub:KJFK:DL:1:")


def test_subscribe_by_button_then_alert_and_clear():
    db = make_db()
    add(db, p=0.2)
    bot, api, state = make_bot(db)
    bot.handle(cb("sub:KJFK:DL:1234:202612191505"), NOW)
    assert "Подписка оформлена" in api.sent[-1][1] and api.answered[-1] == "Подписка оформлена"

    out = []
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: out.append((c, t))) == 0
    db.execute("UPDATE flight_score_flight SET p_disrupt = 0.55")
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: out.append((c, t))) == 1
    assert out[-1][0] == "7" and "ALERT" in out[-1][1]
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: out.append((c, t))) == 0  # без повторов
    db.execute("UPDATE flight_score_flight SET p_disrupt = 0.45")  # внутри запаса: не снимаем
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: out.append((c, t))) == 0
    db.execute("UPDATE flight_score_flight SET p_disrupt = 0.3")
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: out.append((c, t))) == 1
    assert "снизился" in out[-1][1]


def test_subscription_ends_after_departure():
    db = make_db()
    add(db)
    bot, api, state = make_bot(db)
    bot.handle(msg("/sub DL1234"), NOW)
    assert "Подписка оформлена" in api.sent[-1][1]
    out = []
    later = datetime(2026, 12, 19, 15, 10, tzinfo=UTC)
    add(db, number="9", scored="2026-12-19T15:05:00Z")  # свежий расчёт
    assert check_subscriptions(db, state, CFG, later, lambda c, t: out.append(t)) == 1
    assert "Подписка завершена" in out[-1]
    assert state.execute("SELECT COUNT(*) FROM subscription").fetchone()[0] == 0


def test_text_flight_number_shows_card_with_button_and_unknown_flight():
    db = make_db()
    add(db, details="снег")
    bot, api, _ = make_bot(db)
    bot.handle(msg("dl 1234"), NOW)
    _, text, kb = api.sent[-1]
    assert "DL 1234" in text and "снег" in text and kb[0][0]["text"] == "🔔 Подписаться"
    bot.handle(msg("AA77"), NOW)
    assert "не найден" in api.sent[-1][1]


def test_my_and_unsubscribe():
    db = make_db()
    add(db)
    bot, api, state = make_bot(db)
    bot.handle(msg("/sub DL1234"), NOW)
    bot.handle(msg("/my"), NOW)
    assert "DL 1234" in api.sent[-1][1]
    bot.handle(cb(api.sent[-1][2][0][0]["callback_data"]), NOW)
    assert api.answered[-1] == "Подписка удалена" and "Подписок нет" in api.edited[-1][2]


def test_stale_scores_reported():
    db = make_db()
    add(db, scored="2026-12-19T06:00:00Z")
    bot, api, state = make_bot(db)
    bot.handle(msg("/flights JFK"), NOW)
    assert "устарели" in api.sent[-1][1]
    assert check_subscriptions(db, state, CFG, NOW, lambda c, t: None) == 0


def test_merge_time_variants():
    from flightml.score import merge_time_variants
    t = pd.Timestamp("2026-12-19 13:15", tz="UTC")
    f = pd.DataFrame({"origin_icao": ["KJFK"] * 3, "carrier": ["B6"] * 3, "flight_number": ["2129"] * 3,
                      "T": [t, t + pd.Timedelta(minutes=5), t + pd.Timedelta(hours=10)], "n": [1, 2, 4]})
    out = merge_time_variants(f)
    assert len(out) == 2 and out.iloc[0]["T"] == t + pd.Timedelta(minutes=5) and out.iloc[0]["n"] == 3
