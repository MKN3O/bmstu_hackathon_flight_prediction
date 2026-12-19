import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from flightcollector.config import HttpConfig, load_config
from flightcollector.http import FetchError, HttpClient
from flightcollector.sources import awc, open_meteo
from flightcollector.storage import Storage

FIX = Path(__file__).parent / "fixtures"
NOW = "2026-12-19T11:15:00Z"


def test_metar_insert_is_idempotent():
    db = Storage(":memory:")
    rows = awc.parse_many(json.loads((FIX / "awc_metar.json").read_text()), awc.parse_metar, NOW)
    assert db.insert("metar", rows) == len(rows)
    assert db.insert("metar", rows) == 0
    assert db.counts()["metar"] == len(rows)


def test_open_meteo_same_slot_replaces_new_slot_appends():
    db = Storage(":memory:")
    data = {"hourly": {"time": ["2026-12-19T12:00"], "temperature_2m": [1.0], "visibility": [9000.0]}}
    fetched = datetime(2026, 12, 19, 11, 10, tzinfo=UTC)
    rows = open_meteo.parse_hourly("KJFK", data, fetched, "2026-12-19T11:00:00Z")
    assert rows[0]["lead_hours"] == pytest.approx(0.833, abs=1e-3)
    assert rows[0]["cape"] is None
    db.insert("openmeteo_hourly", rows, on_conflict="replace")
    data["hourly"]["temperature_2m"] = [2.0]
    db.insert("openmeteo_hourly", open_meteo.parse_hourly("KJFK", data, fetched, "2026-12-19T11:00:00Z"), "replace")
    db.insert("openmeteo_hourly", open_meteo.parse_hourly("KJFK", data, fetched, "2026-12-19T12:00:00Z"), "replace")
    got = db.conn.execute("SELECT fetch_slot, temperature_2m FROM openmeteo_hourly ORDER BY fetch_slot").fetchall()
    assert [tuple(r) for r in got] == [("2026-12-19T11:00:00Z", 2.0), ("2026-12-19T12:00:00Z", 2.0)]


def _client(handler) -> HttpClient:
    cfg = HttpConfig(max_retries=3, backoff_base_s=0, backoff_max_s=0)
    return HttpClient(cfg, transport=httpx.MockTransport(handler))


def test_http_retries_then_succeeds():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503) if len(calls) < 3 else httpx.Response(200, json={"ok": True})

    async def go():
        async with _client(handler) as http:
            return await http.get("https://example.test/x")

    assert asyncio.run(go()).json() == {"ok": True}
    assert len(calls) == 3


def test_http_no_retry_on_404_and_gives_up_on_persistent_500():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(404 if request.url.path == "/missing" else 500)

    async def go(path):
        async with _client(handler) as http:
            await http.get(f"https://example.test{path}")

    with pytest.raises(FetchError, match="HTTP 404"):
        asyncio.run(go("/missing"))
    assert calls.count("/missing") == 1
    with pytest.raises(FetchError, match="4 попыток"):
        asyncio.run(go("/broken"))
    assert calls.count("/broken") == 4


def test_config_env_overrides(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "airports: [KJFK]\nstorage: {sqlite_path: db/x.db}\n"
        "http: {user_agent: '${UA_TEST:-default-ua}'}\njobs: {metar: {interval_s: 60, lookback_hours: 2}}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FLIGHT_AIRPORTS", "kord, KATL")
    monkeypatch.delenv("FLIGHT_DB_PATH", raising=False)
    cfg = load_config(cfg_file)
    assert cfg.airports == ["KATL", "KORD"]
    assert cfg.sqlite_path == tmp_path / "db" / "x.db"
    assert cfg.http.user_agent == "default-ua"
    assert cfg.job("metar").interval_s == 60 and cfg.job("metar").options == {"lookback_hours": 2}

    monkeypatch.setenv("FLIGHT_AIRPORTS", "KJFK,BAD")
    with pytest.raises(ValueError, match="ICAO"):
        load_config(cfg_file)
