# -*- coding: utf-8 -*-
"""R72（2026-11-30 治本收口）：城际傍晚自愈接进新盘出站口。

此前 _heal_intercity_evening_stubs + _reseat_arrival_hotel_after_intercity
只挂在 GET 读闸与改乘/班次显式操作口——新生成的盘（/plan/start、确认轮、
换局、主车道）聊天首答仍带 09:00 早班桩，要刷新一次才被读闸改掉。
本文件钉住：①共享助手 _heal_intercity_at_turn 的守卫语义（plan 空/
keep/both 引擎盘跳过，与 GET 读闸同款）；②6 个出站口的接线不回潮
（源码门）；③heal 死代码（3 连 return）不回潮。
"""

from __future__ import annotations

import asyncio
import io
from pathlib import Path
from types import SimpleNamespace

import app.api.plan as plan_api
from app.api.plan import _heal_intercity_at_turn

_API_PLAN = (
    Path(__file__).resolve().parents[1] / "app" / "api" / "plan.py"
)


def _session(plan, sequence_choice=None):
    return SimpleNamespace(
        plan=plan, sequence_choice=sequence_choice, session_id="s-r72"
    )


def test_turn_heal_skips_when_plan_absent(monkeypatch):
    calls: list[str] = []

    async def _heal(session, agent):
        calls.append("heal")

        return []

    def _reseat(session, agent):
        calls.append("reseat")

        return []

    monkeypatch.setattr(plan_api, "_heal_intercity_evening_stubs", _heal)
    monkeypatch.setattr(plan_api, "_reseat_arrival_hotel_after_intercity", _reseat)
    asyncio.run(_heal_intercity_at_turn(_session(None), object()))
    assert calls == []


def test_turn_heal_skips_engine_keep_both(monkeypatch):
    calls: list[str] = []

    async def _heal(session, agent):
        calls.append("heal")

        return []

    def _reseat(session, agent):
        calls.append("reseat")

        return []

    monkeypatch.setattr(plan_api, "_heal_intercity_evening_stubs", _heal)
    monkeypatch.setattr(plan_api, "_reseat_arrival_hotel_after_intercity", _reseat)
    for choice in ("keep", "both"):
        calls.clear()
        asyncio.run(
            _heal_intercity_at_turn(_session(object(), choice), object())
        )
        assert calls == [], f"engine copy choice={choice} must not heal"


def test_turn_heal_runs_heal_then_reseat(monkeypatch):
    calls: list[str] = []

    async def _heal(session, agent):
        calls.append("heal")

        return ["healed"]

    def _reseat(session, agent):
        calls.append("reseat")

        return ["reseated"]

    monkeypatch.setattr(plan_api, "_heal_intercity_evening_stubs", _heal)
    monkeypatch.setattr(plan_api, "_reseat_arrival_hotel_after_intercity", _reseat)
    asyncio.run(_heal_intercity_at_turn(_session(object()), object()))
    assert calls == ["heal", "reseat"]


def test_turn_heal_wired_at_all_fresh_plan_exits():
    """源码门：6 个新盘出站口接线不回潮 + 助手守卫在位 + 死代码清零。"""
    raw = io.open(_API_PLAN, "rb").read().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    assert raw.count("await _heal_intercity_at_turn(session, agent)")  == 7
    assert raw.count("async def _heal_intercity_at_turn(") == 1
    # GET 读闸同款守卫（keep/both 引擎盘跳过）在助手内
    helper_src = raw.split("async def _heal_intercity_at_turn")[1].split("async def")[0]
    assert 'in ("keep", "both")' in helper_src
    # heal 尾部 3 连死 return 不回潮
    assert (nl + "    return notes" + nl + "    return notes") not in raw