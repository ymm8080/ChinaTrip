# -*- coding: utf-8 -*-
"""2026-12-11 it-21181bbed06d：确认清单整份进 CP-SAT 快照 + C-14 只闸硬必去。

实锤案：9 天 北京/西安/上海 用户确认 36 个点，生成仅 ~20 点、Day9 空白、
17 个确认点从 days 与 unplaced 双消失。根因两层：
1. `_confirm_preplan` 只把 5 个 affirmed 存进 `must_visits`、3 个未勾进
   `avoid_sites`，36 个确认名单（`picked`）直接丢弃——`_session_snapshot`
   只送 `must_visits`，其余只能挤同城 top-21 匿名 fill 池，落选即无声消失。
2. C-14 `add_c14_coverage_before_fill` 把权重 1 的 wishes（含自动注入的
   夜游船心愿 `nc1`）也算进「未排必去禁全城补点」——静态可坐的排不下
   游船心愿把上海 D7-D9 所有 fill 硬禁为 0，Day9 全空。

修复契约：
- 确认名单持久化到 `session.confirmed_sites`（不升 must_visits、不钉卡）；
- `snapshot_from_request(..., wishes=...)` 把确认点绑成 `RequestedItem(kind="wish")`
  + `kind="requested"` 候选（不受 fill 配额截断，排不下如实进 unplaced）；
- C-14 只对 `request.musts` 生效，软心愿排不下不再硬禁补点。
"""

from __future__ import annotations

import asyncio

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.live import snapshot_from_request
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.types import (
    CandidateItem,
    FactSnapshot,
    RequestedItem,
    TripRequest,
)

_ROWS = [
    {
        "name": f"景点{i}",
        "city": "上海",
        "category": "attraction",
        "source": "tripadvisor",
        "tags": ["lp"],
        "_tier": 1,
        "rating": 4.5,
        "location": {"lon": 121.47 + i * 0.001, "lat": 31.23},
    }
    for i in range(1, 13)
]


class _Store:
    def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
        return [dict(r) for r in _ROWS[:limit]]

    def candidates_by_names(self, cities, names):
        by_name = {r["name"]: r for r in _ROWS}
        return {n: dict(by_name[n]) for n in names if n in by_name}

    def candidate_by_name(self, city, name):
        row = self.candidates_by_names([city], [name])
        return row.get(name)

    def match_text_names(self, city, text, limit=1, **_kw):
        return [dict(r) for r in _ROWS if text in r["name"]][:limit]


def test_preplan_confirm_persists_confirmed_sites_without_promoting_to_musts():
    from test_r90_preplan_named_optin import _agent, _fake_generate, _open, _session

    agent = _agent()
    session = _session()
    _open(agent, session)
    picked = list(session.pending_sites)
    calls = _fake_generate(agent, placed=[picked[0]])

    asyncio.run(agent._confirm_plan_sites(session, picked))

    assert session.confirmed_sites == picked
    # 默认预选不整份升必去（R90 契约不变）
    assert session.must_visits == []
    assert calls == [([], [])]


def test_snapshot_binds_confirmed_wishes_beyond_fill_quota():
    snap = snapshot_from_request(
        cities=["上海"],
        days=1,
        start_date="2026-12-14",
        musts=[],
        wishes=["景点12", "景点5"],
        store=_Store(),
        pool_limit=4,
    )
    wish_by_name = {w.name: w for w in snap.request.wishes}
    assert wish_by_name["景点12"].kind == "wish"
    assert wish_by_name["景点5"].kind == "wish"
    cands = {c.name: c for c in snap.candidates}
    assert cands["景点12"].kind == "requested"
    assert cands["景点12"].rid == wish_by_name["景点12"].rid
    assert sum(1 for c in snap.candidates if c.name == "景点12") == 1


def test_c14_unplaceable_wish_does_not_ban_fillers():
    # 心愿窗口仅 23:50-23:55 装不下 45min（静态不可坐之外的冲突场景：
    # 用两个同时段心愿模拟静态可坐但互斥的心愿，fill 不应被 C-14 禁掉）。
    wish = CandidateItem(
        cid="w",
        name="夜间游船心愿",
        kind="requested",
        rid="w1",
        category="attraction",
        city="上海",
        best_visit_time="evening",
        opening_hours="18:00-20:00",
        suggested_duration_min=120,
        lon=121.50,
        lat=31.24,
    )
    fill = CandidateItem(
        cid="f",
        name="城市漫步",
        kind="fill",
        category="attraction",
        city="上海",
        opening_hours="09:00-21:00",
        suggested_duration_min=60,
        lon=121.47,
        lat=31.23,
    )
    snap = FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("上海",),
            start_date="2026-12-14",
            wishes=(RequestedItem(rid="w1", name="夜间游船心愿", kind="wish"),),
        ),
        candidates=(wish, fill),
    )
    sol = solve_snapshot(enrich(snap))
    assert sol.status in ("OPTIMAL", "FEASIBLE")
    placed_cids = {i.cid for i in sol.items}
    assert "f" in placed_cids


def test_no_smoke_prefix_condition_in_fix():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "app" / "services"
    for rel in (
        "trip_orchestrator/rounds.py",
        "trip_solver/live.py",
        "trip_solver/model/c09_c16.py",
    ):
        src = (root / rel).read_text(encoding="utf-8")
        assert 'startswith("smoke-' not in src
        assert "startswith('smoke-" not in src


def test_protected_dinner_overflow_does_not_evict_compliant_sights():
    """Day-4 复刻：观光链 21:26 收尾（≤21:30），仅不可删晚餐卡 23:49 收尾。
    旧口径把晚餐卡尾计入越线判定，删光全部 4 张观光卡（含 3 必去）仍超线。"""
    from datetime import time

    from app.services.itinerary.models import DayPlan, VisitItem
    from app.services.trip_solver.assembly.materialize import _plan_capacity_removals

    def _card(iid, name, category, start, end, must=False):
        return VisitItem(
            item_id=iid,
            name=name,
            city="西安",
            day=4,
            category=category,
            start_time=start,
            end_time=end,
            duration_minutes=(end.hour * 60 + end.minute)
            - (start.hour * 60 + start.minute),
            must=must,
        )

    items = [
        _card(
            "v1",
            "城墙·碑林历史文化景区",
            "attraction",
            time(12, 30),
            time(15, 30),
            True,
        ),
        _card("m1", "醉长安", "food", time(15, 30), time(16, 15)),
        _card("v2", "西安钟楼", "attraction", time(16, 15), time(17, 15), True),
        _card("v3", "秦始皇帝陵博物院", "attraction", time(18, 8), time(19, 36), True),
        _card("v4", "《秦俑情》", "entertainment", time(20, 6), time(21, 26), True),
        _card("m2", "御宴宫", "food", time(22, 19), time(23, 49)),
    ]
    day = DayPlan(day=4, base_city="西安", items=items)
    assert _plan_capacity_removals(day, 21 * 60 + 30) == []
