# -*- coding: utf-8 -*-
"""R92 regression: geo-invariant move/drop leaves orphan shuttle cards + untimed moves.

Production case it-7f0a52bb129c (session 6fc8bb7c58874de9b877dea774732ea6):
Day 1 Beijing had 慕田峪长城 removed by cluster-purity/geo invariants, but its
engine-materialized access-out-v1 (09:00-10:38) and access-return-v1 (14:38-16:16)
shuttle cards stayed behind as orphans, making Day 1 an empty shuttle round-trip.
Meanwhile 钟鼓楼 was reunited onto Day 1 with start_time=None because non-relax
_apply_geo_invariants (called by refresh_legs) never re-sequenced untimed visits.
"""

from __future__ import annotations

from datetime import time
from pathlib import Path

from app.services.agent.plan import _apply_geo_invariants
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem

AGENT_PLAN = (
    Path(__file__).resolve().parents[1] / "app" / "services" / "agent" / "plan.py"
)
API_PLAN = Path(__file__).resolve().parents[1] / "app" / "api" / "plan.py"


def _visit(
    item_id: str,
    name: str,
    lon: float,
    lat: float,
    *,
    day: int = 1,
    start: time | None = time(9, 0),
    minutes: int = 90,
    category: str = "attraction",
    must: bool = False,
) -> VisitItem:
    end = (
        time(start.hour + (start.minute + minutes) // 60, (start.minute + minutes) % 60)
        if start is not None
        else None
    )
    return VisitItem(
        item_id=item_id,
        name=name,
        city="北京",
        day=day,
        category=category,
        duration_minutes=minutes,
        start_time=start,
        end_time=end,
        location=GeoPoint(lon=lon, lat=lat),
        must=must,
    )


def _hotel_morning(day: int) -> VisitItem:
    return VisitItem(
        item_id=f"hotel-morning-d{day}",
        name="🏨 从酒店出发",
        city="北京",
        day=day,
        category="hotel",
        duration_minutes=0,
        start_time=time(8, 0),
        end_time=time(8, 0),
        soft_pin=True,
    )


def _by_id(plan: ItineraryPlan, item_id: str):
    return next(
        (i for d in plan.days for i in d.items if (i.item_id or "") == item_id),
        None,
    )


def test_purity_drop_sweeps_orphan_shuttle_cards_on_day1():
    """慕田峪被簇日纯度移出后，Day1 的 access-out/access-return 不得空跑残留。"""
    # Day1 主片区 = 什刹海（钟鼓楼 + 南锣鼓巷 ≤2km 成簇），慕田峪远在 65km 外；
    # Day2 主片区 = 南城天坛/颐和园（非到达日亦满 4 件且无慕田峪簇伴）→ 无日可收。
    d1_items = [
        _hotel_morning(1),
        _visit(
            "access-out-v1",
            "🚌 去程 · 前门大街北口 → 班车约98分",
            116.40,
            39.90,
            day=1,
            start=time(9, 0),
            minutes=98,
        ),
        _visit(
            "v1",
            "慕田峪长城",
            116.560,
            40.430,
            day=1,
            start=time(10, 38),
            minutes=240,
            must=True,
        ),
        _visit(
            "access-return-v1",
            "回城",
            116.40,
            39.90,
            day=1,
            start=time(14, 38),
            minutes=98,
        ),
        _visit("v2", "钟鼓楼", 116.397, 39.940, day=1, start=time(16, 27), minutes=90),
        _visit("v3", "南锣鼓巷", 116.403, 39.937, day=1, start=time(18, 0), minutes=90),
    ]
    d2_items = [
        _hotel_morning(2),
        _visit("v4", "天坛", 116.412, 39.883, day=2, start=time(9, 0), minutes=120),
        _visit("v5", "颐和园", 116.274, 39.998, day=2, start=time(13, 0), minutes=150),
        _visit(
            "v6", "天安门广场", 116.397, 39.909, day=2, start=time(16, 0), minutes=60
        ),
        _visit(
            "v7", "八达岭长城", 116.017, 40.359, day=2, start=time(17, 0), minutes=60
        ),
    ]
    plan = ItineraryPlan(
        itinerary_id="it-test-r92-purity",
        cities=["北京"],
        days=[
            DayPlan(day=1, base_city="北京", items=d1_items),
            DayPlan(day=2, base_city="北京", items=d2_items),
        ],
    )

    notes = _apply_geo_invariants(plan)

    ids = [i.item_id for i in plan.days[0].items]
    assert "v1" not in [i.item_id for d in plan.days for i in d.items]
    assert "access-out-v1" not in ids, "宿主移出后去程班车卡必须级联清掉"
    assert "access-return-v1" not in ids, "宿主移出后回城班车卡必须级联清掉"
    assert "v2" in ids and "v3" in ids
    assert any("慕田峪长城" in n for n in notes)


def test_reunite_tight_kin_non_relax_resequences_moved_visit_time():
    """非 relax 调用（refresh_legs）归位钟鼓楼到 Day1 后，必须补排时刻，不留 None。"""
    d1_items = [
        _hotel_morning(1),
        _visit("v2", "南锣鼓巷", 116.403, 39.937, day=1, start=time(10, 0), minutes=90),
    ]
    d2_items = [
        _hotel_morning(2),
        _visit("v3", "天坛", 116.412, 39.883, day=2, start=time(9, 0), minutes=120),
        _visit("v8", "钟鼓楼", 116.397, 39.940, day=2, start=time(14, 0), minutes=90),
    ]
    plan = ItineraryPlan(
        itinerary_id="it-test-r92-reunite",
        cities=["北京"],
        days=[
            DayPlan(day=1, base_city="北京", items=d1_items),
            DayPlan(day=2, base_city="北京", items=d2_items),
        ],
    )

    _apply_geo_invariants(plan, relax_pins=False)

    moved = _by_id(plan, "v8")
    assert moved is not None and moved.day == 1
    assert moved.start_time is not None, "归位清时刻后非 relax 路径也必须重排出时刻"
    assert moved.end_time is not None


def test_moved_remote_visit_render_cards_do_not_stay_on_old_day():
    """远郊预约接驳景点被归位/挪日后，旧日的 access 卡必须清掉（不跨天漂移）。"""
    d1_items = [
        _hotel_morning(1),
        _visit(
            "access-out-v9",
            "🚌 去程 · 专线",
            116.40,
            39.90,
            day=1,
            start=time(8, 30),
            minutes=98,
        ),
        _visit(
            "v9", "八达岭长城", 116.017, 40.359, day=1, start=time(10, 8), minutes=180
        ),
        _visit(
            "access-return-v9",
            "回城",
            116.40,
            39.90,
            day=1,
            start=time(14, 0),
            minutes=98,
        ),
        _visit("v2", "钟鼓楼", 116.397, 39.940, day=1, start=time(16, 27), minutes=90),
        _visit("v3", "南锣鼓巷", 116.403, 39.937, day=1, start=time(18, 0), minutes=90),
    ]
    d2_items = [
        _hotel_morning(2),
        _visit("v10", "潭柘寺", 116.024, 39.902, day=2, start=time(9, 30), minutes=120),
    ]
    plan = ItineraryPlan(
        itinerary_id="it-test-r92-moved",
        cities=["北京"],
        days=[
            DayPlan(day=1, base_city="北京", items=d1_items),
            DayPlan(day=2, base_city="北京", items=d2_items),
        ],
    )

    _apply_geo_invariants(plan, relax_pins=True)

    d1_ids = [i.item_id for i in plan.days[0].items]
    assert "v9" not in d1_ids
    assert "access-out-v9" not in d1_ids
    assert "access-return-v9" not in d1_ids


def test_clean_same_day_render_cards_survive_and_idempotent():
    """宿主与卡同天健在：零误删；二次跑地理不变式零改动。"""
    d1_items = [
        _hotel_morning(1),
        _visit(
            "access-out-v9",
            "🚌 去程 · 专线",
            116.40,
            39.90,
            day=1,
            start=time(8, 30),
            minutes=98,
        ),
        _visit(
            "v9", "八达岭长城", 116.017, 40.359, day=1, start=time(10, 8), minutes=180
        ),
        _visit(
            "access-return-v9",
            "回城",
            116.40,
            39.90,
            day=1,
            start=time(14, 0),
            minutes=98,
        ),
    ]
    plan = ItineraryPlan(
        itinerary_id="it-test-r92-clean",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=d1_items)],
    )

    first_notes = _apply_geo_invariants(plan)
    snap = plan.model_dump()
    second_notes = _apply_geo_invariants(plan)
    assert plan.model_dump() == snap
    assert second_notes == []
    assert _by_id(plan, "access-out-v9") is not None
    assert _by_id(plan, "access-return-v9") is not None
    assert first_notes == []


def test_fast_turn_output_branch_sweeps_orphan_render_cards():
    """消息主端点 fast-turn（alternatives=False）旁路同样必须过孤儿卡扫闸。"""
    src = API_PLAN.read_text(encoding="utf-8")
    fast_turn_expr = "_with_gap_bridges(_strip_untimed_items(session.plan))"
    assert "_sweep_orphan_render_cards(session.plan)" in src, (
        "fast-turn 出站旁路未过 _sweep_orphan_render_cards，脏本体仍会直达前端"
    )
    assert fast_turn_expr not in src


def test_fallback_cursor_snaps_to_opening_hours_after_orphan_sweep():
    """清掉幽灵班车后，07:45 晨卡 + 09:30 开门的钟鼓楼吸附到 09:30 落位。"""
    from app.services.agent.plan import _fallback_sequence_times
    from app.services.itinerary.pipeline import drop_orphan_render_cards

    items = [
        _hotel_morning(1),
        _visit(
            "access-out-v1",
            "🚌 去程",
            116.40,
            39.90,
            day=1,
            start=time(9, 0),
            minutes=98,
        ),
        _visit("v8", "钟鼓楼", 116.397, 39.940, day=1, start=None, minutes=90),
        _visit(
            "meal-dinner-1",
            "晚饭",
            116.39,
            39.93,
            day=1,
            start=time(18, 27),
            minutes=45,
            category="food",
        ),
    ]
    items[1].synthetic = True
    items[3].opening_hours = "10:00-21:00"
    items[2].poi_id = "ct_北京_60"
    items[
        2
    ].opening_hours = (
        "3月26日至10月25日 09:30-17:30开放；10月26日至12月31日 09:30-16:30开放"
    )
    items[0].anchor_location = GeoPoint(lon=116.4074, lat=39.9042)
    plan = ItineraryPlan(
        itinerary_id="it-test-r92-hours-snap",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=items)],
    )
    drop_orphan_render_cards(plan)
    _fallback_sequence_times(plan)
    moved = _by_id(plan, "v8")
    assert moved.start_time is not None and moved.start_time >= time(9, 30)
