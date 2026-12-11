"""酒店信息缺失晨卡出发腿 1h 上限计入排期（it-d5ce80e6bc4d day2 回归）。

场景：day2 hotel-morning 8:30 离店、无真坐标、出发腿按「最多约 1 小时」
上限估算（legs._attach_hotel_gap_legs，next_leg_minutes=60），但此前
enforce_travel_gaps 对无坐标晨卡不计腿，首站仍排 9:00——「显示 1 小时
车程却排在离店 +0」。修复：首站不得早于「离店时刻 + 60」，后续卡按
车程间隔顺延级联。8:30 + 1h = 9:30，不是 9am。

对齐条件（legs._attach_hotel_gap_legs 晨卡条件，rules.
morning_hotel_missing_gap）：hotel-morning 无真坐标、未挂班次链
（next_leg_mode != "access"）、当天存在同城带坐标下一站；酒店已验证
（有真坐标）/班次链/跨城换乘日不按此上限腿计排期。"""

from datetime import time

from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import (
    HOTEL_MISSING_LEG_MINUTES,
    morning_hotel_missing_gap,
)
from app.services.trip_solver.assembly.materialize import enforce_travel_gaps

BEIJING_CENTER = (116.4074, 39.9042)  # (lon, lat)
FORBIDDEN_CITY = (116.40965974331732, 39.92549569079433)


def _morning(start=time(8, 30), end=time(9, 0), loc=None, next_leg_mode=None):
    return VisitItem(
        item_id="hotel-morning-d2",
        name="🏨 从酒店出发",
        category="hotel",
        city="北京",
        day=2,
        duration_minutes=int(
            (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
        ),
        start_time=start,
        end_time=end,
        location=GeoPoint(lon=loc[0], lat=loc[1]) if loc else None,
        anchor_location=GeoPoint(lon=BEIJING_CENTER[0], lat=BEIJING_CENTER[1]),
        next_leg_mode=next_leg_mode,
    )


def _site(iid, name, start, end, dur, loc=FORBIDDEN_CITY):
    return VisitItem(
        item_id=iid,
        name=name,
        category="museum",
        city="北京",
        day=2,
        start_time=start,
        end_time=end,
        duration_minutes=dur,
        location=GeoPoint(lon=loc[0], lat=loc[1]) if loc else None,
    )


def _plan(items, day=2):
    return ItineraryPlan(
        itinerary_id="it-d5ce80e6bc4d",
        cities=["北京"],
        days=[DayPlan(day=day, base_city="北京", items=items)],
        assumptions=[],
    )


def _hhmm(item, attr):
    t = getattr(item, attr)
    return t.hour * 60 + t.minute


def test_day2_hotel_missing_leave_830_one_hour_transport_next_site_930_not_9am():
    """leave hotel 8:30 + default 1h transport (hotel address missing) →
    next site 9:30, not 9am."""
    morning = _morning(start=time(8, 30), end=time(9, 0))
    first = _site("v3", "故宫博物院", time(9, 0), time(13, 0), 240)
    plan = _plan([morning, first], day=2)

    notes = enforce_travel_gaps(plan)

    assert _hhmm(first, "start_time") == 8 * 60 + 30 + HOTEL_MISSING_LEG_MINUTES
    assert _hhmm(first, "start_time") == 9 * 60 + 30  # 9:30, not 9am
    assert _hhmm(first, "end_time") - _hhmm(first, "start_time") == 240  # duration kept
    assert notes  # 顺延留痕


def test_cascade_pushes_downstream_after_hotel_missing_morning():
    """首站顺延后，后续卡按车程间隔顺延级联。"""
    morning = _morning()
    a = _site("v3", "故宫博物院", time(9, 0), time(13, 0), 240)
    b = _site(
        "v4",
        "恭王府",
        time(13, 35),
        time(15, 35),
        120,
        loc=(116.38625931251946, 39.93722278482286),
    )
    plan = _plan([morning, a, b], day=2)

    enforce_travel_gaps(plan)

    assert _hhmm(a, "start_time") == 9 * 60 + 30
    assert _hhmm(b, "start_time") >= _hhmm(a, "end_time")


def test_hotel_verified_morning_not_capped_at_one_hour():
    """酒店已验证（晨卡有真坐标）→ 不按 1h 上限腿计排期。"""
    morning = _morning(start=time(8, 30), end=time(9, 0), loc=BEIJING_CENTER)
    first = _site("v3", "故宫博物院", time(9, 0), time(13, 0), 240)
    assert morning_hotel_missing_gap([morning, first], morning) is None


def test_access_chain_morning_not_capped_at_one_hour():
    """已挂班次链（next_leg_mode=access）→ 真实测算在场，不按 1h 上限腿。"""
    morning = _morning(next_leg_mode="access")
    first = _site("v3", "故宫博物院", time(9, 0), time(13, 0), 240)
    assert morning_hotel_missing_gap([morning, first], morning) is None


def test_no_same_city_coordinated_next_no_gap():
    """当天没有同城带坐标下一站 → 不按上限腿。"""
    morning = _morning()
    assert morning_hotel_missing_gap([morning], morning) is None


def test_hotel_missing_leg_minutes_is_one_hour():
    assert HOTEL_MISSING_LEG_MINUTES == 60
