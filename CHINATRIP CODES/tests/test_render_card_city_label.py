# -*- coding: utf-8 -*-
"""派生接驳卡城标（2026-12-05 it-35388ff7afd7 Day3 实报）。

症状：9 天「北京 → 西安 → 上海」（起始城北京玩 3 天，西安/上海各 3 天）的
Day 3 去程/回城班车卡 `city` 是上海——H5 天头取「当天首张非晨卡的城市」，
于是北京行程的第三天被标成「上海」（用户看到 day3 上海 / day4 西安 /
day7 上海）。

根因：`trip_solver.assembly.materialize._base_city` 用朴素日-城索引
`cities[min(day-1, len-1)]`——第 4 天起一律落最后一城。修复后改走与盘面
一致的日窗（city_days / origin_days 感知；双缺省时按 legacy 均分）。

另加 `pipeline.align_render_card_cities`：旧盘读时按当天实际城市拨正派生卡
（access-out-/access-return-/taxi-board-），幂等。
"""

from types import SimpleNamespace

from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem
from app.services.itinerary.pipeline import align_render_card_cities
from app.services.trip_solver.assembly.materialize import _base_city


def _snapshot(cities, days, city_days=None, origin_days=0):
    request = SimpleNamespace(
        cities=tuple(cities),
        days=days,
        city_days=dict(city_days or {}),
        origin_days=origin_days,
    )
    return SimpleNamespace(request=request)


def _card(iid, city, day, name="🚌 去程 · 班车约98分", cat="transfer"):
    return VisitItem(
        item_id=iid,
        name=name,
        category=cat,
        city=city,
        day=day,
        synthetic=True,
    )


# ---------------- _base_city：日窗口径 ----------------


def test_base_city_respects_origin_days_and_city_days():
    """北京 3 / 西安 3 / 上海 3：Day3=北京，不再被朴素索引标成上海。"""
    snap = _snapshot(
        ["北京", "西安", "上海"],
        9,
        city_days={"西安": 3, "上海": 3},
        origin_days=3,
    )
    got = [_base_city(snap, d) for d in range(1, 10)]
    assert got == ["北京"] * 3 + ["西安"] * 3 + ["上海"] * 3


def test_base_city_even_split_without_allocation():
    """无分城天数/起始城天数：按 legacy 均分（2 目的地 9 天 = 4 + 5）。"""
    snap = _snapshot(["北京", "西安", "上海"], 9)
    got = [_base_city(snap, d) for d in range(1, 10)]
    assert got == ["西安"] * 4 + ["上海"] * 5


def test_base_city_closed_trip_last_day_returns_origin():
    """北京→西安→北京 6 天：末日晚间回出发城，城标为北京。"""
    snap = _snapshot(["北京", "西安", "北京"], 6)
    assert [_base_city(snap, d) for d in range(1, 7)] == ["西安"] * 5 + ["北京"]


def test_base_city_single_city():
    assert _base_city(_snapshot(["上海"], 3), 2) == "上海"


# ---------------- align_render_card_cities：旧盘读时自愈 ----------------


def test_align_render_card_cities_fixes_wrong_day3_cards():
    day3 = DayPlan(
        day=3,
        base_city="北京",
        items=[
            VisitItem(
                item_id="hotel-morning-d3",
                name="🏨 从酒店出发",
                category="hotel",
                city="北京",
                day=3,
            ),
            _card("access-out-v9", "上海", 3),
            VisitItem(
                item_id="v9", name="慕田峪长城", category="historic", city="北京", day=3
            ),
            _card("access-return-v9", "上海", 3, name="回城"),
            VisitItem(
                item_id="hotel-night-d3",
                name="🏨 回酒店·夜间休息",
                category="hotel",
                city="北京",
                day=3,
            ),
        ],
    )
    plan = ItineraryPlan(
        itinerary_id="it-x", cities=["北京", "西安", "上海"], days=[day3]
    )

    assert align_render_card_cities(plan) == 2
    by_id = {i.item_id: i for i in day3.items}
    assert by_id["access-out-v9"].city == "北京"
    assert by_id["access-return-v9"].city == "北京"
    # 幂等 + 不动真站点
    assert align_render_card_cities(plan) == 0
    assert by_id["v9"].city == "北京"


def test_align_render_card_cities_keeps_morning_card_city():
    """晨卡是出发城（转场日≠当天活动城），不参与对齐也不被改。"""
    day4 = DayPlan(
        day=4,
        base_city="西安",
        items=[
            VisitItem(
                item_id="hotel-morning-d4",
                name="🏨 从酒店出发",
                category="hotel",
                city="北京",
                day=4,
            ),
            VisitItem(
                item_id="v11", name="小雁塔", category="attraction", city="西安", day=4
            ),
        ],
    )
    plan = ItineraryPlan(
        itinerary_id="it-y", cities=["北京", "西安", "上海"], days=[day4]
    )
    assert align_render_card_cities(plan) == 0
    assert day4.items[0].city == "北京"


def test_align_render_card_cities_empty_plan():
    assert align_render_card_cities(None) == 0
