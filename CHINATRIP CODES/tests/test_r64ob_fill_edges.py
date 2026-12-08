# -*- coding: utf-8 -*-
"""R64ob 边缘行为补测（2026-11-30）——r56d_fill_scrub_fastpath 之外的
两条失败路径语义：

- 填充失败：原样返回会话盘引用、绝不挡出站、绝不抛错（scrub 对其是否
  就地生效由实现自选——幂等修正，不另钉）；
- 清零失败：副本原样交付（字段保留），调用方无感。
"""

from types import SimpleNamespace

import app.api.plan as plan_mod
import app.services.itinerary.legs as legs_mod
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _access_card(item_id, name, seq, km=3.3):
    c = VisitItem(
        item_id=item_id,
        name=name,
        day=3,
        seq=seq,
        category="sight",
        city="北京",
        location=GeoPoint(lon=116.4, lat=40.0),
    )
    c.next_leg_detail = {
        "mode": "access",
        "taxi_km": km,
        "taxi_minutes": 19,
        "taxi_cost": 14,
        "access_cost": 20,
        "options": [{"mode": "shuttle", "taxi_km": km, "taxi_minutes": 19}],
    }
    return c


def _out_chain_card(item_id="access-out-d3-1", service="慕田峪专线"):
    c = VisitItem(
        item_id=item_id,
        name="🚌 乘车前往慕田峪长城",
        day=3,
        seq=2,
        category="transfer",
        city="北京",
    )
    c.next_leg_detail = {
        "mode": "access",
        "service_name": service,
        "gateway": "东直门",
    }
    return c


def _board(seq=3):
    return VisitItem(
        item_id="taxi-board-d3-%d" % seq,
        name="🚕 打车前往乘车点",
        day=3,
        seq=seq,
        category="transfer",
        city="北京",
    )


def _board_day_plan():
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[
            DayPlan(
                day=3,
                base_city="北京",
                items=[
                    _access_card("v1", "鸟巢", 1),
                    _out_chain_card(),
                    _board(),
                ],
            )
        ],
    )


def test_fill_failure_returns_session_plan_without_raise(monkeypatch):
    """填充失败：原样返回会话盘引用（is 同一对象）、绝不挡出站、绝不抛错。"""

    def _boom(_sn, **kwargs):
        # 真实调用带 retime=...（R39c keep/both 判位），桩必须收，**kwargs
        # 让未来新增可选参数也不会再把「填充失败」测试变成 TypeError。
        raise RuntimeError("heal down")

    monkeypatch.setattr(plan_mod, "heal_free_meal_cards", _boom)
    plan = _board_day_plan()
    session = SimpleNamespace(session_id="s-1")
    resp = plan_mod._with_free_meal_fill(plan, session)
    assert resp is plan


def test_scrub_failure_does_not_block_outbound(monkeypatch):
    """清零失败不挡出站：副本原样交付（字段保留），调用方无感。"""

    def _boom(_p):
        raise RuntimeError("scrub down")

    monkeypatch.setattr(legs_mod, "_scrub_board_day_taxi_fields", _boom)
    plan = _board_day_plan()
    session = SimpleNamespace(session_id="s-1")
    resp = plan_mod._with_free_meal_fill(plan, session)
    assert resp is not plan
    assert resp.days[0].items[0].next_leg_detail["taxi_km"] == 3.3
