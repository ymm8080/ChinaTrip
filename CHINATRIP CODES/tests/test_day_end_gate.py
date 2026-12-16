# -*- coding: utf-8 -*-
"""观光 21:00 最晚开场闸（2026-12-09 拍板，2026-12-10 明确为开场时刻）。

会话 it-5fb55be2345c Day7 实录：田子坊 22:43-00:13、外滩 00:43-02:05。
入场闸只拦「几点开场」，夜属性（外滩 bvt=evening）又整类豁免，于是夜景
点被顺延到半夜。本闸与 R91 必去口径一致：必去清时刻待 audit 营救，营救
不了才落 unplaced；非必去直接移出转想排（reason=day_overflow）。
"""

from __future__ import annotations

from datetime import time

from app.services.agent.plan import _evict_past_day_end_sights
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _v(item_id, name, start, end, *, cat="sight", **kw):
    dur = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return VisitItem(
        item_id=item_id,
        name=name,
        city="上海",
        day=1,
        category=cat,
        duration_minutes=kw.pop("dur", max(dur, 0)),
        location=GeoPoint(lon=121.47, lat=31.23),
        start_time=start,
        end_time=end,
        **kw,
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="t",
        cities=["上海"],
        days=[DayPlan(day=1, base_city="上海", items=items)],
        assumptions=[],
    )


def test_evening_bvt_past_day_end_stripped_for_must():
    """外滩 bvt=evening 不豁免日终闸：必去 21:30 收尾 → 清时刻待营救。"""
    plan = _plan(
        [
            _v(
                "bund",
                "外滩",
                time(21, 30),
                time(22, 50),
                cat="attraction",
                best_visit_time="evening",
                must=True,
            )
        ]
    )
    notes = _evict_past_day_end_sights(plan)
    assert notes and "外滩" in notes[0] and "21:00" in notes[0]
    # 必去不直接丢：留在当天、清时刻（audit 会再尝试顶回白天窗）。
    assert [i.name for i in plan.days[0].items] == ["外滩"]
    assert plan.days[0].items[0].start_time is None
    assert plan.days[0].items[0].end_time is None
    assert not plan.unplaced


def test_non_must_past_day_end_evicted():
    """非必去 20:50-22:10（21:00 前已开场）不越闸，合法保留到 22:10。"""
    plan = _plan([_v("x", "某夜景点", time(20, 50), time(22, 10), cat="park")])
    assert _evict_past_day_end_sights(plan) == []
    assert [i.name for i in plan.days[0].items] == ["某夜景点"]
    assert not plan.unplaced


def test_start_after_day_end_evicted():
    plan = _plan([_v("x", "晚点", time(21, 15), time(22, 0), cat="park")])
    assert _evict_past_day_end_sights(plan)
    assert plan.unplaced[0].reason == "day_overflow"


def test_within_day_end_kept():
    plan = _plan([_v("x", "夜景广场", time(19, 30), time(21, 0), cat="park")])
    assert _evict_past_day_end_sights(plan) == []
    assert plan.days[0].items[0].start_time is not None


def test_allday_text_non_street_subject_to_day_end():
    """全天营业文本豁免 16:30 入场闸，21:00 前开场即可玩到晚上——
    田子坊 19:30-21:40（00:00-24:00）合法保留；21:15 才开场才移出。"""
    plan = _plan(
        [
            _v(
                "tzf",
                "田子坊",
                time(21, 15),
                time(22, 40),
                cat="ancient_town",
                opening_hours="周一至周日 00:00-24:00具体营业状态以当天开放情况为准",
            )
        ]
    )
    notes = _evict_past_day_end_sights(plan)
    assert notes and "田子坊" in notes[0] and "21:00" in notes[0]
    assert plan.days[0].items == []
    assert plan.unplaced and plan.unplaced[0].reason == "day_overflow"


def test_exempt_non_sightseeing_kept():
    """餐/住/演出/夜游/用户钉住时刻不受日终闸（晚场演出、夜游照旧）。"""
    plan = _plan(
        [
            _v("f", "晚饭（自由安排）", time(20, 30), time(22, 0), cat="food"),
            _v("h", "回酒店·夜间休息", time(22, 0), time(23, 0), cat="hotel"),
            _v(
                "s",
                "晚场演出",
                time(20, 30),
                time(22, 30),
                cat="entertainment",
                best_visit_time="show",
            ),
            _v(
                "c",
                "黄浦江夜游",
                time(19, 30),
                time(21, 30),
                cat="theme_park",
                opening_hours="夜游18:00-21:30",
            ),
            _v("p", "用户钉住", time(21, 30), time(22, 30), cat="park", pinned=True),
        ]
    )
    assert _evict_past_day_end_sights(plan) == []
    assert len(plan.days[0].items) == 5


def test_idempotent_second_run_clean():
    plan = _plan([_v("x", "晚点", time(21, 15), time(22, 10), cat="park")])
    assert _evict_past_day_end_sights(plan)
    assert _evict_past_day_end_sights(plan) == []
    assert len(plan.unplaced) == 1


def test_evening_must_starting_before_2100_kept_even_past_2200():
    """用户明确 21:00 是开场闸不是收尾闸：必去夜景 20:30-22:10 不清时刻。"""
    plan = _plan(
        [
            _v(
                "bund",
                "外滩",
                time(20, 30),
                time(22, 10),
                cat="attraction",
                best_visit_time="evening",
                must=True,
            )
        ]
    )
    assert _evict_past_day_end_sights(plan) == []
    assert plan.days[0].items[0].start_time == time(20, 30)
    assert not plan.unplaced
