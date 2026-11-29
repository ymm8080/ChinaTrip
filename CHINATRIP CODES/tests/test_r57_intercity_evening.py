# -*- coding: utf-8 -*-
"""R57（2026-11-29 用户令）城际交通腿三件套——存量自愈 + 整腿搬家。

1. 存量自愈（api 层 heal）：早晨桩（mock MU1001 09:00、不到达出发城）首次
   GET 即改选傍晚班（15:00-21:00…窗内最早，mock=17:00 当晚到达），受影响天
   非钉重排，幂等；早回上午窗（回城日早于末日的既有拍板）不动。
2. transfer 整腿搬家（move 端点同参 day + after_item_id=None 日首）：搬家后
   seq 重排、时刻原样；越界/锚不存在报 ValueError——对应前端「城际腿跟其它
   景点一样可挪日期/顺序」。

生成端傍晚窗（去程/hop 班次窗）本轮降界挂账：短途「转场日当天还要玩到达城」
的形状需要 solver 级出发城补点配套（见工作区 r57 取证），此处不测。
"""

from __future__ import annotations

import asyncio
from datetime import time

from app.api.plan import (
    _heal_intercity_evening_stubs,
    _reseat_arrival_hotel_after_intercity,
)
from app.services.agent.plan import PlanningAgent, PlanSession
from app.services.flights import MockFlightService
from app.services.itinerary import TransferItem, VisitItem
from app.services.itinerary.models import DayPlan, ItineraryPlan
from app.services.trains import MockTrainService


class _NoLLM:
    async def chat(self, messages, *, temperature=0.3, max_tokens=None):
        raise AssertionError("transfer paths must not call the LLM")


class EmptyTrains(MockTrainService):
    """任何城市对都无火车 → 航班链独立验证。"""

    async def search(self, from_city, to_city, date):
        return []


def _agent() -> PlanningAgent:
    return PlanningAgent(
        _NoLLM(), train_service=EmptyTrains(), flight_service=MockFlightService()
    )


def _visit(item_id: str, day: int, city: str, start: str | None = None) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=f"点 {item_id}",
        day=day,
        city=city,
        start_time=time(9, 0) if start == "am" else None,
        end_time=time(11, 0) if start == "am" else None,
        duration_minutes=120 if start == "am" else None,
    )


def _stub_session(cities: list[str] | None = None) -> PlanSession:
    session = PlanSession(
        session_id="r57-heal",
        device_id="dev-r57",
        cities=cities or ["上海", "成都"],
        days=4,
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
    session.plan = ItineraryPlan(
        itinerary_id="it-r57",
        cities=cities or ["上海", "成都"],
        days=[
            DayPlan(day=1, base_city="上海", items=[_visit("v1", 1, "上海", "am")]),
            DayPlan(
                day=2, base_city="上海", items=[xfer, _visit("v2", 2, "上海", "am")]
            ),
            DayPlan(day=3, base_city="成都", items=[_visit("v3", 3, "成都", "am")]),
            DayPlan(day=4, base_city="成都", items=[_visit("v4", 4, "成都", "am")]),
        ],
        assumptions=[],
    )
    return session


def _xfer_of(session: PlanSession) -> TransferItem:
    return next(
        i for d in session.plan.days for i in d.items if isinstance(i, TransferItem)
    )


def test_heal_retimes_legacy_stub_to_evening_and_is_idempotent():
    agent = _agent()
    session = _stub_session()
    asyncio.run(_heal_intercity_evening_stubs(session, agent))
    xfer = _xfer_of(session)
    assert xfer.start_time == time(17, 0)
    assert xfer.end_time == time(20, 0)
    assert xfer.flight_no == "MU1002"
    assert any("傍晚" in str(a) for a in session.plan.assumptions)
    assumptions_before = len(session.plan.assumptions)
    notes2 = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes2 == []  # 幂等：改签后不再命中
    assert len(session.plan.assumptions) == assumptions_before
    assert _xfer_of(session).start_time == time(17, 0)


def test_heal_skips_arrival_back_at_origin():
    """到出发城的早晨桩=早回上午窗口径，自愈不碰。"""
    agent = _agent()
    session = _stub_session(cities=["成都", "上海"])  # to_city=成都==cities[0]
    notes = asyncio.run(_heal_intercity_evening_stubs(session, agent))
    assert notes == []
    xfer = _xfer_of(session)
    assert xfer.start_time == time(9, 0)
    assert xfer.flight_no == "MU1001"


def test_move_transfer_across_days_seq_renumbered_time_kept():
    agent = _agent()
    session = _stub_session()
    _report, summary, _notes = agent.move_item(
        session, "t89", new_day=3, after_item_id=None
    )
    assert any("移到" in str(x) for x in summary.change_summary)
    xfer = _xfer_of(session)
    assert xfer.day == 3
    d3 = session.plan.days[2]
    assert d3.items and isinstance(d3.items[0], TransferItem)
    assert d3.items[0].item_id == "t89"
    assert all(
        i.seq == 1
        for d in session.plan.days
        for i in d.items
        if isinstance(i, TransferItem)
    )
    assert xfer.start_time == time(9, 0)  # 时刻原样搬家
    assert xfer.end_time == time(12, 0)


def test_move_transfer_within_day_after_visit():
    agent = _agent()
    session = _stub_session()
    agent.move_item(session, "t89", new_day=2, after_item_id="v2")
    d2 = session.plan.days[1]
    ids = [i.item_id for i in d2.items]
    assert ids[-1] == "t89"  # v2 之后插入 → 列表尾


def test_move_transfer_validation_errors():
    agent = _agent()
    session = _stub_session()
    for day, after, code in (
        (9, None, "day_not_found"),
        (2, "nope", "after_not_found"),
    ):
        try:
            agent.move_item(session, "t89", new_day=day, after_item_id=after)
            raise AssertionError(f"expected ValueError {code}")
        except ValueError as exc:
            assert str(exc) == code


def _evening_session_with_early_checkin():
    """已自愈形态（傍晚班）+ 到达城入住卡错误地排在腿前。"""
    session = _stub_session()
    d2 = session.plan.days[1]
    xfer = next(i for i in d2.items if isinstance(i, TransferItem))
    xfer.start_time = time(17, 0)
    xfer.end_time = time(20, 0)
    xfer.flight_no = "MU1002"
    checkin = _visit("hotel-checkin-d2", 2, "成都")
    checkin.category = "hotel"
    checkin.start_time = time(13, 30)
    checkin.end_time = time(14, 30)
    checkin.duration_minutes = 60
    d2.items.insert(0, checkin)
    return session


def test_reseat_moves_arrival_checkin_after_evening_leg():
    agent = _agent()
    session = _evening_session_with_early_checkin()
    notes = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes
    d2 = session.plan.days[1]
    ids = [i.item_id for i in d2.items]
    assert ids.index("hotel-checkin-d2") > ids.index("t89")
    checkin = next(i for i in d2.items if i.item_id == "hotel-checkin-d2")
    assert checkin.start_time is not None and checkin.start_time >= time(20, 0)
    # 幂等：再跑不再动
    notes2 = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes2 == []
    d2b = session.plan.days[1]
    ids2 = [i.item_id for i in d2b.items]
    assert ids2.index("hotel-checkin-d2") > ids2.index("t89")


def test_reseat_skips_morning_leg_and_after_arrival_cards():
    """≤12:00 出发的腿（早回口径）不触发；到达后再排的酒店卡也不动。"""
    agent = _agent()
    session = _evening_session_with_early_checkin()
    d2 = session.plan.days[1]
    xfer = next(i for i in d2.items if isinstance(i, TransferItem))
    xfer.start_time = time(9, 0)
    xfer.end_time = time(12, 0)
    checkin = next(i for i in d2.items if i.item_id == "hotel-checkin-d2")
    checkin.start_time = time(13, 30)  # 已在到达后
    notes = _reseat_arrival_hotel_after_intercity(session, agent)
    assert notes == []
    assert next(
        i for i in d2.items if i.item_id == "hotel-checkin-d2"
    ).start_time == time(13, 30)
