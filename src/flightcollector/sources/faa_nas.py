"""FAA NAS Status (nasstatus.faa.gov): текущие ground stop, ground delay program, задержки и закрытия аэропортов США.

Отдаёт XML. Подтверждённых отмен конкретных рейсов здесь нет: это статус аэропорта/воздушного пространства.
Структура: <Delay_type><Name>…</Name><…_List><элемент>…</элемент></…_List></Delay_type>.
Разбираем обобщённо: каждый элемент списка становится событием, все его поля кладём в details_json.
"""

from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime

from ..http import HttpClient
from ..timeutil import iso

URL = "https://nasstatus.faa.gov/api/airport-status-information"

_CATEGORY_RULES = (
    ("ground stop", "ground_stop"),
    ("ground delay", "ground_delay"),
    ("arrival/departure", "arr_dep_delay"),
    ("closure", "closure"),
    ("airspace flow", "airspace_flow"),
)
_HOURS_RE = re.compile(r"(\d+)\s*hour", re.I)
_MINUTES_RE = re.compile(r"(\d+)\s*minute", re.I)


async def fetch_status_xml(http: HttpClient) -> str:
    resp = await http.get(URL)
    return resp.text


def category_of(delay_type: str) -> str:
    low = delay_type.lower()
    for needle, cat in _CATEGORY_RULES:
        if needle in low:
            return cat
    return "other"


def parse_duration_min(text: str | None) -> float | None:
    """'1 hour and 5 minutes' -> 65.0; '45 minutes' -> 45.0."""
    if not text:
        return None
    h = _HOURS_RE.search(text)
    m = _MINUTES_RE.search(text)
    if not h and not m:
        return None
    return float((int(h.group(1)) if h else 0) * 60 + (int(m.group(1)) if m else 0))


def parse_update_time(text: str | None) -> str | None:
    """'Sat Dec 19 11:05:57 2026 GMT' -> '2026-12-19T11:05:57Z'."""
    if not text:
        return None
    s = text.strip().removesuffix("GMT").removesuffix("UTC").strip()
    return iso(datetime.strptime(s, "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC))


def _flatten(el: ET.Element, prefix: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in el.attrib.items():
        out[f"{prefix}@{k}"] = v
    children = list(el)
    if not children:
        text = (el.text or "").strip()
        if text:
            out[prefix or el.tag] = text
        return out
    seen: dict[str, int] = {}
    for ch in children:
        n = seen.get(ch.tag, 0)
        seen[ch.tag] = n + 1
        key = ch.tag if n == 0 else f"{ch.tag}[{n}]"
        out |= _flatten(ch, f"{prefix}.{key}" if prefix else key)
    return out


def _pick(details: dict[str, str], suffix: str) -> float | None:
    for k, v in details.items():
        if k == suffix or k.endswith("." + suffix):
            return parse_duration_min(v)
    return None


def parse_nas_xml(text: str, fetched_at: str) -> tuple[str, list[dict]]:
    """Возвращает (update_time, события). Если в XML нет Update_Time, берём время сбора."""
    root = ET.fromstring(text)
    update_time = parse_update_time(root.findtext("Update_Time")) or fetched_at
    events: list[dict] = []
    for dt in root.iter("Delay_type"):
        delay_type = (dt.findtext("Name") or "").strip() or "Unknown"
        for lst in dt:
            if lst.tag == "Name":
                continue
            for item in lst:
                details = _flatten(item)
                details["_tag"] = item.tag
                airport = details.get("ARPT") or details.get("CTL_Element")
                details_json = json.dumps(details, ensure_ascii=False, sort_keys=True)
                events.append({
                    "update_time": update_time,
                    "event_hash": hashlib.sha1(f"{delay_type}|{details_json}".encode()).hexdigest()[:16],
                    "category": category_of(delay_type),
                    "delay_type": delay_type,
                    "airport_faa": airport.strip().upper() if airport else None,
                    "icao": None,  # заполняется в collector по справочнику
                    "reason": details.get("Reason"),
                    "delay_min_min": _pick(details, "Min"),
                    "delay_avg_min": _pick(details, "Avg"),
                    "delay_max_min": _pick(details, "Max"),
                    "details_json": details_json,
                    "fetched_at": fetched_at,
                })
    return update_time, events
