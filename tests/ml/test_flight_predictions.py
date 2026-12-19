import sqlite3
import pandas as pd
import pytest
from flightml.score import store_flight_predictions


def test_flight_predictions_keep_routes_separate_and_average_duplicate_observations():
    db = sqlite3.connect(':memory:')
    t = pd.Timestamp('2026-12-19T15:00:00Z')
    common = dict(origin_icao='KJFK', carrier='AA', flight_number=12, T=t,
                  sched_arr_utc=t + pd.Timedelta(hours=2), p_cancel=0.1, weight=0.25)
    q = pd.DataFrame([dict(common, dest_icao='KORD', p=0.2),
                      dict(common, dest_icao='KORD', p=0.4),
                      dict(common, dest_icao='KATL', p=0.6)])
    with db:
        count = store_flight_predictions(db, q, '2026-12-19T12:00:00Z', {'KJFK': 'wind', 'KORD': 'snow'})
    assert count == 2
    rows = db.execute('SELECT dest_icao, disruption_probability, origin_factors, destination_factors, schedule_source FROM flight_predictions ORDER BY dest_icao').fetchall()
    assert rows[0][0] == 'KATL' and rows[0][1] == pytest.approx(0.6)
    assert rows[1][0] == 'KORD' and rows[1][1] == pytest.approx(0.3)
    assert rows[1][2:] == ('wind', 'snow', 'bts_typical')
    db.close()
