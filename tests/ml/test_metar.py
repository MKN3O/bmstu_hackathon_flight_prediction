import pytest

from flightml.metar import parse


def test_basic_us_metar():
    m = parse("METAR KJFK 191051Z 32007KT 10SM SCT200 BKN250 02/M06 A3005 RMK AO2 SLP174 T00221056 $")
    assert m.station == "KJFK" and m.report_type == "METAR"
    assert (m.wdir_deg, m.wspd_kt, m.wgst_kt) == (320, 7, None)
    assert m.visib_sm == 10
    assert m.clouds == [("SCT", 20000, None), ("BKN", 25000, None)]
    assert m.ceiling_ft == 25000 and m.flight_category == "VFR"
    assert (m.temp_c, m.dewp_c) == (2.2, -5.6)  # из группы T в ремарках
    assert m.altim_hpa == pytest.approx(1017.6, abs=0.15)  # 30.05 inHg; AWC округляет до 1017.7
    assert m.unparsed == []


def test_thunderstorm_gusts_cb():
    m = parse("KJFK 010232Z 10017G26KT 7SM TSRA SCT033CB SCT055 OVC070 10/08 A2957 RMK AO2 PK WND 10029/0219")
    assert (m.wspd_kt, m.wgst_kt) == (17, 26)
    f = m.features()
    assert f["wx_ts"] and f["wx_ra"] and f["cb_tcu"] and not f["wx_sn"]
    assert f["ceiling_ft"] == 7000 and f["lowest_cloud_ft"] == 3300


def test_low_visibility_freezing_and_vv():
    m = parse("SPECI KORD 150455Z AUTO 03012G20KT 1 1/2SM -FZRA BR VV004 M01/M02 A2990 RMK AO2")
    assert m.report_type == "SPECI" and m.auto
    assert m.visib_sm == 1.5
    assert m.vert_vis_ft == 400 and m.ceiling_ft == 400
    assert m.flight_category == "LIFR"
    f = m.features()
    assert f["wx_fz"] and f["wx_ra"] and f["wx_br"] and not f["wx_heavy"]


@pytest.mark.parametrize(
    "vis, expected",
    [("1/4SM", 0.25), ("M1/4SM", 0.25), ("P6SM", 6.0), ("3SM", 3.0), ("2 1/2SM", 2.5), ("9999", 6.213), ("0800", 0.497)],
)
def test_visibility_variants(vis, expected):
    assert parse(f"KXXX 010000Z 00000KT {vis} CLR 10/05 A3000").visib_sm == pytest.approx(expected, abs=1e-3)


def test_vrb_calm_heavy_snow_and_categories():
    m = parse("KDEN 010000Z VRB03KT 1/2SM +SN FG OVC003 M05/M06 A2980")
    assert m.wdir_vrb and m.wdir_deg is None and m.wspd_kt == 3
    f = m.features()
    assert f["wx_sn"] and f["wx_heavy"] and f["wx_fg"] and f["flight_category"] == "LIFR"
    assert parse("KXXX 010000Z 00000KT 4SM BR BKN020 10/09 A3000").flight_category == "MVFR"
    assert parse("KXXX 010000Z 00000KT 2SM BR BKN020 10/09 A3000").flight_category == "IFR"


def test_international_metar_stops_at_trend():
    m = parse("UUEE 191030Z 24005MPS 9999 -SN BKN012 M03/M05 Q1012 R06L/290050 TEMPO 1200 SHSN")
    assert m.wspd_kt == pytest.approx(9.7, abs=0.1)
    assert m.visib_sm == pytest.approx(6.213, abs=1e-3)
    assert m.altim_hpa == 1012
    assert m.wx == ["-SN"]  # SHSN из TEMPO не попал в текущую погоду


def test_missing_groups_dont_crash():
    m = parse("KXXX 010000Z AUTO ///// //// // ////// M05/ A3000 RMK AO2 PWINO")
    assert m.temp_c == -5 and m.dewp_c is None and m.wspd_kt is None
