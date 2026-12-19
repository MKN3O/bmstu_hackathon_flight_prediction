"""SQLite-хранилище сырого слоя (raw). Запись идемпотентна: повторный сбор тех же данных не плодит дубли.

Принцип против утечки будущего на этапе признаков: у каждой записи есть время, когда данные стали
известны (obs_time/issue_time/update_time/fetched_at), и его нельзя терять.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode = WAL;

-- Справочник аэропортов (AWC airport API): координаты, коды, ВПП
CREATE TABLE IF NOT EXISTS airports (
    icao          TEXT PRIMARY KEY,
    iata          TEXT,
    faa           TEXT,
    name          TEXT,
    state         TEXT,
    country       TEXT,
    lat           REAL,
    lon           REAL,
    elev_ft       REAL,
    magdec        TEXT,
    runways_json  TEXT,
    updated_at    TEXT NOT NULL
);

-- METAR: одна строка на сводку. Ключ включает raw_text, чтобы исправленные (COR) сводки не терялись.
CREATE TABLE IF NOT EXISTS metar (
    icao          TEXT NOT NULL,
    obs_time      TEXT NOT NULL,
    raw_text      TEXT NOT NULL,
    metar_type    TEXT,
    report_time   TEXT,
    receipt_time  TEXT,          -- когда сводка реально появилась в AWC
    temp_c        REAL,
    dewp_c        REAL,
    wdir_deg      INTEGER,       -- NULL при переменном ветре
    wdir_vrb      INTEGER NOT NULL DEFAULT 0,
    wspd_kt       REAL,
    wgst_kt       REAL,
    visib_sm      REAL,
    visib_raw     TEXT,
    altim_hpa     REAL,
    slp_hpa       REAL,
    wx_string     TEXT,
    cover         TEXT,
    clouds_json   TEXT,
    flt_cat       TEXT,
    payload_json  TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (icao, obs_time, raw_text)
);
CREATE INDEX IF NOT EXISTS ix_metar_obs ON metar (obs_time);

-- TAF целиком
CREATE TABLE IF NOT EXISTS taf (
    icao          TEXT NOT NULL,
    issue_time    TEXT NOT NULL,
    taf_hash      TEXT NOT NULL,
    raw_text      TEXT NOT NULL,
    bulletin_time TEXT,
    valid_from    TEXT,
    valid_to      TEXT,
    remarks       TEXT,
    payload_json  TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (icao, issue_time, taf_hash)
);

-- Периоды прогноза TAF (FM/TEMPO/BECMG/PROB), развёрнутые по строкам
CREATE TABLE IF NOT EXISTS taf_period (
    icao          TEXT NOT NULL,
    issue_time    TEXT NOT NULL,
    taf_hash      TEXT NOT NULL,
    idx           INTEGER NOT NULL,
    time_from     TEXT,
    time_to       TEXT,
    time_bec      TEXT,
    change        TEXT,
    probability   INTEGER,
    wdir_deg      INTEGER,
    wdir_vrb      INTEGER NOT NULL DEFAULT 0,
    wspd_kt       REAL,
    wgst_kt       REAL,
    visib_sm      REAL,
    visib_raw     TEXT,
    vert_vis_ft   REAL,
    wx_string     TEXT,
    clouds_json   TEXT,
    PRIMARY KEY (icao, issue_time, taf_hash, idx)
);

-- Снимки FAA NAS Status: по одному на update_time, с исходным XML для перепарсинга
CREATE TABLE IF NOT EXISTS nas_snapshot (
    update_time   TEXT PRIMARY KEY,
    n_events      INTEGER NOT NULL,
    raw_xml       TEXT NOT NULL,
    fetched_at    TEXT NOT NULL
);

-- События NAS: ground stop, ground delay program, задержки вылета/прилёта, закрытия, AFP
CREATE TABLE IF NOT EXISTS nas_event (
    update_time   TEXT NOT NULL,
    event_hash    TEXT NOT NULL,
    category      TEXT NOT NULL,  -- ground_stop | ground_delay | arr_dep_delay | closure | airspace_flow | other
    delay_type    TEXT NOT NULL,  -- исходное имя из XML
    airport_faa   TEXT,
    icao          TEXT,
    reason        TEXT,
    delay_min_min REAL,
    delay_avg_min REAL,
    delay_max_min REAL,
    details_json  TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    PRIMARY KEY (update_time, event_hash)
);
CREATE INDEX IF NOT EXISTS ix_nas_event_icao ON nas_event (icao, update_time);

-- Open-Meteo почасово. Каждый сбор сохраняется отдельно (fetch_slot), чтобы знать,
-- какой прогноз был доступен на момент времени.
CREATE TABLE IF NOT EXISTS openmeteo_hourly (
    icao                  TEXT NOT NULL,
    valid_time            TEXT NOT NULL,
    fetch_slot            TEXT NOT NULL,
    fetched_at            TEXT NOT NULL,
    lead_hours            REAL NOT NULL,  -- valid_time - fetched_at; < 0 означает прошлое
    temperature_2m        REAL,
    dew_point_2m          REAL,
    relative_humidity_2m  REAL,
    precipitation         REAL,
    rain                  REAL,
    showers               REAL,
    snowfall              REAL,
    snow_depth            REAL,
    weather_code          INTEGER,
    pressure_msl          REAL,
    cloud_cover           REAL,
    cloud_cover_low       REAL,
    visibility            REAL,
    wind_speed_10m        REAL,
    wind_direction_10m    REAL,
    wind_gusts_10m        REAL,
    cape                  REAL,
    freezing_level_height REAL,
    lifted_index          REAL,
    PRIMARY KEY (icao, valid_time, fetch_slot)
);

-- ===== OpenSky =====
-- Снимки /states/all: время, число бортов, остаток кредитов
CREATE TABLE IF NOT EXISTS opensky_snapshot (
    snapshot_time     TEXT PRIMARY KEY,
    n_states          INTEGER NOT NULL,
    n_near            INTEGER NOT NULL,
    bbox              TEXT NOT NULL,
    credits_remaining INTEGER,
    fetched_at        TEXT NOT NULL
);

-- Текущие позиции (только последний снимок) — для дашборда
CREATE TABLE IF NOT EXISTS opensky_state_latest (
    icao24          TEXT PRIMARY KEY,
    snapshot_time   TEXT NOT NULL,
    callsign        TEXT,
    origin_country  TEXT,
    time_position   TEXT,
    last_contact    TEXT,
    lon             REAL,
    lat             REAL,
    baro_alt_m      REAL,
    geo_alt_m       REAL,
    on_ground       INTEGER NOT NULL,
    velocity_ms     REAL,
    true_track      REAL,
    vertical_rate   REAL,
    squawk          TEXT,
    spi             INTEGER,
    position_source INTEGER,
    category        INTEGER,
    near_icao       TEXT,
    near_dist_km    REAL
);

-- История позиций, но только бортов у наших аэропортов и с прореживанием (history_interval_s)
CREATE TABLE IF NOT EXISTS opensky_state (
    snapshot_time   TEXT NOT NULL,
    icao24          TEXT NOT NULL,
    callsign        TEXT,
    origin_country  TEXT,
    time_position   TEXT,
    last_contact    TEXT,
    lon             REAL,
    lat             REAL,
    baro_alt_m      REAL,
    geo_alt_m       REAL,
    on_ground       INTEGER NOT NULL,
    velocity_ms     REAL,
    true_track      REAL,
    vertical_rate   REAL,
    squawk          TEXT,
    spi             INTEGER,
    position_source INTEGER,
    category        INTEGER,
    near_icao       TEXT,
    near_dist_km    REAL,
    PRIMARY KEY (snapshot_time, icao24)
);
CREATE INDEX IF NOT EXISTS ix_opensky_state_near ON opensky_state (near_icao, snapshot_time);

-- Загрузка аэропортов по каждому снимку
CREATE TABLE IF NOT EXISTS opensky_airport_load (
    snapshot_time TEXT NOT NULL,
    icao          TEXT NOT NULL,
    n_ground      INTEGER NOT NULL,  -- на земле в радиусе
    n_air         INTEGER NOT NULL,  -- в воздухе в радиусе
    n_air_low     INTEGER NOT NULL,  -- в воздухе ниже low_alt_m (заход/вылет)
    PRIMARY KEY (snapshot_time, icao)
);

-- Взлёты/посадки в реальном времени (по смене on_ground между снимками)
CREATE TABLE IF NOT EXISTS opensky_movement (
    icao24    TEXT NOT NULL,
    event     TEXT NOT NULL,  -- takeoff | landing
    time_to   TEXT NOT NULL,  -- событие произошло между time_from и time_to
    time_from TEXT NOT NULL,
    icao      TEXT NOT NULL,
    callsign  TEXT,
    PRIMARY KEY (icao24, event, time_to)
);
CREATE INDEX IF NOT EXISTS ix_opensky_movement_icao ON opensky_movement (icao, time_to);

-- Рейсы из /flights/all (все аэропорты мира; данные OpenSky за прошлые сутки)
CREATE TABLE IF NOT EXISTS opensky_flight (
    icao24           TEXT NOT NULL,
    first_seen       TEXT NOT NULL,
    last_seen        TEXT,
    callsign         TEXT,
    est_dep_airport  TEXT,
    est_arr_airport  TEXT,
    dep_horiz_dist_m REAL,
    dep_vert_dist_m  REAL,
    arr_horiz_dist_m REAL,
    arr_vert_dist_m  REAL,
    dep_candidates   INTEGER,
    arr_candidates   INTEGER,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY (icao24, first_seen)
);
CREATE INDEX IF NOT EXISTS ix_opensky_flight_dep ON opensky_flight (est_dep_airport, first_seen);
CREATE INDEX IF NOT EXISTS ix_opensky_flight_arr ON opensky_flight (est_arr_airport, last_seen);

-- Какие 2-часовые окна /flights/all уже забраны (чтобы не тратить кредиты повторно)
CREATE TABLE IF NOT EXISTS opensky_flight_window (
    window_start TEXT PRIMARY KEY,
    window_end   TEXT NOT NULL,
    n_flights    INTEGER NOT NULL,
    fetched_at   TEXT NOT NULL
);

-- Журнал запусков задач
CREATE TABLE IF NOT EXISTS flight_score (
    icao TEXT NOT NULL,
    scored_at TEXT NOT NULL CHECK (
        length(scored_at) = 20 AND
        scored_at GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z' AND
        strftime('%Y-%m-%dT%H:%M:%SZ', scored_at, '+0 seconds') IS NOT NULL AND
        strftime('%Y-%m-%dT%H:%M:%SZ', scored_at, '+0 seconds') = scored_at
    ),
    score REAL NOT NULL CHECK (typeof(score) IN ('integer', 'real') AND score BETWEEN 0 AND 1),
    details TEXT,
    PRIMARY KEY (icao, scored_at)
);

CREATE TABLE IF NOT EXISTS fetch_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    job           TEXT NOT NULL,
    started_at    TEXT NOT NULL,
    finished_at   TEXT NOT NULL,
    ok            INTEGER NOT NULL,
    rows_written  INTEGER NOT NULL DEFAULT 0,
    error         TEXT
);
"""

TABLES = (
    "airports", "metar", "taf", "taf_period", "nas_snapshot", "nas_event", "openmeteo_hourly",
    "opensky_snapshot", "opensky_state_latest", "opensky_state", "opensky_airport_load",
    "opensky_movement", "opensky_flight", "opensky_flight_window",
    "fetch_log", "flight_score",
)


class Storage:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()

    # колонки, добавленные после первого релиза: (таблица, колонка, тип)
    _ADDED_COLUMNS = (("openmeteo_hourly", "lifted_index", "REAL"),)

    def _migrate(self) -> None:
        """Добавляет недостающие колонки в базу, созданную старой версией схемы."""
        for table, col, typ in self._ADDED_COLUMNS:
            have = {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if col not in have:
                with self.conn:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")

    def close(self) -> None:
        self.conn.close()

    def insert(self, table: str, rows: Iterable[Mapping[str, Any]], on_conflict: str = "ignore") -> int:
        """Пакетная вставка. on_conflict: 'ignore' (оставить старое) или 'replace' (обновить). Возвращает число записанных строк."""
        rows = list(rows)
        if not rows:
            return 0
        if table not in TABLES:
            raise ValueError(f"Неизвестная таблица {table}")
        verb = {"ignore": "INSERT OR IGNORE", "replace": "INSERT OR REPLACE"}[on_conflict]
        cols = list(rows[0].keys())
        sql = f"{verb} INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})"
        before = self.conn.total_changes
        with self.conn:
            self.conn.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
        return self.conn.total_changes - before

    def replace_all(self, table: str, rows: Iterable[Mapping[str, Any]]) -> int:
        """Полная замена содержимого таблицы одной транзакцией (для слоя «текущее состояние»)."""
        rows = list(rows)
        if table not in TABLES:
            raise ValueError(f"Неизвестная таблица {table}")
        with self.conn:
            self.conn.execute(f"DELETE FROM {table}")
            if rows:
                cols = list(rows[0].keys())
                self.conn.executemany(
                    f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                    [tuple(r[c] for c in cols) for r in rows],
                )
        return len(rows)

    def log_fetch(self, job: str, started_at: str, finished_at: str, ok: bool, rows: int, error: str | None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO fetch_log (job, started_at, finished_at, ok, rows_written, error) VALUES (?, ?, ?, ?, ?, ?)",
                (job, started_at, finished_at, int(ok), rows, error),
            )

    def airports(self) -> dict[str, sqlite3.Row]:
        return {r["icao"]: r for r in self.conn.execute("SELECT * FROM airports")}

    def counts(self) -> dict[str, int]:
        return {t: self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES}
