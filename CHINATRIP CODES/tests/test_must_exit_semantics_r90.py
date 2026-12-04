# -*- coding: utf-8 -*-
"""必去/王牌卡统一退出语义（R90，2026-12-04 四项挂账拍板）。

锁四条产品规则，防止四个「消失出口」语义回退：
    R-1：必去卡排不下时刻时永不走 drop 删除通道——暂留原天待重排，
         由出站闸 demote_untimed_musts 降级到 unplaced + 横幅披露。
    ③ ：跨城日合法暂存的必去/王牌无时刻卡不记 rule4 硬 error；
         普通无时刻卡仍硬失败（防「第3天厦门+9am航班」静默漏检）。
    R-3：多个必去排不下时，降级产物按 must_visits 点名序落 unplaced。
    R-2：有必去未排上时主动给「加天数 / 精简必去」建议，幂等去重。
"""

from __future__ import annotations

from datetime import time

from app.services.agent.plan import drop_dangling_visits
from app.services.itinerary import validate_plan
from app.services.itinerary.models import (
    DayPlan,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary.request_coverage import (
    demote_untimed_musts,
    overcapacity_advice,
)


def _visit(
    name,
    *,
    day=1,
    must=False,
    pinned=False,
    created=False,
    curated=False,
    tier=None,
    start=None,
    end=None,
    city="上海",
):
    return VisitItem(
        item_id=f"v-{name}",
        name=name,
        day=day,
        city=city,
        must=must,
        pinned=pinned,
        created=created,
        curated=curated,
        tier=tier,
        start_time=start,
        end_time=end,
    )


def _plan(items, *, cities=("上海", "苏州")):
    return ItineraryPlan(
        itinerary_id="it-r90",
        cities=list(cities),
        days=[DayPlan(day=1, base_city=cities[0], items=items)],
    )


# --- R-1：必去卡不被 drop 删除 --------------------------------------------


def test_r1_must_untimed_stays_on_day_not_dropped():
    """必去无时刻卡在混合日不被 drop 当残渣删掉（等 demote 接手）。"""
    timed = _visit("已排景点", start=time(9, 0), end=time(10, 0))
    must = _visit("颐和园", must=True)
    plan = _plan([timed, must])
    notes = drop_dangling_visits(plan)
    assert any(i.item_id == "v-颐和园" for i in plan.days[0].items), (
        "必去无时刻卡不应被 drop 删除"
    )
    assert any("颐和园" in n for n in notes), "应披露暂留待重排"


def test_r1_plain_untimed_still_dropped():
    """非受保护的普通无时刻卡仍按原口径删除（防止豁免面扩大）。"""
    timed = _visit("已排景点", start=time(9, 0), end=time(10, 0))
    plain = _visit("普通残渣")
    plan = _plan([timed, plain])
    drop_dangling_visits(plan)
    assert all(i.item_id != "v-普通残渣" for i in plan.days[0].items)


# --- ③：rule4 对合法暂存卡豁免 --------------------------------------------


def _rule4(plan):
    report = validate_plan(plan, poi_hours=[])
    return [v for v in report.violations if v.rule_id == 4]


def test_rule4_exempts_must_untimed_on_transfer_day():
    tr = TransferItem(
        item_id="t1",
        day=1,
        seq=1,
        start_time=time(14, 0),
        end_time=time(16, 0),
        from_city="上海",
        to_city="苏州",
    )
    must = _visit("颐和园", must=True)
    plan = _plan([tr, must])
    assert _rule4(plan) == [], "必去合法暂存的无时刻卡不应记 rule4 error"


def test_rule4_exempts_created_curated_tier3():
    tr = TransferItem(
        item_id="t1",
        day=1,
        seq=1,
        start_time=time(14, 0),
        end_time=time(16, 0),
        from_city="上海",
        to_city="苏州",
    )
    plan = _plan(
        [
            tr,
            _visit("手建", created=True),
            _visit("精选", curated=True),
            _visit("王牌", tier=3),
            _visit("钉住", pinned=True),
        ]
    )
    assert _rule4(plan) == []


def test_rule4_still_errors_on_plain_untimed():
    """普通无时刻卡在跨城日仍必须硬失败——不静默漏检。"""
    tr = TransferItem(
        item_id="t1",
        day=1,
        seq=1,
        start_time=time(14, 0),
        end_time=time(16, 0),
        from_city="上海",
        to_city="苏州",
    )
    plan = _plan([tr, _visit("普通景点")])
    hits = _rule4(plan)
    assert len(hits) >= 1, "普通无时刻卡仍应记 rule4 error"


# --- R-3：按点名序降级 ----------------------------------------------------


def test_r3_demote_follows_must_visit_order():
    plan = _plan(
        [
            _visit("后点名", must=True),
            _visit("先点名", must=True),
        ]
    )
    notes = demote_untimed_musts(plan, must_order=["先点名", "后点名"])
    assert [u.name for u in plan.unplaced] == ["先点名", "后点名"]
    assert len(notes) == 2


def test_r3_demote_idempotent():
    plan = _plan([_visit("A", must=True), _visit("B", must=True)])
    demote_untimed_musts(plan, must_order=["A", "B"])
    assert demote_untimed_musts(plan, must_order=["A", "B"]) == []
    assert len(plan.unplaced) == 2


# --- R-2：超容量主动建议 --------------------------------------------------


def test_r2_advice_when_unarranged():
    advice = overcapacity_advice(["颐和园", "天安门"], ["颐和园", "天安门", "故宫"], 2)
    assert "颐和园" in advice
    assert "加" in advice or "增加" in advice or "精简" in advice


def test_r2_no_advice_when_all_arranged():
    assert overcapacity_advice([], ["颐和园"], 2) is None


def test_r2_en_advice():
    advice = overcapacity_advice(["Summer Palace"], ["Summer Palace"], 2, lang="en")
    assert "must-visits" in advice
