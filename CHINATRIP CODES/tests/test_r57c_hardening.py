# -*- coding: utf-8 -*-
"""R57c 部署硬化测试（2026-11-30 worktree 重放版）：

- C-6 annotate/读路径双 scrub：当日存在 taxi-board-* 且去程接驳链在场
  （access-out-* 明细带 service_name，与前端 chainOnOutboundCard 同口径）
  时，同日其它卡出向接驳明细打车段清零；回城明细、无链盘面零扰动。
- C-7 /h5 静态响应 Cache-Control: no-cache（tip 已由并行会话提交，本测钉住）。
- C-4 手动改乘守卫/回改归并行 63ed61b4（其自带 3 测），此处不重复。
"""

from fastapi.testclient import TestClient

from app.main import app
from app.services.itinerary import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)
from app.services.itinerary.legs import _scrub_board_day_taxi_fields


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


def _ret_card():
    c = VisitItem(
        item_id="v9",
        name="回城卡",
        day=3,
        seq=9,
        category="sight",
        city="北京",
    )
    c.next_leg_detail = {
        "mode": "access",
        "direction": "return",
        "taxi_km": 9.9,
        "taxi_minutes": 30,
        "taxi_cost": 27,
    }
    return c


def test_scrub_on_board_day_with_out_chain():
    plan = ItineraryPlan(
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
                    _ret_card(),
                ],
            )
        ],
    )
    _scrub_board_day_taxi_fields(plan)
    items = plan.days[0].items
    assert items[0].next_leg_detail["taxi_km"] == 0.0
    assert items[0].next_leg_detail["taxi_minutes"] == 0
    assert items[0].next_leg_detail["options"][0]["taxi_km"] == 0.0
    # 回城明细不动（R62 口径：回城尾段打车行保留）
    assert items[3].next_leg_detail["taxi_km"] == 9.9


def test_scrub_skips_board_day_without_out_chain():
    """legacy 盘面（board 日但无 access-out 去程链）：晨卡自出整块链，
    打车行有消费方——不清。"""
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[
            DayPlan(
                day=3,
                base_city="北京",
                items=[_access_card("v1", "鸟巢", 1), _board()],
            )
        ],
    )
    _scrub_board_day_taxi_fields(plan)
    assert plan.days[0].items[0].next_leg_detail["taxi_km"] == 3.3


def test_no_board_no_scrub():
    plan = ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[
            DayPlan(
                day=3,
                base_city="北京",
                items=[_access_card("v1", "鸟巢", 1), _out_chain_card()],
            )
        ],
    )
    _scrub_board_day_taxi_fields(plan)
    assert plan.days[0].items[0].next_leg_detail["taxi_km"] == 3.3


def test_h5_static_responses_carry_no_cache():
    """C-7：/h5 静态响应必须带 Cache-Control: no-cache（毒缓存副本坑）。"""
    client = TestClient(app)
    r = client.get("/h5/")
    assert r.status_code == 200
    assert "no-cache" in (r.headers.get("cache-control") or "").lower()
    r2 = client.get("/h5/index.html")
    assert "no-cache" in (r2.headers.get("cache-control") or "").lower()


def test_get_read_path_wires_scrub():
    """读路径接线源码门：_plan_turn_body 组装前调 scrub（R58b 回灌在其后
    发生会被它洗掉）。"""
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    legs_src = io.open(
        os.path.join(root, "app", "services", "itinerary", "legs.py"),
        encoding="utf-8",
    ).read()
    api_src = io.open(
        os.path.join(root, "app", "api", "plan.py"),
        encoding="utf-8",
    ).read()
    assert "与前端 chainOnOutboundCard 同口径" in legs_src
    assert "_scrub_bdt(_resp_final)" in api_src
    assert (
        'body["plan"] = _with_free_meal_fill(_resp_plan, session)'
        in api_src
    )
    # 无条件填充回归门：条件分支形态不得回潮
    assert (
        'if alternatives:\n            body["plan"] = _with_free_meal_fill'
        not in api_src
    )
