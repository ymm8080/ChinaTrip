# -*- coding: utf-8 -*-
"""R84b: 班次回填尊重腿自身窗口 + 闭合返程腿傍晚窗。

回归背景（2026-12-04 部署探针实锤）：fill_structural_leg_numbers 此前
无窗 pick_best_* 并**无条件**覆盖 start/end——装配层（R84）给腿的
8:30/17:00 窗口语义被全天最早班（08:00）顶掉；闭合返程腿（17:00
傍晚窗构造，materialize xfer-return）被掰回 08:40 早班。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.services.itinerary.models import DayPlan, ItineraryPlan, TransferItem
from app.services.trip_solver.leg_numbers import fill_structural_leg_numbers


class _FakeTrain3:
    """三班假火车：早 / 午 / 晚——窗口语义可见。"""

    async def search(self, from_city, to_city, date):
        from app.services.trains import TrainOption

        return [
            TrainOption(
                train_no="Gearly",
                dep_time=time(8, 0),
                arr_time=time(10, 0),
                duration_minutes=120,
                from_station="A",
                to_station="B",
                from_city=from_city,
                to_city=to_city,
                date=date,
            ),
            TrainOption(
                train_no="Gnoon",
                dep_time=time(13, 0),
                arr_time=time(15, 0),
                duration_minutes=120,
                from_station="A",
                to_station="B",
                from_city=from_city,
                to_city=to_city,
                date=date,
            ),
            TrainOption(
                train_no="Geve",
                dep_time=time(18, 0),
                arr_time=time(20, 0),
                duration_minutes=120,
                from_station="A",
                to_station="B",
                from_city=from_city,
                to_city=to_city,
                date=date,
            ),
        ]


class _FakeFlight3:
    async def search(self, from_city, to_city, date):
        from app.services.flights import FlightOption

        return [
            FlightOption(
                flight_no="MU1001",
                dep_time=time(9, 0),
                arr_time=time(11, 30),
                duration_minutes=150,
            ),
            FlightOption(
                flight_no="MU1003",
                dep_time=time(13, 0),
                arr_time=time(15, 30),
                duration_minutes=150,
            ),
            FlightOption(
                flight_no="MU1002",
                dep_time=time(17, 0),
                arr_time=time(19, 30),
                duration_minutes=150,
            ),
        ]


def _plan(days, cities=None):
    return ItineraryPlan(
        itinerary_id="t",
        cities=cities or ["北京", "上海"],
        days=days,
    )


def _leg(item_id, day, frm, to, dep, mode="train"):
    return TransferItem(
        item_id=item_id,
        day=day,
        seq=0,
        from_city=frm,
        to_city=to,
        mode=mode,
        start_time=dep,
        end_time=time(min(dep.hour + 2, 23), dep.minute),
        duration_minutes=120,
    )


def test_morning_leg_keeps_morning_window():
    plan = _plan(
        [
            DayPlan(
                day=2,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(8, 30))],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=_FakeTrain3(), flights=None
        )
    )
    leg = plan.days[0].items[0]
    assert leg.train_no == "Gearly"
    assert leg.start_time == time(8, 0)


def test_afternoon_window_leg_not_yanked_to_morning():
    plan = _plan(
        [
            DayPlan(
                day=2,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(17, 0))],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=_FakeTrain3(), flights=None
        )
    )
    leg = plan.days[0].items[0]
    assert leg.train_no == "Gnoon"  # 午后窗内最早，不是全天最早
    assert leg.start_time == time(13, 0)


def test_closing_return_leg_window():
    days = [
        DayPlan(day=1, base_city="北京", items=[]),
        DayPlan(
            day=2,
            base_city="上海",
            items=[_leg("xfer-return-d2", 2, "上海", "北京", time(17, 0))],
        ),
    ]
    plan = _plan(days)
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=_FakeTrain3(), flights=None
        )
    )
    leg = plan.days[1].items[0]
    assert leg.train_no == "Gnoon"
    assert leg.start_time == time(13, 0)


def test_afternoon_flight_leg_uses_evening_window():
    plan = _plan(
        [
            DayPlan(
                day=2,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(17, 0), mode="flight")],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=None, flights=_FakeFlight3()
        )
    )
    leg = plan.days[0].items[0]
    assert leg.flight_no == "MU1003"
    assert leg.start_time == time(13, 0)


def test_morning_flight_leg_uses_morning_window():
    plan = _plan(
        [
            DayPlan(
                day=2,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(8, 30), mode="flight")],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=None, flights=_FakeFlight3()
        )
    )
    leg = plan.days[0].items[0]
    assert leg.flight_no == "MU1001"
    assert leg.start_time == time(9, 0)


def test_misdated_leg_number_only_no_time_stamp():
    """宿主日不一致的结构卡（item.day != dp.day）只填号、不盖时刻——
    时刻属于 dp.day 那一天，盖到别的天会串天。"""
    plan = _plan(
        [
            DayPlan(
                day=1,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(8, 30))],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=_FakeTrain3(), flights=None
        )
    )
    leg = plan.days[0].items[0]
    assert leg.train_no == "Gearly"  # 号照填
    assert leg.start_time == time(8, 30)  # 占位时刻原样保留


def test_no_window_train_keeps_placeholder():
    """午后窗无班 → 诚实保留占位卡（不拿窗外班冒充）。"""

    class _OnlyMorning:
        async def search(self, from_city, to_city, date):
            from app.services.trains import TrainOption

            return [
                TrainOption(
                    train_no="Gonly",
                    dep_time=time(8, 0),
                    arr_time=time(10, 0),
                    duration_minutes=120,
                    from_station="A",
                    to_station="B",
                    from_city=from_city,
                    to_city=to_city,
                    date=date,
                )
            ]

    plan = _plan(
        [
            DayPlan(
                day=2,
                base_city="北京",
                items=[_leg("xfer-d2", 2, "北京", "上海", time(17, 0))],
            )
        ]
    )
    asyncio.run(
        fill_structural_leg_numbers(
            plan, start_date="2026-11-24", trains=_OnlyMorning(), flights=None
        )
    )
    leg = plan.days[0].items[0]
    assert leg.train_no is None
    assert leg.start_time == time(17, 0)
