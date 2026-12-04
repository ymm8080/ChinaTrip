# -*- coding: utf-8 -*-
"""快路径的接驳感知容量（R88c）。

背景：`wish_fast` 全文没有 access/shuttle 概念，`_build_item` 只取
`suggested_duration_min` 当占用时长。慕田峪这类「班次型远郊点」单程专线
90 分钟 + 末段 8 分钟 + 候车，往返约 4 小时，真实占用是一整天；快路径按
4 小时算容量，于是「排得下/排不下」这个判定本身就是错的，让位额度 3 张
也是按市内景点拍的。

本文件锁四件事：
1. 档案源注入后，快路径落的卡必须挂上接驳链（与引擎同一口径）；
2. 班次表注入后，卡必须被钉进班次窗——班次型远郊点不可能排到下午；
3. 整日量级件的让位额度按占用给，不再固定 3 张；
4. 未注入档案（测试/离线）时行为与改动前完全一致——不许隐式读库。
"""

from __future__ import annotations

import pytest

from app.services import poi_access
from app.services.access_services import configure_store as configure_services
from app.services.agent.wish_fast import (
    _MAX_EVICT,
    _MAX_EVICT_FULL_DAY,
    _max_evict_for,
    _round_trip_access_minutes,
    place_wish,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)

# 慕田峪长城（北京怀柔）：坐标与接驳参数取自线上档案口径——
# 单程专线 90 分钟、景区末段 8 分钟、候车 30 分钟。
_MUTIANYU = GeoPoint(lon=116.5598, lat=40.4267)
_WANGFUJING = GeoPoint(lon=116.4104, lat=39.9149)
_TIANANMEN = GeoPoint(lon=116.3974, lat=39.9087)

_MT_PROFILE = {
    "to_poi": "慕田峪长城",
    "access_mode": "shuttle",
    "access_service_minutes": 90,
    "access_wait_minutes": 30,
    "access_last_mile_minutes": 8,
    "access_boarding_lon": 116.3982,
    "access_boarding_lat": 39.8988,
    "poi_lon": _MUTIANYU.lon,
    "poi_lat": _MUTIANYU.lat,
}

#: 前门旅游专线实测行（与 tests/test_leg_fares.py 的 _svc_row 同源）：
#: 去程 07:30/08:30/09:30/10:30，回程 14:30/15:30/16:30，车上 90 分钟。
_MT_SERVICE = {
    "city": "北京",
    "poi_name": "慕田峪长城",
    "mode": "shuttle",
    "service_name": "前门旅游专线",
    "operator": "北京旅游集散中心",
    "boarding_stop": "前门大街北口",
    "boarding_lon": 116.3982,
    "boarding_lat": 39.8988,
    "alight_stop": "慕田峪长城 P1/P4 停车场",
    "outbound_times": ["07:30", "08:30", "09:30", "10:30"],
    "outbound_first": None,
    "outbound_last": None,
    "outbound_frequency_minutes": None,
    "ride_minutes": 90,
    "return_times": ["14:30", "15:30", "16:30"],
    "return_first": None,
    "return_last": "16:30",
    "return_frequency_minutes": None,
    "return_ride_minutes": None,
    "return_arrive_last": None,
    "fare_cny": 80.0,
    "fare_kind": "round_trip",
    "fare_note": "往返车费 80 元",
    "ticket_channel": None,
    # 严格官方行闸（access_services.STRICT_OFFICIAL）：只有官方核实的
    # 时刻才允许吃接驳链，缺这两栏整行会被丢弃、退回打车模型。
    "official_status": "verified",
    "window_source": "official",
}


class _FakeProfileStore:
    """假档案源（poi_access.configure_profiles 的入参形状）。"""

    def __init__(self, profiles):
        self._profiles = profiles

    def access_profiles(self, cities=None):
        return dict(self._profiles)


class _FakeServiceStore:
    """假班次源（access_services.configure_store 的入参形状）。"""

    def __init__(self, rows):
        self._rows = rows

    def access_services(self, cities=None):
        return [dict(r) for r in self._rows]


def _reset():
    poi_access.configure_profiles(None)
    poi_access._CITY_PROFILE_CACHE.clear()
    configure_services(None)


@pytest.fixture
def full_access_chain():
    """生产同款：档案源 + 班次表都注入（plan.py 初始化时的两次 configure）。"""
    _reset()
    poi_access.configure_profiles(
        _FakeProfileStore({("北京", "慕田峪长城"): dict(_MT_PROFILE)})
    )
    poi_access._CITY_PROFILE_CACHE.clear()
    configure_services(_FakeServiceStore([_MT_SERVICE]))
    try:
        yield
    finally:
        _reset()


@pytest.fixture
def without_profile():
    _reset()
    try:
        yield
    finally:
        _reset()


def _visit(name: str, location: GeoPoint, day: int, *, dur: int = 90, tier: int = 10):
    return VisitItem(
        item_id=f"v-{name}",
        name=name,
        city="北京",
        day=day,
        duration_minutes=dur,
        location=location,
        category="sight",
        tier=tier,
    )


def _plan(day_items: dict[int, list[VisitItem]]) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-access-capacity",
        cities=["北京"],
        days=[
            DayPlan(day=no, base_city="北京", items=list(items))
            for no, items in day_items.items()
        ],
    )


def _mutianyu_poi() -> dict:
    return {
        "source_poi_id": "ct_北京_mutianyu",
        "name": "慕田峪长城",
        "city": "北京",
        "category": "sight",
        "source": "amap",
        "location": [_MUTIANYU.lon, _MUTIANYU.lat],
        "suggested_duration_min": 240,
    }


def _placed(plan: ItineraryPlan, item_id: str) -> VisitItem:
    return next(
        i for d in plan.days for i in d.items if getattr(i, "item_id", None) == item_id
    )


# --- 1. 档案注入 → 必须挂上接驳链 --------------------------------------------


def test_fast_wish_attaches_shuttle_chain(full_access_chain):
    plan = _plan({1: [_visit("天安门", _TIANANMEN, 1)], 2: []})
    placement = place_wish(
        plan, name="慕田峪长城", poi=_mutianyu_poi(), city="北京", item_id="v-mt"
    )
    assert placement is not None
    item = _placed(placement.plan, "v-mt")
    assert item.access_mode == "shuttle"
    assert item.access_service_minutes == 90
    assert item.access_wait_minutes == 30
    assert item.access_last_mile_minutes == 8
    # 往返 = 2×(车上+末段+候车) = 2×128 = 256 → 整日量级
    assert _round_trip_access_minutes(item) == 256
    assert _max_evict_for(item) == _MAX_EVICT_FULL_DAY


# --- 2. 班次表注入 → 必须被钉进班次窗 ----------------------------------------


def test_fast_wish_pins_scheduled_access_into_service_window(full_access_chain):
    """班次型远郊点绝不该被顺排到下午：07:30–10:30 才有车去。"""
    plan = _plan(
        {
            1: [
                _visit("天安门", _TIANANMEN, 1, dur=120),
                _visit("王府井", _WANGFUJING, 1, dur=120),
            ],
            2: [],
        }
    )
    placement = place_wish(
        plan, name="慕田峪长城", poi=_mutianyu_poi(), city="北京", item_id="v-mt"
    )
    assert placement is not None
    item = _placed(placement.plan, "v-mt")
    assert item.access_depart_times == ["07:30", "08:30", "09:30", "10:30"]
    assert item.start_time is not None
    # 首班 07:30 + 车上 90 + 末段 8 = 09:08 最早到达；任何晚于半天的起点都是错判
    assert item.start_time.hour < 12


# --- 3. 让位额度按占用给 ------------------------------------------------------


def test_round_trip_installs_only_for_scheduled_access():
    """市内点恒为 0（继续走打车模型）；缺班次分钟数也按 0 处理，不猜。"""
    city_item = _visit("王府井", _WANGFUJING, 1)
    assert _round_trip_access_minutes(city_item) == 0

    no_service = _visit("慕田峪长城", _MUTIANYU, 1)
    no_service.access_mode = "shuttle"
    no_service.access_service_minutes = None
    assert _round_trip_access_minutes(no_service) == 0


def test_full_day_item_gets_full_day_eviction_budget(full_access_chain):
    """一天被 5 张市内弱卡塞满（5×150=750 分钟，已顶满日窗）时：
    整日件要么老实返回 None 交回主车道，要么清掉的卡多于旧额度 3 张——
    绝不允许「让位 3 张就宣布排进去了」。"""
    stuffed = [_visit(f"市内点{i}", _WANGFUJING, 1, dur=150, tier=11) for i in range(5)]
    plan = _plan({1: stuffed})
    placement = place_wish(
        plan, name="慕田峪长城", poi=_mutianyu_poi(), city="北京", item_id="v-mt"
    )
    if placement is None:
        return  # 诚实交回主车道，可接受
    assert len(placement.removed) > _MAX_EVICT
    item = _placed(placement.plan, "v-mt")
    assert item.start_time is not None
    # 让位后当天不该留下没时刻的卡（H5 诚实口径）
    day = next(d for d in placement.plan.days if d.day == item.day)
    untimed = [
        i for i in day.items if isinstance(i, VisitItem) and i.start_time is None
    ]
    assert untimed == []


# --- 4. 未注入档案 → 行为与改动前一致 ----------------------------------------


def test_fast_wish_without_profiles_keeps_taxi_behaviour(without_profile):
    plan = _plan({1: [_visit("天安门", _TIANANMEN, 1)], 2: []})
    placement = place_wish(
        plan, name="慕田峪长城", poi=_mutianyu_poi(), city="北京", item_id="v-mt"
    )
    assert placement is not None
    item = _placed(placement.plan, "v-mt")
    assert item.access_mode is None
    assert _round_trip_access_minutes(item) == 0
    assert _max_evict_for(item) == _MAX_EVICT
