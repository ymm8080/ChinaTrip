# -*- coding: utf-8 -*-
"""R57 必去优先级收口回归（2026-11-29 用户「故宫/长城最重要，优先级最高」）。

用户实录（8 天 上海3+成都3+北京2，心愿单 14 必去）：慕田峪长城被同天
城心必去（颐和园 300′+圆明园 180′）挤成灰卡，故宫被端点日铁律移除——
北京两天最后只剩什刹海/鸟巢/颐和园/圆明园，头牌全灭。

本文件锁远郊占天完整化（_separate_remote_must_days 收口）：
①占天日上挪不走的城心必去，远郊件重要度不吃亏（名录秩/档位 ≤）时
  让位落「想去」——不再共享同天把远郊必去挤成灰卡；
②reopen 保位（远郊件已有时刻=占天诉求已兑现）不挤邻居；
③严格更弱的远郊件不抢城心王牌的日子。
（端点必去压缩保留见 test_untimed_final_sweep.py R57 用例。）
"""

from datetime import time as _t

from app.services.agent.plan import (
    _mark_remote_visits,
    _separate_remote_must_days,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)

GG = (116.40965974331732, 39.92549569079433)  # 故宫博物院（城心）
TT = (116.41283971321243, 39.88360247943743)  # 天坛（城心）
YHY = (116.27494430074763, 39.99872644169878)  # 颐和园（~15km 非远郊）
MTY = (116.55980232499265, 40.426661851582196)  # 慕田峪长城（>50km 远郊）


def _v(item_id, name, *, dur, lon, lat, day=1, **kw):
    base = dict(
        item_id=item_id,
        name=name,
        city="北京",
        day=day,
        duration_minutes=dur,
        category="sight",
        location=GeoPoint(lon=lon, lat=lat),
    )
    base.update(kw)
    return VisitItem(**base)


def _plan(days):
    return ItineraryPlan(
        itinerary_id="it-r57",
        cities=["北京"],
        days=days,
        assumptions=[],
    )


def _sights(day):
    return [v.item_id for v in day.items if (v.category or "") not in ("food", "hotel")]


def test_remote_must_evicts_unrehomeable_city_must():
    # 占天日上的城心必去无处可挪（单日行程，同档 rank 0）→ 让位落
    # 「想去」，远郊必去独占该天；不再共享同天挤成灰卡。
    gg = _v("gg", "故宫博物院", dur=240, lon=GG[0], lat=GG[1], must=True, site_rank=0)
    mt = _v("mt", "慕田峪长城", dur=180, lon=MTY[0], lat=MTY[1], must=True, site_rank=0)
    plan = _plan([DayPlan(day=1, base_city="北京", items=[gg, mt])])
    _mark_remote_visits(plan)
    assert mt.remote is True and gg.remote is False
    notes = _separate_remote_must_days(plan)
    d1 = next(d for d in plan.days if d.day == 1)
    assert _sights(d1) == ["mt"], "远郊占天日只留远郊必去"
    evicted = next(u for u in plan.unplaced if u.name == "故宫博物院")
    assert evicted.reason == "yield_remote_must"
    assert any("远郊那天只留" in n and "让位" in n for n in notes)


def test_remote_must_evicts_weaker_rank_city_must():
    # 5A 档城心件（rank 30）挡 rank 0 远郊必去 → 同样让位（秩严格判）。
    ymy = _v(
        "ymy",
        "海淀区圆明园景区",
        dur=180,
        lon=YHY[0],
        lat=YHY[1],
        must=True,
        site_rank=30,
    )
    mt = _v("mt", "慕田峪长城", dur=180, lon=MTY[0], lat=MTY[1], must=True, site_rank=0)
    plan = _plan([DayPlan(day=1, base_city="北京", items=[ymy, mt])])
    _mark_remote_visits(plan)
    _separate_remote_must_days(plan)
    d1 = next(d for d in plan.days if d.day == 1)
    assert _sights(d1) == ["mt"]
    assert any(
        u.name == "海淀区圆明园景区" and u.reason == "yield_remote_must"
        for u in plan.unplaced
    )


def test_reopen_timed_remote_keeps_neighbors():
    # reopen 保位：远郊必去已有时刻=占天诉求已兑现，不再把邻居挤落「想去」。
    yhy = _v("yhy", "颐和园", dur=300, lon=YHY[0], lat=YHY[1], must=True, site_rank=0)
    mt = _v(
        "mt",
        "慕田峪长城",
        dur=180,
        lon=MTY[0],
        lat=MTY[1],
        must=True,
        site_rank=0,
        pinned=True,
        start_time=_t(11, 38),
        end_time=_t(14, 38),
    )
    plan = _plan([DayPlan(day=1, base_city="北京", items=[yhy, mt])])
    _mark_remote_visits(plan)
    _separate_remote_must_days(plan, preserve_timed=True)
    assert any(v.item_id == "yhy" for v in plan.days[0].items), "邻居不被挤走"
    assert all(u.name != "颐和园" for u in plan.unplaced)


def test_stronger_city_must_not_evicted_by_weaker_remote():
    # 严格更弱的远郊件（rank 40）不抢城心王牌（rank 0）的日子。
    weak = _v(
        "wk", "远郊庄园", dur=180, lon=MTY[0], lat=MTY[1], must=True, site_rank=40
    )
    gg = _v("gg", "故宫博物院", dur=240, lon=GG[0], lat=GG[1], must=True, site_rank=0)
    plan = _plan([DayPlan(day=1, base_city="北京", items=[weak, gg])])
    _mark_remote_visits(plan)
    _separate_remote_must_days(plan)
    d1 = next(d for d in plan.days if d.day == 1)
    assert _sights(d1) == ["wk", "gg"], "更强城心必去保留共享"
    assert all(u.name != "故宫博物院" for u in plan.unplaced)
