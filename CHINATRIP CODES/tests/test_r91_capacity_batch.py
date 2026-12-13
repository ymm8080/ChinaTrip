# -*- coding: utf-8 -*-
"""R91：容量超出时先算完整删除集合，再一次性删除/重排。"""

from __future__ import annotations

from datetime import time

from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem
from app.services.trip_solver.assembly.materialize import (
    _plan_capacity_removals,
    enforce_travel_gaps,
    materialize_plan,
)
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    Solution,
    SolutionItem,
    TripRequest,
)


def _site(
    item_id: str,
    name: str,
    *,
    start: time,
    end: time,
    rank: int | None,
    must: bool = False,
    cat: str = "park",
    pinned: bool = False,
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        city="北京",
        day=1,
        category=cat,
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
        site_rank=rank,
        must=must,
        pinned=pinned,
    )


def _plan(items: list[VisitItem]) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-r91-capacity",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
    )


def test_capacity_removal_set_is_planned_before_real_deletion():
    a = _site("v1", "高优", start=time(9, 0), end=time(13, 0), rank=0)
    b = _site("v2", "次优", start=time(13, 0), end=time(17, 0), rank=40)
    c = _site("v3", "低优", start=time(17, 0), end=time(21, 1), rank=45)
    d = _site("v4", "最低", start=time(21, 0), end=time(22, 32), rank=50)
    day = _plan([a, b, c, d]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30)

    # 预计算带完整集合：删 v4 后剩余卡顺延 1 分钟即收口，故只需删 v4；
    # 关键是集合在真实删除前一次算好，而不是边删边重排。
    assert [v.item_id for v in victims] == ["v4"]
    assert all(v in day.items for v in victims)

    plan = _plan([a, b, c, d])
    notes = enforce_travel_gaps(plan)
    names = [i.name for dd in plan.days for i in dd.items]
    assert "最低" not in names
    assert "低优" in names
    assert {u.name for u in plan.unplaced} >= {"最低"}
    assert any("容量超出" in n for n in notes)


def test_must_removed_by_capacity_is_user_visible():
    a = _site("v1", "必去甲", start=time(9, 0), end=time(13, 0), rank=0, must=True)
    b = _site("v2", "必去乙", start=time(13, 0), end=time(17, 0), rank=30, must=True)
    c = _site("v3", "必去丙", start=time(17, 0), end=time(22, 30), rank=50, must=True)
    plan = _plan([a, b, c])

    notes = enforce_travel_gaps(plan)

    names = [i.name for dd in plan.days for i in dd.items]
    assert "必去丙" not in names
    assert "必去丙" in plan.unarranged_musts
    assert any(
        u.name == "必去丙" and u.reason != "capacity" and "冲突" in u.reason
        for u in plan.unplaced
    )
    assert any("容量超出" in n and "必去丙" in n for n in notes)


def test_capacity_removal_spares_the_landmark_even_when_overflow_is_unfixable():
    """名录本体（site_rank 0，兵马俑）永不作容量牺牲品。

    it-21181bbed06d 西安盘：溢出由钉死的晚场卡造成，删兵马俑根本救不回
    末日，却把整盘唯一未保护的观光件（本体）当容量弃子删掉。本体不进池，
    无合法牺牲品就返回空集，让下游按原口径诚实披露。
    """
    bing = _site(
        "v-bing", "秦始皇帝陵博物院", start=time(9, 0), end=time(13, 0), rank=0
    )
    lunch = _site(
        "food-lunch", "午餐", start=time(13, 0), end=time(14, 0), rank=None, cat="food"
    )
    dinner = _site(
        "food-dinner", "晚餐", start=time(19, 0), end=time(20, 0), rank=None, cat="food"
    )
    # 钉住的晚场卡不可挪，溢出 30 分钟与兵马俑无关
    late = _site(
        "v-pinned", "夜游", start=time(20, 0), end=time(22, 0), rank=40, pinned=True
    )
    day = _plan([bing, lunch, dinner, late]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30)

    assert "v-bing" not in [v.item_id for v in victims]
    assert victims == []


def test_capacity_removal_drops_the_must_before_the_landmark():
    """名录本体压过必去：溢出时删必去、留兵马俑（不能「谁先到谁先删」）。"""
    bing = _site(
        "v-bing", "秦始皇帝陵博物院", start=time(14, 0), end=time(18, 0), rank=0
    )
    must = _site(
        "v-must", "必去景点", start=time(18, 0), end=time(22, 0), rank=40, must=True
    )
    day = _plan([bing, must]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30)

    assert [v.item_id for v in victims] == ["v-must"]
    assert "v-bing" not in [v.item_id for v in victims]

    plan = _plan([bing, must])
    enforce_travel_gaps(plan)
    names = [i.name for dd in plan.days for i in dd.items]
    assert "秦始皇帝陵博物院" in names
    assert "必去景点" not in names
    assert any(
        u.name == "必去景点" and u.reason != "capacity" and "冲突" in u.reason
        for u in plan.unplaced
    )


def test_materialize_carries_site_rank_so_the_landmark_is_recognised():
    """引擎物化的卡必须带名录秩——否则本体保护对真实计划全盲。

    it-21181bbed06d 的根因：候选（live._row_site_rank）有 site_rank=0，
    materialize_plan 只搬 tier，卡上 site_rank 恒 None → 容量排序按「无秩
    50」先删兵马俑，_is_landmark 也判 False。本用例锁死「候选秩随卡」。
    """
    cand = CandidateItem(
        cid="c-bing",
        name="秦始皇帝陵博物院",
        poi_id="p-bing",
        kind="requested",
        rid="r-bing",
        category="sight",
        site_rank=0,
        suggested_duration_min=240,
        city="西安",
    )
    snapshot = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("西安",),
            start_date="2026-12-14",
            musts=(
                RequestedItem(rid="r-bing", name="秦始皇帝陵博物院", poi_id="p-bing"),
            ),
        ),
        candidates=(cand,),
    )
    solution = Solution(
        status="OPTIMAL",
        items=[SolutionItem(cid="c-bing", day=1, start_min=9 * 60, end_min=13 * 60)],
    )

    plan = materialize_plan(solution, snapshot)

    card = next(
        i for d in plan.days for i in d.items if getattr(i, "poi_id", None) == "p-bing"
    )
    assert isinstance(card, VisitItem)
    assert card.tier is None
    assert card.site_rank == 0


def test_manual_order_overrides_site_rank_for_capacity_victims():
    """2026-12-13 用户令：装配容量让位也不许按 site_rank 插队。

    手排 [甲,乙,丙]，site_rank 故意反序（甲 50 最该被旧口径先删）。
    溢出只需删一张晚卡 → 必须删行尾的丙，甲乙保留。
    """
    a = _site("v1", "甲", start=time(9, 0), end=time(13, 0), rank=50, must=True)
    b = _site("v2", "乙", start=time(13, 0), end=time(17, 0), rank=40, must=True)
    c = _site("v3", "丙", start=time(17, 0), end=time(22, 30), rank=30, must=True)
    day = _plan([a, b, c]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30, ["甲", "乙", "丙"])

    assert [v.item_id for v in victims] == ["v3"]

    plan = _plan([a, b, c])
    enforce_travel_gaps(plan, ["甲", "乙", "丙"])
    names = [i.name for dd in plan.days for i in dd.items]
    assert "甲" in names and "乙" in names and "丙" not in names
    assert any(u.name == "丙" and "冲突" in u.reason for u in plan.unplaced)


def test_unlisted_filler_yields_before_listed_wish():
    """未点名填充排第一档：先于已点名心愿被删，哪怕心愿 site_rank 更差。"""
    a = _site("v-a", "必去甲", start=time(9, 0), end=time(13, 0), rank=20, must=True)
    w = _site("v-w", "心愿乙", start=time(13, 0), end=time(18, 0), rank=50, must=False)
    f = _site("v-f", "填充丙", start=time(18, 0), end=time(22, 30), rank=20, must=False)
    day = _plan([a, w, f]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30, ["必去甲", "心愿乙"])

    assert [v.item_id for v in victims] == ["v-f"]


def test_unlisted_must_yields_after_listed_wish():
    """未点名但卡面 must 的点排最后一档：已点名心愿先删它后删。"""
    w = _site("v-w", "心愿甲", start=time(9, 0), end=time(13, 0), rank=50, must=False)
    um = _site(
        "v-um", "必去乙", start=time(13, 0), end=time(22, 30), rank=50, must=True
    )
    day = _plan([w, um]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30, ["心愿甲"])

    assert [v.item_id for v in victims] == ["v-w", "v-um"]


def test_manual_order_outranks_landmark_protection():
    """2026-12-13 用户确认：手排序压过名录本体保护。

    本体手排在必去之后时，本体先进牺牲池（行尾先删）；本体手排在
    首位时仍靠手排位置被保（不是靠本体身份绝对保护）。
    """
    must = _site(
        "v-must",
        "必去甲",
        start=time(18, 0),
        end=time(22, 0),
        rank=40,
        must=True,
    )
    bing = _site(
        "v-bing",
        "秦始皇帝陵博物院",
        start=time(14, 0),
        end=time(18, 0),
        rank=0,
    )
    day = _plan([bing, must]).days[0]

    victims = _plan_capacity_removals(day, 21 * 60 + 30, ["必去甲", "秦始皇帝陵博物院"])

    assert [v.item_id for v in victims] == ["v-bing", "v-must"]

    day_first = _plan([bing, must]).days[0]
    victims_first = _plan_capacity_removals(
        day_first, 21 * 60 + 30, ["秦始皇帝陵博物院", "必去甲"]
    )
    assert [v.item_id for v in victims_first] == ["v-must"]


def test_capacity_clears_wish_tier_before_must_go():
    """先清心愿档（2026-12-13 用户令）：容量溢出时心愿行先于真必去被删，
    哪怕心愿在手排序里更靠前；档内再按行序倒序（丙行尾先删）。"""
    wish = _site(
        "v-wish",
        "心愿乙",
        start=time(9, 0),
        end=time(13, 0),
        rank=50,
        must=False,
    )
    must_a = _site(
        "v-musta",
        "必去甲",
        start=time(13, 0),
        end=time(17, 0),
        rank=20,
        must=True,
    )
    must_c = _site(
        "v-mustc",
        "必去丙",
        start=time(17, 0),
        end=time(22, 30),
        rank=20,
        must=True,
    )
    day = _plan([wish, must_a, must_c]).days[0]

    victims = _plan_capacity_removals(
        day,
        21 * 60 + 30,
        ["心愿乙", "必去甲", "必去丙"],
        ["心愿乙"],
    )

    assert [v.item_id for v in victims] == ["v-wish", "v-mustc"]
