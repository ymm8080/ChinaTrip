# -*- coding: utf-8 -*-
"""R87 收口时序回归（2026-12-05 it-fc76fdeb4b1c：Day3/Дay7 铁律 7）。

病根：`_plan_turn_body` 先在 3583-3584 装配 `body["plan"]` /
`body["violations"]`，随后才跑腿间隔自愈 + 腿窗让位 + 铁律 7 顺延——
收口改的是 `session.plan`，交付副本早已定格。加上 `_save_session` 又在
`_plan_turn_body` 之前落库，于是日志里明明有「travel-gap enforce」，用户
拿到的响应与库里的盘面却仍是 0 分钟贴排（上海中心 16:30 → M50 16:30）。

本测试锁三件事：
1. 收口必须先于响应副本装配：`body["plan"]` 里 0 分钟贴排已被推开；
2. `body["violations"]` 不再带 rule 7 error；
3. `_save_session` 落库前跑收口——存下去的盘面本身是干净的。
"""

from __future__ import annotations

from datetime import time

import pytest

from app.api import plan as plan_api
from app.api.plan import _plan_turn_body, _save_session
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.trip_orchestrator.session import PlanSession

# 上海两点 ~30 分钟车程（上海中心 → M50 原型）。
LOC_A = GeoPoint(lon=121.5057, lat=31.2354)
LOC_B = GeoPoint(lon=121.4419, lat=31.2489)


def _visit(
    item_id: str,
    name: str,
    start: time,
    end: time,
    *,
    loc: GeoPoint | None,
    category: str = "attraction",
) -> VisitItem:
    return VisitItem(
        item_id=item_id,
        name=name,
        city="上海",
        day=7,
        category=category,
        location=loc,
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
    )


def _gap_plan() -> ItineraryPlan:
    """16:30 收工 → 16:30 开场（0 分钟），外加 21:00 夜卡。"""
    return ItineraryPlan(
        itinerary_id="it-r87-turn",
        cities=["上海"],
        days=[
            DayPlan(
                day=7,
                base_city="上海",
                items=[
                    _visit(
                        "v18", "上海中心大厦", time(14, 30), time(16, 30), loc=LOC_A
                    ),
                    _visit("v20", "M50创意园", time(16, 30), time(17, 45), loc=LOC_B),
                    _visit(
                        "hotel-night-d7",
                        "🏨 回酒店·夜间休息",
                        time(21, 0),
                        time(21, 30),
                        loc=None,
                        category="hotel",
                    ),
                ],
            )
        ],
    )


@pytest.fixture()
def _quiet(monkeypatch):
    """出站链上的 DB/网络重活 no-op，只留 R87 收口真跑。"""
    monkeypatch.setattr(plan_api, "heal_item_ids", lambda session: None)
    monkeypatch.setattr(plan_api, "heal_meal_cards", lambda session: None)
    monkeypatch.setattr(plan_api, "heal_non_meal_meal_cards", lambda session: None)
    monkeypatch.setattr(
        plan_api, "heal_arrival_light", lambda plan, reconcile=True: None
    )
    monkeypatch.setattr(plan_api, "_open_meal_leg_gaps", lambda plan: [])
    monkeypatch.setattr(plan_api, "enforce_entry_gate", lambda plan: [])
    monkeypatch.setattr(plan_api, "annotate_legs", lambda plan, only_missing=False: 0)
    monkeypatch.setattr(plan_api, "_audit_must_coverage", lambda session: None)
    monkeypatch.setattr(plan_api, "_with_free_meal_fill", lambda plan, session: plan)
    monkeypatch.setattr(plan_api, "_with_gap_bridges", lambda plan: plan)
    monkeypatch.setattr(plan_api, "_plan_for_response", lambda plan: plan)
    monkeypatch.setattr(plan_api, "get_poi_detail_store", lambda: object())

    import app.services.agent.plan as agent_plan

    monkeypatch.setattr(agent_plan, "_apply_flag_schedule", lambda plan: None)


def _rule7_errors(body: dict) -> list:
    return [
        v
        for v in body.get("violations", [])
        if int(getattr(v, "rule_id", 0)) == 7
        and str(getattr(v, "severity", "")).endswith("error")
    ]


def test_turn_body_enforces_gap_before_assembling_response(_quiet):
    session = PlanSession(
        session_id="s-r87-turn", device_id="d1", state="ready", plan=_gap_plan()
    )

    body = _plan_turn_body(session, "ok", None, alternatives=False)

    delivered = {i.item_id: i for i in body["plan"].days[0].items}
    assert delivered["v20"].start_time == time(17, 0)
    assert not _rule7_errors(body)
    # 夜卡不被前拽回白天。
    assert delivered["hotel-night-d7"].start_time == time(21, 0)


def test_turn_body_mutates_session_plan_too(_quiet):
    session = PlanSession(
        session_id="s-r87-turn", device_id="d1", state="ready", plan=_gap_plan()
    )

    _plan_turn_body(session, "ok", None, alternatives=False)

    stored = {i.item_id: i for i in session.plan.days[0].items}
    assert stored["v20"].start_time == time(17, 0)


class _Store:
    def __init__(self) -> None:
        self.saved = None

    def save(self, session) -> None:
        self.saved = session


class _Agent:
    pass


def test_save_session_persists_travel_gap_close_out(_quiet, monkeypatch):
    monkeypatch.setattr(
        plan_api, "_resync_engine_shuttle_timetable", lambda session: []
    )
    session = PlanSession(
        session_id="s-r87-save", device_id="d1", state="ready", plan=_gap_plan()
    )
    store = _Store()

    _save_session(_Agent(), store, session)

    assert store.saved is session
    saved = {i.item_id: i for i in session.plan.days[0].items}
    assert saved["v20"].start_time == time(17, 0)
