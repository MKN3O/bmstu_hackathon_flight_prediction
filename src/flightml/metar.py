"""Парсер METAR/SPECI из сырого текста.

Один и тот же парсер используется для истории (IEM) и для живых данных (AWC rawOb), чтобы признаки
на обучении и в работе считались одинаково. Разбирается основная часть до RMK / трендов
(TEMPO, BECMG, NOSIG); из ремарок берём только точную температуру (группа T).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

HPA_PER_INHG = 33.8639
M_PER_SM = 1609.344

_WIND = re.compile(r"^(?P<dir>\d{3}|VRB)(?P<spd>\d{2,3})(?:G(?P<gst>\d{2,3}))?(?P<unit>KT|MPS|KMH)$")
_WIND_VAR = re.compile(r"^\d{3}V\d{3}$")
_VIS_SM = re.compile(r"^(?P<pm>[PM])?(?:(?P<whole>\d{1,2})|(?P<num>\d)/(?P<den>\d{1,2}))SM$")
_VIS_M = re.compile(r"^(?P<m>\d{4})(?:NDV)?$")
_RVR = re.compile(r"^R\d{2}[LCR]?/")
_WX = re.compile(
    r"^(?P<int>[-+]|VC)?(?P<desc>MI|PR|BC|DR|BL|SH|TS|FZ)?"
    r"(?P<ph>(?:DZ|RA|SN|SG|IC|PL|GR|GS|UP|BR|FG|FU|VA|DU|SA|HZ|PY|PO|SQ|FC|SS|DS)*)$"
)
_CLOUD = re.compile(r"^(?P<cov>FEW|SCT|BKN|OVC)(?P<h>\d{3}|///)(?P<typ>CB|TCU|///)?$")
_VV = re.compile(r"^VV(?P<h>\d{3}|///)$")
_TEMP = re.compile(r"^(?P<t>M?\d{2})/(?P<d>M?\d{2})?$")
_ALT_A = re.compile(r"^A(?P<v>\d{4})$")
_ALT_Q = re.compile(r"^Q(?P<v>\d{4})$")
_T_GROUP = re.compile(r"\bT(?P<ts>[01])(?P<t>\d{3})(?:(?P<ds>[01])(?P<d>\d{3}))?\b")
_STOP = {"RMK", "TEMPO", "BECMG", "NOSIG"}


@dataclass
class Metar:
    station: str | None = None
    report_type: str = "METAR"  # METAR | SPECI
    auto: bool = False
    corrected: bool = False
    wdir_deg: int | None = None
    wdir_vrb: bool = False
    wspd_kt: float | None = None
    wgst_kt: float | None = None
    visib_sm: float | None = None
    wx: list[str] = field(default_factory=list)
    clouds: list[tuple[str, int | None, str | None]] = field(default_factory=list)  # (покрытие, высота ft, CB/TCU)
    vert_vis_ft: int | None = None
    temp_c: float | None = None
    dewp_c: float | None = None
    altim_hpa: float | None = None
    unparsed: list[str] = field(default_factory=list)

    # ---- производные ----

    @property
    def ceiling_ft(self) -> int | None:
        """Нижняя граница облаков: самый низкий слой BKN/OVC или вертикальная видимость."""
        layers = [h for cov, h, _ in self.clouds if cov in ("BKN", "OVC") and h is not None]
        if self.vert_vis_ft is not None:
            layers.append(self.vert_vis_ft)
        return min(layers) if layers else None

    @property
    def flight_category(self) -> str | None:
        """FAA: LIFR (<500 ft или <1 SM), IFR (<1000 или <3), MVFR (<=3000 или <=5), иначе VFR."""
        if self.visib_sm is None and self.ceiling_ft is None and not self.clouds:
            return None
        cig = self.ceiling_ft if self.ceiling_ft is not None else 100_000
        vis = self.visib_sm if self.visib_sm is not None else 99.0
        if cig < 500 or vis < 1:
            return "LIFR"
        if cig < 1000 or vis < 3:
            return "IFR"
        if cig <= 3000 or vis <= 5:
            return "MVFR"
        return "VFR"

    def has(self, *codes: str) -> bool:
        """Есть ли явление в любой группе погоды, например has('TS'), has('FZ'), has('SN')."""
        return any(c in w for w in self.wx for c in codes)

    def features(self) -> dict:
        d = asdict(self)
        d.pop("unparsed")
        clouds = d.pop("clouds")
        d["wx"] = " ".join(self.wx) or None
        heavy = any(w.startswith("+") for w in self.wx)
        d |= {
            "ceiling_ft": self.ceiling_ft,
            "lowest_cloud_ft": min((h for _, h, _ in clouds if h is not None), default=None),
            "cb_tcu": any(t in ("CB", "TCU") for _, _, t in clouds),
            "flight_category": self.flight_category,
            "wx_ts": self.has("TS"),
            "wx_fz": self.has("FZ"),  # FZRA/FZDZ/FZFG: обледенение
            "wx_sn": self.has("SN", "SG"),
            "wx_pl": self.has("PL", "IC", "GS", "GR"),
            "wx_ra": self.has("RA", "DZ"),
            "wx_fg": self.has("FG"),
            "wx_br": self.has("BR", "HZ", "FU"),
            "wx_bl": self.has("BL"),
            "wx_heavy": heavy,
            "wx_sq": self.has("SQ", "FC"),
        }
        return d


def _num(s: str) -> float:
    return -float(s[1:]) if s.startswith("M") else float(s)


def parse(raw: str) -> Metar:
    m = Metar()
    tokens = raw.replace("=", " ").split()
    i = 0
    if tokens and tokens[0] in ("METAR", "SPECI"):
        m.report_type = tokens[0]
        i = 1
    if i < len(tokens) and re.fullmatch(r"[A-Z][A-Z0-9]{3}", tokens[i]):
        m.station = tokens[i]
        i += 1
    if i < len(tokens) and re.fullmatch(r"\d{6}Z", tokens[i]):
        i += 1

    while i < len(tokens):
        t = tokens[i]
        if t in _STOP:
            break
        if t == "AUTO":
            m.auto = True
        elif t in ("COR", "CCA", "CCB"):
            m.corrected = True
        elif w := _WIND.match(t):
            factor = {"KT": 1.0, "MPS": 1.943844, "KMH": 0.539957}[w["unit"]]
            m.wdir_vrb = w["dir"] == "VRB"
            m.wdir_deg = None if m.wdir_vrb else int(w["dir"])
            m.wspd_kt = round(int(w["spd"]) * factor, 1)
            m.wgst_kt = round(int(w["gst"]) * factor, 1) if w["gst"] else None
        elif _WIND_VAR.match(t) or _RVR.match(t):
            pass
        elif t.isdigit() and len(t) == 1 and i + 1 < len(tokens) and (v := _VIS_SM.match(tokens[i + 1])) and v["num"]:
            # видимость «1 1/2SM» записана двумя токенами
            m.visib_sm = int(t) + int(v["num"]) / int(v["den"])
            i += 1
        elif v := _VIS_SM.match(t):
            m.visib_sm = float(v["whole"]) if v["whole"] else int(v["num"]) / int(v["den"])
        elif t == "CAVOK":
            m.visib_sm = 10000 / M_PER_SM
        elif (v := _VIS_M.match(t)) and m.visib_sm is None:
            m.visib_sm = round(int(v["m"]) / M_PER_SM, 3)
        elif t in ("CLR", "SKC", "NSC", "NCD"):
            pass
        elif c := _CLOUD.match(t):
            h = None if c["h"] == "///" else int(c["h"]) * 100
            typ = c["typ"] if c["typ"] in ("CB", "TCU") else None
            m.clouds.append((c["cov"], h, typ))
        elif vv := _VV.match(t):
            m.vert_vis_ft = None if vv["h"] == "///" else int(vv["h"]) * 100
        elif tp := _TEMP.match(t):
            m.temp_c = _num(tp["t"])
            m.dewp_c = _num(tp["d"]) if tp["d"] else None
        elif a := _ALT_A.match(t):
            m.altim_hpa = round(int(a["v"]) / 100 * HPA_PER_INHG, 1)
        elif q := _ALT_Q.match(t):
            m.altim_hpa = float(q["v"])
        elif t not in ("NOSIG",) and (wx := _WX.match(t)) and (wx["ph"] or wx["desc"] in ("TS", "SH")):
            m.wx.append(t)
        else:
            m.unparsed.append(t)
        i += 1

    # точная температура из ремарок: T01000061 -> 10.0 / 6.1
    if "RMK" in tokens and (tg := _T_GROUP.search(raw.split(" RMK ", 1)[-1])):
        m.temp_c = (-1 if tg["ts"] == "1" else 1) * int(tg["t"]) / 10
        if tg["d"]:
            m.dewp_c = (-1 if tg["ds"] == "1" else 1) * int(tg["d"]) / 10
    return m
