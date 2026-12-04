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
