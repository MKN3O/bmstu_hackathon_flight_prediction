"""NOAA Aviation Weather Center Data API (aviationweather.gov/api/data): METAR, TAF, справочник аэропортов.

Ключ не нужен. AWC уже декодирует сводки в JSON; здесь мы нормализуем поля и сохраняем исходный JSON
целиком (payload_json), чтобы при необходимости перепарсить сырой текст своим парсером.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from ..http import HttpClient
from ..timeutil import from_epoch, iso, parse_iso

BASE_URL = "https://aviationweather.gov/api/data"
CHUNK = 50  # аэропортов на один запрос

_FRACTION_RE = re.compile(r"^(?:(\d+)\s+)?(\d+)/(\d+)$")


def _chunks(items: list[str], n: int) -> Iterator[list[str]]:
    for i in range(0, len(items), n):
        yield items[i : i + n]


def _dumps(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _num(v: Any) -> float | None:
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def parse_visib(v: Any) -> float | None:
    """Видимость AWC в статутных милях: 10, '10+', '6+', '1/2', '1 1/2', 'P6SM', 'M1/4'. '10+' -> 10.0."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().upper().removesuffix("SM").removesuffix("+").lstrip("PM").strip()
    if not s:
        return None
    if m := _FRACTION_RE.match(s):
        whole = int(m.group(1) or 0)
        return whole + int(m.group(2)) / int(m.group(3))
    return _num(s)


def parse_wdir(v: Any) -> tuple[int | None, int]:
    """Направление ветра -> (градусы | None, флаг переменного ветра)."""
    if v is None:
        return None, 0
    if isinstance(v, str) and v.strip().upper() == "VRB":
        return None, 1
    d = _num(v)
    return (int(d) if d is not None else None), 0


async def _get_json(http: HttpClient, endpoint: str, params: dict[str, Any]) -> list[dict]:
    resp = await http.get(f"{BASE_URL}/{endpoint}", params=params)
    if resp.status_code == 204 or not resp.content.strip():
        return []
    data = resp.json()
    return data if isinstance(data, list) else [data]


# ---------- METAR ----------

async def fetch_metars(http: HttpClient, icaos: list[str], hours: float = 2) -> list[dict]:
    out: list[dict] = []
    for chunk in _chunks(icaos, CHUNK):
        out += await _get_json(http, "metar", {"ids": ",".join(chunk), "format": "json", "hours": hours})
    return out


def parse_metar(item: dict, fetched_at: str) -> dict | None:
    icao = item.get("icaoId")
    obs = from_epoch(item.get("obsTime"))
    raw = item.get("rawOb")
    if not icao or obs is None or not raw:
        return None
    wdir, vrb = parse_wdir(item.get("wdir"))
    return {
        "icao": icao,
        "obs_time": iso(obs),
        "raw_text": raw,
        "metar_type": item.get("metarType"),
        "report_time": iso(parse_iso(item.get("reportTime"))),
        "receipt_time": iso(parse_iso(item.get("receiptTime"))),
        "temp_c": _num(item.get("temp")),
        "dewp_c": _num(item.get("dewp")),
        "wdir_deg": wdir,
        "wdir_vrb": vrb,
        "wspd_kt": _num(item.get("wspd")),
        "wgst_kt": _num(item.get("wgst")),
        "visib_sm": parse_visib(item.get("visib")),
        "visib_raw": None if item.get("visib") is None else str(item.get("visib")),
        "altim_hpa": _num(item.get("altim")),
        "slp_hpa": _num(item.get("slp")),
        "wx_string": item.get("wxString"),
        "cover": item.get("cover"),
        "clouds_json": _dumps(item.get("clouds")),
        "flt_cat": item.get("fltCat"),
        "payload_json": _dumps(item),
        "fetched_at": fetched_at,
    }


# ---------- TAF ----------

async def fetch_tafs(http: HttpClient, icaos: list[str]) -> list[dict]:
    out: list[dict] = []
    for chunk in _chunks(icaos, CHUNK):
        out += await _get_json(http, "taf", {"ids": ",".join(chunk), "format": "json"})
    return out


def parse_taf(item: dict, fetched_at: str) -> tuple[dict, list[dict]] | None:
    icao = item.get("icaoId")
    issue = parse_iso(item.get("issueTime"))
    raw = item.get("rawTAF")
    if not icao or issue is None or not raw:
        return None
    taf_hash = hashlib.sha1(raw.encode()).hexdigest()[:16]
    key = {"icao": icao, "issue_time": iso(issue), "taf_hash": taf_hash}
    taf = key | {
        "raw_text": raw,
        "bulletin_time": iso(parse_iso(item.get("bulletinTime"))),
        "valid_from": iso(from_epoch(item.get("validTimeFrom"))),
        "valid_to": iso(from_epoch(item.get("validTimeTo"))),
        "remarks": (item.get("remarks") or "").strip() or None,
        "payload_json": _dumps(item),
        "fetched_at": fetched_at,
    }
    periods = []
    for idx, f in enumerate(item.get("fcsts") or []):
        wdir, vrb = parse_wdir(f.get("wdir"))
        prob = _num(f.get("probability"))
        periods.append(key | {
            "idx": idx,
            "time_from": iso(from_epoch(f.get("timeFrom"))),
            "time_to": iso(from_epoch(f.get("timeTo"))),
            "time_bec": iso(from_epoch(f.get("timeBec"))),
            "change": f.get("fcstChange"),
            "probability": int(prob) if prob is not None else None,
            "wdir_deg": wdir,
            "wdir_vrb": vrb,
            "wspd_kt": _num(f.get("wspd")),
            "wgst_kt": _num(f.get("wgst")),
            "visib_sm": parse_visib(f.get("visib")),
            "visib_raw": None if f.get("visib") is None else str(f.get("visib")),
            "vert_vis_ft": _num(f.get("vertVis")),
            "wx_string": f.get("wxString"),
            "clouds_json": _dumps(f.get("clouds")),
        })
    return taf, periods


# ---------- Справочник аэропортов ----------

async def fetch_airports(http: HttpClient, icaos: list[str]) -> list[dict]:
    out: list[dict] = []
    for chunk in _chunks(icaos, CHUNK):
        out += await _get_json(http, "airport", {"ids": ",".join(chunk), "format": "json"})
    return out


def parse_airport(item: dict, fetched_at: str) -> dict | None:
    icao = item.get("icaoId")
    if not icao:
        return None
    return {
        "icao": icao,
        "iata": item.get("iataId") or None,
        "faa": item.get("faaId") or None,
        "name": (item.get("name") or "").strip() or None,
        "state": item.get("state"),
        "country": item.get("country"),
        "lat": _num(item.get("lat")),
        "lon": _num(item.get("lon")),
        "elev_ft": _num(item.get("elev")),
        "magdec": item.get("magdec"),
        "runways_json": _dumps(item.get("runways")),
        "updated_at": fetched_at,
    }


def parse_many(items: Iterable[dict], parser, fetched_at: str) -> list:
    return [r for r in (parser(i, fetched_at) for i in items) if r is not None]
