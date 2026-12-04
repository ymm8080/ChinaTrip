# -*- coding: utf-8 -*-
"""R59b 优先级分诊与诚实披露回归（2026-11-29 用户选 A 全量改）。

c89b6e81 实录链的修复点：
①空档填充不补必去来源件（故宫以 extras-8 非必去卡回魂案）；
②空档填充/端点压缩档做「当天闭馆」日期闸（周一闭馆不再进周一）；
③移除端点日必去前判定真实阻塞原因（闭馆点名日期/容量点名必去），
  unplaced chip 带 must 来源标记；
④选点层桶/品类闸豁免必去——必去不再进 type_asks 被问「默认未排入」；
⑤覆盖横幅尾缀容错（圆明园 vs 海淀区圆明园景区 不再误报未排上）；
⑥B-01 降级落 unplaced 带 must/opening_hours；
⑦api 缝尝试过而未承接时补事实披露（源码门）。
"""

from datetime import time as _t

from app.services.agent.plan import (
    PlanningAgent,
    _cand_name_hits_musts,
    _fill_leftover_with_diverse_sights,
    _must_removal_blocker,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    UnplacedCandidate,
    VisitItem,
)
from app.services.itinerary.request_coverage import (
    _twin_cover,
    unarranged_must_visits,
)

GG_HOURS = (
    "周一关闭(法定节假日除外),4月1日至10月31日,周二至周日08:30-17:00"
    "(16:00停止检票),11月1日至3月31日,周二至周日08:30-16:30(15:30停止检票)"
)


def _v(item_id, name, *, day, dur=90, lon=116.40, lat=39.91, **kw):
    base = dict(
        item_id=item_id,
        name=name,
        city="北京",
        day=day,
        duration_minutes=dur,
        category="attraction",
        location=GeoPoint(lon=lon, lat=lat),
    )
    base.update(kw)
    return VisitItem(**base)


def _arrival(day_no, frm="成都"):
    return TransferItem(
        item_id=f"t-in-d{day_no}",
        day=day_no,
        seq=1,
        mode="train",
        from_city=frm,
        to_city="北京",
        start_time=_t(9, 0),
        end_time=_t(12, 0),
    )


def _must_gg(day_no, **kw):
    base = dict(
        dur=240,
        must=True,
        pinned=True,
        tier=1,
        site_rank=0,
        opening_hours=GG_HOURS,
    )
    base.update(kw)
    return _v("gg", "故宫博物院", day=day_no, **base)


# --------------------------------------------------------------- ① 填充跳过必去件
def _fill_plan(start_date="2026-12-02"):
    return ItineraryPlan(
        itinerary_id="it-r59b",
        cities=["北京"],
        start_date=start_date,
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    _v(
                        "hm",
                        "出发",
                        day=1,
                        dur=30,
                        category="hotel",
                        start_time=_t(8, 30),
                        end_time=_t(9, 0),
                    ),
                    _v(
                        "dinner",
                        "晚饭",
                        day=1,
                        dur=90,
                        category="food",
                        start_time=_t(19, 0),
                        end_time=_t(20, 30),
                        lon=116.44,
                        lat=39.90,
                    ),
                ],
            )
        ],
        assumptions=[],
    )


def test_filler_skips_must_origin_candidate():
    plan = _fill_plan()
    plan.unplaced = [
        UnplacedCandidate(
            name="故宫博物院",
            category="museum",
            duration_minutes=120,
            location=GeoPoint(lon=116.46, lat=39.93),
            city="北京",
            poi_id="gg",
            must=True,  # 被裁必去（R59b 起带旗）
            opening_hours=GG_HOURS,
        )
    ]
    notes = _fill_leftover_with_diverse_sights(plan)
    assert not notes, "必去来源件不得被空档填充加回"
    assert all(i.name != "故宫博物院" for d in plan.days for i in d.items)


def test_filler_still_places_plain_candidate():
    plan = _fill_plan()
    plan.unplaced = [
        UnplacedCandidate(
            name="老舍茶馆",
            category="attraction",
            duration_minutes=90,
            location=GeoPoint(lon=116.46, lat=39.93),
            city="北京",
            poi_id="ls",
        )
    ]
    notes = _fill_leftover_with_diverse_sights(plan)
    assert notes, "普通候选照常补"
    assert any(i.name == "老舍茶馆" for d in plan.days for i in d.items)


# --------------------------------------------------------------- ② 填充闭馆日闸
def test_filler_skips_closed_monday_for_candidate():
    plan = _fill_plan(start_date="2026-12-07")  # 周一
    plan.unplaced = [
        UnplacedCandidate(
            name="故宫博物院",
            category="museum",
            duration_minutes=120,
            location=GeoPoint(lon=116.46, lat=39.93),
            city="北京",
            poi_id="gg",
            opening_hours=GG_HOURS,  # 周一关闭
        )
    ]
    notes = _fill_leftover_with_diverse_sights(plan)
    assert not notes, "周一闭馆件不得被补进周一空档（c89b 案 extras 回魂变体）"
    assert all(i.name != "故宫博物院" for d in plan.days for i in d.items)


# --------------------------------------------------------------- ③ 移除诚实披露
def _beijing_plan(start_date, gg_day, *, days, regular_full):
    """北京多日盘：gg 独占 gg_day（到达/端点形态）；其余天按 regular_full
    塞满同级必去（圆明园 180 + 天坛 150，带时刻）或只放轻量什刹海。"""
    days_out = []
    for d in range(1, days + 1):
        if d == gg_day:
            items = [_must_gg(d, start_time=None, end_time=None)]
            if d == 1:
                items.insert(0, _arrival(1))
            days_out.append(DayPlan(day=d, base_city="北京", items=items))
            continue
        if regular_full:
            items = [
                _v(
                    f"y{d}",
                    "圆明园",
                    day=d,
                    dur=180,
                    must=True,
                    pinned=True,
                    tier=3,
                    site_rank=40,
                    start_time=_t(9, 0),
                    end_time=_t(12, 0),
                    lon=116.31,
                    lat=40.00,
                ),
                _v(
                    f"t{d}",
                    "天坛",
                    day=d,
                    dur=150,
                    must=True,
                    pinned=True,
                    tier=1,
                    site_rank=0,
                    start_time=_t(13, 0),
                    end_time=_t(15, 30),
                    lon=116.41,
                    lat=39.88,
                ),
            ]
        else:
            items = [
                _v(
                    f"light{d}",
                    "什刹海",
                    day=d,
                    dur=60,
                    start_time=_t(14, 30),
                    end_time=_t(15, 30),
                    lon=116.38,
                    lat=39.94,
                ),
            ]
        days_out.append(DayPlan(day=d, base_city="北京", items=items))
    return ItineraryPlan(
        itinerary_id="it-r59b",
        cities=["北京"],
        start_date=start_date,
        days=days_out,
        assumptions=[],
    )


def _run_rescue(plan):
    agent = PlanningAgent.__new__(PlanningAgent)
    agent._wish_bindings = {}
    agent._solve = lambda *a, **kw: None
    return agent._must_visit_crossday_rescue(plan, protect=set())


def test_rescue_removal_names_closed_day(monkeypatch):
    """故宫被端点日规则裁掉时，披露要点名真实阻塞（第2天闭馆），
    unplaced chip 带 must 来源——不再给「想加回可指定其他天」这种无解指引。"""
    plan = _beijing_plan("2026-12-06", gg_day=1, days=2, regular_full=False)
    monkeypatch.setattr(
        "app.services.agent.plan._fallback_sequence_times", lambda p: None
    )
    out, notes = _run_rescue(plan)
    chip = next((u for u in out.unplaced if u.name == "故宫博物院"), None)
    assert chip is not None and chip.reason == "endpoint_stay"
    assert chip.must is True, "移除的必去 chip 必须带 must 来源标记"
    assert chip.opening_hours == GG_HOURS
    assert any("第2天闭馆" in n for n in notes), f"闭馆阻塞要点名日期: {notes}"
    assert any("调整" in n for n in notes), "披露要给可行路径（调日期）"


def test_rescue_removal_names_capacity_occupants(monkeypatch):
    """其余各天开放但被必去占满：披露点名占用的必去（要加回请删减/加天）。"""
    plan = _beijing_plan("2026-11-30", gg_day=1, days=2, regular_full=True)
    monkeypatch.setattr(
        "app.services.agent.plan._fallback_sequence_times", lambda p: None
    )
    out, notes = _run_rescue(plan)
    chip = next((u for u in out.unplaced if u.name == "故宫博物院"), None)
    assert chip is not None and chip.reason == "endpoint_stay"
    assert chip.must is True
    assert any("已被必去占满" in n for n in notes), f"容量阻塞要点名占用必去: {notes}"


def test_rescue_compression_skipped_when_own_day_closed(monkeypatch):
    """故宫绑在周一到达日（闭馆日）：压缩档必须跳过（周一给故宫压到 60 分钟
    仍是闭馆卡）——移除并披露容量阻塞；任何一天都不得有带时刻的故宫卡。"""
    plan = _beijing_plan("2026-11-30", gg_day=1, days=3, regular_full=True)
    for it in plan.days[0].items:
        if it.item_id == "gg":
            it.opening_hours = "周一关闭,周二至周日10:00-22:00"
    monkeypatch.setattr(
        "app.services.agent.plan._fallback_sequence_times", lambda p: None
    )
    out, notes = _run_rescue(plan)
    chip = next((u for u in out.unplaced if u.name == "故宫博物院"), None)
    kept = [i for d in out.days for i in d.items if i.item_id == "gg"]
    assert all(i.start_time is None for i in kept), "闭馆日不得给故宫排时刻"
    assert chip is not None and chip.must is True, "应移除落想去且带必去旗"
    assert any("已被必去占满" in n for n in notes), f"容量披露: {notes}"


# --------------------------------------------------------------- ③b blocker 单元
def test_blocker_helper_closed_and_capacity():
    plan = _beijing_plan("2026-12-06", gg_day=1, days=2, regular_full=False)
    gg = _must_gg(1, start_time=None, end_time=None)
    zh, en = _must_removal_blocker(plan, "北京", gg)
    assert "闭馆" in zh and "第2天" in zh, zh
    plan2 = _beijing_plan("2026-11-30", gg_day=1, days=2, regular_full=True)
    zh2, en2 = _must_removal_blocker(plan2, "北京", gg)
    assert "已被必去占满" in zh2 and "圆明园" in zh2, zh2


# --------------------------------------------------------------- ④ 选点豁免必去
def _cand(name, rating, *, cat="museum", tags=("unesco",), src="unesco", city="北京"):
    return {
        "name": name,
        "category": cat,
        "source": src,
        "tags": list(tags),
        "rating": rating,
        "rating_count": 100,
        "suggested_duration_min": 120,
        "location": (116.40, 39.91),
        "city": city,
        "source_poi_id": f"p_{name}",
        "address": "北京市",
        "best_visit_time": "any",
    }


def test_selection_bucket_spares_musts():
    rows = [
        _cand("大运河博物馆", 4.99),
        _cand("中国国家博物馆", 4.98),
        _cand("故宫博物院", 4.90, tags=("unesco", "5a")),
    ]
    ta = []
    picked = PlanningAgent._deterministic_selection(
        rows,
        3,
        {"北京": (1, 3)},
        transfer_days=set(),
        arrival_days=set(),
        type_asks=ta,
        must_names={"故宫博物院"},
    )
    names = [p.get("name") for p in picked]
    assert "故宫博物院" in names, "必去行不受桶上限裁剪"
    assert not [a for a in ta if a["name"] == "故宫博物院"], "必去不进 type_asks"
    assert any(a["name"] == "中国国家博物馆" for a in ta), "非必去同行照旧被裁+待问"


def test_selection_bucket_without_musts_keeps_cap():
    rows = [
        _cand("大运河博物馆", 4.99),
        _cand("中国国家博物馆", 4.98),
        _cand("故宫博物院", 4.90, tags=("unesco", "5a")),
    ]
    ta = []
    PlanningAgent._deterministic_selection(
        rows,
        3,
        {"北京": (1, 3)},
        transfer_days=set(),
        arrival_days=set(),
        type_asks=ta,
    )
    assert any(a["name"] == "故宫博物院" for a in ta), "无 must_names 时旧口径不变"


def test_cand_name_hits_musts_unit():
    assert _cand_name_hits_musts("故宫博物院", {"故宫博物院"})
    assert _cand_name_hits_musts("鸟巢(国家体育场)", {"国家体育场"})
    assert not _cand_name_hits_musts("故宫钟表馆", {"国家体育场"})
    assert not _cand_name_hits_musts("", {"故宫"})


# --------------------------------------------------------------- ⑤ 横幅尾缀容错
def _plan_with(name):
    return ItineraryPlan(
        itinerary_id="it-r59b",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    _v(
                        "x",
                        name,
                        day=1,
                        dur=120,
                        start_time=_t(9, 0),
                        end_time=_t(11, 0),
                    ),
                ],
            )
        ],
        assumptions=[],
    )


def test_unarranged_tails_covered():
    assert unarranged_must_visits(_plan_with("海淀区圆明园景区"), ["圆明园"]) == []
    assert unarranged_must_visits(_plan_with("故宫博物院"), ["故宫博物院"]) == []


def test_twin_rule_distinct_site_still_flagged():
    assert not _twin_cover("外滩", "外滩源"), "专名性后缀仍是不同景点"
    assert unarranged_must_visits(_plan_with("外滩源"), ["外滩"]) == ["外滩"]


# --------------------------------------------------------------- ⑥ B-01 降级带旗
def test_demoted_must_carries_flags():
    from app.services.itinerary.request_coverage import demote_untimed_musts

    plan = ItineraryPlan(
        itinerary_id="it-r59b",
        cities=["北京"],
        days=[
            DayPlan(
                day=1,
                base_city="北京",
                items=[
                    _must_gg(1, start_time=None, end_time=None),
                ],
            )
        ],
        assumptions=[],
        unplaced=[],
    )
    notes = demote_untimed_musts(plan)
    assert notes
    u = next(u for u in plan.unplaced if u.name == "故宫博物院")
    assert u.must is True and u.opening_hours == GG_HOURS


# --------------------------------------------------------------- ⑦ api 缝披露门
def test_seam_disclosure_wiring_present():
    import io
    import os
    from pathlib import Path

    # 缺省走本仓根（跨平台），R59B_REPO 仍可显式覆盖
    root = os.environ.get("R59B_REPO", str(Path(__file__).resolve().parents[1]))
    src = io.open(os.path.join(root, "app", "api", "plan.py"), encoding="utf-8").read()
    assert src.count("seam_attempted_local") >= 2, "缝尝试标记接线"
    assert "求解引擎未能承接本次生成" in src, "未承接必须披露"
