"""R93（2026-12-04 圆明园重复腿案）回归测试。

用户实报两处：
①「after 圆明园 there are three duplicate transportation legs for 13.5 km,
30 minutes, one of them even calculate twice in transportation period time」
——站点被 remove 后幽灵接驳卡（access-out-<id>）残留，腿链跨幽灵卡重算；
②「回城 14:10 打车约30分 REPEAT THREE TIMES」——纯打车回程的
taxi_minutes 就是回程本身，hint 尾段 + 卡面 + 页脚腿行三处同屏。

修复：remove 级联删 dependent 渲染卡 + 出站/入库孤儿卡清闸；
纯打车回程不出尾段（hint 与卡面时刻同步）。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.itinerary.legs import (
    _return_hint_source,
    _return_hint_text,
    attach_return_cards,
    reconcile_return_projection,
)
from app.services.itinerary.models import DayPlan, DiffOp, ItineraryPlan, VisitItem
from app.services.itinerary.pipeline import (
    apply_diffs,
    drop_orphan_render_cards,
)


def _plan(*items: VisitItem, day: int = 1) -> ItineraryPlan:
    return ItineraryPlan(
        itinerary_id="it-test-r93",
        cities=["北京"],
        days=[DayPlan(day=day, base_city="北京", items=list(items))],
    )


def _visit(item_id: str, name: str, start="09:00", minutes=120) -> VisitItem:
    hh, mm = (int(x) for x in start.split(":"))
    end = hh * 60 + mm + minutes
    return VisitItem(
        item_id=item_id,
        name=name,
        category="park",
        city="北京",
        day=1,
        start_time=start,
        end_time=f"{end // 60:02d}:{end % 60:02d}",
        duration_minutes=minutes,
    )


def _by_id(plan: ItineraryPlan, item_id: str):
    return next(i for d in plan.days for i in d.items if (i.item_id or "") == item_id)


# ---------------------------------------------------------------- 级联删除


def test_remove_cascades_dependent_render_cards():
    plan = _plan(
        _visit("hotel-morning-d1", "🏨 从酒店出发"),
        _visit("access-out-v1", "🚌 去程", start="07:00", minutes=110),
        _visit("v1", "八达岭长城", start="09:00", minutes=180),
        _visit("v2", "圆明园", start="14:00", minutes=60),
    )
    out = apply_diffs(plan, [DiffOp(op="remove", item_id="v1")])
    ids = [i.item_id for d in out.days for i in d.items]
    assert "v1" not in ids
    assert "access-out-v1" not in ids  # R93: 幽灵去程卡随站点一起走
    assert "v2" in ids


def test_drop_orphan_render_cards_sweeps_legacy_dirty_plan():
    # 升级前旧会话盘：v1 已不在盘面，access-out-v1 / access-return-v1 /
    # taxi-board-v1 幽灵卡残留（1520 会话实录）。
    plan = _plan(
        _visit("hotel-morning-d1", "🏨 从酒店出发"),
        _visit("access-out-v1", "🚌 去程", start="07:00", minutes=110),
        _visit("access-return-v1", "🚌 回城", start="11:00", minutes=110),
        _visit("v2", "圆明园", start="13:49", minutes=60),
    )
    dropped = drop_orphan_render_cards(plan)
    assert dropped == 2
    ids = [i.item_id for d in plan.days for i in d.items]
    assert "access-out-v1" not in ids and "access-return-v1" not in ids
    assert "v2" in ids
    # 幂等
    assert drop_orphan_render_cards(plan) == 0


def test_drop_orphan_keeps_cards_with_live_owner():
    plan = _plan(
        _visit("access-out-v1", "🚌 去程", start="07:00", minutes=110),
        _visit("v1", "八达岭长城", start="09:00", minutes=180),
    )
    assert drop_orphan_render_cards(plan) == 0


def test_drop_orphan_render_card_on_wrong_day():
    """宿主还在盘面、但接驳卡漂到别的天：按孤儿清掉。

    2026-12-05 it-665d00e2bea1 实录：上海 Day7 的 access-out-v7 落到北京
    Day3，旧闸只看宿主是否还在（在），跨天漂移漏检。
    """
    day1 = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _visit("access-out-v7", "🚌 去程", start="09:00", minutes=110),
            _visit("v2", "钟鼓楼", start="10:30", minutes=90),
        ],
    )
    day2 = DayPlan(
        day=2,
        base_city="上海",
        items=[_visit("v7", "外滩", start="09:00", minutes=90)],
    )
    plan = ItineraryPlan(
        itinerary_id="it-test-r93-crossday",
        cities=["北京", "上海"],
        days=[day1, day2],
    )
    assert drop_orphan_render_cards(plan) == 1
    assert "access-out-v7" not in [i.item_id for i in day1.items]
    assert "v7" in [i.item_id for i in day2.items]


# ------------------------------------------------- 纯打车回程不重复尾段


def _taxi_return_detail() -> dict:
    return {
        "mode": "taxi",
        "direction": "return",
        "to_city": True,
        "taxi_km": 13.5,
        "taxi_minutes": 30,
        "wait_minutes": 0,
        "service_minutes": 30,
        "walk_minutes": 0,
        "gateway": None,
        "alight": None,
        "next_stop": "市区",
        "service_name": None,
        "board_time": "14:10",
        "next_item_id": None,
        "depart_time": "14:10",
        "arrive_time": "14:40",
        "taxi_cost": 45,
    }


def test_pure_taxi_return_no_tail_dup():
    site = _visit("v2", "圆明园", start="12:40", minutes=90)
    site.next_leg_detail = _taxi_return_detail()
    site.next_leg_minutes = 30
    site.distance_to_next_km = 13.5
    site.next_leg_mode = "taxi"
    plan = _plan(_visit("hotel-morning-d1", "🏨 从酒店出发"), site)
    out = attach_return_cards(plan)
    d1 = out.days[0]
    card = next(i for i in d1.items if (i.item_id or "").startswith("access-return-"))
    site_out = _by_id(out, "v2")
    # R93：卡本身就是这段打车——不再挂尾段腿行（页脚不再重复一行 13.5km/30分）
    assert card.distance_to_next_km is None
    assert card.next_leg_minutes is None
    # 景区卡只剩一行同步 hint，时刻与卡面一致（attach_return_cards 在深拷贝
    # 副本上投影，断言读 out）
    assert site_out.return_hint == "🚌 回城 14:10 · 约 14:40"
    assert site_out.distance_to_next_km is None and site_out.next_leg_minutes is None
    # 明细保留（重建/点选重排还要用）
    assert card.next_leg_detail.get("direction") == "return"


def test_shuttle_return_keeps_tail():
    detail = _taxi_return_detail()
    detail.update(
        {
            "mode": "access",
            "service_name": "前门旅游专线",
            "alight": "前门发车中心",
            "next_stop": "圆明园",
            "taxi_minutes": 30,
            "taxi_km": 13.37,
            "taxi_cost": 37,
            "depart_time": None,
            "arrive_time": None,
        }
    )
    site = _visit("v1", "八达岭长城", start="13:20", minutes=180)
    site.next_leg_detail = detail
    plan = _plan(site)
    out = attach_return_cards(plan)
    card = next(
        i for i in out.days[0].items if (i.item_id or "").startswith("access-return-")
    )
    # R38 班车回程：落点 → 下一站真尾段保留
    assert card.distance_to_next_km == 13.37
    assert card.next_leg_minutes == 30
    assert card.next_leg_cost_cny == 37


def test_hint_synced_after_clamp():
    # 班次 depart 早于散场 → 钳到卡面 end_time，hint 必须跟卡面（1520 会话
    # 实报 hint 14:49 vs 卡面 15:35 同屏冲突）。
    detail = _taxi_return_detail()
    detail["depart_time"] = "13:50"  # 早于 14:10 散场
    site = _visit("v2", "圆明园", start="12:40", minutes=90)  # end 14:10
    site.next_leg_detail = detail
    plan = _plan(site)
    out = attach_return_cards(plan)
    card = next(
        i for i in out.days[0].items if (i.item_id or "").startswith("access-return-")
    )
    assert str(card.start_time) == "14:10:00"
    assert _by_id(out, "v2").return_hint == "🚌 回城 14:10 · 约 14:40"


def test_reconcile_hint_uses_card_times_and_no_taxi_tail():
    # R66 场景：annotate 回魂后 reconcile 清腿行 + 补 hint——hint 时刻以
    # 实际回城卡为准，纯打车回程不拼尾段。
    detail = _taxi_return_detail()
    detail["taxi_minutes"] = 72
    detail["depart_time"] = "14:49"
    detail["arrive_time"] = "16:01"
    site = _visit("v2", "圆明园", start="14:35", minutes=60)
    site.next_leg_detail = detail
    site.next_leg_minutes = 72
    site.distance_to_next_km = 22.39
    card = _visit(
        "access-return-v2", "🚌 回城（打车回市区）", start="15:35", minutes=72
    )
    card.next_leg_detail = dict(detail, owner_item_id="v2", to_city=True)
    plan = _plan(site, card)
    reconcile_return_projection(plan)
    assert site.return_hint == "🚌 回城 15:35 · 约 16:47"
    assert site.distance_to_next_km is None
    assert site.next_leg_minutes is None


def test_hint_source_strips_tail_for_taxi_only():
    d = _taxi_return_detail()
    src = _return_hint_source(d)
    assert "taxi_minutes" not in src and "next_stop" not in src
    # 无「打车约30分 → 市区」尾句
    assert "打车" not in _return_hint_text(src)
    d2 = dict(_taxi_return_detail(), service_name="前门旅游专线", alight="前门")
    assert _return_hint_source(d2) is d2
