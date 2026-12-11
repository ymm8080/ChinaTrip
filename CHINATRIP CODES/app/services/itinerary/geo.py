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
    正：种子不再「补足 k 个」——新种子必须与已选种子相距 >
    _CLUSTER_MAX_KM。否则密集城心的点会被互相当成种子，再靠事后簇间
    合并在 10km 内链式传递，把整城并成一簇（k 形同虚设，「一簇一天」
    无从落地）。种子间留足 10km 后，同片区点天然落同一簇，无需事后合并。

    2026-12-07 追加：删除事后「簇间最小成员距离 ≤10km 即合并」的单链路
    规则——它会把 A-B≤10km、B-C≤10km 但 A-C≈20km 的三簇链式并成一簇；
    更会把已超种子 10km 上限的 None 成组簇经近邻重新拖回原簇，破坏归属
    上限语义。无归属点只在彼此 ≤10km 时成组，永不回并已归属簇。
    """
    if k < 1:
        return [None] * len(candidates)
    pts: list[tuple[float, float] | None] = [
        _xy(c.get(location_key)) for c in candidates
    ]
    if not any(p is not None for p in pts):
        return [None] * len(candidates)

    # 种子：第一个有坐标点；后续每轮取「离已选种子最小距离最大」的点，
    # 且必须与所有已选种子相距 >10km（与归属上限同口径）。同一片区的
    # 近点不再各占一个种子；k 是上限而非必须补足的簇数。
    seeds: list[tuple[float, float]] = []
    first = next(p for p in pts if p is not None)
    seeds.append(first)
    while len(seeds) < k:
        best: tuple[float, float] | None = None
        best_dist = -1.0
        for p in pts:
            if p is None or p in seeds:
                continue
            dist = min(
                haversine_km(
                    GeoPoint(lon=p[0], lat=p[1]),
                    GeoPoint(lon=s[0], lat=s[1]),
                )
                for s in seeds
            )
            if dist > best_dist:
                best_dist, best = dist, p
        if best is None or best_dist <= _CLUSTER_MAX_KM:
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

    # 按候选出现顺序密编号（确定性 0..m-1；m ≤ k）。种子已互距 >10km，
    # None 成组簇也不会回并，故无需事后合并。
    out: list[int | None] = [None] * len(candidates)
    new_of: dict[int, int] = {}
    for pos, cid in enumerate(assigned):
        if cid is None:
            continue
        if cid not in new_of:
            new_of[cid] = len(new_of)
        out[pos] = new_of[cid]
    return out


#: 「簇必须能塞进一天」的物理半径（km）。C-26 把同簇同日升级为硬约束
#: 后，簇半径必须小于一天可步行覆盖的范围，否则整城并成一簇会把十几
#: 个必去点压进同一天（2026-12-08 it-376f6fa5fa0f 实测：15 个上海必去
#: 点全落 `上海#0`，C-26 下求解器直接 UNKNOWN）。2km 同时覆盖用户实录
#: 南京东路步行街 ↔ 上海博物馆（1.15km）必须同簇同天。
TIGHT_CLUSTER_KM = 2.0


def cluster_tight(
    candidates: list[dict],
    radius_km: float = TIGHT_CLUSTER_KM,
    *,
    location_key: str = "location",
) -> list[int | None]:
    """物理紧凑簇（C-26 硬约束的簇口径）：簇内任一点距簇首 ≤ radius_km。

    与 `cluster_days` 的区别：`cluster_days` 的 k 是「该城停留天数」，
    密集城心会被并为单簇；这里按**实际距离**切分，簇数不绑定天数，
    每簇都能独立塞进一天。用簇首而非传递闭包判定，避免 A-B≤2km、
    B-C≤2km 却 A-C≈4km 的链式并簇（旧 `cluster_days` 的同款错误）。

    顺序敏感但确定性：候选按出现顺序扫，落入首个「距簇首 ≤ radius_km」
    的簇，否则另开新簇。无坐标点返回 None。
    """
    if radius_km <= 0:
        return [None] * len(candidates)
    clusters: list[list[tuple[float, float]]] = []
    out: list[int | None] = []
    for cand in candidates:
        xy = _xy(cand.get(location_key))
        if xy is None:
            out.append(None)
            continue
        target: int | None = None
        for cid, leader in enumerate(clusters):
            if (
                haversine_km(
                    GeoPoint(lon=xy[0], lat=xy[1]),
                    GeoPoint(lon=leader[0], lat=leader[1]),
                )
                <= radius_km
            ):
                target = cid
                break
        if target is None:
            clusters.append(xy)
            target = len(clusters) - 1
        out.append(target)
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
