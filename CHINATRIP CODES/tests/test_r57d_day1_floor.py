# -*- coding: utf-8 -*-
"""R57d：day1 出发时刻地板进填充——comment_day_start（"LEAVE HOTEL ON
11AM"）之下不得被多样性补点占用（live 实录 M50 09:00 vs 11:00 出发）。"""
from datetime import time

from app.services.agent.plan import _fill_leftover_with_diverse_sights
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.itinerary.models import UnplacedCandidate


def _fill_plan():
    return ItineraryPlan(
        itinerary_id="it-r57d",
        cities=["北京"],
        start_date="2026-12-02",
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    VisitItem(
                        item_id="hm",
                        name="出发",
                        day=1,
                        seq=1,
                        category="hotel",
                        city="北京",
                        duration_minutes=30,
                        start_time=time(8, 30),
                        end_time=time(9, 0),
                    ),
                    VisitItem(
                        item_id="dinner",
                        name="晚饭",
                        day=1,
                        seq=2,
                        category="food",
                        city="北京",
                        duration_minutes=90,
                        start_time=time(19, 0),
                        end_time=time(20, 30),
                    ),
                ],
            )
        ],
        assumptions=[],
    )


def _cand():
    return UnplacedCandidate(
        name="老舍茶馆",
        category="attraction",
        duration_minutes=90,
        location=GeoPoint(lon=116.46, lat=39.93),
        city="北京",
        poi_id="ls",
    )


def test_filler_respects_day1_departure_floor():
    plan = _fill_plan()
    plan.unplaced = [_cand()]
    notes = _fill_leftover_with_diverse_sights(
        plan, day1_floor_minutes=11 * 60
    )
    assert notes, "候选应被补进（11:00 后仍有空档）"
    placed = [
        i
        for d in plan.days
        for i in d.items
        if i.name == "老舍茶馆" and i.start_time
    ]
    assert placed, "补进件须带时刻"
    hh = placed[0].start_time.hour * 60 + placed[0].start_time.minute
    assert hh >= 11 * 60, "补点不得早于 day1 出发地板 11:00（got %s）" % (
        placed[0].start_time,
    )


def test_filler_without_floor_unchanged():
    plan = _fill_plan()
    plan.unplaced = [_cand()]
    notes = _fill_leftover_with_diverse_sights(plan)
    assert notes, "无地板时照常补（基线不回退）"
