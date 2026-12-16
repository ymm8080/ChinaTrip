# -*- coding: utf-8 -*-
"""R56d 补（2026-11-30）：①_with_free_meal_fill 出站副本交付前统一清
board-day 打车段（单点覆盖全部出站口——heal 的尾部全量 annotate 会把打车段
重算回来，实录 hotel-morning-d2 0.98km）；②消息回合快路径（alternatives=
False，心愿回合跳备选装配）同样走填充——此前被 if alternatives 闸掉，
回合内自由餐卡暂时无推荐、刷新才恢复。"""

import re

from app.api import plan as planmod
from app.services.itinerary import (
    DayPlan,
    ItineraryPlan,
    VisitItem,
)


def _morning_with_taxi():
    m = VisitItem(
        item_id="hotel-morning-d3",
        name="🏨 从酒店出发",
        day=3,
        seq=1,
        category="hotel",
        city="北京",
    )
    m.next_leg_detail = {
        "mode": "access",
        "taxi_km": 0.98,
        "taxi_minutes": 31,
        "taxi_cost": 13,
    }
    return m


def _out_chain_card():
    c = VisitItem(
        item_id="access-out-hotel-morning-d3",
        name="🚌 乘车前往慕田峪长城",
        day=3,
        seq=2,
        category="transfer",
        city="北京",
    )
    c.next_leg_detail = {"mode": "access", "service_name": "慕田峪专线"}
    return c


def _board():
    return VisitItem(
        item_id="taxi-board-hotel-morning-d3",
        name="🚕 打车前往乘车点",
        day=3,
        seq=3,
        category="transfer",
        city="北京",
    )


def _plan():
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[
            DayPlan(
                day=3,
                base_city="北京",
                items=[_morning_with_taxi(), _out_chain_card(), _board()],
            )
        ],
    )


class _Session:
    session_id = "r56d-fill"


def test_fill_scrubs_board_day_taxi_on_response_copy(monkeypatch):
    monkeypatch.setattr(planmod, "heal_free_meal_cards", lambda sn, **kwargs: None)
    plan = _plan()
    out = planmod._with_free_meal_fill(plan, _Session())
    m = out.days[0].items[0]
    assert m.next_leg_detail["taxi_km"] == 0.0
    assert m.next_leg_detail["taxi_minutes"] == 0
    # 填充只落 deepcopy 出站副本——入参（会话盘侧）原对象不动
    assert plan.days[0].items[0].next_leg_detail["taxi_km"] == 0.98


def test_turn_exit_fills_unconditionally():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "api" / "plan.py").read_text(
        encoding="utf-8"
    )
    # 快路径不再被 if alternatives 闸掉（回合内自由餐卡暂时无推荐）
    assert (
        'if alternatives:\n            body["plan"] = _with_free_meal_fill' not in src
    )
    assert src.count('body["plan"] = _with_free_meal_fill(_resp_plan, session)') == 1
    # fill 出站副本交付前统一清 board-day 打车段（实现无关锚：scrub 调用必须
    # 在 fill 函数体内，作用于出站副本）
    fill_head = src.index("def _with_free_meal_fill(")
    fill_end = src.index("def _plan_for_response(")
    assert re.search(r"_scrub_bdt\(_resp", src[fill_head:fill_end])
