# -*- coding: utf-8 -*-
"""地理不变式（聚族→定天→日内）2026-11-16：去重/簇日/族亲和/晨卡下限。

去重/簇日/族亲和/晨卡下限的地理不变式测试。
2026-12-05：交付前日内地理排序自愈（交付前地理自愈闸），
用户顺序权威（keep/both/order_locked）豁免口径。
"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

from app.services.agent.plan import (
    _apply_geo_invariants,
    _dedupe_visit_keepers,
    _fill_leftover_with_diverse_sights,
    _geo_sequence_plan,
    _user_order_locked,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    UnplacedCandidate,
    VisitItem,
)


def _v(item_id, name, lon, lat, *, day=1, cat="sight", start=None, pinned=False):
    return VisitItem(
        item_id=item_id,
        name=name,
        city="上海",
        day=day,
        category=cat,
        duration_minutes=90,
        location=GeoPoint(lon=lon, lat=lat),
        start_time=start,
        end_time=time(start.hour + 1, start.minute) if start else None,
        pinned=pinned,
    )


def _morning(day=1, start=time(10, 30)):
    return VisitItem(
        item_id=f"hotel-morning-d{day}",
        name="出发",
        city="上海",
        day=day,
        category="hotel",
        duration_minutes=0,
        start_time=start,
        end_time=start,
    )


def _plan(items, days=2):
    return ItineraryPlan(
        itinerary_id="t",
        cities=["上海"],
        days=[
            DayPlan(day=n, base_city="上海", items=[i for i in items if i.day == n])
            for n in range(1, days + 1)
        ],
    )


def _day_names(plan, day):
    return [i.name for i in plan.days[day - 1].items if isinstance(i, VisitItem)]


def test_dedupe_keeps_the_twin_with_coordinates():
    """同站孪生：无坐标的钉住卡不得压过有坐标的真身（朱家角案）。"""
    no_loc = VisitItem(
        item_id="a",
        name="朱家角镇",
        city="上海",
        day=2,
        category="sight",
        duration_minutes=180,
        pinned=True,
    )
    good = _v("b", "朱家角古镇", 121.05, 31.114, day=2)
    keepers, dropped = _dedupe_visit_keepers([no_loc, good])
    assert len(keepers) == 1
    assert keepers[0].name == "朱家角古镇"
    assert keepers[0].location is not None
    assert dropped == ["朱家角镇"]


def test_geo_invariant_evicts_far_item_from_cluster_day():
    """陆家嘴簇日塞进 40km 外的件：不变式必须把它清出该日。"""
    a = _v("a", "上海中心大厦", 121.505, 31.235, day=1, start=time(9, 0))
    b = _v("b", "黄浦江游览（东方明珠码头）", 121.500, 31.240, day=1, start=time(11, 0))
    far = _v("c", "朱家角大清邮局", 121.065, 31.111, day=1, start=time(14, 0))
    plan = _plan([a, b, far])
    _apply_geo_invariants(plan)
    assert "朱家角大清邮局" not in _day_names(plan, 1)


def test_pinned_only_card_moves_and_lands_after_departure_card():
    """非必去钉住件可被聚族挪走，且挪后不得早于当天晨卡（上海 D2 案）。"""
    morning = _morning(day=2, start=time(10, 30))
    a = _v("a", "上海博物馆", 121.475, 31.230, day=2, start=time(9, 0))
    b = _v("b", "豫园", 121.492, 31.227, day=2, start=time(13, 0))
    c = _v("c", "外滩", 121.490, 31.240, day=2, start=time(17, 0))
    far = _v("d", "朱家角镇", 121.046, 31.103, day=2, start=time(15, 0), pinned=True)
    plan = _plan([morning, a, b, c, far])
    _apply_geo_invariants(plan, relax_pins=True)
    assert "朱家角镇" not in _day_names(plan, 2)
    moved = [
        i for d in plan.days for i in d.items if getattr(i, "name", "") == "朱家角镇"
    ]
    assert moved
    if moved[0].start_time is not None:
        assert moved[0].start_time >= time(8, 30)


def test_fill_keeps_new_card_inside_the_days_cluster():
    """补点族亲和：当天已有陆家嘴件，40km 外的候选不得补进来。"""
    a = _v("a", "上海中心大厦", 121.505, 31.235, day=1, start=time(9, 0))
    plan = _plan([a], days=1)
    bench = [
        UnplacedCandidate(
            name="朱家角大清邮局",
            category="sight",
            duration_minutes=60,
            location=GeoPoint(lon=121.065, lat=31.111),
            city="上海",
            poi_id="far",
        )
    ]
    assert _fill_leftover_with_diverse_sights(plan, bench=bench) == []


def test_fill_skips_same_place_core_duplicate():
    """同地内核：已有「朱家角镇」，不再补「朱家角古镇」。"""
    a = _v("a", "朱家角镇", 121.046, 31.103, day=1, start=time(9, 0))
    plan = _plan([a])
    bench = [
        UnplacedCandidate(
            name="朱家角古镇",
            category="sight",
            duration_minutes=180,
            location=GeoPoint(lon=121.050, lat=31.114),
            city="上海",
            poi_id="dup",
        )
    ]
    assert _fill_leftover_with_diverse_sights(plan, bench=bench) == []


# --- 2026-12-05 用户「同日游玩顺序要跟地理就近」：交付前日内地理排序自愈 -------


def _d9_items() -> list[object]:
    """上海南京东路案（2026-12-05 实录）：酒店 → 豫园 → 武康 → 南京东 → 新天地
    → 酒店夜，用户要「南京东路挨着酒店/晚饭锚」。
    """
    return [
        VisitItem(
            item_id="hotel-morning-d9",
            name="Hotel Morning",
            city="上海",
            day=9,
            category="hotel",
            duration_minutes=30,
            start_time=time(8, 30),
            end_time=time(9, 0),
            anchor_location=GeoPoint(lon=121.4737, lat=31.2304),
            soft_pin=True,
        ),
        VisitItem(
            item_id="v25",
            name="Yu Garden",
            city="上海",
            day=9,
            category="park",
            duration_minutes=120,
            must=True,
            best_visit_time="afternoon",
            start_time=time(9, 30),
            end_time=time(11, 30),
            location=GeoPoint(lon=121.4913, lat=31.2271),
        ),
        VisitItem(
            item_id="v26",
            name="Wukong Road",
            city="上海",
            day=9,
            category="attraction",
            duration_minutes=90,
            must=True,
            best_visit_time="any",
            start_time=time(12, 9),
            end_time=time(13, 39),
            location=GeoPoint(lon=121.451, lat=31.2117),
        ),
        VisitItem(
            item_id="v27",
            name="Nanjing Road Pedestrian Street",
            city="上海",
            day=9,
            category="attraction",
            duration_minutes=90,
            must=True,
            best_visit_time="any",
            start_time=time(14, 18),
            end_time=time(15, 48),
            location=GeoPoint(lon=121.4823, lat=31.2367),
        ),
        VisitItem(
            item_id="v28",
            name="Xintiandi",
            city="上海",
            day=9,
            category="historic",
            duration_minutes=75,
            must=True,
            best_visit_time="any",
            start_time=time(16, 21),
            end_time=time(17, 36),
            location=GeoPoint(lon=121.4806, lat=31.2238),
        ),
        VisitItem(
            item_id="hotel-night-d9",
            name="Hotel Night",
            city="上海",
            day=9,
            category="hotel",
            duration_minutes=12,
            start_time=time(21, 18),
            end_time=time(21, 30),
            soft_pin=True,
        ),
    ]


def _d9_plan() -> ItineraryPlan:
    items = _d9_items()
    return ItineraryPlan(
        itinerary_id="it-fc76fdeb4b1c",
        cities=["上海"],
        days=[DayPlan(day=9, base_city="上海", items=items)],
    )


def test_geo_sequence_orders_sights_near_hotel_chain():
    """交付边界日内地理排序：同日游玩顺序跟地理就近，南京东路挨着酒店晨锚。"""
    plan = _d9_plan()
    _geo_sequence_plan(plan)
    names = [
        i.name
        for i in plan.days[0].items
        if isinstance(i, VisitItem) and str(i.category or "") not in ("food", "hotel")
    ]
    assert names, "日内重排后至少留下一条观光件"
    # 南京东路应当位于链的最前方（挨着酒店晨锚）
    assert names[0] == "Nanjing Road Pedestrian Street", (
        f"首位应是南京东路步行街，实际是 {names[0]}"
    )


def test_geo_sequence_is_idempotent():
    """幂等：重跑同一天零改动，不得再排回非地理序。"""
    plan = _d9_plan()
    _geo_sequence_plan(plan)
    first = [
        (i.item_id, str(i.start_time) if i.start_time else None)
        for i in plan.days[0].items
        if isinstance(i, VisitItem)
    ]
    notes = _geo_sequence_plan(plan)
    second = [
        (i.item_id, str(i.start_time) if i.start_time else None)
        for i in plan.days[0].items
        if isinstance(i, VisitItem)
    ]
    assert first == second
    assert notes == []


def test_geo_sequence_respects_user_order_lock():
    """用户手排落锚（拖拽/改时进场锁）豁免交付前地理自愈。"""
    assert _user_order_locked(SimpleNamespace(order_locked=True))
    assert _user_order_locked(
        SimpleNamespace(order_locked=False, sequence_choice="keep")
    )
    assert not _user_order_locked(
        SimpleNamespace(order_locked=False, sequence_choice=None)
    )


# --- 2026-12-13 it-f27133c838ff Day8 上海案：软时段锚不再当段界 ----


def _sh_day8_plan() -> ItineraryPlan:
    """上海 Day8 实录点位（it-f27133c838ff）：博物馆（人民广场西岸）→
    科技馆（浦东）→ 外滩（西岸，evening）→ 黄浦江游览（东方明珠码头，
    夜游信号）旧序跨江折返三度；整段地理最优合法序为
    博物馆→科技馆→游船→外滩（只多换一对晚锚的相对序）。"""

    def _hotel(item_id: str, name: str, s: time, e: time) -> VisitItem:
        return VisitItem(
            item_id=item_id,
            name=name,
            city="上海",
            day=8,
            category="hotel",
            duration_minutes=30,
            start_time=s,
            end_time=e,
            anchor_location=GeoPoint(lon=121.4737, lat=31.2304),
            soft_pin=True,
        )

    def _sight(
        item_id: str,
        name: str,
        lon: float,
        lat: float,
        dur: int,
        s: time,
        e: time,
        *,
        bvt: str | None = None,
        hours: str | None = None,
    ) -> VisitItem:
        return VisitItem(
            item_id=item_id,
            name=name,
            poi_id=f"poi-{item_id}",
            city="上海",
            day=8,
            category="attraction",
            duration_minutes=dur,
            must=True,
            best_visit_time=bvt,
            opening_hours=hours,
            start_time=s,
            end_time=e,
            location=GeoPoint(lon=lon, lat=lat),
        )

    items: list[object] = [
        _hotel("hotel-morning-d8", "从酒店出发", time(8, 30), time(9, 0)),
        _sight(
            "v-museum",
            "上海博物馆",
            121.4756,
            31.2283,
            180,
            time(9, 30),
            time(12, 30),
            bvt="any",
            hours="09:00-17:00",
        ),
        _sight(
            "v-scitech",
            "上海科技馆",
            121.5414,
            31.2181,
            256,
            time(13, 0),
            time(17, 16),
            bvt="any",
            hours="09:00-17:00",
        ),
        _sight(
            "v-bund",
            "外滩",
            121.4903,
            31.2398,
            60,
            time(17, 46),
            time(18, 46),
            bvt="evening",
            hours="周一至周日 00:00-24:00",
        ),
        _sight(
            "v-cruise",
            "黄浦江游览（东方明珠码头）",
            121.5080,
            31.2443,
            74,
            time(19, 16),
            time(20, 30),
            bvt="evening",
        ),
        _hotel("hotel-night-d8", "回酒店", time(21, 0), time(21, 30)),
    ]
    return ItineraryPlan(
        itinerary_id="it-f27133c838ff",
        cities=["上海"],
        days=[DayPlan(day=8, base_city="上海", items=items)],
    )


def test_geo_sequence_softanchors_join_pool_day8():
    """软锚（外滩 evening / 黄浦江游览夜游信号）进池整段重排：只换晚锚
    相对序省一次跨江；两晚锚落时仍 ≥17:00 且仍在科技馆闭馆窗内之前。"""
    plan = _sh_day8_plan()
    _geo_sequence_plan(plan)
    sights = [
        i.name
        for i in plan.days[0].items
        if isinstance(i, VisitItem) and str(i.category or "") not in ("food", "hotel")
    ]
    assert sights == [
        "上海博物馆",
        "上海科技馆",
        "黄浦江游览（东方明珠码头）",
        "外滩",
    ], f"Day8 应整段地理重排为 博物馆→科技馆→游船→外滩，实际 {sights}"
    starts = {
        i.name: i.start_time for i in plan.days[0].items if isinstance(i, VisitItem)
    }
    # 夜窗守住：游船/外滩开场不早于 evening 窗下限 17:00
    assert starts["外滩"] >= time(17, 0)
    assert starts["黄浦江游览（东方明珠码头）"] >= time(17, 0)
    # 科技馆整段仍在 09:00-17:00 营业窗内（开场 ≤ 入场闸，收口 ≤ 闭馆）
    sci = next(
        i
        for i in plan.days[0].items
        if isinstance(i, VisitItem) and i.name == "上海科技馆"
    )
    assert sci.end_time <= time(17, 0)
    # 全日时刻单调不重叠
    mins = [
        i.start_time.hour * 60 + i.start_time.minute
        for i in plan.days[0].items
        if isinstance(i, VisitItem) and i.start_time is not None
    ]
    assert mins == sorted(mins)


def test_geo_sequence_softanchor_pool_idempotent():
    """整段重排后重跑零改动（已是地理最优序不再翻转）。"""
    plan = _sh_day8_plan()
    _geo_sequence_plan(plan)
    first = [
        (i.item_id, str(i.start_time) if i.start_time else None)
        for i in plan.days[0].items
        if isinstance(i, VisitItem)
    ]
    notes = _geo_sequence_plan(plan)
    second = [
        (i.item_id, str(i.start_time) if i.start_time else None)
        for i in plan.days[0].items
        if isinstance(i, VisitItem)
    ]
    assert first == second
    assert notes == []
