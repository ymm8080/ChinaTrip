# -*- coding: utf-8 -*-
"""R95 铁律1 餐卡收口（2026-12-05 it-35388ff7afd7 Day2/Day9 实报）。

两种形态：
- Day2：自由晚饭 19:00-20:30 被 798 艺术区（17:15-20:45）整段包含，但占位卡
  锚点还停在前一站（故宫）——同址豁免无锚可证，校验按双订报错；
- Day9：晚饭 17:30-19:00 与田子坊 17:00-18:00 部分重叠（餐溢出宿主窗尾），
  不可能嵌套，必须另找空档。

`repair_meal_overlaps` 在 heal/腿/入场所有闸之后跑：合法同址嵌套不动；整段
包含但锚漂的占位卡锚回宿主；部分溢出重排到真空档。收口后同一份 plan 上
`validate_plan` 不应再有 rule-1 error。
"""

from datetime import time

from app.services.agent.plan import (
    _meal_nesting_host,
    _reconcile_meal_site_overlaps,
    repair_meal_overlaps,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary.rules import validate_plan

BJ_798 = GeoPoint(lon=116.49469993457899, lat=39.984133251365485)
BJ_PALACE = GeoPoint(lon=116.40965974331732, lat=39.92549569079433)
SH_TIANZIFANG = GeoPoint(lon=121.46904159152578, lat=31.20869421683342)
SH_BUND = GeoPoint(lon=121.4903, lat=31.2398)


def _item(
    iid: str,
    name: str,
    cat: str,
    start: time,
    dur: int,
    *,
    city: str,
    day: int,
    loc: GeoPoint | None = None,
    anchor: GeoPoint | None = None,
    poi_id: str | None = None,
) -> VisitItem:
    m = start.hour * 60 + start.minute
    return VisitItem(
        item_id=iid,
        name=name,
        poi_id=poi_id,
        category=cat,
        city=city,
        day=day,
        location=loc,
        anchor_location=anchor,
        anchor_from_prev=anchor is not None,
        start_time=start,
        end_time=time((m + dur) // 60 % 24, (m + dur) % 60),
        duration_minutes=dur,
        soft_pin=(cat == "food"),
    )


def _plan(*, city: str, day: int, items: list[VisitItem]) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id=f"it-r95-{day}",
        cities=[city],
        days=[DayPlan(day=day, base_city=city, items=items)],
    )


def _r1(plan: ItineraryPlan) -> list:
    return [v for v in validate_plan(plan, poi_hours=[]).violations if v.rule_id == 1]


def test_contained_free_dinner_reanchors_to_host():
    """整段含在 798 窗内、锚点漂到故宫 → 锚回 798，时刻不动，rule1 清零。"""
    plan = _plan(
        city="北京",
        day=2,
        items=[
            _item(
                "v8",
                "798艺术区",
                "gallery",
                time(17, 15),
                210,
                city="北京",
                day=2,
                loc=BJ_798,
            ),
            _item(
                "food-dinner-ph-d2",
                "晚饭（自由安排）",
                "food",
                time(19, 0),
                90,
                city="北京",
                day=2,
                anchor=BJ_PALACE,  # 旧锚：故宫，不是 798
            ),
        ],
    )
    assert len(_r1(plan)) == 1  # 锚不同址 → 按双订判

    notes = repair_meal_overlaps(plan)

    dinner = next(i for i in plan.days[0].items if i.item_id == "food-dinner-ph-d2")
    assert dinner.start_time == time(19, 0)  # 时刻不动（游览途中用餐）
    assert dinner.end_time == time(20, 30)
    assert dinner.anchor_location is not None
    assert abs(dinner.anchor_location.lon - BJ_798.lon) < 1e-9
    assert abs(dinner.anchor_location.lat - BJ_798.lat) < 1e-9
    assert notes
    assert _r1(plan) == []


def test_partial_meal_overlap_moves_to_free_slot():
    """晚饭溢出台子坊窗尾（17:00-18:00 vs 17:30-19:00）→ 改到 18:00-19:00。"""
    plan = _plan(
        city="上海",
        day=9,
        items=[
            _item(
                "v25",
                "田子坊",
                "ancient_town",
                time(17, 0),
                60,
                city="上海",
                day=9,
                loc=SH_TIANZIFANG,
            ),
            _item(
                "meal-dinner-9",
                "晚饭",
                "food",
                time(17, 30),
                90,
                city="上海",
                day=9,
                anchor=SH_BUND,
            ),
            _item(
                "v34",
                "外滩",
                "attraction",
                time(19, 0),
                120,
                city="上海",
                day=9,
                loc=SH_BUND,
            ),
        ],
    )
    assert len(_r1(plan)) == 1

    notes = repair_meal_overlaps(plan)

    dinner = next(i for i in plan.days[0].items if i.item_id == "meal-dinner-9")
    assert dinner.start_time == time(18, 0)
    assert dinner.end_time == time(19, 0)
    assert dinner.duration_minutes == 60
    assert notes
    assert _r1(plan) == []


def test_legal_nested_meal_is_left_alone_and_idempotent():
    """已同址嵌套（餐在宿主窗内且同址）= 合法，不动、不披露；重复调用零动作。"""
    plan = _plan(
        city="北京",
        day=2,
        items=[
            _item(
                "v8",
                "798艺术区",
                "gallery",
                time(17, 15),
                210,
                city="北京",
                day=2,
                loc=BJ_798,
            ),
            _item(
                "food-dinner-ph-d2",
                "晚饭（自由安排）",
                "food",
                time(19, 0),
                90,
                city="北京",
                day=2,
                anchor=BJ_798,
            ),
        ],
    )
    assert _r1(plan) == []

    assert repair_meal_overlaps(plan) == []
    assert plan.assumptions == []
    assert repair_meal_overlaps(plan) == []
    assert _r1(plan) == []


def test_idempotent_after_move():
    """部分溢出修完后再跑一次应零改动（不反复搬卡/追加披露）。"""
    plan = _plan(
        city="上海",
        day=9,
        items=[
            _item(
                "v25",
                "田子坊",
                "ancient_town",
                time(17, 0),
                60,
                city="上海",
                day=9,
                loc=SH_TIANZIFANG,
            ),
            _item(
                "meal-dinner-9",
                "晚饭",
                "food",
                time(17, 30),
                90,
                city="上海",
                day=9,
                anchor=SH_BUND,
            ),
            _item(
                "v34",
                "外滩",
                "attraction",
                time(19, 0),
                120,
                city="上海",
                day=9,
                loc=SH_BUND,
            ),
        ],
    )
    first = repair_meal_overlaps(plan)
    second = repair_meal_overlaps(plan)
    assert first
    assert second == []
    assert _r1(plan) == []


def test_late_standalone_lunch_moves_into_lunch_window():
    """2026-12-05 it-35388ff7afd7 Day4：午餐 15:30-16:30 独立成卡（不嵌在
    景区窗内）→ 收口拉回 11:30–12:30（用户「NOT OTHERS LIKE 3PM」）。"""
    plan = _plan(
        city="西安",
        day=4,
        items=[
            _item(
                "v11",
                "小雁塔",
                "attraction",
                time(13, 30),
                120,
                city="西安",
                day=4,
            ),
            _item(
                "meal-lunch-4",
                "午餐",
                "food",
                time(15, 30),
                60,
                city="西安",
                day=4,
            ),
        ],
    )
    notes = repair_meal_overlaps(plan)
    lunch = next(i for i in plan.days[0].items if i.item_id == "meal-lunch-4")
    assert time(11, 30) <= lunch.start_time <= time(12, 30)
    assert notes
    assert _r1(plan) == []


def test_lunch_nested_in_site_period_is_left_alone():
    """用户允许「LUNCH ARRANGED IN SITE PERIOD」：整段嵌在景区游览窗内的
    午餐（如 14:00-15:00）不按钟点收紧。"""
    xa_wall = GeoPoint(lon=108.9475, lat=34.2608)
    plan = _plan(
        city="西安",
        day=4,
        items=[
            _item(
                "v14",
                "城墙·碑林历史文化景区",
                "attraction",
                time(13, 0),
                240,
                city="西安",
                day=4,
                loc=xa_wall,
            ),
            _item(
                "meal-lunch-4",
                "午餐",
                "food",
                time(14, 0),
                60,
                city="西安",
                day=4,
                anchor=xa_wall,
            ),
        ],
    )
    assert repair_meal_overlaps(plan) == []
    lunch = next(i for i in plan.days[0].items if i.item_id == "meal-lunch-4")
    assert lunch.start_time == time(14, 0)


def test_late_lunch_with_blocked_window_drops_card_legacy_style():
    """it-35388ff7afd7 Day4 真实形状：09:00–12:00 城际腿 + 90 分缓冲把
    11:30–12:30 午档全挡住，且小雁塔只有 2 小时（不构成 legacy 大点宿主）
    → 按 legacy 午卡口径（铁律 20 过午不强插）收起占位并披露，绝不把
    15:30 的独立午饭留在盘上。"""
    xa_site = GeoPoint(lon=108.9439, lat=34.2450)
    plan = _plan(
        city="西安",
        day=4,
        items=[
            TransferItem(
                item_id="xfer-d4",
                day=4,
                seq=1,
                from_city="北京",
                to_city="西安",
                mode="train",
                start_time=time(9, 0),
                end_time=time(12, 0),
            ),
            _item(
                "v11",
                "小雁塔",
                "attraction",
                time(13, 30),
                120,
                city="西安",
                day=4,
                loc=xa_site,
            ),
            _item(
                "meal-lunch-4",
                "午餐",
                "food",
                time(15, 30),
                60,
                city="西安",
                day=4,
            ),
        ],
    )
    notes = repair_meal_overlaps(plan)
    assert all(i.item_id != "meal-lunch-4" for i in plan.days[0].items)
    assert any("已收起" in n for n in notes)
    assert _r1(plan) == []


def test_late_dinner_card_uses_legacy_dinner_window():
    """晚卡也按 legacy 窗收口：15:30 的「晚饭」→ 17:00–19:30 档（默认 19:00）。"""
    plan = _plan(
        city="西安",
        day=4,
        items=[
            _item(
                "meal-dinner-4",
                "晚饭",
                "food",
                time(15, 30),
                90,
                city="西安",
                day=4,
            ),
        ],
    )
    notes = repair_meal_overlaps(plan)
    dinner = next(i for i in plan.days[0].items if i.item_id == "meal-dinner-4")
    assert time(17, 0) <= dinner.start_time <= time(19, 30)
    assert notes


def test_dinner_nests_inside_two_hour_evening_site():
    """时间紧涨时晚饭可嵌进晚间景点：外滩 19:00-21:00 装得下晚饭
    19:00-20:30，不再把晚饭提前到 17:30 与上一景点撞车。"""
    plan = _plan(
        city="上海",
        day=9,
        items=[
            _item(
                "v25",
                "田子坊",
                "ancient_town",
                time(16, 30),
                60,
                city="上海",
                day=9,
                loc=SH_TIANZIFANG,
            ),
            _item(
                "meal-dinner-9",
                "晚饭",
                "food",
                time(19, 0),
                90,
                city="上海",
                day=9,
            ),
            _item(
                "v34",
                "外滩",
                "attraction",
                time(19, 0),
                120,
                city="上海",
                day=9,
                loc=SH_BUND,
            ),
        ],
    )
    day = plan.days[0]
    dinner = next(i for i in day.items if i.item_id == "meal-dinner-9")
    bund = next(i for i in day.items if i.item_id == "v34")
    # 2 小时外滩也认作晚饭宿主（宿主观光窗 ≥ 餐卡 +30 分钟）。
    assert _meal_nesting_host(day, dinner, 19 * 60, 90) is bund

    _reconcile_meal_site_overlaps(plan, day)

    assert dinner.start_time == time(19, 0)
    assert dinner.end_time == time(20, 30)
    assert dinner.anchor_location is not None
    assert abs(dinner.anchor_location.lon - SH_BUND.lon) < 1e-9
    assert _r1(plan) == []


def test_reconcile_reanchors_stale_contained_dinner():
    """Day2 形态：晚饭整段在 798 窗内但锚点停在前一站 → 对账时锚回 798，
    不改时刻（同址豁免恢复）。"""
    plan = _plan(
        city="北京",
        day=2,
        items=[
            _item(
                "v8",
                "798艺术区",
                "gallery",
                time(17, 15),
                210,
                city="北京",
                day=2,
                loc=BJ_798,
            ),
            _item(
                "food-dinner-ph-d2",
                "晚饭（自由安排）",
                "food",
                time(19, 0),
                90,
                city="北京",
                day=2,
                anchor=BJ_PALACE,
            ),
        ],
    )
    day = plan.days[0]
    dinner = next(i for i in day.items if i.item_id == "food-dinner-ph-d2")
    _reconcile_meal_site_overlaps(plan, day)
    assert dinner.start_time == time(19, 0)
    assert dinner.end_time == time(20, 30)
    assert dinner.anchor_location is not None
    assert abs(dinner.anchor_location.lon - BJ_798.lon) < 1e-9
    assert _r1(plan) == []
