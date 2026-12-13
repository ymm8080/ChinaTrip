"""R96 请求内 POI 只读备忘回归（2026-12-13 规划延迟）.

实测：一次 sites/confirm 里 `_resolve_must_poi_ids` 被出站审计调 3–4 次，
每次 236 个库会话（~2.4s）；`top_pois_in_city` 一次请求查 6 遍。备忘只在
HTTP 请求入口播种，请求外（脚本/后台任务）行为必须与之前逐次查库一致。
"""

from __future__ import annotations

from app.services.poi_details import (
    PoiDetailStore,
    begin_request_read_memo,
    end_request_read_memo,
    request_read_memo_active,
)


def test_r96_request_read_memo_dedupes_lookups(monkeypatch):
    store = PoiDetailStore()
    cand_calls: list[tuple] = []
    city_calls: list[tuple] = []

    def fake_candidate(city, name):
        cand_calls.append((city, name))
        return {"poi_id": "p1", "name": name, "tags": []}

    def fake_city(city, limit=30, *, exclude_food=True):
        city_calls.append((city, limit, exclude_food))
        return [{"poi_id": "p1", "name": "故宫博物院"}]

    monkeypatch.setattr(store, "_candidate_by_name_uncached", fake_candidate)
    monkeypatch.setattr(store, "_top_pois_in_city_uncached", fake_city)

    # 请求外：没有备忘，逐次查库（脚本/后台任务语义零变化）。
    assert not request_read_memo_active()
    store.candidate_by_name("北京", "故宫博物院")
    store.candidate_by_name("北京", "故宫博物院")
    assert len(cand_calls) == 2

    token = begin_request_read_memo()
    try:
        assert request_read_memo_active()
        first = store.candidate_by_name("北京", "故宫博物院")
        second = store.candidate_by_name("北京", "故宫博物院")
        assert len(cand_calls) == 3  # 第二次命中备忘
        assert first == second and first is not second  # 深拷贝进出
        store.top_pois_in_city("北京")
        store.top_pois_in_city("北京")
        assert len(city_calls) == 1

        # 写路径清空备忘：同请求先写后读必须读到新值。
        assert store.upsert(
            "p1",
            city="北京",
            name="故宫博物院",
            opening_hours="09:00-17:00",
            hours_source="ctrip",
        )
        store.candidate_by_name("北京", "故宫博物院")
        assert len(cand_calls) == 4
    finally:
        end_request_read_memo(token)
    assert not request_read_memo_active()

    # 出口复位后不再复用上一请求的备忘。
    store.candidate_by_name("北京", "故宫博物院")
    assert len(cand_calls) == 5


def test_r96_candidate_lookup_skips_nonactive_query_when_no_memory_hit(monkeypatch):
    """`_memory` 无命中行时不查全库下线集（生产 _memory 为空，此前每次库
    未命中都白查一遍：31ms × 240 次/请求）。有命中行时照旧过滤。"""
    store = PoiDetailStore()

    def boom(*_a, **_kw):
        raise AssertionError("_nonactive_pids must not run without memory hits")

    monkeypatch.setattr(store, "_nonactive_pids", boom)
    assert store.candidate_by_name("北京", "不存在的点") is None

    # 内存里有别名行 → 必须查下线集再过滤（语义不变）。
    store._memory["B9"] = {
        "name": "另一个名字",
        "name_aliases": ["不存在的点"],
        "city": "北京市",
        "location": None,
    }
    calls: list[bool] = []

    def fake_nonactive(*, force_refresh=False):
        calls.append(force_refresh)
        return set()

    monkeypatch.setattr(store, "_nonactive_pids", fake_nonactive)
    row = store.candidate_by_name("北京", "不存在的点")
    assert row is not None and calls == [True]
