import json
from pathlib import Path

import pytest

from flightcollector.sources import awc

FIX = Path(__file__).parent / "fixtures"
NOW = "2026-12-19T11:15:00Z"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("10+", 10.0),
        ("6+", 6.0),
        (6, 6.0),
        (0.25, 0.25),
        ("1/2", 0.5),
        ("1 1/2", 1.5),
        ("P6SM", 6.0),
        ("M1/4", 0.25),
        (None, None),
        ("", None),
        ("garbage", None),
    ],
)
def test_parse_visib(raw, expected):
    assert awc.parse_visib(raw) == expected


def test_parse_wdir():
    assert awc.parse_wdir(320) == (320, 0)
    assert awc.parse_wdir("VRB") == (None, 1)
    assert awc.parse_wdir(None) == (None, 0)


def test_parse_metar_real_payload():
    items = json.loads((FIX / "awc_metar.json").read_text())
    rows = {r["icao"]: r for r in awc.parse_many(items, awc.parse_metar, NOW)}
    mia = rows["KMIA"]
    assert mia["obs_time"].endswith("Z")
    assert mia["wspd_kt"] == 12 and mia["wgst_kt"] == 20
    assert mia["visib_sm"] == 6.0
    assert mia["wx_string"] == "BR"
    assert mia["flt_cat"] == "IFR"
    assert json.loads(mia["payload_json"])["icaoId"] == "KMIA"
    assert rows["KBOS"]["visib_sm"] == 10.0 and rows["KBOS"]["visib_raw"] == "10+"


def test_parse_metar_skips_incomplete():
    assert awc.parse_metar({"icaoId": "KJFK"}, NOW) is None


def test_parse_taf_real_payload():
    items = json.loads((FIX / "awc_taf.json").read_text())
    taf, periods = awc.parse_taf(items[0], NOW)
    assert taf["icao"] == "KJFK" and taf["raw_text"].startswith("TAF KJFK")
    assert taf["valid_from"] < taf["valid_to"]
    assert len(periods) == len(items[0]["fcsts"]) > 0
    assert [p["idx"] for p in periods] == list(range(len(periods)))
    assert all(p["taf_hash"] == taf["taf_hash"] for p in periods)
    assert periods[1]["change"] == "FM"
