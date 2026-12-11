# -*- coding: utf-8 -*-
"""R92 (2026-12-10): 尽量多排景点——夜游/外滩进晚间，景点优先于午晚餐。

生产会话 b9aa6d4c（第 7 天 2026-12-20 上海）取证：
- CP-SAT 装配出口 `materialize_plan` 构造 `UnplacedCandidate` 时丢掉
  `best_visit_time / opening_hours / location / city`，库里的 `bvt=evening`
  游船与外滩落到 unplaced 后变成「无窗无夜标的白天大点」，被 16:00 入场闸挡死；
- 即便补上 `bvt=evening`，legacy 补点探针的 19:00-20:30 晚餐保护带会把
  豫园 17:30 结束后 18:00-20:00 的游船卡死，晚间空档反被 180 分钟娱乐件占满。
"""

from __future__ import annotations

from datetime import time
from pathlib import Path
from types import SimpleNamespace

from app.services.agent.plan import (
    _dinner_placeholder,
    _fill_leftover_with_diverse_sights,
    _probe_visit_slot,
    _with_meal_bands,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    UnplacedCandidate,
    VisitItem,
)
from app.services.itinerary.solver import (
    PoiHours,
    generic_entry_cap,
    sightseeing_day_end_cap,
)
from app.services.trip_solver.assembly.materialize import materialize_plan
from app.services.trip_solver.snapshot import snapshot_from_dict


def _sight(
    name: str,
    *,
    item_id: str = "v1",
    category: str = "attraction",
    start: time | None = None,
    end: time | None = None,
    dur: int = 120,
    bvt: str | None = None,
    hours: str | None = None,
    must: bool = False,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        poi_id=f"p-{item_id}",
        category=category,
        city="上海",
        day=7,
        start_time=start,
        end_time=end,
        duration_minutes=dur,
        best_visit_time=bvt,
        opening_hours=hours,
        must=must,
        location=GeoPoint(lon=121.49, lat=31.23),
    )


def _day7_plan(
    *extra: VisitItem, unplaced: list[UnplacedCandidate] = ()
) -> ItineraryPlan:
    flight = TransferItem(
        item_id="xfer-d7",
        day=7,
        from_city="西安",
        to_city="上海",
        mode="flight",
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
        seq=0,
    )
    morning = _sight(
        "🏨 从酒店出发",
        item_id="hotel-morning-d7",
        category="hotel",
        start=time(6, 0),
        end=time(6, 30),
        dur=30,
    )
    jade = _sight(
        "玉佛禅寺",
        item_id="v-jade",
        start=time(13, 30),
        end=time(15, 0),
        dur=90,
        hours="08:00-17:00",
        must=True,
    )
    yuyuan = _sight(
        "豫园",
        item_id="v-yuyuan",
        category="park",
        start=time(15, 30),
        end=time(17, 30),
        dur=120,
        hours="09:00-21:00",
        must=True,
    )
    night = _sight(
        "🏨 回酒店·夜间休息",
        item_id="hotel-night-d7",
        category="hotel",
        start=time(23, 18),
        end=time(23, 48),
        dur=30,
    )
    items = [morning, flight, jade, yuyuan, *extra, night]
    return ItineraryPlan(
        itinerary_id="it-r92-day7",
        cities=["上海"],
        start_date="2026-12-14",
        days=[DayPlan(day=7, base_city="上海", items=items)],
        unplaced=unplaced,
    )


def _unplaced_bund() -> UnplacedCandidate:
    return UnplacedCandidate(
        name="外滩",
        poi_id="p-bund",
        category="attraction",
        duration_minutes=120,
        city="上海",
        location=GeoPoint(lon=121.49, lat=31.24),
        best_visit_time="evening",
        opening_hours="周一至周日 00:00-24:00",
        reason="day_capacity_conflict",
    )


def _unplaced_cruise() -> UnplacedCandidate:
    return UnplacedCandidate(
        name="黄浦江游览（东方明珠码头）",
        poi_id="p-cruise",
        category="theme_park",
        duration_minutes=120,
        city="上海",
        location=GeoPoint(lon=121.50, lat=31.24),
        best_visit_time="evening",
        reason="day_capacity_conflict",
    )


# --- 1. 排程层开放形态豁免与 CP-SAT / 出站闸同口径 -------------------------


def test_open_form_all_day_window_exempt_at_scheduling_layer():
    allday = PoiHours(poi_id="p-bund", opens=time(0, 0), closes=time(23, 59))
    assert generic_entry_cap(_sight("外滩", dur=120), allday) is None
    # 无营业窗只对街区语义行豁免；普通景点缺营业窗仍吃 16:00 大点闸
    street = _sight("武康路", category="citywalk", dur=120)
    assert generic_entry_cap(street, None) is None
    plain_unknown = _sight("某普通景点", category="attraction", dur=120)
    assert generic_entry_cap(plain_unknown, None) == 16 * 60


# --- 2. SITES > DINNER：夜场件不被 19:00-20:30 软餐带卡死 -------------------


def test_dinner_band_yields_to_evening_sights_and_night_cruises():
    yuyuan = _sight(
        "豫园",
        item_id="v-yuyuan",
        category="park",
        start=time(15, 30),
        end=time(17, 30),
        dur=120,
    )
    walls = [(15 * 60 + 30, 17 * 60 + 30, yuyuan)]
    cruise = _sight(
        "黄浦江游览（东方明珠码头）",
        dur=120,
        bvt="evening",
    )
    plain_start = _probe_visit_slot(cruise, walls, [], {}, 21 * 60 + 30, floor=390)
    assert plain_start == 17 * 60 + 30  # 同城夹具零车程，最早 17:30
    # 旧保护带把 18:00-20:00 判死；R92 对夜属性件只保留午餐带
    assert (
        _probe_visit_slot(
            cruise,
            _with_meal_bands(walls, 120, cruise),
            [],
            {},
            21 * 60 + 30,
            floor=390,
        )
        == 17 * 60 + 30
    )
    # 无夜属性的普通大点仍不许横跨 19:00-20:30 晚餐保护带
    ordinary = _sight("普通室内馆", dur=120)
    assert (
        _probe_visit_slot(
            ordinary,
            _with_meal_bands(walls, 120, ordinary),
            [],
            {},
            21 * 60 + 30,
            floor=17 * 60 + 30,
        )
        is None
    )


def test_probe_respects_sightseeing_latest_start_gate():
    plain = _sight("普通馆", dur=150, hours="08:00-22:00", start=None)
    # 19:00 起 150 分钟 = 21:30 收尾，越过 21:00 观光日终闸 → 不可落位
    assert (
        _probe_visit_slot(
            plain,
            [],
            [],
            {"p-v1": PoiHours(poi_id="p-v1", opens=time(8, 0), closes=time(22, 0))},
            21 * 60 + 30,
            floor=19 * 60,
        )
        is None
    )
    cruise = _sight("黄浦江游览", dur=150, bvt="evening")
    assert sightseeing_day_end_cap(cruise) is None


# --- 3. 第 7 天收尾补点全链：游船/外滩进晚间，晚餐让位并诚实披露 ------------


def test_day7_leftover_fill_arranges_evening_sight_over_dinner():
    dinner = _dinner_placeholder(
        _day7_plan().days[0], (time(19, 0), time(20, 30)), city="上海"
    )
    dinner.start_time = time(19, 0)
    dinner.end_time = time(20, 30)
    plan = _day7_plan(dinner, unplaced=[_unplaced_cruise(), _unplaced_bund()])

    notes = _fill_leftover_with_diverse_sights(plan, reopen_days={7})

    placed_evening = [
        i
        for i in plan.days[0].items
        if isinstance(i, VisitItem)
        and i.category != "hotel"
        and i.start_time is not None
        and i.start_time >= time(17, 30)
        and i.name in {"外滩", "黄浦江游览（东方明珠码头）"}
    ]
    assert placed_evening, notes
    first = placed_evening[0]
    assert first.start_time == time(18, 0)
    end_min = first.end_time.hour * 60 + first.end_time.minute
    assert end_min <= 21 * 60
    assert all(u.name != first.name for u in plan.unplaced)
    assert any("按类型多样性补了" in n for n in notes)
    # 晚餐占位若放不下，必须显式披露「游览途中就地解决」，不得静默丢卡
    if not any(getattr(i, "category", "") == "food" for i in plan.days[0].items):
        assert any("游览途中就地解决" in n for n in plan.assumptions)


def test_sessionless_show_filter_does_not_drop_night_cruise():
    night_boat = UnplacedCandidate(
        name="黄浦江夜游",
        poi_id="p-nb",
        category="show",
        duration_minutes=120,
        city="上海",
        location=GeoPoint(lon=121.50, lat=31.24),
        opening_hours="日游11:00-17:45，夜游18:00-21:00",
        reason="cap",
    )
    plan = _day7_plan(unplaced=[night_boat])
    _fill_leftover_with_diverse_sights(plan, reopen_days={7})
    assert any(
        getattr(i, "name", None) == "黄浦江夜游" and i.start_time is not None
        for i in plan.days[0].items
    )


# --- 4. CP-SAT 装配出口：unplaced 保留夜间语义/坐标/城市 --------------------


def test_materialize_unplaced_preserves_evening_metadata():
    raw = {
        "schema_version": 2,
        "request": {
            "days": 1,
            "cities": ["上海"],
            "start_date": None,
            "musts": [],
            "pins": [],
        },
        "candidates": [
            {
                "cid": "c-bund",
                "rid": "r-bund",
                "kind": "requested",
                "name": "外滩",
                "poi_id": "p-bund",
                "category": "attraction",
                "city": "上海",
                "lon": 121.49,
                "lat": 31.24,
                "opening_hours": "周一至周日 00:00-24:00",
                "best_visit_time": "evening",
                "suggested_duration_min": 120,
            }
        ],
        "access_profiles": [],
        "travel": [],
        "weather": [],
        "source": "synthetic-r92",
    }
    snap = snapshot_from_dict(raw)
    sol = SimpleNamespace(
        items=[],
        access_legs=[],
        meal_anchors=[],
        unplaced=[{"rid": "r-bund", "name": "外滩", "reason": "day_capacity_conflict"}],
    )
    plan = materialize_plan(sol, snap)
    assert len(plan.unplaced) == 1
    u = plan.unplaced[0]
    assert u.best_visit_time == "evening"
    assert u.opening_hours == "周一至周日 00:00-24:00"
    assert u.city == "上海"
    assert u.location is not None and abs(u.location.lon - 121.49) < 1e-6
    assert u.must is True  # R59b：必去来源件不被当普通 filler 回魂


def test_no_smoke_prefix_gates_in_r92_changes():
    app_dir = Path(__file__).resolve().parents[1] / "app"
    for rel in (
        "services/agent/plan.py",
        "services/itinerary/solver.py",
        "services/trip_solver/assembly/materialize.py",
    ):
        text = (app_dir / rel).read_text(encoding="utf-8")
        assert "smoke-" not in text
