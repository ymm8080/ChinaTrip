"""R92（2026-12-04 用户令）：

「first transportation leg from hotel in the morning is not able to
calculate due to missing hotel information. we should set that
transportation leg show as <maximum 1 hour estimation due to missing
hotel information>, then have that transportation leg click into 高德
IN THE SAME WAY AS OTHERS」「LAST TRANSPORTATION LEG BACK TO HOTEL IS
THE SAME」——酒店卡没验证（无真坐标）时：

① 晨卡出发腿 → 「最多约 1 小时」上限腿（``next_leg_hotel_missing`` 标，
   公里数/费用宁缺毋假）；
② 当天没有真实回城链时，末站 → 酒店也挂同款上限腿（此前整段消失）。

前端统一腿行照常渲染与点击（高德 URI 起点=当前位置，不依赖酒店坐标；
回酒店腿终点未知 → 高德路线页自填）。酒店验证后 annotate 全量重算即
恢复真实测算——上限腿自动退场。
"""

from datetime import time

import pytest

from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem

SUMMER_PALACE = (116.275, 39.9994)  # (lon, lat)


def _morning() -> VisitItem:
    return VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        duration_minutes=0,
        start_time=time(8, 30),
        end_time=time(8, 30),
    )


def _v(iid, name, start_time, end_time, loc=None):
    return VisitItem(
        item_id=iid,
        name=name,
        city="北京",
        day=1,
        start_time=start_time,
        end_time=end_time,
        duration_minutes=60,
        location=GeoPoint(lon=loc[0], lat=loc[1]) if loc else None,
    )


def _night() -> VisitItem:
    return VisitItem(
        item_id="hotel-night-d1",
        name="🏨 回酒店·夜间休息",
        category="hotel",
        city="北京",
        day=1,
        duration_minutes=60,
        start_time=time(21, 0),
        end_time=time(22, 0),
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="t92",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=items)],
        assumptions=[],
    )


def test_morning_departure_leg_is_capped_estimate_without_hotel():
    """酒店未验证：晨卡出发腿=最多约 1 小时上限腿，不报假公里数。"""
    plan = _plan(
        [
            _morning(),
            _v("s1", "颐和园", time(9, 20), time(11, 55), loc=SUMMER_PALACE),
        ]
    )
    annotate_legs(plan)
    leg = plan.days[0].items[0]
    assert leg.next_leg_hotel_missing is True
    assert leg.distance_to_next_km is None
    assert leg.next_leg_minutes == 60
    assert leg.next_leg_cost_cny is None
    assert leg.next_leg_mode == "taxi"
    detail = leg.next_leg_detail or {}
    assert detail.get("hotel_missing") is True
    assert detail.get("to_hotel") is False
    assert "direction" not in detail  # 不投影成回城卡


def test_return_to_hotel_leg_appears_when_hotel_missing():
    """酒店未验证：末站 → 酒店也出「最多约 1 小时」上限腿（此前整段消失）。"""
    plan = _plan(
        [
            _morning(),
            _v("s1", "颐和园", time(9, 20), time(11, 55), loc=SUMMER_PALACE),
            _v("s2", "南锣鼓巷", time(13, 0), time(16, 0), loc=(116.4033, 39.9416)),
            _night(),
        ]
    )
    annotate_legs(plan)
    leg = plan.days[0].items[-2]  # 末站（夜卡透明，不挂腿）
    assert leg.next_leg_hotel_missing is True
    assert leg.next_leg_minutes == 60
    assert leg.distance_to_next_km is None
    detail = leg.next_leg_detail or {}
    assert detail.get("hotel_missing") is True
    assert detail.get("to_hotel") is True


def test_verified_hotel_restores_real_legs_and_clears_caps():
    """酒店验证后（晨卡/夜卡带真坐标）：真测算回归，上限腿退场（幂等重推导）。"""
    plan = _plan(
        [
            _morning(),
            _v("s1", "颐和园", time(9, 20), time(11, 55), loc=SUMMER_PALACE),
            _v("s2", "南锣鼓巷", time(13, 0), time(16, 0), loc=(116.4033, 39.9416)),
            _night(),
        ]
    )
    # 验证酒店：晨卡/夜卡都落到真坐标（set-hotel 双向同步的生产形态）
    plan.days[0].items[0].location = GeoPoint(lon=116.4074, lat=39.9042)
    plan.days[0].items[-1].location = GeoPoint(lon=116.4074, lat=39.9042)
    annotate_legs(plan)
    for item in plan.days[0].items:
        assert item.next_leg_hotel_missing is False
    morning = plan.days[0].items[0]
    assert morning.distance_to_next_km is not None  # 真公里数回来了
    tail = plan.days[0].items[-2]
    assert tail.distance_to_next_km is not None  # 末站 → 酒店真测算
    assert tail.next_leg_minutes is not None


def test_transfer_day_morning_gets_no_fake_hotel_leg():
    """跨城日晨卡（下一站是换乘卡、同城无景点）：不出假上限腿。"""
    from app.services.itinerary.models import TransferItem

    plan = _plan(
        [
            _morning(),
            TransferItem(
                item_id="xfer-d1",
                name="🚄 前往西安",
                seq=1,
                from_city="北京",
                to_city="西安",
                day=1,
                start_time=time(9, 0),
            ),
            _night(),
        ]
    )
    annotate_legs(plan)
    morning = plan.days[0].items[0]
    assert morning.next_leg_hotel_missing is False
    assert morning.next_leg_minutes is None  # 换乘卡负责，不出酒店腿


def test_existing_return_chain_blocks_hotel_gap_leg():
    """当天已有真实回城链（远郊打车回城）：末站不再叠上限腿。

    晨卡出发腿不受影响——酒店未验证时它照旧挂上限腿（①口径）。
    """
    plan = _plan(
        [
            _morning(),
            _v(
                "mt",
                "慕田峪长城",
                time(10, 8),
                time(13, 8),
                loc=(116.5598, 40.4267),
            ),
            _night(),
        ]
    )
    # 距城心 ≥ TAIL_RETURN_MIN_KM → _attach_plain_tail_return 出打车回城链
    annotate_legs(plan)
    mt = plan.days[0].items[1]
    assert mt.next_leg_detail is not None
    assert mt.next_leg_detail.get("direction") == "return"  # 真回城链在场
    assert mt.next_leg_hotel_missing is False  # 不往回城链上叠上限腿
    assert plan.days[0].items[0].next_leg_hotel_missing is True  # 晨卡①口径照旧


def test_hotel_leg_still_missing_after_returning_to_city():
    """远郊回城后在城里吃晚饭（晚饭锚在回城渲染卡上）：回酒店这段仍要挂上限腿。

    D1 北京真实形状：圆明园 → 🚌 回城（打车回市区）→ 晚饭 → 夜卡。
    回城链起自圆明园，不等于「人已到酒店」——最后一段照旧缺，要上限口径。
    """
    mt = _v("mt", "慕田峪长城", time(10, 8), time(13, 8), loc=(116.5598, 40.4267))
    # 真回城链（班次档案）挂在慕田峪卡上，回城卡紧随其后
    mt.access_mode = "shuttle"
    mt.access_boarding = GeoPoint(lon=116.3982, lat=39.8988)
    mt.access_service_minutes = 90
    mt.access_wait_minutes = 10
    mt.access_last_mile_minutes = 8
    mt.access_ride_minutes = 90
    mt.access_return_times = ["14:30", "15:30", "16:30"]
    mt.access_service_name = "前门旅游专线"
    mt.access_boarding_stop = "前门大街北口"
    mt.access_alight_stop = "慕田峪长城 P1"
    back = VisitItem(
        item_id="access-return-d1",
        name="🚌 回城（打车回市区）",
        category="transfer",
        city="北京",
        day=1,
        start_time=time(15, 30),
        end_time=time(16, 30),
    )
    dinner = VisitItem(
        item_id="food-dinner-ph-d1",
        name="晚饭（自由安排）",
        category="food",
        city="北京",
        day=1,
        duration_minutes=90,
        anchor_from_prev=True,
        start_time=time(19, 0),
        end_time=time(20, 30),
    )
    plan = _plan([_morning(), mt, back, dinner, _night()])
    annotate_legs(plan)
    # 回城链真的在场（起自慕田峪），回城卡是它的渲染件
    assert (mt.next_leg_detail or {}).get("direction") == "return"
    assert dinner.next_leg_hotel_missing is True
    assert dinner.next_leg_minutes == 60
    assert (dinner.next_leg_detail or {}).get("to_hotel") is True


def test_coordless_last_placeholder_still_gets_hotel_leg():
    """末站是无坐标占位餐卡（D7 上海落地午饭）：回酒店腿照样挂上限口径。

    回酒店腿终点本就是未知酒店、前端不依赖坐标（高德路线页自填终点），
    不能因为末站算不出坐标就让这最后一段整段消失。
    """
    lunch = VisitItem(
        item_id="food-lunch-ph-d1",
        name="午饭（自由安排）",
        category="food",
        city="北京",
        day=1,
        duration_minutes=60,
        start_time=time(12, 0),
        end_time=time(13, 0),
    )
    plan = _plan([_morning(), lunch, _night()])
    annotate_legs(plan)
    assert lunch.next_leg_hotel_missing is True
    assert lunch.next_leg_minutes == 60
    assert (lunch.next_leg_detail or {}).get("to_hotel") is True


def test_cross_city_tail_gets_no_hotel_leg_on_origin_city_card():
    """落地日尾段（午饭还在上一座城、随后换乘）：「回酒店」由换乘卡负责。

    D7 上海真实形状：西安午饭 12:00 → 17:00 换乘飞上海 → 夜卡 21:00。
    把上限腿挂在西安的午饭卡上等于说「从西安午饭打车回上海酒店」，是错的。
    """
    lunch = VisitItem(
        item_id="food-lunch-ph-d1",
        name="午饭（自由安排）",
        category="food",
        city="北京",
        day=1,
        duration_minutes=60,
        start_time=time(12, 0),
        end_time=time(13, 0),
    )
    night = _night()
    night.city = "上海"
    plan = _plan([_morning(), lunch, night])
    annotate_legs(plan)
    assert lunch.next_leg_hotel_missing is False
    assert lunch.next_leg_minutes is None


def test_gap_leg_is_idempotent():
    """annotate 重复跑：上限腿重推导，不叠加、不残留（_clear_leg 幂等）。"""
    plan = _plan(
        [
            _morning(),
            # 市心景点（距城锚 < TAIL_RETURN_MIN_KM）：不触发远郊回城链
            _v("s1", "天安门广场", time(9, 20), time(11, 55), loc=(116.3975, 39.9089)),
            _night(),
        ]
    )
    annotate_legs(plan)
    annotate_legs(plan)
    annotate_legs(plan, only_missing=True)
    leg = plan.days[0].items[0]
    assert leg.next_leg_hotel_missing is True
    assert leg.next_leg_minutes == 60
    tail = plan.days[0].items[-2]
    assert tail.next_leg_hotel_missing is True
    assert tail.next_leg_minutes == 60
