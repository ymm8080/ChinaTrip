# -*- coding: utf-8 -*-
"""R82：缺省 fill 均分排除出发城（C-17 语义同源）——池侧城市调用录制。

取证背景：上海→杭州 2 天（origin_days=0、无 city_days）实录 day2=上海 的
伪反序盘。类级成因= snapshot_from_request 缺省 fill 分支把出发城也均进池；
R82 起缺省均分只给停留城（出发城/闭合返程标记不取数）。
"""

from app.services.trip_solver.live import snapshot_from_request
from app.services.trip_solver.shadow.replay import SnapshotStore
from app.services.trip_solver.types import CandidateItem


class _RecordingStore(SnapshotStore):
    def __init__(self, items):
        super().__init__(items)
        self.cities_queried = []

    def top_pois_in_city(
        self, city: str, limit: int = 30, *, exclude_food: bool = True
    ):
        self.cities_queried.append(str(city))
        return super().top_pois_in_city(city, limit, exclude_food=exclude_food)


def _item(cid, name, city):
    return CandidateItem(
        cid=cid,
        name=name,
        poi_id="p_%s" % cid,
        city=city,
        category="sight",
        tier=3,
        lon=120.15,
        lat=30.28,
    )


def _store():
    return _RecordingStore(
        [
            _item("c1", "外滩", "上海"),
            _item("c2", "豫园", "上海"),
            _item("c3", "西湖", "杭州"),
            _item("c4", "灵隐寺", "杭州"),
        ]
    )


def _snap(store, cities, days, **kw):
    return snapshot_from_request(
        cities=cities,
        days=days,
        start_date="2026-12-07",
        musts=[],
        store=store,
        **kw,
    )


def test_default_fill_excludes_origin_city():
    # 上海→杭州 2 天，双缺省：出发城不进 fill 池（C-17 同源）。
    store = _store()
    _snap(store, ["上海", "杭州"], 2)
    assert "杭州" in store.cities_queried
    assert "上海" not in store.cities_queried


def test_default_fill_keeps_single_city():
    # 单城行程没有「出发城」语义——照常取数。
    store = _store()
    _snap(store, ["杭州"], 2)
    assert "杭州" in store.cities_queried


def test_origin_days_one_keeps_origin_in_pool():
    # origin_days=1：出发城真实停留（C-17 窗 (1,1)）——窗分支照常取数。
    store = _store()
    _snap(store, ["上海", "杭州"], 3, origin_days=1)
    assert "上海" in store.cities_queried
    assert "杭州" in store.cities_queried


def test_default_fill_excludes_closed_tail_origin():
    # 闭合行程（末城==出发城）：尾城是返程标记，同 norm 排除。
    store = _store()
    _snap(store, ["上海", "杭州", "上海"], 3)
    assert "杭州" in store.cities_queried
    assert "上海" not in store.cities_queried
