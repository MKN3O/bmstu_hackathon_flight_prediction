import sqlite3
from datetime import UTC, datetime

import pytest

from flightcollector.config import AlertsConfig
from flightcollector.telegram_bot import open_state, sync

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
CFG = AlertsConfig()
AIRPORTS = ["KJFK", "KORD"]


def make():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    # таблицу flight_score создаёт автор модели; в тестах создаём её сами
    db.execute(
        "CREATE TABLE flight_score (icao TEXT NOT NULL, scored_at TEXT NOT NULL, score REAL NOT NULL, "
        "details TEXT, PRIMARY KEY (icao, scored_at))"
    )
    return db, open_state(":memory:"), []


def score(db, icao="KJFK", value=0.8, at="2026-12-19T11:30:00Z", details=None):
    db.execute("INSERT INTO flight_score VALUES (?, ?, ?, ?)", (icao, at, value, details))


def run(db, state, sent, cfg=CFG):
    return sync(db, state, AIRPORTS, cfg, NOW, sent.append)


def test_below_threshold_no_alert():
    db, state, sent = make()
    score(db, value=0.5)
    assert run(db, state, sent) == (0, 0)
    assert len(sent) == 1 and "Бот запущен" in sent[0]  # только приветствие первого запуска


def test_alert_once_then_resolved_with_hysteresis():
    db, state, sent = make()
    score(db, value=0.75, at="2026-12-19T11:40:00Z", details="ветер и низкая облачность")
    assert run(db, state, sent) == (1, 0)
    assert "скор 0.75" in sent[-1] and "низкая облачность" in sent[-1]
    assert run(db, state, sent) == (0, 0)          # повторов нет
    assert len(sent) == 1
    score(db, value=0.65, at="2026-12-19T11:50:00Z")  # ниже порога, но выше порога минус запас
    assert run(db, state, sent) == (0, 0)
    score(db, value=0.55, at="2026-12-19T11:55:00Z")
    assert run(db, state, sent) == (0, 1)
    assert sent[-1].startswith("СНЯТО KJFK")


def test_uses_latest_score_per_airport():
    db, state, sent = make()
    score(db, "KJFK", 0.95, at="2026-12-19T10:30:00Z")
    score(db, "KJFK", 0.20, at="2026-12-19T11:30:00Z")   # свежий скор низкий
    score(db, "KORD", 0.90)
    assert run(db, state, sent) == (1, 0)
    assert "KORD" in sent[-1] and "KJFK" not in sent[-1].split("ALERT")[1]


def test_stale_score_ignored_and_keeps_active_alert():
    db, state, sent = make()
    score(db, value=0.99, at="2026-12-19T08:00:00Z")      # старше 120 минут
    assert run(db, state, sent) == (0, 0)
    db2, state2, sent2 = make()
    score(db2, value=0.9)
    run(db2, state2, sent2)
    later = datetime(2026, 12, 19, 14, 0, tzinfo=UTC)      # модель замолчала: скор устарел
    assert sync(db2, state2, AIRPORTS, CFG, later, sent2.append) == (0, 0)
    assert len(sent2) == 1                                  # ложного «СНЯТО» нет


def test_unknown_airport_ignored():
    db, state, sent = make()
    score(db, "KXXX", 0.99)
    assert run(db, state, sent) == (0, 0)


def test_failed_send_is_retried():
    db, state, sent = make()
    score(db, value=0.9)

    def boom(_):
        raise RuntimeError("telegram down")

    with pytest.raises(RuntimeError):
        sync(db, state, AIRPORTS, CFG, NOW, boom)
    assert run(db, state, sent) == (1, 0)


def test_missing_table_does_not_crash():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    state = open_state(":memory:")
    assert sync(db, state, AIRPORTS, CFG, NOW, lambda t: None) == (0, 0)
