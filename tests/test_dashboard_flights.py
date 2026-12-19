import sqlite3
from pathlib import Path

from dashboard import server


def test_flights_show_only_selected_origin_and_preserve_missing_destination(monkeypatch):
    db = sqlite3.connect(':memory:')
    db.executescript('''
        CREATE TABLE airports (icao TEXT, iata TEXT, name TEXT, lat REAL, lon REAL);
        CREATE TABLE opensky_flight (icao24 TEXT, callsign TEXT, first_seen TEXT, last_seen TEXT,
                                    est_dep_airport TEXT, est_arr_airport TEXT);
        INSERT INTO airports VALUES ('KJFK', 'JFK', 'Kennedy', 40.6, -73.8);
        INSERT INTO airports VALUES ('KORD', 'ORD', 'Chicago', 42.0, -87.9);
        INSERT INTO opensky_flight VALUES ('aaaaaa', 'AAA123', '2026-12-18T10:00:00Z',
                                          '2026-12-18T12:00:00Z', 'KJFK', 'KORD');
        INSERT INTO opensky_flight VALUES ('bbbbbb', 'BBB123', '2026-12-18T11:00:00Z',
                                          NULL, 'KJFK', NULL);
        INSERT INTO opensky_flight VALUES ('cccccc', 'CCC123', '2026-12-18T12:00:00Z',
                                          NULL, 'KORD', 'KJFK');
    ''')
    monkeypatch.setattr(server, 'DB', Path(__file__))
    monkeypatch.setattr(server.sqlite3, 'connect', lambda *args, **kwargs: db)
    results = server.flights('KJFK')
    assert [row['callsign'] for row in results] == ['BBB123', 'AAA123']
    assert results[0]['est_arr_airport'] is None
    assert results[1]['arr_iata'] == 'ORD'
    assert results[1]['arr_lat'] == 42.0


def test_invalid_airport_is_rejected(monkeypatch):
    monkeypatch.setattr(server, 'DB', Path(__file__))
    assert server.flights('KJFK;DROP') == []


def test_weather_forecast_chooses_latest_available_run(monkeypatch):
    from datetime import datetime, timedelta, timezone
    db = sqlite3.connect(':memory:')
    db.execute('''CREATE TABLE openmeteo_hourly (
        icao TEXT, valid_time TEXT, fetched_at TEXT, temperature_2m REAL, precipitation REAL,
        wind_speed_10m REAL, wind_gusts_10m REAL, visibility REAL, weather_code INTEGER)''')
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    stamp = lambda dt: dt.strftime('%Y-%m-%dT%H:%M:%SZ')
    valid = stamp(now + timedelta(hours=1))
    for hours, temp in [(3, 5), (1, 8)]:
        db.execute('INSERT INTO openmeteo_hourly VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                   ('KJFK', valid, stamp(now-timedelta(hours=hours)), temp, 0, 5, 6, 10000, 0))
    db.execute('INSERT INTO openmeteo_hourly VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
               ('KJFK', valid, stamp(now+timedelta(days=1)), 99, 0, 5, 6, 10000, 0))
    monkeypatch.setattr(server, 'DB', Path(__file__))
    monkeypatch.setattr(server.sqlite3, 'connect', lambda *args, **kwargs: db)
    rows = server.weather_forecast('KJFK')
    assert len(rows) == 1 and rows[0]['temperature_2m'] == 8
