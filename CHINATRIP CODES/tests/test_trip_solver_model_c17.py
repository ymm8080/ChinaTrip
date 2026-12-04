from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

from ortools.sat.python import cp_model

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.c17_city_days import (
    add_c17_city_days,
    city_day_windows,
)
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.snapshot import default_golden_path, load_golden

G14 = Path(default_golden_path()).with_name("g14_city_days_windows.json")


def test_city_day_windows_origin_days_shift():
    """起始城真实首站（2026-11-22 用户拍板）：出发城占 (1,k) 活动窗，
    目的地窗右移 k 天（legacy _city_day_ranges shift 分支镜像）。"""
    # 开式：北京玩 2 天 → 西安吃满余下
    assert city_day_windows(["北京", "西安"], 5, {}, origin_days=2) == {
        "西安": (3, 5),
        "北京": (1, 2),
    }
    # 闭合：北京(3)→西安(3)→北京(1 返程标记)——尾城 <2 天仍是返程标记，
    # 同名键只留起始段（legacy shift 分支同款）
    assert city_day_windows(
        ["北京", "西安", "北京"], 7, {"西安": 3, "北京": 1}, origin_days=3
    ) == {"西安": (4, 7), "北京": (1, 3)}
    # k 钳位：k ≥ days-1 收到 days-1（至少留 1 天给目的地）
    assert city_day_windows(["北京", "西安"], 3, {}, origin_days=5) == {
        "西安": (3, 3),
        "北京": (1, 2),
    }
    # 单城无出发城语义：origin_days 忽略
    assert city_day_windows(["西安"], 2, {}, origin_days=2) == {"西安": (1, 2)}


def test_city_day_windows_closed_tail_real_stay():
    """闭合尾城 city_days ≥2 = 真实停留（legacy 797f350 口径对齐）：尾城
    占最后 k_tail 天窗，真实目的地在 1..days-k_tail 切窗，回城日提前。"""
    assert city_day_windows(["北京", "西安", "北京"], 7, {"西安": 3, "北京": 2}) == {
        "西安": (1, 5),
        "北京": (6, 7),
    }
    # k=1 仍是纯返程标记（旧口径不变）
    assert city_day_windows(["北京", "西安", "北京"], 7, {"西安": 3, "北京": 1}) == {
        "西安": (1, 7)
    }


def test_city_day_windows_mirror_legacy_split():
    # 常规多城：出发城不吃天，真实目的地按请求序连续切窗
    assert city_day_windows(["北京", "杭州", "上海"], 5, {"杭州": 2, "上海": 3}) == {
        "杭州": (1, 2),
        "上海": (3, 5),
    }
    # 闭合行程：尾城=返程标记，末位真实目的地吃满到 days
    assert city_day_windows(
        ["北京", "杭州", "上海", "北京"], 3, {"杭州": 1, "上海": 1, "北京": 1}
    ) == {"杭州": (1, 1), "上海": (2, 3)}
    # 预算溢出：后位城市被钳到剩余天
    assert city_day_windows(["北京", "杭州", "上海"], 4, {"杭州": 3, "上海": 3}) == {
        "杭州": (1, 3),
        "上海": (4, 4),
    }
    # 预算不足：末位吃满到 days 吸收余天
    assert city_day_windows(["北京", "杭州", "上海"], 5, {"杭州": 1, "上海": 1}) == {
        "杭州": (1, 1),
        "上海": (2, 5),
    }
    # 单城：全日程窗
    assert city_day_windows(["上海"], 2, {"上海": 2}) == {"上海": (1, 2)}


def test_c17_locks_candidates_into_city_windows():
    snapshot, _expect, _prov = load_golden(str(G14))
    enriched = enrich(snapshot)
    sol = solve_snapshot(enriched)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status

    by_cid = {c.cid: c for c in snapshot.candidates}
    names_placed = {by_cid[i.cid].name for i in sol.items}
    for item in sol.items:
        city = by_cid[item.cid].city
        if city == "杭州":
            assert item.day in (1, 2)
        elif city == "上海":
            assert item.day in (3, 4, 5)
        else:
            raise AssertionError("窗外城市被排入：%s day%s" % (city, item.day))
    # 必去全覆盖 + 出发城候选灭活（legacy：出发城不收候选）
    assert not sol.unplaced
    assert "故宫博物院" not in names_placed
    for m in ("西湖风景名胜区", "灵隐寺", "外滩", "豫园"):
        assert m in names_placed


def test_c17_absent_keeps_free_allocation_untouched():
    """缺省 city_days=() → 零约束：多城语料 g10 行为不变（自由分配）。"""
    g10 = Path(default_golden_path()).with_name("g10_city_coherence.json")
    snapshot, _e, _p = load_golden(str(g10))
    assert snapshot.request.city_days == ()
    enriched = enrich(snapshot)
    sol = solve_snapshot(enriched)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    assert not sol.unplaced


def _mini_free_world(cities, days_n):
    """R82 合成世界：双缺省多城请求 + 沪杭津京四候选 + 全 presence 变量。"""
    snapshot = SimpleNamespace(
        request=SimpleNamespace(
            days=days_n, cities=list(cities), city_days={}, origin_days=0
        ),
        candidates=[
            SimpleNamespace(cid="c_sh", name="外滩", city="上海", kind="requested"),
            SimpleNamespace(cid="c_hz", name="西湖", city="杭州", kind="requested"),
            SimpleNamespace(cid="c_tj", name="古文化街", city="天津", kind="requested"),
            SimpleNamespace(
                cid="c_bj", name="故宫博物院", city="北京", kind="requested"
            ),
        ],
    )
    enriched = SimpleNamespace(snapshot=snapshot)
    m = cp_model.CpModel()
    days = list(range(1, days_n + 1))
    presence = {
        (c.cid, d): m.NewBoolVar("p_%s_%d" % (c.cid, d))
        for c in snapshot.candidates
        for d in days
    }
    bundle = SimpleNamespace(model=m, presence=presence, days=days)
    add_c17_city_days(bundle, enriched)
    return m, presence, days, snapshot


def test_c17_free_defaults_forbid_origin_after_destination():
    """双缺省开式多城：禁「目的地在前、出发城在后天」回退；同日共处合法。"""
    m, presence, _days, _snap = _mini_free_world(["上海", "杭州"], 2)
    m.Add(presence[("c_hz", 1)] == 1)  # 目的地 day1
    m.Add(presence[("c_sh", 2)] == 1)  # 出发城 day2 → 倒序
    assert cp_model.CpSolver().Solve(m) == cp_model.INFEASIBLE

    m2, presence2, _d2, _s2 = _mini_free_world(["上海", "杭州"], 2)
    m2.Add(presence2[("c_sh", 1)] == 1)
    m2.Add(presence2[("c_hz", 2)] == 1)
    assert cp_model.CpSolver().Solve(m2) in (
        cp_model.FEASIBLE,
        cp_model.OPTIMAL,
    )

    # 不钉 day1=出发城：出发城与首目的地同日共处仍合法
    m3, presence3, _d3, _s3 = _mini_free_world(["上海", "杭州"], 2)
    m3.Add(presence3[("c_sh", 1)] == 1)
    m3.Add(presence3[("c_hz", 1)] == 1)
    assert cp_model.CpSolver().Solve(m3) in (
        cp_model.FEASIBLE,
        cp_model.OPTIMAL,
    )


def test_c17_free_defaults_closed_trip_return_allowed():
    """闭合行程排除：回城日出发城出现在尾天是合法形态（约束不启用）。"""
    m, presence, _days, _snap = _mini_free_world(["天津", "北京", "天津"], 2)
    m.Add(presence[("c_bj", 1)] == 1)  # 北京 day1
    m.Add(presence[("c_tj", 2)] == 1)  # 回天津 day2（闭合回尾）
    assert cp_model.CpSolver().Solve(m) in (
        cp_model.FEASIBLE,
        cp_model.OPTIMAL,
    )


def test_c17_free_defaults_single_city_untouched():
    """单城无出发城语义：任意放置不受约束。"""
    m, presence, _days, _snap = _mini_free_world(["上海"], 2)
    m.Add(presence[("c_sh", 2)] == 1)
    assert cp_model.CpSolver().Solve(m) in (
        cp_model.FEASIBLE,
        cp_model.OPTIMAL,
    )


def test_c17_g10_free_order_stays_non_decreasing():
    """g10 零漂移：自由分配解的天序沿城市序非降（约束下保持原形态）。"""
    g10 = Path(default_golden_path()).with_name("g10_city_coherence.json")
    snapshot, _e, _p = load_golden(str(g10))
    sol = solve_snapshot(enrich(snapshot))
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    assert not sol.unplaced
    norm_cities = [str(c).strip().removesuffix("市") for c in snapshot.request.cities]
    by_cid = {c.cid: c for c in snapshot.candidates}
    order = [
        norm_cities.index(str(by_cid[item.cid].city or "").strip().removesuffix("市"))
        for item in sorted(sol.items, key=lambda i: i.day)
    ]
    assert order == sorted(order), order


def test_c17_day_order_wiring_source():
    """源码门：非降约束只在双缺省自由分配分支接线 + 闭合排除在位。"""
    src = (
        io.open(
            Path(__file__).resolve().parents[1]
            / "app"
            / "services"
            / "trip_solver"
            / "model"
            / "c17_city_days.py",
            "rb",
        )
        .read()
        .decode("utf-8")
    )
    assert src.count("def add_c17_day_order(") == 1
    assert src.count("add_c17_day_order(bundle, enriched)") == 2
    assert "闭合行程：回城日的出发城合法" in src
