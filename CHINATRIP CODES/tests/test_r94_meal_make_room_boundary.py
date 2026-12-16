# -*- coding: utf-8 -*-
"""R94 餐卡让位硬边界（2026-12-05 it-9c877062459e Day5 铁律1 实锤）。

盘面：西安第5天已有 14:00-15:30 的晚饭卡，钟楼 12:23-13:53、午饭卡缺失。
读闸 heal_arrival_light → _ensure_meal_cards 补午饭卡时，_make_room_for_meal
把钟楼顺延到 13:00-14:30 给午饭腾位，但让位链排除占位餐卡，看不见晚饭卡，
于是造出「钟楼 13:00-14:30 与 晚饭 14:00-15:30 重叠」的铁律1 error。

口径：补一张餐卡时，被顺延的观光件不得压进同日任何一张已排餐卡的窗口；
压窗则整条让位失败，_place_meal_card 另择槽位（午卡退到 11:30，钟楼顺到
12:30-14:00），绝不靠造重叠换卡。
"""

from datetime import time

from app.services.agent.plan import _ensure_meal_cards
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import validate_plan


def _item(
    iid: str,
    name: str,
    cat: str,
    start: time,
    dur: int,
    *,
    loc: GeoPoint | None = None,
    must: bool = False,
    best_visit_time: str | None = None,
) -> VisitItem:
    m = start.hour * 60 + start.minute
    return VisitItem(
        item_id=iid,
        name=name,
        city="西安",
        day=5,
        category=cat,
        location=loc,
        start_time=start,
        end_time=time((m + dur) // 60 % 24, (m + dur) % 60),
        duration_minutes=dur,
        must=must,
        best_visit_time=best_visit_time,
    )


def _plan() -> ItineraryPlan:
    terracotta = GeoPoint(lon=109.28197811147041, lat=34.38624601555811)
    bell = GeoPoint(lon=108.94708852376608, lat=34.25936478014531)
    items = [
        _item(
            "v17", "秦始皇兵马俑博物馆", "attraction", time(10, 0), 90, loc=terracotta
        ),
        _item("v18", "西安钟楼", "attraction", time(12, 23), 90, loc=bell, must=True),
        _item("meal-dinner-5", "晚饭", "food", time(14, 0), 90),
    ]
    return ItineraryPlan(
        itinerary_id="it-9c877062459e",
        cities=["西安"],
        days=[DayPlan(day=5, base_city="西安", items=items)],
    )


def _r1_errors(plan: ItineraryPlan) -> list[str]:
    return [
        v.message
        for v in validate_plan(plan, poi_hours=[]).violations
        if v.rule_id == 1 and v.severity.value == "error"
    ]


def test_ensure_meal_cards_does_not_push_sight_into_existing_dinner():
    """补午饭卡不得把钟楼顺延进 14:00 的晚饭卡（铁律1）。"""
    plan = _plan()
    assert _r1_errors(plan) == []

    _ensure_meal_cards(plan, reconcile=True)

    d5 = plan.days[0]
    lunch = next(
        i for i in d5.items if i.category == "food" and i.item_id != "meal-dinner-5"
    )
    bell = next(i for i in d5.items if i.item_id == "v18")
    dinner = next(i for i in d5.items if i.item_id == "meal-dinner-5")

    # 午饭退到窗口下沿，钟楼顺到 12:30-14:00，晚饭保持 14:00-15:30。
    assert lunch.start_time == time(11, 30)
    assert bell.start_time == time(12, 30)
    assert bell.end_time == time(14, 0)
    assert dinner.start_time == time(14, 0)
    assert _r1_errors(plan) == []


def test_meal_boundary_is_window_not_earliest_start():
    """晚饭卡让位不能被 12:00 的午饭卡误挡（逐窗比较，非最早开席点）。"""
    items = [
        _item("meal-lunch-5", "午饭", "food", time(12, 0), 60),
        _item(
            "v1", "景点甲", "attraction", time(18, 45), 30, best_visit_time="evening"
        ),
        _item("meal-dinner-5", "晚饭", "food", time(19, 0), 90),
    ]
    plan = ItineraryPlan(
        itinerary_id="it-boundary",
        cities=["西安"],
        days=[DayPlan(day=1, base_city="西安", items=items)],
    )
    from app.services.agent.plan import _make_room_for_meal

    dinner = next(i for i in plan.days[0].items if i.item_id == "meal-dinner-5")
    # 晚饭卡要 19:00-20:30，18:45 的甲挡住；让位链把甲顺到 20:30。
    # 12:00 的午饭卡不应作为「最早开席点」把这次让位一票否决。
    assert _make_room_for_meal(plan.days[0], dinner, 19 * 60, 90) is True
    moved = next(i for i in plan.days[0].items if i.item_id == "v1")
    assert moved.start_time == time(20, 30)
