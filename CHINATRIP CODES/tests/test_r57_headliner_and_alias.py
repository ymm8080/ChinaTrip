# -*- coding: utf-8 -*-
"""R57：口语短名落地 + 头部地标 wish 保底（2026-11-29 成都熊猫基地案）。

1) candidate_by_name 别名元素等值绑定——此前只认 name_zh 精确等值，
   简报读点给「大熊猫基地」、正名「成都大熊猫繁育研究基地」永远绑不上，
   图商检索一挂整条丢弃（实录 WARNING: amap search failed for 大熊猫基地）。
   别名与正名同权参与精确绑定；元素级等值才收，不做子串。
2) match_text_names 已读 name_aliases（variants 通道）——数据侧补口语短形
   后，简报通道零 LLM 确定性命中（本测钉住不回退）。
3) 引擎缝 snapshot_from_request 对多站背书头部行（named_site_count>=3 且
   档位<=2、非餐）在城市窗口 >=2 天时升格 wish 级 requested（池行已是
   fill 候选时原位升格、不造双候选）；coverage 字典序第一层保证排得下必
   在场；1 日窗不提升；宽度不足零扰动。
"""
from types import SimpleNamespace

from test_poi_details import _store_with_rows

from app.services.poi_details import PoiDetailStore
from app.services.trip_solver.live import snapshot_from_request


def _poi_row(**kw):
    base = dict(
        source_poi_id="ct_cd_0",
        name_zh="成都大熊猫繁育研究基地",
        name_en="Chengdu Research Base of Giant Panda Breeding",
        name_aliases=["大熊猫繁育研究基地", "熊猫基地", "大熊猫基地"],
        city="成都",
        category="zoo",
        status="active",
        source="amap",
        rating=4.6,
        rating_count=None,
        rating_source="ctrip",
        tags=["ta", "lp", "intl", "mindtrip", "layla"],
        best_visit_time="any",
        suggested_duration_min=180,
        indoor=None,
        rain_ok=None,
        review_tags=[],
        review_tags_en=[],
        intro=None,
        intro_en=None,
        address_en=None,
        opening_hours_en=None,
        reservation_required=None,
        reservation_advance_days=None,
        booking_url=None,
        address="四川省成都市成华区外北熊猫大道1375号",
        opening_hours="07:30-18:00",
    )
    base.update(kw)
    return SimpleNamespace(**base)


class _AliasQuery:
    """candidate_by_name 的 DB 桩：两列查询（Poi+loc_txt）第 1 发（name_zh 精确）
    回空、第 2 发（别名 contains）回行；单列查询（_nonactive_pids）恒回空。"""

    def __init__(self, rows, state, cols):
        self._rows = rows
        self._state = state
        self._poi_q = len(cols) == 2

    def filter(self, *a, **k):
        return self

    def limit(self, n):
        return self

    def all(self):
        if not self._poi_q:
            return []
        self._state["poi_calls"] += 1
        if self._state["poi_calls"] <= 1:
            return []
        return [(self._rows[0], "POINT(104.13953 30.73945)")]


class _AliasSession:
    def __init__(self, rows, state):
        self._rows = rows
        self._state = state

    def query(self, *cols):
        return _AliasQuery(self._rows, self._state, cols)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_candidate_by_name_binds_alias_short_form():
    """口语短名（大熊猫基地）经别名等值落到真实 POI——落地链不再依赖图商检索。"""
    shared = {"poi_calls": 0}
    store = PoiDetailStore(
        session_factory=lambda: _AliasSession([_poi_row()], shared)
    )
    row = store.candidate_by_name("成都", "大熊猫基地")
    assert row is not None
    assert row["name"] == "成都大熊猫繁育研究基地"
    assert row["location"] == (104.13953, 30.73945)
    assert row["category"] == "zoo"


def test_candidate_by_name_memory_alias_short_form():
    """DB 不可用时内存路径同样认别名等值（fail-open 同语义）。"""
    store = PoiDetailStore()
    store._memory["mx1"] = {
        "name": "成都大熊猫繁育研究基地",
        "name_aliases": ["大熊猫繁育研究基地", "熊猫基地", "大熊猫基地"],
        "city": "成都",
        "category": "zoo",
        "source": "amap",
        "rating": 4.6,
        "tags": ["ta", "lp"],
        "location": (104.13953, 30.73945),
    }
    row = store.candidate_by_name("成都", "熊猫基地")
    assert row is not None
    assert row["name"] == "成都大熊猫繁育研究基地"


def test_match_text_names_alias_hits_short_form():
    """简报通道：别名（口语短形）出现在文里即命中——零 LLM 确定性读点。"""
    rows = [
        (
            "成都大熊猫繁育研究基地",
            "Chengdu Research Base of Giant Panda Breeding",
            ["大熊猫繁育研究基地", "熊猫基地", "大熊猫基地"],
            "zoo",
            "成都",
        ),
        ("春熙路", "Chunxi Road", None, "citywalk", "成都"),
    ]
    store = _store_with_rows(rows)
    hits = [
        h["name"]
        for h in store.match_text_names(
            "成都", "成都三日游。我想去大熊猫基地看熊猫，再安排几个经典景点。"
        )
    ]
    assert "成都大熊猫繁育研究基地" in hits


def _pool_store(rows):
    class _PoolStore(PoiDetailStore):
        def __init__(self, src):
            super().__init__()
            self._src_rows = src

        def top_pois_in_city(self, city, limit=30, *, exclude_food=True):
            return [
                dict(r)
                for r in self._src_rows
                if (r.get("city") or "成都") == city
            ][:limit]

    return _PoolStore(rows)


def _pool_rows(headliner_tags):
    head = {
        "name": "成都大熊猫繁育研究基地",
        "source_poi_id": "t1",
        "city": "成都",
        "category": "zoo",
        "source": "amap",
        "rating": 4.6,
        "tags": list(headliner_tags),
        "suggested_duration_min": 180,
        "opening_hours": "07:30-18:00",
        "location": (104.13953, 30.73945),
    }
    plains = []
    for i in range(1, 6):
        plains.append(
            {
                "name": "平原景点%d" % i,
                "source_poi_id": "p%d" % i,
                "city": "成都",
                "category": "sight",
                "source": "amap",
                "rating": 4.2,
                "tags": [],
                "suggested_duration_min": 90,
                "opening_hours": "09:00-17:00",
                "location": (104.06, 30.66),
            }
        )
    return [head] + plains


def test_headliner_promoted_as_wish_on_multi_day_city():
    snap = snapshot_from_request(
        cities=["成都"],
        days=3,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(_pool_rows(["ta", "lp", "viator"])),
    )
    assert len(snap.request.wishes) == 1
    wish = snap.request.wishes[0]
    assert wish.name == "成都大熊猫繁育研究基地"
    assert wish.kind == "wish"
    hits = [
        c
        for c in snap.candidates
        if c.name == "成都大熊猫繁育研究基地"
    ]
    assert len(hits) == 1, "同 POI 不得出现双候选"
    assert hits[0].kind == "requested"
    assert hits[0].rid == wish.rid


def test_headliner_not_promoted_on_single_day():
    snap = snapshot_from_request(
        cities=["成都"],
        days=1,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(_pool_rows(["ta", "lp", "viator"])),
    )
    assert snap.request.wishes == ()
    hits = [c for c in snap.candidates if c.name == "成都大熊猫繁育研究基地"]
    assert len(hits) == 1
    assert hits[0].kind == "fill"


def test_headliner_not_promoted_when_width_weak():
    snap = snapshot_from_request(
        cities=["成都"],
        days=3,
        start_date="2026-12-05",
        musts=[],
        store=_pool_store(_pool_rows(["5a"])),
    )
    assert snap.request.wishes == ()
