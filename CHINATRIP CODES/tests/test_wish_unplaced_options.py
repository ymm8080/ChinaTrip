# -*- coding: utf-8 -*-
"""排不下时给具体方案（R88d）。

R86 的 `_unplaced_wish_note` 只说「可以指定哪天去、加一天，或说换掉哪个
景点」——全是方向，不给答案。快路径明明有整张 plan，应该直接算出
「哪天最空 / 加一天装不装得下 / 撤哪几张能腾位」，让附言给用户可点选项。

本文件锁三件事：
1. 选项计算只读不写，且接驳件的「占一整天」要进有效时长；
2. 附言带上具体天号/小时数/可撤卡名，旧 diag 无 options 时措辞不变；
3. try_fast_wish 排不下时确实把 options 写进 diag（不是只算不用）。
"""

from __future__ import annotations

import asyncio

import pytest

from app.services import poi_access
from app.services.agent import wish_fast
from app.services.agent.wish_fast import _unplaced_options
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.trip_orchestrator.conversation import _unplaced_wish_note
from tests.test_wish_fast_access_capacity import (
    _MT_PROFILE,
    _MT_SERVICE,
    _FakeProfileStore,
    _FakeServiceStore,
)

_MUTIANYU = GeoPoint(lon=116.5598, lat=40.4267)
_GUOMAO = GeoPoint(lon=116.4074, lat=39.9042)


@pytest.fixture
def full_access_chain():
    poi_access.configure_profiles(
        _FakeProfileStore({("北京", "慕田峪长城"): dict(_MT_PROFILE)})
    )
    poi_access._CITY_PROFILE_CACHE.clear()
    from app.services.access_services import configure_store

    configure_store(_FakeServiceStore([_MT_SERVICE]))
    try:
        yield
    finally:
        poi_access.configure_profiles(None)
        poi_access._CITY_PROFILE_CACHE.clear()
        configure_store(None)


def _visit(name: str, day: int, dur: int, *, tier: int = 10, pinned: bool = False):
    return VisitItem(
        item_id=f"v-{name}-{day}",
        name=name,
        city="北京",
        day=day,
        duration_minutes=dur,
        location=_GUOMAO,
        category="sight",
        tier=tier,
        pinned=pinned,
    )


def _plan() -> ItineraryPlan:
    """第 1 天 4 张（其中一张钉住不能撤），第 2 天 1 张。"""
    return ItineraryPlan(
        itinerary_id="it-unplaced-options",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    _visit("故宫", 1, 180, tier=2),
                    _visit("景山", 1, 60, tier=11),
                    _visit("北海", 1, 90, tier=11),
                    _visit("用户钉住的馆", 1, 120, tier=11, pinned=True),
                ],
            ),
            DayPlan(day=2, base_city="北京", items=[_visit("天坛", 2, 120, tier=5)]),
        ],
    )


def _poi() -> dict:
    return {
        "name": "慕田峪长城",
        "city": "北京",
        "category": "sight",
        "location": [_MUTIANYU.lon, _MUTIANYU.lat],
        "suggested_duration_min": 240,
    }


# --- 1. 选项计算 --------------------------------------------------------------


def test_options_pick_emptiest_day_and_name_removable_cards(full_access_chain):
    plan = _plan()
    before = [(d.day, [i.name for i in d.items]) for d in plan.days]
    opts = _unplaced_options(plan, city="北京", poi=_poi())

    assert opts["least_day"] == 2  # 1 个景点 vs 第 1 天 4 个
    assert opts["least_visits"] == 1
    assert opts["least_hours"] == 2.0
    # 240 游览 + 2×(90 专线+30 候车+8 末段) = 496 分钟 ≈ 8.3 小时
    assert opts["effective_hours"] == 8.3
    assert opts["add_day_fits"] is True
    assert opts["swap_helps"] is True  # 750-120=630min 空档已够 496min
    # 最空那天只有 1 张、且是低档可撤卡
    assert opts["weak"] == ["天坛"]
    # 纯读盘：算完选项不许动盘
    assert [(d.day, [i.name for i in d.items]) for d in plan.days] == before


def test_options_skip_pinned_cards(full_access_chain):
    """第 1 天最空时也不能把用户钉住的卡列成「换掉」。"""
    plan = ItineraryPlan(
        itinerary_id="it-pinned-only",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[_visit("用户钉住的馆", 1, 60, tier=11, pinned=True)],
            )
        ],
    )
    opts = _unplaced_options(plan, city="北京", poi=_poi())
    assert opts["weak"] == []
    assert opts["least_day"] == 1


# --- 2. 附言格式 --------------------------------------------------------------


def test_note_gives_concrete_options(full_access_chain):
    opts = _unplaced_options(_plan(), city="北京", poi=_poi())
    note = _unplaced_wish_note(
        {
            "unplaced": {
                "name": "慕田峪长城",
                "city": "北京",
                "duration_min": 240,
                "options": opts,
            }
        }
    )
    assert "慕田峪长城" in note
    assert "第 2 天最空" in note
    assert "8.3" in note  # 接驳后的实际占用
    assert "加一天装得下" in note
    assert "天坛" in note  # 具体可撤卡，不是「换掉哪个景点」


def test_swap_advice_not_given_when_it_cannot_free_enough(full_access_chain):
    """撤掉最弱两张仍不够时，不许说「换掉就能腾位」这种空头支票。"""
    plan = ItineraryPlan(
        itinerary_id="it-tight",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    _visit("钉住的大卡", 1, 700, tier=11, pinned=True),
                    _visit("可撤小卡甲", 1, 60, tier=11),
                    _visit("可撤小卡乙", 1, 60, tier=11),
                ],
            )
        ],
    )
    opts = _unplaced_options(plan, city="北京", poi=_poi())
    # 空档 750-820→0，撤掉两张 60min 也远不够 496min
    assert opts["swap_helps"] is False
    note = _unplaced_wish_note(
        {
            "unplaced": {
                "name": "慕田峪长城",
                "city": "北京",
                "duration_min": 240,
                "options": opts,
            }
        }
    )
    assert "还不够" in note
    assert "腾位" not in note


def test_note_without_options_keeps_legacy_wording():
    """旧调用方/既有测试只给 name/city/duration_min，措辞不许漂移。"""
    note = _unplaced_wish_note(
        {"unplaced": {"name": "慕田峪长城", "city": "北京", "duration_min": 240}}
    )
    assert "北京的天数已经排满" in note
    assert "可以指定哪天去、加一天，或说换掉哪个景点" in note
    assert "第 2 天" not in note


# --- 3. try_fast_wish 确实写 options -----------------------------------------


class _FakeAgent:
    def alloc_item_id(self, plan):
        return "v-new"


def test_try_fast_wish_writes_options_into_diag(monkeypatch, full_access_chain):
    plan = _plan()

    class _Session:
        def __init__(self, plan):
            self.plan = plan
            self.state = "ready"
            self.cities = ["北京"]
            self.pending_sites = None
            self.pending_wish_cities = None
            self.history = []

    async def _resolve(agent, session, name, *, allow_network):
        return _poi(), "北京"

    monkeypatch.setattr(wish_fast, "_resolve_poi", _resolve)
    monkeypatch.setattr(wish_fast, "place_wish", lambda *a, **kw: None)

    diag: dict = {}
    out = asyncio.run(
        wish_fast.try_fast_wish(
            _FakeAgent(), _Session(plan), "加 慕田峪长城", diag=diag
        )
    )
    assert out is None  # 排不下 → 交主车道
    assert diag["unplaced"]["name"] == "慕田峪长城"
    assert diag["unplaced"]["options"]["least_day"] == 2
    note = _unplaced_wish_note(diag)
    assert "第 2 天最空" in note and "天坛" in note
