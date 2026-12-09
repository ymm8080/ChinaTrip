# -*- coding: utf-8 -*-
"""航班时刻种子库（2026-12-07 用户拍板）：换季日算术 / 快照读取 / 装配 / 兜底.

全部用例零真实网络：换季日只做日期算术，快照用 tmp_path，实时源用
httpx.MockTransport 假传输层。
"""

import asyncio
import json
from datetime import date

import httpx

from app.config import Settings
from app.services.flight_seed import (
    SeedFlightService,
    last_sunday,
    load_seed,
    next_refresh_date,
    season_window,
)
from app.services.flights import MockFlightService
from app.services.flights_variflight import (
    VariFlightFlightService,
    build_flight_service,
)

_SEED_META = {
    "season": "2026-2027 winter",
    "valid_from": "2026-10-25",
    "valid_until": "2027-03-28",
    "generated_at": "2026-12-07T00:00:00+00:00",
    "source": "test",
}


def _write_seed(tmp_path, routes: dict, **meta):
    payload = {**_SEED_META, **meta, "routes": routes}
    p = tmp_path / "flight_seed.json"
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _search(svc, frm="北京", to="西安", day="2026-12-10"):
    return asyncio.run(svc.search(frm, to, day))


# --- 换季日算术 ---------------------------------------------------------------


def test_last_sunday_matches_iata_boundaries():
    assert last_sunday(2026, 10) == date(2026, 10, 25)
    assert last_sunday(2027, 3) == date(2027, 3, 28)
    assert last_sunday(2024, 3) == date(2024, 3, 31)  # 复活节同日，确为周日
    for year in (2024, 2025, 2026, 2027, 2028):
        for month in (3, 10):
            assert last_sunday(year, month).weekday() == 6


def test_season_window_switches_on_boundary_days():
    before = season_window(date(2026, 10, 24))
    assert before.label == "2026 summer"
    assert before.valid_until == date(2026, 10, 25)

    on_winter = season_window(date(2026, 10, 25))
    assert on_winter.label == "2026-2027 winter"
    assert on_winter.valid_until == date(2027, 3, 28)

    on_summer = season_window(date(2027, 3, 28))
    assert on_summer.label == "2027 summer"
    assert on_summer.valid_from == date(2027, 3, 28)


def test_next_refresh_date_is_next_boundary():
    assert next_refresh_date(date(2026, 12, 7)) == date(2027, 3, 28)
    assert next_refresh_date(date(2027, 3, 28)) == date(2027, 10, 31)
    assert next_refresh_date(date(2027, 3, 27)) == date(2027, 3, 28)


# --- 快照读取 ---------------------------------------------------------------


def test_load_seed_missing_file_is_none(tmp_path):
    assert load_seed(tmp_path / "nope.json") is None


def test_load_seed_empty_routes_is_none(tmp_path):
    assert load_seed(_write_seed(tmp_path, {})) is None


def test_load_seed_parses_rows_and_derives_duration(tmp_path):
    path = _write_seed(
        tmp_path,
        {
            "BJS|SIA": [
                {"flight_no": "MU2116", "dep": "07:45", "arr": "09:55"},
                {"flight_no": "CZ3907", "dep": "23:30", "arr": "01:40"},
                {"flight_no": "", "dep": "09:00", "arr": "12:00"},  # 缺班号丢弃
                {"flight_no": "XX1", "dep": "25:00", "arr": "26:00"},  # 非法时刻
                "garbage",
            ]
        },
    )
    seed = load_seed(path)
    assert seed is not None
    assert seed.route_count == 1
    assert seed.flight_count == 2
    got = [(o.flight_no, o.duration_minutes) for o in seed.options("BJS", "SIA")]
    assert got == [("MU2116", 130), ("CZ3907", 130)]  # 跨零点按 +1440 推


# --- 种子服务 ---------------------------------------------------------------


def test_seed_service_returns_real_schedule(tmp_path):
    path = _write_seed(
        tmp_path,
        {
            "BJS|SIA": [
                {
                    "flight_no": "MU2116",
                    "dep": "07:45",
                    "arr": "09:55",
                    "duration_minutes": 130,
                }
            ]
        },
    )
    svc = SeedFlightService(load_seed(path))
    out = _search(svc, frm="北京市", to="西安")  # 市尾归一
    assert [(o.flight_no, o.dep_time.hour, o.duration_minutes) for o in out] == [
        ("MU2116", 7, 130)
    ]


def test_seed_service_never_invents_flights(tmp_path):
    path = _write_seed(
        tmp_path,
        {"BJS|SIA": [{"flight_no": "MU2116", "dep": "07:45", "arr": "09:55"}]},
    )
    svc = SeedFlightService(load_seed(path))
    assert _search(svc, frm="北京", to="上海") == []  # 快照无此航线
    assert _search(svc, frm="北京", to="苏州") == []  # 无民航机场
    assert _search(svc, frm="北京", to="北京") == []


# --- 装配闸门 ---------------------------------------------------------------


def test_build_without_key_prefers_seed(tmp_path):
    path = _write_seed(
        tmp_path,
        {
            "BJS|SIA": [
                {"flight_no": "CA1203", "dep": "13:20", "arr": "15:25"}
            ]
        },
    )
    svc = build_flight_service(
        Settings(flight_api_key="", flight_seed_path=str(path))
    )
    assert isinstance(svc, SeedFlightService)
    assert [o.flight_no for o in _search(svc)] == ["CA1203"]


def test_build_without_key_and_without_seed_is_mock(tmp_path):
    svc = build_flight_service(
        Settings(flight_api_key="", flight_seed_path=str(tmp_path / "missing.json"))
    )
    assert isinstance(svc, MockFlightService)
    assert not isinstance(svc, SeedFlightService)


# --- 实时源失败 → 种子兜底 ---------------------------------------------------


def test_live_failure_falls_back_to_seed(tmp_path):
    path = _write_seed(
        tmp_path,
        {
            "BJS|SIA": [
                {"flight_no": "MU2116", "dep": "07:45", "arr": "09:55"}
            ]
        },
    )
    seed_svc = SeedFlightService(load_seed(path))
    svc = VariFlightFlightService(
        "k",
        transport=httpx.MockTransport(lambda *_: httpx.Response(502)),
        fallback=seed_svc,
    )
    assert [o.flight_no for o in _search(svc)] == ["MU2116"]


def test_live_empty_result_falls_back_to_seed(tmp_path):
    path = _write_seed(
        tmp_path,
        {
            "BJS|SIA": [
                {"flight_no": "HU7137", "dep": "18:10", "arr": "20:20"}
            ]
        },
    )
    seed_svc = SeedFlightService(load_seed(path))
    svc = VariFlightFlightService(
        "k",
        transport=httpx.MockTransport(
            lambda *_: httpx.Response(200, json={"flights": []})
        ),
        fallback=seed_svc,
    )
    assert [o.flight_no for o in _search(svc)] == ["HU7137"]


def test_live_failure_without_fallback_still_empty():
    svc = VariFlightFlightService(
        "k", transport=httpx.MockTransport(lambda *_: httpx.Response(500))
    )
    assert _search(svc) == []


def test_build_with_key_wires_seed_as_fallback(tmp_path):
    path = _write_seed(
        tmp_path,
        {"BJS|SIA": [{"flight_no": "MU2116", "dep": "07:45", "arr": "09:55"}]},
    )
    svc = build_flight_service(
        Settings(flight_api_key=" k123 ", flight_seed_path=str(path))
    )
    assert isinstance(svc, VariFlightFlightService)
    assert svc._api_key == "k123"
    assert isinstance(svc._fallback, SeedFlightService)
