# -*- coding: utf-8 -*-
"""R85（2026-12-03 用户实报「慕田峪长城去程腿混乱：连续两个 SHUTTLE BUS
ARRANGEMENT，一个 8:30 一个 9:30」）：去程接驳链单例闸。

引擎去程卡（access-out-<景区卡id>，R13-#3）是去程接驳链的唯一权威——
同日同站已有去程卡时，annotate 不再给晨卡/前站挂第二份去程链明细。
此前两条链各自选班：晨卡链按「最早可乘班」（8:30）、去程卡按求解器
选定班（9:30），前端去重守卫 chainOnOutboundCard 只罩非 synthetic 的
景区卡， synthetic 晨卡漏网 → 两块两时刻同屏（会话 5fd5d672/eb26b00b
day3 实锤）。legacy 盘（无去程卡）行为不变。
"""

from datetime import time as dtime

from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _site(item_id="v1"):
    return VisitItem(
        item_id=item_id,
        name="慕田峪长城",
        category="historic",
        city="北京",
        day=1,
        location=GeoPoint(lon=116.5598, lat=40.4267),
        start_time=dtime(11, 8),
        end_time=dtime(15, 8),
        duration_minutes=240,
        access_mode="shuttle",
        access_boarding=GeoPoint(lon=116.3982, lat=39.8988),
        access_service_minutes=98,
        access_taxi_minutes=15,
        access_ride_minutes=90,
        access_last_mile_minutes=8,
        access_boarding_stop="前门大街北口",
        access_service_name="前门旅游专线",
        access_depart_times=["07:30", "08:30", "09:30", "10:30"],
        access_return_times=["14:30", "15:30", "16:30"],
    )


def _morning():
    return VisitItem(
        item_id="hotel-morning-d1",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=1,
        start_time=dtime(7, 45),
        end_time=dtime(7, 45),
    )


def _outbound_card(site_id="v1"):
    return VisitItem(
        item_id="access-out-%s" % site_id,
        name="🚌 去程 · 前门大街北口 → 班车约98分",
        category="transfer",
        city="北京",
        day=1,
        start_time=dtime(9, 30),
        end_time=dtime(11, 8),
        duration_minutes=98,
        synthetic=True,
        access_mode="access",
        address="前门大街北口",
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="x",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=list(items))],
        assumptions=[],
    )


def test_morning_card_carries_no_second_outbound_chain():
    """去程卡在场：晨卡不再挂第二份去程链明细（单例闸），腿字段保留。"""
    morning, out, site = _morning(), _outbound_card(), _site()
    plan = _plan([morning, out, site])
    annotate_legs(plan)
    detail = morning.next_leg_detail or {}
    assert not detail.get("service_name"), (
        "晨卡不得再挂去程接驳链明细（去程卡已持有同站链）: %r" % (detail,)
    )
    # 腿字段保留（距离/方式/分钟/费用——页脚统一腿行仍可读）
    assert morning.next_leg_mode == "access"
    assert morning.distance_to_next_km
    # 去程卡自己的链照挂（唯一权威块）：求解器选定的 9:30 班
    od = out.next_leg_detail or {}
    assert od.get("service_name")
    assert od.get("depart_time") == "09:30"
    assert od.get("owner_item_id") == out.item_id


def test_legacy_day_without_outbound_card_keeps_morning_chain():
    """legacy 盘（无去程卡）：晨卡链照挂——闸对 legacy 零影响。"""
    morning, site = _morning(), _site()
    plan = _plan([morning, site])
    annotate_legs(plan)
    detail = morning.next_leg_detail or {}
    assert detail.get("service_name")
    assert detail.get("depart_time")


def test_outbound_card_for_other_site_does_not_gate():
    """闸按站点身份键控：去程卡属于别的站（或悬空）时，本站晨卡链照挂。"""
    morning, site = _morning(), _site()
    dangling = _outbound_card(site_id="v9")  # v9 不在当天盘面
    plan = _plan([morning, dangling, site])
    annotate_legs(plan)
    detail = morning.next_leg_detail or {}
    assert detail.get("service_name")
    assert detail.get("depart_time")


def test_gate_idempotent():
    """幂等：二次 annotate 晨卡仍无链、去程卡链不漂移。"""
    morning, out, site = _morning(), _outbound_card(), _site()
    plan = _plan([morning, out, site])
    annotate_legs(plan)
    first_morning = morning.next_leg_detail
    first_out = dict(out.next_leg_detail or {})
    annotate_legs(plan)
    assert morning.next_leg_detail == first_morning
    assert (out.next_leg_detail or {}).get("depart_time") == first_out.get(
        "depart_time"
    )
