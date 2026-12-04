# -*- coding: utf-8 -*-
"""出站包交付闸回归（2026-12-04 实报「一开规划就 确认失败：http_500」）。

事故链：556ca722 在 `_plan_turn_body` 装配尾部加了「地址/营业时间读库兜底」，
里面引用了本函数并不存在的 `agent` 与 `session_id`（import 还写在 try 外）。
NameError 从 `POST /plan/{id}/sites/confirm` 与 `GET /plan/{id}` 的交付包直接
冒到 ASGI，用户看到「❌ 确认失败：http_500」，而会话其实已经落盘成 ready
（`_save_session` 在 `_plan_turn_body` 之前）——「失败」纯属包装层自伤。

本测试锁三件事：
1. 兜底真的接线：plan 里缺地址的卡由进程级 store 补齐（而不是被 except 吞掉）；
2. `session.plan is None` 的出站（清单确认/clarify）不因 R87 收口闸抛
   AttributeError（heal_leg_gaps(None).days 同型 500）；
3. 源码里不允许再出现未定义名调用（`agent.poi_details` / `noqa: F821`）。
"""

from __future__ import annotations

import inspect
from datetime import time as _t

import pytest
from app.api import plan as plan_api
from app.api.plan import _plan_turn_body
from app.services.itinerary.models import DayPlan, ItineraryPlan, VisitItem
from app.services.trip_orchestrator.session import PlanSession


class FakeDetailStore:
    """只实现补链读口（get / get_by_name）。"""

    def __init__(self, by_id=None):
        self._by_id = by_id or {}

    def get(self, source_poi_id):
        return self._by_id.get(source_poi_id)

    def get_by_name(self, city, name):
        return None


def _plan() -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-turn-body",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    VisitItem(
                        item_id="v1",
                        name="天坛",
                        city="北京",
                        day=1,
                        category="attraction",
                        duration_minutes=120,
                        start_time=_t(9, 0),
                        end_time=_t(11, 0),
                        poi_id="unesco_Q125445",
                        address=None,
                    )
                ],
            )
        ],
    )


@pytest.fixture()
def _quiet_turn_helpers(monkeypatch):
    """把出站链上的 DB/网络重活换成 no-op，只留地址兜底这一段真跑。"""
    monkeypatch.setattr(plan_api, "heal_item_ids", lambda session: None)
    monkeypatch.setattr(plan_api, "heal_meal_cards", lambda session: None)
    monkeypatch.setattr(plan_api, "heal_non_meal_meal_cards", lambda session: None)
    monkeypatch.setattr(
        plan_api, "heal_arrival_light", lambda plan, reconcile=True: None
    )
    monkeypatch.setattr(plan_api, "_open_meal_leg_gaps", lambda plan: [])
    monkeypatch.setattr(plan_api, "enforce_entry_gate", lambda plan: [])
    monkeypatch.setattr(
        plan_api, "annotate_legs", lambda plan, only_missing=False: 0
    )
    monkeypatch.setattr(plan_api, "_audit_must_coverage", lambda session: None)
    monkeypatch.setattr(plan_api, "_with_free_meal_fill", lambda plan, session: plan)
    monkeypatch.setattr(plan_api, "_with_gap_bridges", lambda plan: plan)
    monkeypatch.setattr(plan_api, "_plan_for_response", lambda plan: plan)

    import app.services.agent.plan as agent_plan

    monkeypatch.setattr(agent_plan, "_apply_flag_schedule", lambda plan: None)


def test_turn_body_fills_address_from_process_store(monkeypatch, _quiet_turn_helpers):
    """兜底必须真的调用进程级 store——改回 agent.poi_details/删掉调用即失败。"""
    session = PlanSession(session_id="s1", device_id="d1", state="ready", plan=_plan())
    store = FakeDetailStore(
        by_id={"unesco_Q125445": {"address": "北京市东城区天坛路甲1号"}}
    )
    monkeypatch.setattr(plan_api, "get_poi_detail_store", lambda: store)

    body = _plan_turn_body(
        session, "ok", None, alternatives=False, _r87_guard=False
    )

    item = body["plan"].days[0].items[0]
    assert item.address == "北京市东城区天坛路甲1号"


def test_turn_body_without_plan_does_not_raise():
    """site_confirm/clarify 这类无盘出站：R87 收口闸必须跳过，不能 500。"""
    session = PlanSession(
        session_id="s2",
        device_id="d1",
        state="site_confirm",
        pending_sites=["天坛", "故宫博物院"],
        pending_sites_source="link",
    )

    body = _plan_turn_body(session, None, None)

    assert body["state"] == "site_confirm"
    assert body["sites"] == ["天坛", "故宫博物院"]
    assert "plan" not in body


def test_turn_body_source_has_no_undefined_name_calls():
    """源码门：交付包里不许再出现未定义名 / F821 豁免（本次 500 的真因）。"""
    src = inspect.getsource(plan_api)
    assert "agent.poi_details" not in src
    assert "noqa: F821" not in src

    body_src = inspect.getsource(_plan_turn_body)
    assert "_fill_detail_from_store(session.plan, get_poi_detail_store())" in body_src
