# -*- coding: utf-8 -*-
"""R87（2026-12-04 用户实报「黄浦江游船为什么没有和第九天外滩放一起？按地理
聚簇原理没有起作用嘛？」）：

病根：引擎的地理聚簇机制（R1 近距对同日共处奖励，NEAR_SAMEDAY_KM=5km 口径）
被 R5 守卫 `len(cands) > 20 → cands = []` 整体关闭——长行程（哪怕分块后单块）
候选数轻松超 20（必去+心愿+fill 池），聚簇奖励零参与，近距对被拆到不同天
（实盘：外滩 day9 / 黄浦江游览 day10，两地直线 1.5km）。

修（类级）：撤掉按候选总数的整体关停，改为「先剪枝后建式」——R3a 剪枝
（fill×fill 跳过 / 跨城跳过 / >5km 跳过 / 无坐标跳过）本就把建式成本钉在
存活对数上，与候选总数无关；存活对按距离排序并封顶 MAX_NEAR_COLOCATE_PAIRS
兜底。聚簇奖励在任何行程规模下都在场。
"""

import re
from pathlib import Path
from types import SimpleNamespace

from app.services.trip_solver.entry import ENGINE_CPSAT, solve_trip
from app.services.trip_solver.model import objectives as obj_mod
from app.services.trip_solver.model.objectives import _near_colocate_pairs
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)

BUND = (121.4903, 31.2398)  # 外滩
PIER = (121.493218, 31.232488)  # 黄浦江游览（金陵东路码头）——距外滩 1.5km
FAR = (121.9, 31.6)  # 30km+ 外的 fill


def _cand(cid, rid=None, city="上海", lon=PIER[0], lat=PIER[1]):
    return SimpleNamespace(cid=cid, rid=rid, city=city, lon=lon, lat=lat)


def test_near_pair_found_beyond_twenty_candidates():
    """>20 候选（旧 R5 闸整体关停区）近距对仍在奖励集里——本案正解。"""
    cands = [_cand("bund", rid="r1", lon=BUND[0], lat=BUND[1]), _cand("pier")]
    # 21 个远端 fill（无 rid、>5km）——旧闸因总数 23>20 全灭聚簇
    cands += [_cand(f"f{i}", lon=FAR[0] + i * 0.01, lat=FAR[1]) for i in range(21)]
    pairs = _near_colocate_pairs(SimpleNamespace(candidates=cands))
    keys = {tuple(sorted((a.cid, b.cid))) for a, b, _km in pairs}
    assert ("bund", "pier") in keys


def test_pruning_rules_hold():
    """R3a 剪枝口径不松：fill×fill / 跨城 / 超 5km / 无坐标 都不建式。"""
    near_fill_a = _cand("fa", lon=BUND[0], lat=BUND[1])
    near_fill_b = _cand("fb", lon=PIER[0], lat=PIER[1])
    cross_city = _cand("cc", rid="r9", city="北京", lon=BUND[0], lat=BUND[1])
    far_req = _cand("far", rid="r2", lon=FAR[0], lat=FAR[1])
    no_coord = _cand("nc", rid="r3", lon=None, lat=None)
    req = _cand("req", rid="r1", lon=BUND[0], lat=BUND[1])
    snap = SimpleNamespace(
        candidates=[near_fill_a, near_fill_b, cross_city, far_req, no_coord, req]
    )
    pairs = _near_colocate_pairs(snap)
    keys = {tuple(sorted((a.cid, b.cid))) for a, b, _km in pairs}
    assert ("fa", "fb") not in keys  # fill×fill 不建式
    assert all("cc" not in k for k in keys)  # 跨城不建式
    assert ("far", "req") not in keys  # >5km 不建式
    assert all("nc" not in k for k in keys)  # 无坐标不建式


def test_pair_cap_bounds_cost():
    """存活对封顶 MAX_NEAR_COLOCATE_PAIRS：超大请求集也不炸 tier②。"""
    req = _cand("req", rid="r1", lon=BUND[0], lat=BUND[1])
    # 800 个与 req 近距的 requested（rid 各自不同）——剪枝后仍 800 对
    many = [
        _cand(f"n{i}", rid=f"rr{i}", lon=BUND[0] + (i % 10) * 0.0005, lat=BUND[1])
        for i in range(800)
    ]
    pairs = _near_colocate_pairs(SimpleNamespace(candidates=[req] + many))
    assert len(pairs) <= obj_mod.MAX_NEAR_COLOCATE_PAIRS


def test_r5_blanket_disable_removed():
    """源码门：按候选总数整体关停聚簇的 R5 守卫已撤除。"""
    src = Path(obj_mod.__file__).read_text(encoding="utf-8")
    assert "if len(cands) > 20:" not in src
    # 整词匹配独立变量赋值（R100 的 _morning_cands = [] 含子串但不是 R5 关停）
    assert not re.search(r"(?<![\w])cands\s*=\s*\[\]", src)


def _visit(cid, name, rid, lon, lat, dur, hours, bvt=None, kind="requested"):
    return CandidateItem(
        cid=cid,
        name=name,
        poi_id="poi_" + cid,
        kind=kind,
        rid=rid,
        category="attraction",
        tier=0,
        lon=lon,
        lat=lat,
        opening_hours=hours,
        best_visit_time=bvt,
        suggested_duration_min=dur,
        city="上海",
    )


def test_requested_near_pair_colocates_at_scale():
    """行为锁：23 候选（>20）世界里外滩+游船（1.5km 近距对）落同一天。"""
    musts = (
        RequestedItem(rid="r1", name="外滩", poi_id="poi_bund", kind="must"),
        RequestedItem(rid="r2", name="黄浦江游览", poi_id="poi_pier", kind="must"),
    )
    cands = [
        _visit("bund", "外滩", "r1", *BUND, 90, "全天开放", bvt="evening"),
        _visit("pier", "黄浦江游览", "r2", *PIER, 60, "15:30-22:00", bvt="evening"),
    ]
    cands += [
        _visit(
            f"f{i}",
            f"远郊{i}",
            None,
            FAR[0] + i * 0.01,
            FAR[1],
            240,
            "09:00-18:00",
            kind="fill",
        )
        for i in range(21)
    ]
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=2,
            cities=("上海",),
            start_date="2026-12-09",
            musts=musts,
            wishes=(),
        ),
        candidates=tuple(cands),
        source="r87-test",
    )
    out = solve_trip(snap, flag=ENGINE_CPSAT, budget_s=20.0, fail_loud=True)
    sol = out.solution
    days = {i.cid: i.day for i in sol.items}
    assert "bund" in days and "pier" in days, sol.unplaced
    assert days["bund"] == days["pier"]
