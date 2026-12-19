import sqlite3
import pytest
from flightcollector.storage import Storage


def test_flight_score_schema_and_history():
    storage = Storage(':memory:')
    try:
        storage.insert('flight_score', [
            {'icao': 'KJFK', 'scored_at': '2026-12-19T12:00:00Z', 'score': 0.7, 'details': None},
            {'icao': 'KJFK', 'scored_at': '2026-12-19T13:00:00Z', 'score': 0.9, 'details': 'wind'},
        ])
        assert storage.counts()['flight_score'] == 2
        for timestamp, score in [('2026-12-19 12:00:00', 0.5), ('2026-02-30T12:00:00Z', 0.5), ('2026-12-19T14:00:00Z', 1.1)]:
            with pytest.raises(sqlite3.IntegrityError):
                storage.conn.execute('INSERT INTO flight_score (icao, scored_at, score) VALUES (?, ?, ?)', ('KJFK', timestamp, score))
    finally:
        storage.close()
