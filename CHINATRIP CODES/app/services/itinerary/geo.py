"""商圈/坐标聚类分日（DESIGN §6.1 地理规划器·引擎半边，2026-10-25）。

「哪天去哪片」从 LLM 拍脑袋改为地理聚类给提示：确定性最远点种子
+ 就近分配（k-means 对几十个点过重且不稳定）；LLM 仍定分日，但
候选清单按片区标注 + prompt 规则要求同日尽量同片区——消灭「一天
横穿城三趟」。business_area 非空时优先作为片区标签（用户可读）。
"""

from __future__ import annotations

from math import hypot

from app.services.itinerary.models import GeoPoint
from app.services.itinerary.rules import haversine_km

# 片区归属距离上限（2026-11-07 用户拍板「geo_cluster 距离上限 10 公里」）：
# 旧版就近归属无上限，k 耗尽后 80km 外的离群点也被拖进最近簇（大足石刻
# 挂进成都市区簇=「同片区同天」假象），归属跟随把它排进城内天。超限点
# 返回 None（不归属），走既有的无归属路径（预占最早容量/最空天）。
_CLUSTER_MAX_KM = 10.0


def _xy(loc) -> tuple[float, float] | None:
    try:
        if isinstance(loc, GeoPoint):
            return (loc.lon, loc.lat)
        if isinstance(loc, dict) and "lon" in loc and "lat" in loc:
            return (float(loc["lon"]), float(loc["lat"]))
        if isinstance(loc, (tuple, list)) and len(loc) == 2:
            return (float(loc[0]), float(loc[1]))
    except (TypeError, ValueError):
        return None
    return None


def cluster_days(
    candidates: list[dict],
    k: int,
    *,
    location_key: str = "location",
) -> list[int | None]:
    """把候选按坐标聚成 k 片（确定性）：返回每候选的片区号 0..k-1。

    无坐标候选 → None（不参与聚类，LLM 自行处置）；k<1 或全部无坐标
    → 全 None。最远点选种子，剩余点就近归组——顺序敏感 O(n·k)，几十
    个候选瞬时完成。距最近种子 >10km 的点同样返回 None（片区归属上限，
    2026-11-07 拍板）：k 不够用时离群点不再被硬塞进最近簇。

    2026-12 用户实录（上海 2 日案：上海中心大厦 / 东方明珠被分到两天）修
    正：强制补足 k 个种子的远点策略会把「地理相连的同片区」硬拆成多簇
    （两点即两簇、六点密集区也可能被分成两簇）。簇间最小成员距离 ≤
    _CLUSTER_MAX_KM 的簇必须合并（同片区同天），合并后按首次出现顺序密
    编号——簇数由此不再 > 真实片区数，一个片区不会在多簇里分裂。
    """
    if k < 1:
        return [None] * len(candidates)
    pts: list[tuple[float, float] | None] = [
        _xy(c.get(location_key)) for c in candidates
    ]
    if not any(p is not None for p in pts):
        return [None] * len(candidates)

    # 种子：第一个有坐标点；后续每轮取「离已选种子最小距离最大」的点
    seeds: list[tuple[float, float]] = []
    first = next(p for p in pts if p is not None)
    seeds.append(first)
    while len(seeds) < k:
        best: tuple[float, float] | None = None
        best_dist = -1.0
        for p in pts:
            if p is None or p in seeds:
                continue
            dist = min(hypot(p[0] - s[0], p[1] - s[1]) for s in seeds)
            if dist > best_dist:
                best_dist, best = dist, p
        if best is None or best_dist <= 0:
            break
        seeds.append(best)

    assigned: list[int | None] = []
    for p in pts:
        if p is None:
            assigned.append(None)
            continue
        i = min(
            range(len(seeds)),
            key=lambda i: hypot(p[0] - seeds[i][0], p[1] - seeds[i][1]),
        )
        if (
            haversine_km(
                GeoPoint(lon=p[0], lat=p[1]),
                GeoPoint(lon=seeds[i][0], lat=seeds[i][1]),
            )
            > _CLUSTER_MAX_KM
        ):
            assigned.append(None)  # 片区归属上限（10km，2026-11-07 拍板）
            continue
        assigned.append(i)

    # 种子覆盖不到（>10km）的相邻点：彼此同址/相连（≤10km）时仍要成簇。
    # 2026-12-05 用户实录（长安十二时辰·唐宴 ↔ 主题街区 ≈0.1km）：k 个种子
    # 全落在别处时，一对同址点会双双 None、各自走无归属路径被拆到不同天。
    # 只合并「同为 None」的点——孤零零的超限点仍保持 None（距离上限语义
    # 不变），成组的相邻点拿到自己的片区号，下游按簇同日落位。
    none_pos = [
        pos for pos, cid in enumerate(assigned) if cid is None and pts[pos] is not None
    ]
    if len(none_pos) >= 2:
        np_parent: dict[int, int] = {pos: pos for pos in none_pos}

        def _np_find(x: int) -> int:
            while np_parent[x] != x:
                np_parent[x] = np_parent[np_parent[x]]
                x = np_parent[x]
            return x

        for ii in range(len(none_pos)):
            for jj in range(ii + 1, len(none_pos)):
                p, q = none_pos[ii], none_pos[jj]
                pa, pb = pts[p], pts[q]
                assert pa is not None and pb is not None
                if (
                    haversine_km(
                        GeoPoint(lon=pa[0], lat=pa[1]),
                        GeoPoint(lon=pb[0], lat=pb[1]),
                    )
                    <= _CLUSTER_MAX_KM
                ):
                    rp, rq = _np_find(p), _np_find(q)
                    if rp != rq:
                        np_parent[rp] = rq
        np_groups: dict[int, list[int]] = {}
        for pos in none_pos:
            np_groups.setdefault(_np_find(pos), []).append(pos)
        used_cids = [c for c in assigned if c is not None]
        next_cid = (max(used_cids) + 1) if used_cids else 0
        for group_pos in np_groups.values():
            if len(group_pos) < 2:
                continue
            for pos in group_pos:
                assigned[pos] = next_cid
            next_cid += 1

    # 簇间合并（同片区同天）：某两簇的最小成员距离 ≤ 归属上限 → 同一簇。
    members: dict[int, list[int]] = {}
    for pos, cid in enumerate(assigned):
        if cid is None:
            continue
        members.setdefault(cid, []).append(pos)
    seed_ids = sorted(members)

    parent: dict[int, int] = {sid: sid for sid in seed_ids}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    def _km_between(a_pos: list[int], b_pos: list[int]) -> float:
        best = float("inf")
        for p in a_pos:
            pa = pts[p]
            assert pa is not None
            for q in b_pos:
                pb = pts[q]
                assert pb is not None
                d = haversine_km(
                    GeoPoint(lon=pa[0], lat=pa[1]),
                    GeoPoint(lon=pb[0], lat=pb[1]),
                )
                if d < best:
                    best = d
        return best

    for ai in range(len(seed_ids)):
        for bi in range(ai + 1, len(seed_ids)):
            a, b = seed_ids[ai], seed_ids[bi]
            if _km_between(members[a], members[b]) <= _CLUSTER_MAX_KM:
                union(a, b)

    # 合并后的簇按候选出现顺序密编号（确定性 0..m-1；m ≤ k）。
    out: list[int | None] = [None] * len(candidates)
    new_of: dict[int, int] = {}
    for pos, cid in enumerate(assigned):
        if cid is None:
            continue
        root = find(cid)
        if root not in new_of:
            new_of[root] = len(new_of)
        out[pos] = new_of[root]
    return out


def area_labels(
    candidates: list[dict],
    clusters: list[int | None],
) -> dict[int, str]:
    """片区号 → 用户可读标签：取该片区最常见的 business_area，否则
    「片区N+1」。"""
    names: dict[int, dict[str, int]] = {}
    for cand, cid in zip(candidates, clusters):
        if cid is None:
            continue
        ba = (cand.get("business_area") or "").strip()
        if ba:
            names.setdefault(cid, {})[ba] = names.setdefault(cid, {}).get(ba, 0) + 1
    labels: dict[int, str] = {}
    for cid in {c for c in clusters if c is not None}:
        counter = names.get(cid) or {}
        top = max(counter, key=counter.get) if counter else None
        labels[cid] = top or f"片区{cid + 1}"
    return labels
