"""R60 引擎道夜游/游船 wish 升格回归（2026-11-29 上海外滩游船案）。

引擎道（trip_solver snapshot_from_request）没有 legacy 的晚档收尾桶：
游船行类别漂移 + tier2 动线/时长罚在引擎目标里静默出局（上海实录：外滩
行程零游船，且 assumptions 无 legacy 选点行证明走的是引擎道）。本轮在
R57 头部行保底同缝加「每城池内最佳夜游/游船行升格 wish 级 requested」：
coverage 字典序第一层，排得下必在场；升格行 bvt 钉 evening 锁晚档；
1 日窗不提升；日间船（无夜档信号）零扰动。
"""

from app.services.trip_solver.live import snapshot_from_request


def _pool_store(rows):
    from app.services.poi_details import PoiDetailStore

    class _PoolStore(PoiDetailStore):
        def __init__(self, src):
            super().__init__()
            self._src_rows = src

        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [
                dict(r) for r in self._src_rows if (r.get("city") or "上海") == city
            ][:limit]

    return _PoolStore(rows)


def _cruise_row(**kw):
    base = dict(
        name="黄浦江游览（东方明珠码头）",
        source_poi_id="c1",
        city="上海",
        category="theme_park",
        source="amap",
        rating=None,
        tags=[],
        suggested_duration_min=120,
        opening_hours=None,
        best_visit_time="evening",
        location=(121.50, 31.24),
    )
    base.update(kw)
    return base


def _plains(n: int = 5) -> list[dict]:
    return [
        {
            "name": "城市景点%d" % i,
            "source_poi_id": "p%d" % i,
            "city": "上海",
            "category": "sight",
            "source": "amap",
            "rating": 4.2,
            "tags": [],
            "suggested_duration_min": 90,
            "opening_hours": "09:00-17:00",
            "best_visit_time": "any",
            "location": (121.40 + i * 0.01, 31.22),
        }
        for i in range(1, n + 1)
    ]


def test_engine_promotes_night_cruise_as_city_wish():
    snap = snapshot_from_request(
        cities=["上海"],
        days=2,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(_plains() + [_cruise_row()]),
    )
    wish_names = [w.name for w in snap.request.wishes]
    assert "黄浦江游览（东方明珠码头）" in wish_names
    hits = [c for c in snap.candidates if c.name == "黄浦江游览（东方明珠码头）"]
    assert len(hits) == 1, "同 POI 不得出现双候选"
    assert hits[0].kind == "requested"
    assert hits[0].best_visit_time == "evening"


def test_engine_sixteen_pu_row_promoted_via_hours_signal():
    """十六铺名不含「船/夜游」字样（靠「黄浦江游」词素）且 bvt=any——
    夜档信号来自营业文本夜游段；升格后 bvt 钉 evening。"""
    rows = _plains() + [
        _cruise_row(
            name="黄浦江游览(十六铺码头)",
            best_visit_time="any",
            opening_hours="日游11:00-17:45，夜游18:00-21:00",
            rating=4.4,
            source_poi_id="c2",
        )
    ]
    snap = snapshot_from_request(
        cities=["上海"],
        days=2,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(rows),
    )
    wish_names = [w.name for w in snap.request.wishes]
    assert "黄浦江游览(十六铺码头)" in wish_names
    hits = [c for c in snap.candidates if c.name == "黄浦江游览(十六铺码头)"]
    assert hits and hits[0].kind == "requested"
    assert hits[0].best_visit_time == "evening"


def test_engine_day_boat_not_promoted():
    """北海公园游船（bvt=any、hours 无夜档段）是日间船——零扰动。"""
    rows = _plains() + [
        _cruise_row(
            name="北海公园游船",
            category="entertainment",
            best_visit_time="any",
            opening_hours=None,
            source_poi_id="c3",
        )
    ]
    snap = snapshot_from_request(
        cities=["上海"],
        days=2,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(rows),
    )
    assert all(w.name != "北海公园游船" for w in snap.request.wishes)
    hits = [c for c in snap.candidates if c.name == "北海公园游船"]
    assert hits and hits[0].kind == "fill"


def test_engine_single_day_not_promoted():
    rows = _plains() + [_cruise_row()]
    snap = snapshot_from_request(
        cities=["上海"],
        days=1,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(rows),
    )
    assert all(w.name != "黄浦江游览（东方明珠码头）" for w in snap.request.wishes)
    hits = [c for c in snap.candidates if c.name == "黄浦江游览（东方明珠码头）"]
    assert hits and hits[0].kind == "fill"


def test_engine_deep_scans_pool_for_cruise_when_pool_shallow():
    """引擎池=7×days/城（上海 2 天=14 行）：黄浦江游览全城 #16/#25 恒在
    池外——池外形态补扫（legacy 窗外保位同语义）仍升格 wish。"""
    rows = _plains(n=20) + [_cruise_row()]
    snap = snapshot_from_request(
        cities=["上海"],
        days=2,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(rows),
    )
    wish_names = [w.name for w in snap.request.wishes]
    assert "黄浦江游览（东方明珠码头）" in wish_names
    hits = [c for c in snap.candidates if c.name == "黄浦江游览（东方明珠码头）"]
    assert len(hits) == 1 and hits[0].kind == "requested"
    assert hits[0].best_visit_time == "evening"
