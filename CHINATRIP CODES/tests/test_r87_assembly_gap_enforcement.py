"""R87 装配出口铁律 4/7 收口测试（2026-12-04）。

病根（生产会话 ts-20261203225021285855 实锤 + 离线复现 11 错）：
* push_after_intercity 首卡地板 30（铁律 4 要 90）、连续推卡 0 分钟贴排
  （铁律 7）、酒店晨卡被推过腿、窗内钉卡原样交付；
* attach_meal_cards 把真餐厅餐卡贴缝插进景点之间（gap 0 双侧）；
* 编辑链（edit_session_via_trip_solver）只 materialize+compact，无 push。

修复：reseat_cards_inside_transfer_window（腿窗让位，装配+GET 读闸共用）
+ push_after_intercity 三修 + enforce_travel_gaps（装配出口铁律 7 收口，
与 rules.travel_gap_violations 同一腿公式）。
"""

from __future__ import annotations

from datetime import time

from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary.rules import travel_gap_needed, validate_plan
from app.services.itinerary.solver import sightseeing_day_end_cap
from app.services.trip_solver.assembly.materialize import (
    enforce_travel_gaps,
    push_after_intercity,
    reseat_cards_inside_transfer_window,
)

# 北京两点 ~12.9km（圆明园/颐和园原型）；上海两点 ~2.3km
LOC_A = GeoPoint(lon=116.3136, lat=40.0021)
LOC_B = GeoPoint(lon=116.2749, lat=39.9987)
LOC_C = GeoPoint(lon=116.4947, lat=39.9841)


def _visit(
    item_id,
    name,
    day,
    start,
    end,
    *,
    loc=None,
    category="park",
    pinned=False,
    must=False,
    city="北京",
):
    return VisitItem(
        item_id=item_id,
        name=name,
        city=city,
        day=day,
        category=category,
        location=loc,
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
        pinned=pinned,
        must=must,
    )


def _xfer(day, start, end, *, from_city="北京", to_city="成都"):
    return TransferItem(
        item_id=f"xfer-d{day}",
        day=day,
        seq=1,
        from_city=from_city,
        to_city=to_city,
        mode="train",
        start_time=start,
        end_time=end,
        duration_minutes=(end.hour * 60 + end.minute)
        - (start.hour * 60 + start.minute),
    )


def _plan(days_items):
    return ItineraryPlan(
        itinerary_id="it-r87",
        cities=["北京", "成都"],
        days=[DayPlan(day=d, base_city=c, items=items) for d, c, items in days_items],
    )


def _gap_violations(plan):
    rep = validate_plan(plan, poi_hours=[])
    return [
        v
        for v in rep.violations
        if v.rule_id in (4, 7) and str(v.severity).endswith("error")
    ]


# --- push_after_intercity -------------------------------------------------


def test_push_first_card_gets_intercity_buffer_not_30():
    """首卡地板=90（铁律 4）：腿 08:30-11:00，11:30 的卡必须推到 ≥12:30。"""
    sight = _visit(
        "v1", "宽窄巷子", 3, time(11, 30), time(13, 0), loc=LOC_A, city="成都"
    )
    plan = _plan([(3, "成都", [_xfer(3, time(8, 30), time(11, 0)), sight])])
    push_after_intercity(plan)
    assert (sight.start_time.hour, sight.start_time.minute) == (12, 30)
    assert not _gap_violations(plan)


def test_push_consecutive_cards_keep_travel_gap():
    """连续被推的两张卡之间必须保腿（旧游标打包=0 分钟贴排）。"""
    a = _visit("v1", "圆明园", 3, time(9, 0), time(10, 30), loc=LOC_A, city="成都")
    b = _visit("v2", "颐和园", 3, time(10, 30), time(12, 30), loc=LOC_B, city="成都")
    plan = _plan([(3, "成都", [_xfer(3, time(8, 30), time(11, 0)), a, b])])
    push_after_intercity(plan)
    need = travel_gap_needed(a, b)
    assert need
    gap = (b.start_time.hour * 60 + b.start_time.minute) - (
        a.end_time.hour * 60 + a.end_time.minute
    )
    assert gap >= need
    assert not _gap_violations(plan)


def test_morning_card_clamped_before_leg():
    """酒店晨卡钳回腿前（腿始−90 收工），不再被推过腿。"""
    morning = _visit(
        "hotel-morning-d3",
        "🏨 从酒店出发",
        3,
        time(8, 30),
        time(9, 0),
        category="hotel",
        city="成都",
    )
    sight = _visit(
        "v1", "宽窄巷子", 3, time(9, 30), time(11, 0), loc=LOC_A, city="成都"
    )
    plan = _plan([(3, "成都", [morning, _xfer(3, time(8, 30), time(11, 0)), sight])])
    push_after_intercity(plan)
    assert (morning.end_time.hour, morning.end_time.minute) == (7, 0)
    assert not _gap_violations(plan)


def test_pinned_card_inside_window_reseated_with_note():
    """窗内钉卡（人还在腿上）落地重排+披露；腿后钉卡不动。"""
    pinned_in = _visit(
        "v1",
        "长江索道",
        6,
        time(9, 0),
        time(9, 30),
        loc=LOC_A,
        pinned=True,
        city="成都",
    )
    pinned_after = _visit(
        "v2",
        "洪崖洞",
        6,
        time(15, 0),
        time(17, 0),
        loc=LOC_B,
        pinned=True,
        city="成都",
    )
    plan = _plan(
        [(6, "成都", [_xfer(6, time(8, 30), time(10, 30)), pinned_in, pinned_after])]
    )
    push_after_intercity(plan)
    assert (pinned_in.start_time.hour, pinned_in.start_time.minute) == (12, 0)
    assert (pinned_after.start_time.hour, pinned_after.start_time.minute) == (15, 0)
    assert any("长江索道" in n and "落地后" in n for n in plan.assumptions)
    assert not _gap_violations(plan)


def test_reseat_skips_evening_return_leg():
    """傍晚返程腿不处理（离城侧归 C-05 顶盖）。"""
    sight = _visit("v1", "天坛", 4, time(16, 0), time(17, 30), loc=LOC_A)
    plan = _plan([(4, "北京", [sight, _xfer(4, time(17, 0), time(19, 30))])])
    assert reseat_cards_inside_transfer_window(plan) == []
    assert (sight.start_time.hour, sight.start_time.minute) == (16, 0)


def test_reseat_idempotent():
    morning = _visit(
        "hotel-morning-d3",
        "🏨 从酒店出发",
        3,
        time(8, 30),
        time(9, 0),
        category="hotel",
        city="成都",
    )
    plan = _plan([(3, "成都", [morning, _xfer(3, time(8, 30), time(11, 0))])])
    assert reseat_cards_inside_transfer_window(plan)
    assert reseat_cards_inside_transfer_window(plan) == []


# --- enforce_travel_gaps --------------------------------------------------


def test_enforce_meal_wedged_between_sights_gets_legs():
    """真餐厅餐卡贴缝（双侧 gap 0）→ 餐卡与后卡顺移出腿（复现盘 day3 原型）。"""
    a = _visit("v1", "杜甫草堂", 3, time(12, 0), time(14, 15), loc=LOC_A, city="成都")
    meal = _visit(
        "meal-lunch-3",
        "蜀九香火锅",
        3,
        time(14, 15),
        time(15, 15),
        loc=LOC_B,
        category="food",
        city="成都",
    )
    b = _visit("v2", "环球中心", 3, time(15, 15), time(19, 15), loc=LOC_C, city="成都")
    plan = _plan([(3, "成都", [a, meal, b])])
    assert _gap_violations(plan)  # 修复前确有违规
    notes = enforce_travel_gaps(plan)
    assert notes
    need1 = travel_gap_needed(a, meal)
    need2 = travel_gap_needed(meal, b)
    assert (meal.start_time.hour * 60 + meal.start_time.minute) >= (
        a.end_time.hour * 60 + a.end_time.minute
    ) + (need1 or 0)
    assert (b.start_time.hour * 60 + b.start_time.minute) >= (
        meal.end_time.hour * 60 + meal.end_time.minute
    ) + (need2 or 0)
    assert not _gap_violations(plan)


def test_enforce_placeholder_meal_breaks_chain_like_validator():
    """无坐标餐占位=断链（校验器同口径）：贴排不违规、不挪。"""
    a = _visit("v1", "故宫", 2, time(9, 0), time(13, 0), loc=LOC_A)
    lunch = _visit("meal-lunch-2", "午餐", 2, time(13, 0), time(14, 0), category="food")
    b = _visit("v2", "天坛", 2, time(14, 0), time(16, 0), loc=LOC_B)
    plan = _plan([(2, "北京", [a, lunch, b])])
    assert enforce_travel_gaps(plan) == []
    assert (b.start_time.hour, b.start_time.minute) == (14, 0)


def test_enforce_anchored_meal_leg_reaches_next_site():
    """占位餐卡 location 为空、但 anchor_location 有值（锚在 1.1km 外）：

    腿行能画出「距下一站 1.1km · 步行约 18 分钟」，旧排期却把餐卡当无坐标
    断链——下一站仍停在餐卡收尾（用户实报 2026-12-05：18:30 晚饭 →
    18:30 南锣鼓巷，腿被吞）。锚点必须参与铁律 7：下一站按 anchor 距离
    顺延，且校验器同口径报违规。
    """
    # LOC_A + 0.01° 纬度 ≈ 1.11km
    dinner_anchor = GeoPoint(lon=LOC_A.lon, lat=LOC_A.lat + 0.01)
    next_loc = GeoPoint(lon=LOC_A.lon, lat=LOC_A.lat + 0.02)
    prev = _visit("v1", "钟鼓楼", 2, time(15, 30), time(16, 30), loc=LOC_A)
    dinner = _visit(
        "meal-dinner-2", "晚饭", 2, time(17, 0), time(18, 30), category="food"
    )
    dinner.anchor_location = dinner_anchor
    nxt = _visit("v2", "南锣鼓巷", 2, time(18, 30), time(20, 0), loc=next_loc)
    plan = _plan([(2, "北京", [prev, dinner, nxt])])

    # 校验器：晚饭(锚)→南锣鼓巷 的腿此前被断链吞掉，现在必须报铁律 7
    assert _gap_violations(plan)

    notes = enforce_travel_gaps(plan)
    need = travel_gap_needed(dinner, nxt)
    assert need
    dinner_end = dinner.end_time.hour * 60 + dinner.end_time.minute
    next_start = nxt.start_time.hour * 60 + nxt.start_time.minute
    assert next_start >= dinner_end + need
    assert next_start > 18 * 60 + 30  # 修复前 18:30 原样
    assert dinner.start_time == time(17, 0)
    assert notes
    assert not _gap_violations(plan)
    # 幂等
    assert enforce_travel_gaps(plan) == []


def test_enforce_nested_meal_inside_host_window_is_left_alone():
    """同址嵌套餐卡（午饭落在宿主参观窗内）不是一段交通：不得被推向宿主收尾。

    旧口径把「全卡最大收尾」当下一张卡下限，同址 0km 餐卡会被硬推到宿主
    end（12:00 午饭 → 13:32），读路径/落库前置后会把引擎盘面改坏。
    """
    host = _visit("v1", "颐和园", 1, time(9, 32), time(13, 32), loc=LOC_A)
    lunch = _visit(
        "food-lunch-ph-d1",
        "午饭（自由安排）",
        1,
        time(12, 0),
        time(13, 0),
        loc=LOC_A,
        category="food",
    )
    plan = _plan([(1, "北京", [host, lunch])])
    assert enforce_travel_gaps(plan) == []
    assert (lunch.start_time.hour, lunch.start_time.minute) == (12, 0)


def test_enforce_overlapping_placeholder_does_not_push_located_card():
    """无坐标占位卡与下一张景点并窗（引擎 keep 盘）：断链后不按重叠硬推。

    R39c 引擎盘（晚饭 18:35-19:20 与 45 分钟奥园同窗）：旧口径把晚餐收尾
    当奥园下限，v9 被推到 19:20、v10 连锁后移——keep/both 交付时刻被重排。
    """
    dinner = _visit(
        "meal-dinner-3", "晚饭", 1, time(18, 35), time(19, 20), category="food"
    )
    v9 = _visit("v9", "奥林匹克公园", 1, time(18, 35), time(19, 20), loc=LOC_A)
    v10 = _visit("v10", "鸟巢", 1, time(19, 53), time(20, 38), loc=LOC_B)
    plan = _plan([(1, "北京", [dinner, v9, v10])])
    assert enforce_travel_gaps(plan) == []
    assert (v9.start_time.hour, v9.start_time.minute) == (18, 35)
    assert (v10.start_time.hour, v10.start_time.minute) == (19, 53)


def test_enforce_unmovable_pin_reverts_day():
    """钉卡挡路挪不动 → 整日回滚原时刻（诚实交校验点名，不造更差盘面）。"""
    a = _visit("v1", "圆明园", 1, time(9, 0), time(10, 30), loc=LOC_A)
    pinned = _visit(
        "v2", "颐和园", 1, time(10, 30), time(12, 30), loc=LOC_B, pinned=True
    )
    plan = _plan([(1, "北京", [a, pinned])])
    assert enforce_travel_gaps(plan) == []
    assert (pinned.start_time.hour, pinned.start_time.minute) == (10, 30)


def test_enforce_session_anchored_show_not_moved_off_real_session():
    """演出场次锚（it-d5ce80e6bc4d《秦俑情》11/14/17 实录 16:24 案）：

    车程顺延不得把带真场次的演出顶到非场次时刻——改吸附到 >=required 的
    下一个真场次；场次信息在场（opening_hours「约11:00/14:00/17:00」）即
    场次锚，与 fixed_sessions 同权；无可行场次则整日回滚保留原场次点。
    """
    from app.services.itinerary.solver import (
        effective_show_sessions,
        show_session_starts,
    )

    qyq_hours = "多场（约11:00/14:00/17:00，以当日公告为准）"
    sessions = show_session_starts(qyq_hours)
    assert sessions == [11 * 60, 14 * 60, 17 * 60]
    assert effective_show_sessions("show", qyq_hours) == sessions

    # 前一卡收尾 + 车程 > 14:00 场次 → 车程需求落 16:xx 非场次时刻
    a = VisitItem(
        item_id="v1",
        name="西安钟楼",
        city="西安",
        day=1,
        category="park",
        location=GeoPoint(lon=108.9415, lat=34.2622),
        start_time=time(9, 0),
        end_time=time(15, 30),
        duration_minutes=390,
    )
    show = VisitItem(
        item_id="qyq",
        name="《秦俑情》",
        city="西安",
        day=1,
        category="entertainment",
        best_visit_time="show",
        opening_hours=qyq_hours,
        location=GeoPoint(lon=109.2809, lat=34.3804),
        start_time=time(14, 0),
        end_time=time(15, 20),
        duration_minutes=80,
    )
    plan = _plan([(1, "西安", [a, show])])
    assert _gap_violations(plan)  # 修复前确有车程违规
    notes = enforce_travel_gaps(plan)
    s = show.start_time.hour * 60 + show.start_time.minute
    # 演出仍在真场次点；不得落到非场次的「顺延」时刻
    assert s in sessions, (show.start_time, sessions, notes)
    # 吸附后车程不再违规
    assert not _gap_violations(plan)


def test_enforce_session_anchored_show_rolls_back_when_no_session_fits():
    """无可行真场次（车程需求越过末场）→ 整日回滚保留原场次点，不造非场次盘面。"""
    qyq_hours = "多场（约11:00/14:00/17:00，以当日公告为准）"
    a = _visit(
        "v1",
        "西安钟楼",
        1,
        time(9, 0),
        time(23, 0),
        loc=GeoPoint(lon=108.9415, lat=34.2622),
        city="西安",
    )
    show = VisitItem(
        item_id="qyq",
        name="《秦俑情》",
        city="西安",
        day=1,
        category="entertainment",
        best_visit_time="show",
        opening_hours=qyq_hours,
        location=GeoPoint(lon=109.2809, lat=34.3804),
        start_time=time(17, 0),
        end_time=time(18, 20),
        duration_minutes=80,
    )
    plan = _plan([(1, "西安", [a, show])])
    enforce_travel_gaps(plan)
    s = show.start_time.hour * 60 + show.start_time.minute
    assert s == 17 * 60  # 原 17:00 场次点保留


def test_enforce_overflow_drops_optional_card():
    """顺延把可选晚卡顶过 21:00 → 让位留痕；保护卡不动。"""
    a = _visit("v1", "大足石刻", 7, time(15, 0), time(20, 30), loc=LOC_A, must=True)
    b = _visit("v2", "洪崖洞", 7, time(20, 30), time(21, 30), loc=LOC_B)
    plan = _plan([(7, "重庆", [a, b])])
    notes = enforce_travel_gaps(plan)
    names = [i.name for d in plan.days for i in d.items]
    assert "洪崖洞" not in names
    assert any("21:00" in n and "让位" in n for n in notes)
    assert not _gap_violations(plan)

    a2 = _visit("v1", "大足石刻", 7, time(15, 0), time(19, 0), loc=LOC_A, must=True)
    b2 = _visit("v2", "洪崖洞", 7, time(19, 0), time(21, 0), loc=LOC_B)
    plan2 = _plan([(7, "重庆", [a2, b2])])
    enforce_travel_gaps(plan2)
    assert [i.name for i in plan2.days[0].items] == ["大足石刻", "洪崖洞"]
    assert b2.start_time == time(19, 30)
    assert b2.end_time == time(21, 30)


def test_enforce_must_sighting_past_day_end_aborts_day():
    """必去观光顺延越 21:00 → 整日回滚（不交付 >21:00 假时刻），交校验器点名。"""
    a = _visit("v1", "大足石刻", 7, time(15, 0), time(20, 30), loc=LOC_A, must=True)
    b = _visit("v2", "洪崖洞", 7, time(20, 30), time(21, 30), loc=LOC_B, must=True)
    plan = _plan([(7, "重庆", [a, b])])
    enforce_travel_gaps(plan)
    # 必去顺延越 21:00 不得交付：整日回滚，原时刻（合法窗）原样保留。
    assert b.start_time.hour * 60 + b.start_time.minute == 20 * 60 + 30
    for day in plan.days:
        for i in day.items:
            if i.start_time is None:
                continue
            s = i.start_time.hour * 60 + i.start_time.minute
            s + (i.duration_minutes or 60)
            cap = sightseeing_day_end_cap(i)
            if cap is not None:
                assert s < cap, f"{i.name} 交付到 {s} >= 21:00 最晚开场闸"


def test_enforce_idempotent():
    a = _visit("v1", "杜甫草堂", 3, time(12, 0), time(14, 15), loc=LOC_A, city="成都")
    meal = _visit(
        "meal-lunch-3",
        "蜀九香火锅",
        3,
        time(14, 15),
        time(15, 15),
        loc=LOC_B,
        category="food",
        city="成都",
    )
    plan = _plan([(3, "成都", [a, meal])])
    enforce_travel_gaps(plan)
    snapshot = [
        (i.item_id, i.start_time, i.end_time) for d in plan.days for i in d.items
    ]
    assert enforce_travel_gaps(plan) == []
    assert [
        (i.item_id, i.start_time, i.end_time) for d in plan.days for i in d.items
    ] == snapshot


def test_night_card_reanchored_after_enforce():
    """夜卡只在末件顶过它时后移，绝不前拽（旧口径会把夜卡拽到末件尾+30）。"""
    a = _visit("v1", "杜甫草堂", 3, time(12, 0), time(14, 15), loc=LOC_A, city="成都")
    b = _visit("v2", "环球中心", 3, time(14, 15), time(18, 15), loc=LOC_B, city="成都")
    night = _visit(
        "hotel-night-d3",
        "🏨 回酒店·夜间休息",
        3,
        time(21, 0),
        time(21, 30),
        category="hotel",
        city="成都",
    )
    plan = _plan([(3, "成都", [a, b, night])])
    enforce_travel_gaps(plan)
    last_end = max(
        i.end_time.hour * 60 + i.end_time.minute
        for d in plan.days
        for i in d.items
        if not i.item_id.startswith("hotel-night")
    )
    night_start = night.start_time.hour * 60 + night.start_time.minute
    # 末件 18:45 左右收工、夜卡原 21:00 已在其后：原时刻保留，不被前拽。
    assert night_start == 21 * 60
    assert night_start >= last_end + 30


def test_night_card_pushed_later_when_last_item_runs_late():
    """末件被顺延到夜卡之后时，夜卡随之后移（仍不得早于末件尾+30）。
    2026-12-09：可选观光顺延越 21:00 日终 → 让位落行（不再用 21:30 软线），
    末件不再跑到夜卡之后，夜卡原时刻（≥末件尾+30）原样保留、不被拉前。"""
    a = _visit(
        "v1", "大足石刻", 7, time(14, 0), time(19, 0), loc=LOC_A, must=True, city="重庆"
    )
    b = _visit("v2", "洪崖洞", 7, time(21, 0), time(22, 30), loc=LOC_B, city="重庆")
    night = _visit(
        "hotel-night-d7",
        "🏨 回酒店·夜间休息",
        7,
        time(21, 0),
        time(21, 30),
        category="hotel",
        city="重庆",
    )
    plan = _plan([(7, "重庆", [a, b, night])])
    enforce_travel_gaps(plan)
    last_end = max(
        i.end_time.hour * 60 + i.end_time.minute
        for d in plan.days
        for i in d.items
        if not i.item_id.startswith("hotel-night")
    )
    night_start = night.start_time.hour * 60 + night.start_time.minute
    assert night_start == 21 * 60
    assert night_start >= last_end + 30


# --- 接线源码门 -------------------------------------------------------------


def test_assembly_and_edit_chain_and_leg_numbers_wired():
    """assemble / 编辑链两处 / 班次回填尾 / GET 读闸 全部接同一对函数。"""
    import inspect

    from app.api import plan as api_plan
    from app.services.trip_solver import leg_numbers, live
    from app.services.trip_solver.assembly import materialize

    assert "enforce_travel_gaps(plan" in inspect.getsource(materialize.assemble)
    edit_src = inspect.getsource(live.edit_session_via_trip_solver)
    assert edit_src.count("push_after_intercity(") == 2
    assert edit_src.count("enforce_travel_gaps(") == 2
    assert "enforce_travel_gaps(plan)" in inspect.getsource(
        leg_numbers.fill_structural_leg_numbers
    )
    get_src = inspect.getsource(api_plan.get_plan_session)
    assert "reseat_cards_inside_transfer_window(session.plan)" in get_src
    assert "enforce_travel_gaps(" in get_src
    assert "manual_priority_names(session)" in get_src
