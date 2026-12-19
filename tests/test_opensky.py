import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from flightcollector.config import HttpConfig
from flightcollector.http import HttpClient
from flightcollector.sources import opensky
from flightcollector.sources.opensky import AirportPoint

JFK = AirportPoint("KJFK", 40.6399, -73.7787)
LGA = AirportPoint("KLGA", 40.7772, -73.8726)
ORD = AirportPoint("KORD", 41.9602, -87.9316)


def state(icao24, t, lat, lon, on_ground, alt=None, callsign="TEST1  "):
    # формат state vector OpenSky (extended=1): 18 полей
    return [icao24, callsign, "United States", t, t, lon, lat, alt, on_ground, 80.0, 90.0, 0.0, None, alt, "1234", False, 0, 4]


@pytest.mark.parametrize(
    "bbox, cost",
    [((40, -74, 41, -73), 1), ((40, -80, 45, -70), 2), ((30, -90, 45, -70), 3), ((24, -125, 50, -66), 4)],
)
def test_states_cost(bbox, cost):
    assert opensky.states_cost(*bbox) == cost


def test_nearest_airport_and_bbox():
    assert opensky.haversine_km(JFK.lat, JFK.lon, LGA.lat, LGA.lon) == pytest.approx(17.3, abs=0.5)
    assert opensky.nearest_airport(40.65, -73.78, [JFK, LGA, ORD], 50)[0] == "KJFK"
    assert opensky.nearest_airport(40.77, -73.87, [JFK, LGA, ORD], 50)[0] == "KLGA"
    assert opensky.nearest_airport(35.0, -100.0, [JFK, LGA, ORD], 50) is None
    lamin, lomin, lamax, lomax = opensky.bbox_around([JFK, ORD], 1.5)
    assert lamin < JFK.lat and lamax > ORD.lat and lomin < ORD.lon and lomax > JFK.lon


def test_parse_states_and_load():
    t = 1797678940
    data = {"time": t, "states": [
        state("a1", t, 40.64, -73.78, True),
        state("a2", t, 40.70, -73.70, False, alt=900.0),
        state("a3", t, 40.90, -73.30, False, alt=11000.0),
        state("a4", t, 35.0, -100.0, False, alt=11000.0),
        ["a5", None, "X", None, t, None, None, None, False, None, None, None, None, None, None, False, 0],
    ]}
    snap, rows = opensky.parse_states(data, [JFK, ORD], radius_km=50)
    assert snap == "2026-12-19T11:15:40Z"
    by = {r["icao24"]: r for r in rows}
    assert by["a1"]["near_icao"] == "KJFK" and by["a1"]["on_ground"] == 1 and by["a1"]["category"] == 4
    assert by["a4"]["near_icao"] is None
    assert by["a5"]["category"] is None and by["a5"]["callsign"] is None  # 17 полей, без позиции
    load = {r["icao"]: r for r in opensky.airport_load(snap, rows, ["KJFK", "KORD"], low_alt_m=3000)}
    assert (load["KJFK"]["n_ground"], load["KJFK"]["n_air"], load["KJFK"]["n_air_low"]) == (1, 2, 1)
    assert load["KORD"]["n_ground"] == load["KORD"]["n_air"] == 0


def test_movement_detector():
    det = opensky.MovementDetector(max_gap_s=600)
    t0 = 1797678000
    snap = lambda t, *states: opensky.parse_states({"time": t, "states": list(states)}, [JFK, ORD], 50)[1]

    assert det.update(snap(t0, state("a1", t0, 40.64, -73.78, True), state("b1", t0, 40.80, -73.60, False, alt=600.0))) == []
    ev = det.update(snap(t0 + 90, state("a1", t0 + 90, 40.66, -73.75, False, alt=300.0),
                         state("b1", t0 + 90, 40.64, -73.78, True)))
    got = {(e["icao24"], e["event"], e["icao"]) for e in ev}
    assert got == {("a1", "takeoff", "KJFK"), ("b1", "landing", "KJFK")}
    assert all(e["time_from"] < e["time_to"] for e in ev)
    # долгий разрыв в данных: смену статуса не засчитываем
    assert det.update(snap(t0 + 2000, state("a1", t0 + 2000, 40.64, -73.78, True))) == []


def test_flight_windows_and_parse():
    day0 = int(datetime(2026, 12, 18, tzinfo=UTC).timestamp())
    w = opensky.flight_windows(day0)
    assert len(w) == 12 and w[0] == (day0, day0 + 7200) and w[-1][1] == day0 + 86400
    row = opensky.parse_flight({"icao24": "ab10cb", "firstSeen": 1797620565, "lastSeen": 1797637779,
                                "estDepartureAirport": "KLAX", "estArrivalAirport": "KJFK", "callsign": "AAL238  "}, "x")
    assert row["callsign"] == "AAL238" and row["first_seen"] < row["last_seen"]
    assert opensky.parse_flight({"icao24": "x"}, "x") is None


def _client(handler):
    http = HttpClient(HttpConfig(max_retries=2, backoff_base_s=0, backoff_max_s=0), transport=httpx.MockTransport(handler))
    return http, opensky.OpenSkyClient(http, "id", "secret")


def test_token_cached_refreshed_on_401_and_single_fetch_when_parallel():
    calls = {"token": 0, "api": 0}

    def handler(req):
        if "openid-connect/token" in str(req.url):
            calls["token"] += 1
            return httpx.Response(200, json={"access_token": f"tok{calls['token']}", "expires_in": 1800})
        calls["api"] += 1
        if req.headers["Authorization"] == "Bearer tok1" and calls["api"] > 2:
            return httpx.Response(401)  # токен «протух»
        return httpx.Response(200, json={"time": 1, "states": []}, headers={"X-Rate-Limit-Remaining": "3990"})

    async def go():
        http, client = _client(handler)
        async with http:
            await asyncio.gather(client.states((40, -74, 41, -73)), client.states((40, -74, 41, -73)))
            assert calls["token"] == 1  # параллельные запросы делят один токен
            await client.states((40, -74, 41, -73))  # 401 -> новый токен -> успех
            assert calls["token"] == 2
            assert client.remaining["states"] == 3990

    asyncio.run(go())


def test_rate_limited_and_404():
    def handler(req):
        if "token" in str(req.url):
            return httpx.Response(200, json={"access_token": "t", "expires_in": 1800})
        if "flights" in str(req.url):
            return httpx.Response(404)
        return httpx.Response(429, headers={"X-Rate-Limit-Retry-After-Seconds": "1234"})

    async def go():
        http, client = _client(handler)
        async with http:
            assert await client.flights_all(0, 7200) == []
            with pytest.raises(opensky.RateLimited) as exc:
                await client.states((40, -74, 41, -73))
            assert exc.value.retry_after_s == 1234
            with pytest.raises(ValueError):
                await client.flights_all(0, 7201)

    asyncio.run(go())
