# -*- coding: utf-8 -*-
"""2026-12-13 慕田峪落单案（会话 8ce9ed1f）：最高优先级远郊必去不得落单。

事故链（9 天 北京/西安/上海，38 必去，慕田峪 tier 1 / site_rank 0）：
远郊日午餐占位卡被物化成离景区最近的城区店（那家小馆·798艺术区店，
~50km）→ 卡上坐标造出「798 → 慕田峪打车 188 分钟」假腿 → heal_leg_gaps
从晚点卡清起，把慕田峪清成无时刻 → 兜底排程排不回 → demote 落想去；
名录秩 10 的老北京胡同游坐进了它的位置。

三道收口的契约：
- A  assembly/meal_fill.fill_placeholder_meals：就近闸（前后站 2.5km 内
   才物化，与引擎绑定餐硬闸同半径）——远郊日午餐不再挂城区店；
- B1 agent.plan.heal_leg_gaps：违规对是「落单餐厅 → 必去」时让位的是
   餐厅（退回占位餐卡），必去照旧由兜底排程按班次坐回；
- B2 hotfix_1117.reseat_stranded_remote_musts（读闸首道）：远郊必去落单
   回座——unplaced 必去 + 当天孤儿班车卡签名 → 按班次回座、其后卡顺延。
   存量会话打开即自愈，幂等。
"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

import pytest

from app.services.agent.plan import heal_leg_gaps
from app.services.itinerary.hotfix_1117 import (
    STRANDED_MEAL_LEG_MIN,
    neutralize_stranded_restaurant,
    reseat_stranded_remote_musts,
    stranded_meal_yields,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    UnplacedCandidate,
    VisitItem,
)
from app.services.itinerary.rules import travel_gap_violations
from app.services.trip_solver.assembly.meal_fill import (
    MEAL_FILL_NEAR_KM,
    fill_placeholder_meals,
)
from app.services.trip_solver.model.c09_c16 import MEAL_NEAR_SIGHT_KM

MUTIANYU = "慕田峪长城"
MUTIANYU_LOC = (116.55980232499265, 40.426661851582196)  # 渤海镇慕田峪村
BOARDING_LOC = (116.398256, 39.898886)  # 前门大街北口（北京旅游集散中心发车点）
NA_JIA_LOC = (116.49715, 39.98427)  # 那家小馆(798艺术区店)
HUTONG_LOC = (116.38983102932275, 39.9337858877593)  # 老北京胡同游（前海西街）
LAN_SONG_LOC = (116.48212437881682, 39.97633171218387)  # 蘭頌餐厅

#: 慕田峪前门旅游专线（真档案口径：09:30 班 + 90 车上 + 8 落客 = 11:08 到站；
#: 首末班整数字段与时刻表同源——legs._access_attach 落卡口径，
#: _pin_service_windows 按整数字段认窗；游览时长 240 与 unplaced 档案一致）
_ACCESS = dict(
    duration_minutes=240,
    access_mode="shuttle",
    access_depart_first=7 * 60 + 30,
    access_depart_last=10 * 60 + 30,
    access_boarding=GeoPoint(lon=BOARDING_LOC[0], lat=BOARDING_LOC[1]),
    access_service_minutes=98,
    access_taxi_minutes=15,
    access_wait_minutes=60,
    access_last_mile_minutes=8,
    access_service_name="前门旅游专线（前门大街北口）",
    access_ride_minutes=90,
    access_boarding_stop="前门大街北口（北京旅游集散中心发车点）",
    access_operator="北京旅游集散中心",
    access_depart_times=["07:30", "08:30", "09:30", "10:30"],
    access_return_times=["14:30", "15:30", "16:30"],
)


def _mins(t: time) -> int:
    return t.hour * 60 + t.minute


def _at(minutes: int) -> time:
    return time(minutes // 60, minutes % 60)


def _card(
    item_id,
    name,
    *,
    start=None,
    end=None,
    cat="historic",
    loc=None,
    must=False,
    site_rank=None,
    pinned=False,
    day=3,
    **extra,
) -> VisitItem:
    dur = extra.pop("duration_minutes", None)
    if start is not None and end is not None:
        dur = _mins(end) - _mins(start)
    return VisitItem(
        item_id=item_id,
        name=name,
        poi_id=None if cat in ("food", "hotel", "transfer") else f"poi-{item_id}",
        category=cat,
        city="北京",
        day=day,
        start_time=start,
        end_time=end,
        duration_minutes=dur,
        location=GeoPoint(lon=loc[0], lat=loc[1]) if loc else None,
        must=must,
        site_rank=site_rank,
        pinned=pinned,
        **extra,
    )


def _hotel(kind: str, start: time, end: time | None = None) -> VisitItem:
    return _card(
        f"hotel-{kind}-d3",
        "🏨 从酒店出发" if kind == "morning" else "🏨 回酒店·夜间休息",
        start=start,
        end=end or start,
        cat="hotel",
    )


def _shuttle() -> VisitItem:
    """引擎去程班车卡（access-out-v7）：09:30 班，98 分钟到站。"""
    return _card(
        "access-out-v7",
        "🚌 去程 · 前门大街北口（北京旅游集散中心发车点） → 班车约98分",
        start=time(9, 30),
        end=time(11, 8),
        cat="transfer",
        synthetic=True,
        access_mode="access",
    )


def _mutianyu(start=None, end=None) -> VisitItem:
    return _card(
        "v7",
        MUTIANYU,
        start=start,
        end=end,
        loc=MUTIANYU_LOC,
        must=True,
        site_rank=0,
        opening_hours="周一至周日 08:00-17:30",
        remote=True,
        **_ACCESS,
    )


def _na_jia_lunch(start=time(11, 15), end=time(12, 0)) -> VisitItem:
    """被物化成城区店的午餐卡（事故形态：坐标在 798 艺术区）。"""
    card = _card(
        "meal-lunch-3",
        "那家小馆(798艺术区店)",
        start=start,
        end=end,
        cat="food",
        loc=NA_JIA_LOC,
    )
    card.poi_id = "poi-najia"
    card.anchor_location = GeoPoint(lon=NA_JIA_LOC[0], lat=NA_JIA_LOC[1])
    return card


def _hutong(start=None, end=None) -> VisitItem:
    return _card(
        "v8",
        "老北京胡同游",
        start=start,
        end=end,
        loc=HUTONG_LOC,
        must=True,
        site_rank=10,
        opening_hours="周一至周日 00:00-24:00",
    )


def _lan_song_dinner(start=None, end=None) -> VisitItem:
    card = _card(
        "meal-dinner-3",
        "蘭頌餐厅",
        start=start,
        end=end,
        cat="food",
        loc=LAN_SONG_LOC,
    )
    card.poi_id = "poi-lansong"
    card.anchor_location = GeoPoint(lon=LAN_SONG_LOC[0], lat=LAN_SONG_LOC[1])
    return card


def _plan(day_items, *, unplaced=()) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-mutianyu-seat",
        cities=["北京"],
        days=[DayPlan(day=3, base_city="北京", items=list(day_items))],
        assumptions=[],
        unplaced=list(unplaced),
    )


def _mutianyu_unplaced() -> UnplacedCandidate:
    return UnplacedCandidate(
        name=MUTIANYU,
        poi_id="ct_北京_8",
        category="historic",
        duration_minutes=240,
        location=GeoPoint(lon=MUTIANYU_LOC[0], lat=MUTIANYU_LOC[1]),
        city="北京",
        day_hint=3,
        reason="must_unseated",
        must=True,
        opening_hours="周一至周日 08:00-17:30",
    )


def _day_visits(plan: ItineraryPlan) -> list[VisitItem]:
    return [i for i in plan.days[0].items if isinstance(i, VisitItem)]


#: 事故当天的引擎原始形态：午餐（后被物化成城区店）排在游览之前。
def _incident_day_items() -> list:
    return [
        _hotel("morning", time(8, 45)),
        _shuttle(),
        _na_jia_lunch(),
        _mutianyu(time(12, 8), time(16, 8)),
        _hutong(time(18, 16), time(19, 46)),
        _lan_song_dinner(time(20, 16), time(21, 1)),
        _hotel("night", time(21, 31)),
    ]


#: 存量会话落库形态（heal 已把慕田峪清掉、降级落 unplaced）。
def _saved_day_items() -> list:
    return [
        _hotel("morning", time(8, 45)),
        _shuttle(),
        _hutong(time(11, 38), time(13, 8)),
        _lan_song_dinner(time(18, 8), time(18, 53)),
        _hotel("night", time(21, 23), time(21, 30)),
    ]


# ---------------------------------------------------------------- A: 就近闸 ---


def test_meal_fill_radius_matches_engine_meal_near_gate():
    assert MEAL_FILL_NEAR_KM == MEAL_NEAR_SIGHT_KM


def _restaurant(cid, name, lon, lat, *, city="北京", quality=4.6):
    return SimpleNamespace(
        cid=cid,
        name=name,
        poi_id=f"poi-{cid}",
        category="food",
        meal_slot="lunch",
        lon=lon,
        lat=lat,
        quality=quality,
        rating_count=500,
        city=city,
        opening_hours="10:00-22:00",
        address=f"{name}地址",
    )


def test_placeholder_lunch_before_remote_visit_never_gets_a_city_restaurant():
    """事故源头：远郊日午餐占位卡排在游览之前，锚点只剩 60km 外的景区——
    旧口径选「离景区最近的城区店」（那家小馆·798），坐标一挂卡就成了
    188 分钟假腿。就近闸后宁留「午餐」占位。"""
    meal = _card("meal-lunch-3", "午餐", start=time(11, 8), end=time(12, 8), cat="food")
    meal.name_en = "Lunch"
    plan = _plan(
        [
            _hotel("morning", time(8, 45)),
            _shuttle(),
            meal,
            _mutianyu(time(12, 8), time(16, 8)),
        ]
    )
    snapshot = SimpleNamespace(
        candidates=(
            _restaurant("r798", "那家小馆·午餐", NA_JIA_LOC[0], NA_JIA_LOC[1]),
            _restaurant("r-qm", "前门涮肉·午餐", BOARDING_LOC[0], BOARDING_LOC[1]),
        )
    )

    fill_placeholder_meals(plan, snapshot)

    assert meal.poi_id is None
    assert meal.name == "午餐"
    assert meal.location is None


def test_placeholder_lunch_near_remote_site_is_still_materialized():
    meal = _card("meal-lunch-3", "午餐", start=time(11, 8), end=time(12, 8), cat="food")
    plan = _plan([_shuttle(), meal, _mutianyu(time(12, 8), time(16, 8))])
    on_site = _restaurant(
        "r-site",
        "慕田峪农家院·午餐",
        MUTIANYU_LOC[0] + 0.01,
        MUTIANYU_LOC[1] + 0.01,
    )

    fill_placeholder_meals(plan, SimpleNamespace(candidates=(on_site,)))

    assert meal.poi_id == "poi-r-site"


def test_placeholder_lunch_between_far_apart_city_sights_keeps_free_card():
    """同一闸对城区日同样成立（用户 2026-11-26 定版「LUNCH SHOULD BE EITHER
    NEAR LAST SITE OR NEAR NEXT SITE」）：前后站相距 25km 的「中点店」不再
    物化——留给读闸 heal_free_meal_cards 按最近站 2km 补店。"""
    west = _card(
        "v1", "西园", start=time(9, 0), end=time(12, 0), cat="park", loc=(116.27, 40.00)
    )
    east = _card(
        "v2",
        "东园",
        start=time(14, 0),
        end=time(17, 0),
        cat="park",
        loc=(116.52, 39.92),
    )
    meal = _card("meal-lunch-3", "午餐", start=time(12, 0), end=time(13, 0), cat="food")
    plan = _plan([west, meal, east])
    midway = (116.395, 39.96)  # 两站中点：离各约 12km

    fill_placeholder_meals(
        plan, SimpleNamespace(candidates=(_restaurant("r-mid", "中点店", *midway),))
    )

    assert meal.poi_id is None


# ------------------------------------------------------- B1: 落单餐厅让位 ----


def test_stranded_restaurant_is_detected_only_against_a_must():
    mutianyu = _mutianyu(time(12, 8), time(16, 8))
    lunch = _na_jia_lunch()
    assert stranded_meal_yields(lunch, mutianyu)

    # 用户手钉的餐馆是用户自己的安排（铁律 19）
    pinned_lunch = _na_jia_lunch()
    pinned_lunch.pinned = True
    assert not stranded_meal_yields(pinned_lunch, mutianyu)
    # 心愿/精选宴秀餐馆同理
    wished_lunch = _na_jia_lunch()
    wished_lunch.must = True
    assert not stranded_meal_yields(wished_lunch, mutianyu)
    # 占位餐卡无坐标，不触发
    free_lunch = _card(
        "meal-lunch-3", "午餐", start=time(11, 8), end=time(12, 0), cat="food"
    )
    assert not stranded_meal_yields(free_lunch, mutianyu)
    # 后卡只是普通可选件：照旧按时刻顺延
    optional = _card(
        "v9", "可选景点", start=time(12, 8), end=time(14, 8), loc=MUTIANYU_LOC
    )
    assert not stranded_meal_yields(lunch, optional)


def test_normal_city_meal_leg_is_not_stranded():
    """城区正常餐腿（餐厅就在下一站旁边）不属于落单——不触发让位。"""
    from app.services.itinerary.rules import travel_gap_needed

    next_sight = _card(
        "v9",
        "天坛",
        start=time(12, 30),
        end=time(14, 30),
        loc=(116.4074, 39.8822),
        must=True,
    )
    lunch = _na_jia_lunch()
    lunch.location = GeoPoint(lon=116.4100, lat=39.8850)  # 天坛隔壁 ~400m
    need = travel_gap_needed(lunch, next_sight)
    # 同址（≤0.5km）口径下无需隔腿（None）；非同址时也只隔地板分钟，远低于落单闸
    assert need is None or need < STRANDED_MEAL_LEG_MIN
    assert not stranded_meal_yields(lunch, next_sight)


def test_neutralize_restaurant_restores_free_meal_card():
    lunch = _na_jia_lunch()
    lunch.next_leg_mode = "taxi"
    lunch.next_leg_minutes = 188

    assert neutralize_stranded_restaurant(lunch) is True

    assert lunch.name == "午餐"
    assert (
        lunch.poi_id is None
        and lunch.location is None
        and lunch.anchor_location is None
    )
    assert lunch.start_time is None and lunch.end_time is None
    assert lunch.next_leg_minutes is None and lunch.next_leg_mode is None
    from app.services.restaurants import is_lunch_placeholder

    assert is_lunch_placeholder(lunch)
    # 幂等：占位卡不再触发
    assert neutralize_stranded_restaurant(lunch) is False


def test_heal_leg_gaps_keeps_the_must_and_yields_the_stranded_restaurant():
    """事故形态整链：798 → 慕田峪 188 分钟假腿。旧口径从晚点卡清起，把
    慕田峪清成无时刻、落想去；新口径落单餐厅退回占位，慕田峪照旧坐回。"""
    plan = _plan(_incident_day_items())

    notes = heal_leg_gaps(plan)

    visits = _day_visits(plan)
    mutianyu = next(v for v in visits if v.name == MUTIANYU)
    lunch = next(v for v in visits if v.item_id == "meal-lunch-3")
    assert mutianyu.start_time is not None, "最高优先级的慕田峪必须带时刻在场"
    assert (_mins(mutianyu.start_time), _mins(mutianyu.end_time)) == (
        11 * 60 + 8,
        15 * 60 + 8,
    )
    assert lunch.name == "午餐" and lunch.location is None and lunch.poi_id is None
    assert travel_gap_violations(3, visits) == []
    assert any("那家小馆(798艺术区店)" in n and "退回占位餐卡" in n for n in notes)


def test_heal_leg_gaps_does_not_touch_a_user_pinned_restaurant():
    items = _incident_day_items()
    lunch = next(i for i in items if i.item_id == "meal-lunch-3")
    lunch.pinned = True
    plan = _plan(items)

    heal_leg_gaps(plan)

    lunch = next(v for v in _day_visits(plan) if v.item_id == "meal-lunch-3")
    assert lunch.name == "那家小馆(798艺术区店)"
    assert lunch.location is not None


# ----------------------------------------------- B2: 远郊必去落单回座（读闸） ---


class _ProfileStore:
    """poi_access 档案源桩：只认慕田峪一条班次档案（真库口径）。"""

    def access_profiles(self, cities):
        return {
            ("北京", MUTIANYU): {
                "access_mode": "shuttle",
                "access_service_minutes": 98,
                "access_boarding_lon": BOARDING_LOC[0],
                "access_boarding_lat": BOARDING_LOC[1],
                "access_wait_minutes": 60,
                "access_last_mile_minutes": 8,
            }
        }


@pytest.fixture()
def profile_store():
    from app.services import poi_access

    before = poi_access._PROFILE_STORE
    poi_access.configure_profiles(_ProfileStore())
    yield
    poi_access.configure_profiles(before)


def _by_name(plan):
    return {i.name if i.name else i.item_id: i for i in _day_visits(plan)}


def test_saved_session_remote_must_is_reseated_on_its_shuttle_day(profile_store):
    """存量落库形态：孤儿班车卡 09:30-11:08 + 慕田峪落 unplaced（day_hint=3）
    + 名录秩 10 的老北京胡同游坐在 11:38。读闸按班次把慕田峪请回，
    其后卡顺延到回城之后。"""
    plan = _plan(_saved_day_items(), unplaced=[_mutianyu_unplaced()])
    plan.assumptions = [
        "必去「慕田峪长城」暂未排上时刻（当天排不下），已列入想去——可指定其他日期或缩短停留后加回",
        "18 个必去排不下（当前 9 天）：慕田峪长城、外滩。建议增加天数或精简必去清单。",
        "day3 第3天 那家小馆(798艺术区店) 12:00 散场到 慕田峪长城 "
        "12:08 开场仅 8 分钟——已带腿重排 2 项",
    ]

    notes = reseat_stranded_remote_musts(plan, must_names=[MUTIANYU, "老北京胡同游"])

    items = _by_name(plan)
    mutianyu = items[MUTIANYU]
    assert (_mins(mutianyu.start_time), _mins(mutianyu.end_time)) == (
        11 * 60 + 8,
        15 * 60 + 8,
    )
    assert mutianyu.must is True
    hutong = items["老北京胡同游"]
    assert hutong.start_time is not None and _mins(hutong.start_time) >= 15 * 60 + 8
    assert travel_gap_violations(3, _day_visits(plan)) == []
    assert [u.name for u in plan.unplaced] == []
    assert any("「慕田峪长城」已按班次回座 11:08-15:08" in n for n in notes)
    # 「没排上」的存量披露撤掉；超容量建议由读闸按新名册重挂
    assert not any("「慕田峪长城」暂未排上时刻" in a for a in plan.assumptions)
    assert not any("18 个必去排不下" in a for a in plan.assumptions)
    assert "day3 第3天 那家小馆" in plan.assumptions[0]  # 历史披露不动


def test_reseat_is_idempotent_and_skips_seated_or_avoided(profile_store):
    healed = _plan(_saved_day_items(), unplaced=[_mutianyu_unplaced()])
    reseat_stranded_remote_musts(healed, must_names=[MUTIANYU])
    assert reseat_stranded_remote_musts(healed, must_names=[MUTIANYU]) == []

    # 用户点掉的必去不回魂
    avoided = _plan(_saved_day_items(), unplaced=[_mutianyu_unplaced()])
    assert (
        reseat_stranded_remote_musts(
            avoided, must_names=[MUTIANYU], avoid_names=[MUTIANYU]
        )
        == []
    )
    assert MUTIANYU not in _by_name(avoided)


def test_reseat_keeps_restaurant_before_the_visit_out_of_the_access_window(
    profile_store,
):
    """落单餐厅压在班车/游览窗里（798 → 慕田峪假腿的另一半）：回座时退回
    占位；窗外的餐厅只顺延、推荐照留。"""
    items = [
        _hotel("morning", time(8, 45)),
        _shuttle(),
        _na_jia_lunch(time(11, 38), time(12, 23)),
        _lan_song_dinner(time(18, 8), time(18, 53)),
        _hotel("night", time(21, 23), time(21, 30)),
    ]
    plan = _plan(items, unplaced=[_mutianyu_unplaced()])

    reseat_stranded_remote_musts(plan, must_names=[MUTIANYU])

    items = _by_name(plan)
    assert _mins(items[MUTIANYU].start_time) == 11 * 60 + 8
    lunch = next(v for v in _day_visits(plan) if v.item_id == "meal-lunch-3")
    assert lunch.location is None and lunch.name == "午餐"
    assert items["蘭頌餐厅"].location is not None  # 窗外：推荐照留
    assert travel_gap_violations(3, _day_visits(plan)) == []


def test_reseat_rolls_back_when_a_pinned_card_sits_on_the_visit(profile_store):
    items = _saved_day_items()
    hutong = next(i for i in items if i.item_id == "v8")
    hutong.pinned = True
    plan = _plan(items, unplaced=[_mutianyu_unplaced()])
    before = [(i.item_id, i.start_time) for i in plan.days[0].items]

    assert reseat_stranded_remote_musts(plan, must_names=[MUTIANYU]) == []

    assert [(i.item_id, i.start_time) for i in plan.days[0].items] == before
    assert [u.name for u in plan.unplaced] == [MUTIANYU]


def test_reseat_untimed_remote_must_card_without_shuttle_card(profile_store):
    """触发①：当天只剩落单的远郊必去卡（无时刻、无去程卡）——同样回座。"""
    items = [
        _hotel("morning", time(8, 30)),
        _mutianyu(),
        _hutong(time(11, 38), time(13, 8)),
        _hotel("night", time(21, 0)),
    ]
    plan = _plan(items)

    notes = reseat_stranded_remote_musts(plan, must_names=[MUTIANYU])

    items = _by_name(plan)
    assert items[MUTIANYU].start_time is not None
    assert items[MUTIANYU].remote is True
    assert travel_gap_violations(3, _day_visits(plan)) == []
    assert notes


# ------------------------------------------------------------ 读闸接线 ----


def test_read_gate_reseats_the_saved_session(profile_store, monkeypatch):
    """接线：_audit_must_coverage 首道跑回座——存量会话打开即自愈，
    unarranged_musts 横幅随之撤下慕田峪。"""
    from app.api import plan as plan_api
    from app.services.agent.plan import PlanSession

    monkeypatch.setattr(plan_api, "_resolve_must_poi_ids", lambda names, cities: {})
    session = PlanSession(
        session_id="sess-mutianyu-seat",
        device_id="dev-test",
        cities=["北京"],
        days=1,
        must_visits=[MUTIANYU, "老北京胡同游"],
        plan=_plan(_saved_day_items(), unplaced=[_mutianyu_unplaced()]),
    )

    plan_api._audit_must_coverage(session)
    plan_api._audit_must_coverage(session)  # 幂等

    items = _by_name(session.plan)
    assert _mins(items[MUTIANYU].start_time) == 11 * 60 + 8
    assert MUTIANYU not in (session.plan.unarranged_musts or [])
    assert all(u.name != MUTIANYU for u in session.plan.unplaced)
    assert not any("「慕田峪长城」暂未排上时刻" in a for a in session.plan.assumptions)
    assert sum("已按班次回座" in a for a in session.plan.assumptions) == 1
