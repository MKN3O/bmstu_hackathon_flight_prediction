import argparse
from contextlib import closing
import csv
import json
import os
import sqlite3
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get('FLIGHT_DB_PATH', 'data/flight.db')).resolve()
AIRPORT_REFERENCE = ROOT.parent / 'data' / 'ref' / 'openflights_airports.dat'


def reference_airports():
    """ICAO reference points used when an airport is outside the monitored set."""
    airports = {}
    if not AIRPORT_REFERENCE.is_file():
        return airports
    with AIRPORT_REFERENCE.open(encoding='utf-8', newline='') as source:
        for row in csv.reader(source):
            if len(row) < 8 or not row[5] or row[5] == r'\N':
                continue
            try:
                lat, lon = float(row[6]), float(row[7])
            except ValueError:
                continue
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                airports.setdefault(row[5], {'iata': None if row[4] == r'\N' else row[4],
                                             'name': row[1], 'lat': lat, 'lon': lon})
    return airports


def data():
    result = {'mode': 'live', 'airports': [], 'planes': [], 'events': [], 'movements': [], 'snapshot': None, 'nas_updated': None, 'forecasts': [], 'error': None}
    if not DB.is_file():
        result['error'] = 'База данных не найдена. Запустите сборщик или укажите FLIGHT_DB_PATH.'
        return result
    try:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            def rows(sql):
                return [dict(row) for row in db.execute(sql)]
            result['airports'] = rows('''SELECT a.icao, a.iata, a.name, a.state, a.lat, a.lon,
                m.obs_time, m.temp_c, m.wspd_kt, m.wgst_kt, m.visib_sm, m.flt_cat, m.wx_string, m.raw_text
                FROM airports a LEFT JOIN metar m ON m.rowid = (SELECT rowid FROM metar
                WHERE icao = a.icao ORDER BY obs_time DESC, fetched_at DESC, rowid DESC LIMIT 1)
                ORDER BY a.icao''')
            result['planes'] = rows('''SELECT icao24, callsign, lat, lon, baro_alt_m, velocity_ms,
                true_track, on_ground, near_icao, snapshot_time FROM opensky_state_latest
                WHERE lat IS NOT NULL AND lon IS NOT NULL''')
            result['events'] = rows('''SELECT icao, airport_faa, category, reason, delay_avg_min, update_time
                FROM nas_event WHERE update_time = (SELECT MAX(update_time) FROM nas_snapshot)
                ORDER BY icao, category''')
            result['movements'] = rows('''SELECT icao, event, substr(time_to, 1, 13) AS hour, count(*) AS count
                FROM opensky_movement WHERE time_to >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-24 hours')
                GROUP BY icao, event, substr(time_to, 1, 13) ORDER BY hour''')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flight_score'").fetchone():
                result['forecasts'] = rows('''SELECT r.icao, r.scored_at, r.score, r.details FROM flight_score r
                    WHERE r.scored_at = (SELECT MAX(scored_at) FROM flight_score WHERE icao = r.icao)''')
            result['snapshot'] = db.execute('SELECT MAX(snapshot_time) FROM opensky_snapshot').fetchone()[0]
            result['nas_updated'] = db.execute('SELECT MAX(update_time) FROM nas_snapshot').fetchone()[0]
    except sqlite3.Error as exc:
        result['error'] = 'Не удалось прочитать базу: ' + str(exc)
    return result


def track(icao24):
    """Recent recorded positions for a selected aircraft, never a predicted route."""
    if not DB.is_file() or len(icao24) != 6 or not all(c in '0123456789abcdef' for c in icao24):
        return []
    try:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('''SELECT lat, lon, snapshot_time
                FROM opensky_state WHERE icao24 = ? AND lat IS NOT NULL AND lon IS NOT NULL
                AND snapshot_time >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-3 hours')
                ORDER BY snapshot_time''', (icao24,))]
    except sqlite3.Error:
        return []


def flights(icao):
    """Recorded OpenSky flights; airport endpoints are OpenSky estimates."""
    if not DB.is_file() or len(icao) != 4 or not icao.isascii() or not icao.isalnum():
        return []
    try:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('''
                SELECT f.icao24, f.callsign, f.first_seen, f.last_seen,
                       f.est_dep_airport, f.est_arr_airport,
                       dep.iata AS dep_iata, arr.iata AS arr_iata,
                       arr.name AS arr_name, arr.lat AS arr_lat, arr.lon AS arr_lon
                FROM opensky_flight f
                LEFT JOIN airports dep ON dep.icao = f.est_dep_airport
                LEFT JOIN airports arr ON arr.icao = f.est_arr_airport
                WHERE f.est_dep_airport = ?
                ORDER BY f.first_seen DESC
            ''', (icao.upper(),))]
    except sqlite3.Error:
        return []


def flight_predictions(icao):
    if not DB.is_file() or len(icao) != 4 or not icao.isascii() or not icao.isalnum():
        return []
    try:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='flight_predictions'").fetchone():
                return []
            rows = [dict(row) for row in db.execute('''
                SELECT p.*, dep.iata AS dep_iata, arr.iata AS arr_iata, arr.name AS arr_name,
                       arr.lat AS arr_lat, arr.lon AS arr_lon
                FROM flight_predictions p
                LEFT JOIN airports dep ON dep.icao = p.origin_icao
                LEFT JOIN airports arr ON arr.icao = p.dest_icao
                WHERE p.origin_icao = ? AND p.scored_at = (
                    SELECT MAX(scored_at) FROM flight_predictions WHERE origin_icao = ?)
                AND p.scheduled_departure_utc > strftime('%Y-%m-%dT%H:%M:%SZ', 'now')
                ORDER BY p.scheduled_departure_utc
            ''', (icao.upper(), icao.upper()))]
            reference = reference_airports()
            for row in rows:
                airport = reference.get(row['dest_icao'])
                if airport:
                    for field in ('iata', 'name', 'lat', 'lon'):
                        if row['arr_' + field] is None:
                            row['arr_' + field] = airport[field]
            return rows
    except sqlite3.Error:
        return []


def weather_forecast(icao):
    """The latest available forecast for each upcoming hour, with its issue time."""
    if not DB.is_file() or len(icao) != 4 or not icao.isascii() or not icao.isalnum():
        return []
    try:
        with closing(sqlite3.connect(DB.as_uri() + '?mode=ro', uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute('''
                SELECT m.valid_time, m.fetched_at, m.temperature_2m, m.precipitation,
                       m.wind_speed_10m, m.wind_gusts_10m, m.visibility, m.weather_code
                FROM openmeteo_hourly m
                WHERE m.icao = ? AND m.valid_time >= strftime('%Y-%m-%dT%H:00:00Z', 'now')
                  AND m.valid_time < strftime('%Y-%m-%dT%H:00:00Z', 'now', '+24 hours')
                  AND m.fetched_at = (SELECT MAX(n.fetched_at) FROM openmeteo_hourly n
                      WHERE n.icao = m.icao AND n.valid_time = m.valid_time
                      AND n.fetched_at <= strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
                GROUP BY m.valid_time ORDER BY m.valid_time
            ''', (icao.upper(),))]
    except sqlite3.Error:
        return []


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ('/api/dashboard', '/api/track', '/api/flights', '/api/flight-predictions', '/api/weather'):
            params = parse_qs(parsed.query)
            if parsed.path == '/api/dashboard':
                payload = data()
            elif parsed.path == '/api/flights':
                payload = flights(params.get('airport', [''])[0])
            elif parsed.path == '/api/flight-predictions':
                payload = flight_predictions(params.get('airport', [''])[0])
            elif parsed.path == '/api/weather':
                payload = weather_forecast(params.get('airport', [''])[0])
            else:
                payload = track(params.get('icao24', [''])[0].lower())
            body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            super().do_GET()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    print(f'Dashboard: http://127.0.0.1:{args.port} (database={DB})')
    ThreadingHTTPServer(('127.0.0.1', args.port), Handler).serve_forever()


if __name__ == '__main__':
    main()
