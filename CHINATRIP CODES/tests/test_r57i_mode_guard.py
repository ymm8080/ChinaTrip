# -*- coding: utf-8 -*-
"""R57i #3（2026-11-29 用户令「城市交通腿放在下午/晚上到达」）：手动改乘
①同走午后窗（12:00-21:00，mock 取 MU1002 17:00——不再回早晨 09:00）；
②新到达早于目的地当日钉住景点 → 改选最早上午班（MU1001 09:00-12:00，钉住
不受影响）；③上午班仍冲突 → 照选并披露「未能避开」。钉住卡原样不动。"""

from __future__ import annotations

import asyncio
from datetime import time

from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.flights import MockFlightService
from app.services.itinerary import VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan, TransferItem
from app.services.trains import MockTrainService


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("mode switch must not call the LLM")


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=MockTrainService(), flight_service=MockFlightService()
    )


def _visit(item_id, day, city, name, start, minutes, pinned=False):
    end = None
    if start is not None:
        base = start.hour * 60 + start.minute + minutes
        end = time(base // 60 % 24, base % 60)
    return VisitItem(
        item_id=item_id,
        name=name,
        day=day,
        city=city,
        start_time=start,
        end_time=end,
        duration_minutes=minutes,
        pinned=pinned,
    )


def _session(pin_at):
    session = PlanSession(
        session_id="r57i-mode",
        device_id="dev-r57i",
        cities=["上海", "成都"],
        days=3,
        state="ready",
        start_date="2026-11-30",
    )
    xfer = TransferItem(
        item_id="t89",
        day=2,
        seq=1,
        from_city="上海",
        to_city="成都",
        mode="flight",
        start_time=time(9, 0),
        end_time=time(12, 0),
        duration_minutes=180,
        flight_no="MU1001",
    )
    pin = _visit("v-pin", 2, "成都", "钉住景点", pin_at, 90, pinned=True)
    session.plan = ItineraryPlan(
        itinerary_id="it-mode",
        cities=["上海", "成都"],
        days=[
            DayPlan(
                day=1,
                base_city="上海",
                items=[_visit("v1", 1, "上海", "上午点", time(9, 0), 120, pinned=True)],
            ),
            DayPlan(day=2, base_city="上海", items=[xfer, pin]),
            DayPlan(
                day=3,
                base_city="成都",
                items=[
                    _visit("v3", 3, "成都", "熊猫基地", time(9, 0), 180, pinned=True)
                ],
            ),
        ],
        assumptions=[],
    )
    return session


def test_mode_switch_no_pin_conflict_keeps_policy_evening():
    """钉住景点在到达之后 → 午后窗 17:00 班保留，不再回早晨 09:00。"""
    agent = _agent()
    session = _session(pin_at=time(21, 0))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    xfer = next(
        i
        for d in session.plan.days
        for i in d.items
        if getattr(i, "item_id", "") == "t89"
    )
    assert xfer.mode == "flight" and xfer.flight_no == "MU1002"
    assert xfer.start_time == time(17, 0) and xfer.end_time == time(20, 0)
    assert not any("钉住" in str(n) for n in notes)


def test_mode_switch_pin_conflict_falls_back_to_morning():
    """钉住景点早于傍晚到达 → 改选最早上午班（MU1001 09:00-12:00），钉住卡原样。"""
    agent = _agent()
    session = _session(pin_at=time(14, 0))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    xfer = next(
        i
        for d in session.plan.days
        for i in d.items
        if getattr(i, "item_id", "") == "t89"
    )
    assert xfer.start_time == time(9, 0) and xfer.end_time == time(12, 0)
    assert xfer.flight_no == "MU1001"
    assert any("改选最早上午班" in str(n) for n in notes)
    pin = next(i for i in session.plan.days[1].items if i.item_id == "v-pin")
    assert pin.start_time == time(14, 0) and pin.pinned  # 钉住卡原样不动


def test_mode_switch_morning_also_conflicting_keeps_pick_and_discloses():
    """钉住景点早于一切可能到达（09:00 到达仍压住）→ 照选傍晚班并披露未能避开。"""
    agent = _agent()
    session = _session(pin_at=time(8, 0))
    _report, _summary, notes = asyncio.run(
        agent.switch_transfer_mode(session, "t89", mode="flight")
    )
    xfer = next(
        i
        for d in session.plan.days
        for i in d.items
        if getattr(i, "item_id", "") == "t89"
    )
    assert xfer.start_time == time(17, 0)  # 午后窗保留
    assert any("未能避开" in str(n) for n in notes)
