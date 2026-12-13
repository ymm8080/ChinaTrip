"""R97b 规划延迟回归：hit_tier 名录分桶等价 + 腿估算复用池化会话工厂。

2026-12-13 离线重放实测（同一 confirm 请求）：
- `hit_tier` 逐行扫整张 heritage 名录：6 次 top_pois_in_city × 每池 ~234 行
  × 302 条名录 ≈ 42 万次 `_name_overlap`，0.78 s/请求（纯 CPU）。
  分桶后候选只剩首字/末字同桶的个位数行，判定须逐位不变。
- `_leg_minutes_estimate` 每次调用 `create_engine(...)` 新建引擎/连接池，
  一次 confirm 13 次调用 ≈ 0.54 s；且 B 点坐标被查两遍。改用
  `app.db.get_session_factory()` 的进程级池，查询次数 A+B 各一次。
"""

from __future__ import annotations

import random

from app.services.itinerary.models import GeoPoint, VisitItem
from app.services.poi_details import _name_overlap, catalog_rank, hit_tier


def _brute_hit_tier(h: dict, heritage: list[tuple[str, int]]) -> int:
    """R97b 之前的逐条扫描实现（对照组）。"""
    r = catalog_rank(h.get("source"), h.get("tags"))
    if r is not None:
        return r
    tags = {str(t).strip().lower() for t in (h.get("tags") or [])}
    source = str(h.get("source") or "").strip().lower()
    if "3a" in tags or source == "3a":
        return 9
    name = h.get("name") or ""
    for ref, tier in heritage:
        if _name_overlap(name, ref):
            return tier
    return 10


_HERITAGE: list[tuple[str, int]] = [
    ("颐和园", 2),
    ("故宫博物院", 1),
    ("灵隐寺", 2),
    ("明十三陵", 1),
    ("泰山", 1),
    ("长城", 2),
    ("西湖", 2),
    ("苏州园林", 2),
    ("大明宫国家遗址公园", 1),
    ("兵马俑", 1),
    ("都江堰", 2),
    ("黄山", 2),
    ("九寨沟", 1),
    ("张家界国家森林公园", 2),
]


def test_r97b_hit_tier_matches_brute_force_on_crafted_names():
    names = [
        "颐和园",  # 全等
        "颐和园景区",  # 首接 + 通用尾
        "北京颐和园",  # 尾接 + 2 字地市前缀
        "颐和园-船坞",  # 中段嵌含 → 不认（既有语义）
        "北京市颐和园",  # 尾接 + 3 字前缀
        "北京市故宫博物院",  # 尾接 3 字
        "故宫",  # <3 字 → 10
        "泰山风景名胜区",  # 首接长尾 → 不认
        "泰山景区",  # 首接通用尾 → 认
        "xx长城",  # 尾接 2 字（拉丁字母也算 len）
        "不存在的景点名称",  # 无命中
        "灵隐寺",  # 全等
        "灵隐飞来峰景区",  # _ref 名是「灵隐寺」不互含 → 10
        "大明宫",  # name 短于 ref 且不互含方向 → 10
        "国家遗址公园",  # 尾接 4 字 >3 → 不认
        "遗址公园",  # ref「大明宫国家遗址公园」尾接？短边需要更长 ref 的前/后
        "",  # 空名
        "  颐和园  ",  # 空格 strip
    ]
    for name in names:
        h = {"name": name, "source": "baidu", "tags": []}
        assert hit_tier(h, _HERITAGE) == _brute_hit_tier(h, _HERITAGE), name


def test_r97b_hit_tier_first_match_in_list_order_wins():
    """名录序优先（非档号最小）：靠后桶里的小档号命中不得越过靠前的命中行。"""
    heritage = [("明十三陵", 2), ("北京明十三陵", 1)]
    h = {"name": "北京明十三陵", "source": "baidu", "tags": []}
    # 逐条扫描：第一行「明十三陵」尾接命中 → 返回 2（不是全等的 1）。
    assert _brute_hit_tier(h, heritage) == 2
    assert hit_tier(h, heritage) == 2


def test_r97b_hit_tier_fuzz_equivalence():
    rng = random.Random(20261213)
    heads = ["北京", "上海", "西安", "苏州", "", "大", "小"]
    cores = [
        "颐和园",
        "故宫博物院",
        "泰山",
        "西湖",
        "长城",
        "灵隐寺",
        "兵马俑",
        "不存在",
    ]
    tails = ["", "景区", "公园", "风景名胜区", "-分园", "博物馆"]
    heritage = [
        (rng.choice(heads) + rng.choice(cores) + rng.choice(tails), rng.randint(1, 2))
        for _ in range(60)
    ]
    heritage += _HERITAGE
    for _ in range(300):
        name = rng.choice(heads) + rng.choice(cores) + rng.choice(tails)
        h = {"name": name, "source": "baidu", "tags": []}
        assert hit_tier(h, heritage) == _brute_hit_tier(h, heritage), name


def test_r97b_hit_tier_catalog_and_3a_shortcuts_unchanged():
    assert hit_tier({"source": "5a", "tags": ["5a"]}, _HERITAGE) == 2
    assert hit_tier({"name": "颐和园", "source": "3a", "tags": []}, _HERITAGE) == 9
    assert hit_tier({"name": "颐和园", "source": "baidu", "tags": []}, []) == 10


# --------------------------------------------------------------------------
# _leg_minutes_estimate：池化工厂 + B 点只查一次


class _FakeRow:
    def __init__(self, location=None):
        self.location = location
        self.address = None


class _FakeQuery:
    def __init__(self, session):
        self._session = session

    def filter(self, *_a):
        return self

    def first(self):
        self._session.first_calls += 1
        if self._session.rows:
            return self._session.rows.pop(0)
        return None


class _FakeSession:
    def __init__(self, rows):
        self.rows = list(rows)
        self.first_calls = 0
        self.closed = False

    def query(self, *_a):
        return _FakeQuery(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _item(name: str) -> VisitItem:
    return VisitItem(item_id=name, name=name, city="北京", day=1)


def test_r97b_leg_estimate_uses_pooled_factory_and_queries_each_side_once(monkeypatch):
    from app.services.agent import plan as plan_mod

    sessions: list[_FakeSession] = []

    def fake_factory():
        sess = _FakeSession(
            [
                _FakeRow(GeoPoint(lon=116.397, lat=39.913)),
                _FakeRow(GeoPoint(lon=116.407, lat=39.923)),
            ]
        )
        sessions.append(sess)
        return sess

    factory_calls = {"n": 0}

    def fake_get_session_factory():
        factory_calls["n"] += 1
        return fake_factory

    monkeypatch.setattr("app.db.get_session_factory", fake_get_session_factory)

    got = plan_mod._leg_minutes_estimate(_item("甲点"), _item("乙点"))
    # 既有语义不变：回填后重新从 VisitItem 读坐标（仍为 None）→ 返回 None，
    # 调用方按无腿/TRAVEL_GAP_FLOOR_MIN 兜底。本轮只保证「不新建 engine、
    # B 点只查一次」：pool 工厂命中 1 次、A/B 共 2 次查询（旧实现 3 次）。
    assert got is None
    assert factory_calls["n"] == 1
    assert sessions[0].first_calls == 2
    assert sessions[0].closed is True


def test_r97b_leg_estimate_with_coords_skips_db(monkeypatch):
    from app.services.agent import plan as plan_mod

    calls = {"n": 0}

    def boom():
        calls["n"] += 1
        raise AssertionError("DB must not be touched when both items have coords")

    monkeypatch.setattr("app.db.get_session_factory", boom)
    a = _item("甲点")
    a.location = GeoPoint(lon=116.397, lat=39.913)
    b = _item("乙点")
    b.location = GeoPoint(lon=116.407, lat=39.923)
    got = plan_mod._leg_minutes_estimate(a, b)
    assert got is not None and got > 0, got
    assert calls["n"] == 0


def test_r97b_leg_estimate_no_coord_returns_none_via_pooled_factory(monkeypatch):
    import app.services.amap_client as amap_mod
    from app.services.agent import plan as plan_mod

    sessions: list[_FakeSession] = []

    def fake_factory():
        sess = _FakeSession([None])
        sessions.append(sess)
        return sess

    monkeypatch.setattr("app.db.get_session_factory", lambda: fake_factory)

    class _FakeAmap:
        def __init__(self, key=None):
            pass

        async def search_poi(self, *a, **k):
            return []

    monkeypatch.setattr(amap_mod, "AmapClient", _FakeAmap)

    got = plan_mod._leg_minutes_estimate(_item("不存在甲"), _item("不存在乙"))
    assert got is None
    assert sessions[0].closed is True
