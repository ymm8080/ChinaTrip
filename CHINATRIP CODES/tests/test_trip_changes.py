# -*- coding: utf-8 -*-
"""行程变更日志（2026-11-13 用户拍板）——diff/摘要纯函数锚。"""

from __future__ import annotations

from datetime import time

from app.services.itinerary import VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan
from app.services.trip_changes import diff_plans, summarize


def _item(name, day, start):
    return VisitItem(
        item_id=f"v-{name}-{day}",
        name=name,
        city="西安",
        day=day,
        start_time=time.fromisoformat(start),
        category="attraction",
        poi_id=f"poi-{name}",
    )


def _plan(*days):
    return ItineraryPlan(
        itinerary_id="it-test",
        cities=["西安"],
        days=[DayPlan(day=d, base_city="西安", items=items) for d, items in days],
    )


def test_diff_add_remove_move_retime():
    old = _plan(
        (1, [_item("大雁塔", 1, "09:00"), _item("城墙", 1, "14:00")]),
        (2, [_item("兵马俑", 2, "09:00")]),
    )
    new = _plan(
        (
            1,
            [
                _item("大雁塔", 1, "10:00"),
                _item("钟楼", 1, "14:00"),
                _item("兵马俑", 1, "13:00"),
            ],
        ),
        (2, []),
    )
    ops = sorted(c["op"] for c in diff_plans(old, new))
    assert ops == ["add", "move", "remove", "retime"]


def test_summary_is_human_readable():
    old = _plan((1, [_item("大雁塔", 1, "09:00")]))
    new = _plan((1, [_item("大雁塔", 1, "10:00")]))
    text = summarize(diff_plans(old, new))
    assert "改时" in text and "大雁塔" in text


def test_no_change_summary():
    plan = _plan((1, [_item("大雁塔", 1, "09:00")]))
    assert summarize(diff_plans(plan, plan)) == "保存（无行程内容变化）"


# --- R-餐卡身份优先（2026-12-05 it-9c877062459e 午餐 9:30 案）-------------
def _meal(name, iid, start, poi_id=None):
    return VisitItem(
        item_id=iid,
        name=name,
        city="北京",
        day=3,
        start_time=time.fromisoformat(start),
        category="food",
        poi_id=poi_id,
    )


def test_meal_slot_by_card_identity_not_clock():
    """卡是身份不是时钟：午餐卡被漂到 9:30 仍标 lunch、晚饭卡 16:15 仍标
    dinner。旧口径按小时推断会标成 breakfast/tea，与卡面自相矛盾。"""
    from app.services.trip_changes import meal_slot_for_detail

    assert meal_slot_for_detail(_meal("午餐", "meal-lunch-3", "09:30")) == "lunch"
    assert (
        meal_slot_for_detail(_meal("午饭（自由安排）", "food-lunch-ph-d3", "09:30"))
        == "lunch"
    )
    assert meal_slot_for_detail(_meal("晚饭", "meal-dinner-3", "16:15")) == "dinner"
    assert (
        meal_slot_for_detail(_meal("Dinner", "food-dinner-ph-d3", "14:00"))
        == "dinner"
    )


def test_meal_slot_unnamed_restaurant_falls_back_to_clock():
    """无身份的普通餐厅卡仍按开席时刻兜底归槽。"""
    from app.services.trip_changes import meal_slot_for_detail

    assert (
        meal_slot_for_detail(_meal("四季民福", "v42", "12:00", poi_id="p1")) == "lunch"
    )
    assert meal_slot_for_detail(_meal("某茶馆", "v43", "15:00", poi_id="p2")) == "tea"
    assert (
        meal_slot_for_detail(_meal("某店", "v44", "09:00", poi_id="p3"))
        == "breakfast"
    )


def test_meal_slot_none_for_non_food():
    from app.services.trip_changes import meal_slot_for_detail

    assert meal_slot_for_detail(_item("颐和园", 3, "09:30")) is None
