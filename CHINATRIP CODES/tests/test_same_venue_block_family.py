"""同址街区 + 声明场次宴秀同日硬绑（引擎侧）回归。

背景（2026-12-05 用户实录 it-daa30ed6db57）：长安十二时辰主题街区与
长安十二时辰·唐宴相距约 0.1km（曼蒂广场同一处），引擎（trip_solver）
生成的行程却把两者拆到两天。legacy 组装链有 `_bind_block_family` 收口，
引擎侧 `CandidateItem.same_venue` 此前无生产者 → C-09 同址嵌套约束恒空。

本文件锁三层：
1. `_bind_block_family_candidates` 生产者：同址街区宿主 + 声明场次宴秀
   才打 `same_venue`，普通餐厅/远点/无坐标不误绑，且幂等。
2. `snapshot_from_request` 接线：引擎快照真实产出宿主锚。
3. C-09 模型语义：`same_venue` 让宴秀只能落在宿主所在日（PRESENCE 蕴含
   + 嵌套窗），绝不拆天。
"""

from __future__ import annotations

from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.live import (
    _bind_block_family_candidates,
    snapshot_from_request,
)
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.shadow.replay import SnapshotStore
from app.services.trip_solver.snapshot import snapshot_from_dict
from app.services.trip_solver.types import CandidateItem

# 西安·曼蒂广场（长安十二时辰主题街区与唐宴同址 ≈0.1km）
_BLOCK_XY = (108.966004, 34.21198)
_TANG_XY = (108.966054, 34.212854)
_BLOCK_HOURS = "全天滚动演艺（10:00-22:00）"
_TANG_HOURS = "午宴12:30场；晚宴18:30场（预订制）"


def _block(**kw):
    base = dict(
        cid="c1",
        name="长安十二时辰主题街区",
        poi_id="show:西安:长安十二时辰主题街区",
        kind="requested",
        rid="r-block",
        category="citywalk",
        lon=_BLOCK_XY[0],
        lat=_BLOCK_XY[1],
        city="西安",
        opening_hours=_BLOCK_HOURS,
        suggested_duration_min=240,
    )
    base.update(kw)
    return CandidateItem(**base)


def _tang(**kw):
    base = dict(
        cid="f1",
        name="长安十二时辰·唐宴",
        poi_id="curated:西安:长安十二时辰·唐宴",
        kind="fill",
        category="food",
        lon=_TANG_XY[0],
        lat=_TANG_XY[1],
        city="西安",
        opening_hours=_TANG_HOURS,
        suggested_duration_min=60,
    )
    base.update(kw)
    return CandidateItem(**base)


# ---------------------------------------------------------------------------
# 1) 生产者：只绑同址街区宿主 + 声明场次宴秀
# ---------------------------------------------------------------------------


def test_producer_binds_co_located_block_banquet():
    out = _bind_block_family_candidates([_block(), _tang()])
    by = {c.cid: c for c in out}
    assert by["f1"].same_venue == "c1"


def test_producer_ignores_far_plain_restaurant_and_self():
    far = _tang(
        cid="f2", name="钟楼旁的馆子", lon=108.99, lat=34.25, poi_id="curated:西安:远"
    )
    plain = _tang(
        cid="f3",
        name="同址普通小馆",
        opening_hours="10:00-22:00",
        poi_id="curated:西安:普通",
    )
    out = _bind_block_family_candidates([_block(), far, plain])
    by = {c.cid: c for c in out}
    assert by["f2"].same_venue is None  # >0.5km 不绑
    assert by["f3"].same_venue is None  # 无声明场次普通餐不绑
    assert by["c1"].same_venue is None  # 宿主自身不绑


def test_producer_is_idempotent_and_does_not_mutate_input():
    block, tang = _block(), _tang()
    out1 = _bind_block_family_candidates([block, tang])
    out2 = _bind_block_family_candidates(out1)
    assert {c.cid: c.same_venue for c in out2} == {c.cid: c.same_venue for c in out1}
    assert tang.same_venue is None  # frozen dataclass：只产生新对象


def test_producer_fails_open_without_block_host():
    out = _bind_block_family_candidates([_tang()])
    assert out[0].same_venue is None


# ---------------------------------------------------------------------------
# 2) snapshot_from_request 接线：引擎快照真实产出宿主锚
# ---------------------------------------------------------------------------


def test_snapshot_from_request_wires_same_venue_anchor():
    store = SnapshotStore([_block()])
    snap = snapshot_from_request(
        cities=["西安"],
        days=2,
        start_date="2026-12-07",
        musts=["长安十二时辰主题街区"],
        store=store,
        food_rows=[
            {
                "source_poi_id": "curated:西安:长安十二时辰·唐宴",
                "name": "长安十二时辰·唐宴",
                "city": "西安",
                "category": "food",
                "location": _TANG_XY,
                "opening_hours": _TANG_HOURS,
                "meal_slot": "any",
            }
        ],
    )
    block = next(c for c in snap.candidates if c.name == "长安十二时辰主题街区")
    tang = next(c for c in snap.candidates if c.name == "长安十二时辰·唐宴")
    assert tang.same_venue == block.cid
    # 第一现场聚类：同址两点必须落在同一 geo_cluster。
    assert tang.geo_cluster
    assert tang.geo_cluster == block.geo_cluster


# ---------------------------------------------------------------------------
# 3) C-09 模型语义：same_venue 让宴秀只能落在宿主所在日
# ---------------------------------------------------------------------------


def _raw_cand(c, **extra):
    return {
        "cid": c.cid,
        "name": c.name,
        "poi_id": c.poi_id,
        "kind": c.kind,
        "rid": c.rid,
        "category": c.category,
        "opening_hours": c.opening_hours,
        "best_visit_time": c.best_visit_time or "any",
        "suggested_duration_min": c.suggested_duration_min,
        "lon": c.lon,
        "lat": c.lat,
        "city": c.city,
        "same_venue": c.same_venue,
        "geo_cluster": c.geo_cluster,
        "meal_slot": c.meal_slot,
        **extra,
    }


def _solve_same_venue(*, explicit_anchor: bool = True):
    block = _block(kind="requested", rid="r-block")
    tang = _tang(
        kind="requested",
        rid="r-tang",
        same_venue=block.cid if explicit_anchor else None,
    )
    raw = {
        "schema_version": 2,
        "request": {
            "days": 2,
            "cities": ("西安",),
            "start_date": "2026-12-07",
            "musts": [
                {"rid": "r-block", "name": block.name, "poi_id": block.poi_id},
                {"rid": "r-tang", "name": tang.name, "poi_id": tang.poi_id},
            ],
            # 把宿主钉到第 2 天：若约束失效，宴秀可能被排到第 1 天。
            "pins": [{"rid": "r-block", "day": 2, "start_min": 12 * 60}],
        },
        "candidates": [_raw_cand(block), _raw_cand(tang)],
        "access_profiles": [],
        "travel": [],
        "weather": [],
        "source": "synthetic-same-venue",
    }
    return solve_snapshot(enrich(snapshot_from_dict(raw)))


def test_same_venue_banquet_never_split_from_host_day():
    sol = _solve_same_venue()
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    days = {i.cid: i.day for i in sol.items}
    assert days.get("c1") == 2, "宿主被钉在第 2 天"
    assert days.get("f1") == 2, "同址宴秀必须跟随宿主同日，绝不拆天"


def test_same_venue_is_derived_in_cp_sat_without_anchor_field():
    """CP-SAT 自己从坐标推导同址对——不依赖上游是否打了 same_venue。

    2026-12-05 用户令「fix cp-sat rather than legacy / first place」：即使
    候选没有显式锚（旧语料/其它装配入口），模型仍须把同址宴秀钉在宿主日。
    """
    sol = _solve_same_venue(explicit_anchor=False)
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    days = {i.cid: i.day for i in sol.items}
    assert days.get("c1") == 2
    assert days.get("f1") == 2, "几何推导的同址对必须同日"


# ---------------------------------------------------------------------------
# 4) 演出 ↔ 同景区宿主（2026-12-05 it-35388ff7afd7：秦俑情 / 兵马俑 拆天）
# ---------------------------------------------------------------------------


def _mausoleum(**kw):
    base = dict(
        cid="v16",
        name="秦始皇帝陵博物院",
        poi_id="5a_296",
        kind="requested",
        rid="r-museum",
        category="attraction",
        lon=109.28197771833138,
        lat=34.386245632396616,
        city="西安",
        opening_hours="08:30-18:00（16:30 停止入园）",
        suggested_duration_min=90,
    )
    base.update(kw)
    return CandidateItem(**base)


def _qinyongqing(**kw):
    base = dict(
        cid="v21",
        name="《秦俑情》",
        poi_id="show:西安:秦俑情",
        kind="requested",
        rid="r-show",
        category="entertainment",
        best_visit_time="show",
        lon=109.28087707179672,
        lat=34.38044823292791,
        city="西安",
        opening_hours="多场次约11:00/14:00/17:00（以当日公告为准）",
        suggested_duration_min=42,
    )
    base.update(kw)
    return CandidateItem(**base)


def test_show_companion_binds_to_same_scenic_area_host():
    from app.services.trip_solver.inputs.same_venue import same_venue_host_map

    got = same_venue_host_map([_mausoleum(), _qinyongqing()])
    assert got.get("v21") == "v16", "演出应贴同景区宿主（≤2km）"


def _solve_show_companion():
    museum = _mausoleum()
    show = _qinyongqing()
    raw = {
        "schema_version": 2,
        "request": {
            "days": 3,
            "cities": ("西安",),
            "start_date": "2026-12-07",
            "musts": [
                {"rid": "r-museum", "name": museum.name, "poi_id": museum.poi_id},
                {"rid": "r-show", "name": show.name, "poi_id": show.poi_id},
            ],
            # 宿主钉第 2 天：若演出没绑宿主，求解器可把它排到别的天。
            "pins": [{"rid": "r-museum", "day": 2, "start_min": 9 * 60}],
        },
        "candidates": [_raw_cand(museum), _raw_cand(show)],
        "access_profiles": [],
        "travel": [],
        "weather": [],
        "source": "synthetic-show-companion",
    }
    return solve_snapshot(enrich(snapshot_from_dict(raw)))


def test_show_companion_never_split_from_host_day():
    sol = _solve_show_companion()
    assert sol.status in ("OPTIMAL", "FEASIBLE"), sol.status
    days = {i.cid: i.day for i in sol.items}
    assert days.get("v16") == 2
    assert days.get("v21") == 2, "同景区演出必须跟随宿主同日（it-35388ff7afd7）"
