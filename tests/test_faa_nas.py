from pathlib import Path

import pytest

from flightcollector.sources import faa_nas

FIX = Path(__file__).parent / "fixtures"
NOW = "2026-07-14T18:31:00Z"


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1 hour and 5 minutes", 65.0),
        ("2 hours and 1 minute", 121.0),
        ("45 minutes", 45.0),
        ("1 hour", 60.0),
        ("", None),
        ("soon", None),
    ],
)
def test_parse_duration_min(text, expected):
    assert faa_nas.parse_duration_min(text) == expected


def test_parse_update_time():
    assert faa_nas.parse_update_time("Sat Dec 19 11:05:57 2026 GMT") == "2026-12-19T11:05:57Z"


def test_parse_synthetic_delays():
    update_time, events = faa_nas.parse_nas_xml((FIX / "nas_synthetic.xml").read_text(), NOW)
    assert update_time == "2026-07-14T18:30:01Z"
    by_airport = {e["airport_faa"]: e for e in events}
    assert by_airport["EWR"]["category"] == "ground_delay"
    assert by_airport["EWR"]["delay_avg_min"] == 65.0
    assert by_airport["EWR"]["delay_max_min"] == 121.0
    assert by_airport["ORD"]["category"] == "ground_stop"
    assert by_airport["ORD"]["reason"] == "thunderstorms"
    atl = by_airport["ATL"]
    assert atl["category"] == "arr_dep_delay"
    assert (atl["delay_min_min"], atl["delay_max_min"]) == (16.0, 30.0)
    assert '"Arrival_Departure@Type": "Departure"' in atl["details_json"]


def test_parse_real_snapshot():
    update_time, events = faa_nas.parse_nas_xml((FIX / "nas_real.xml").read_text(), NOW)
    assert update_time.endswith("Z")
    assert events, "в снимке ожидаются события"
    assert {e["category"] for e in events} <= {
        "ground_stop", "ground_delay", "arr_dep_delay", "closure", "airspace_flow", "other"}
    assert len({e["event_hash"] for e in events}) == len(events)


def test_empty_snapshot():
    xml = "<AIRPORT_STATUS_INFORMATION><Update_Time>Sat Dec 19 11:05:57 2026 GMT</Update_Time></AIRPORT_STATUS_INFORMATION>"
    assert faa_nas.parse_nas_xml(xml, NOW) == ("2026-12-19T11:05:57Z", [])
