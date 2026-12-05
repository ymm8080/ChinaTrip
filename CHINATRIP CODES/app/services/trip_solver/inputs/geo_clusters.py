"""候选站点地理聚类（CP-SAT 第一现场）。

2026-12-05 用户令：「candidate sites cluster on geographic at the first
place, not last step」。引擎此前只有求解后的拆簇软奖励（`objectives`
里的 near-pair reward，且落在 preference 层），同址/同片区站点仍可能被
每天的容量/偏好拉散，最后靠 legacy `_bind_block_family` 收口——正是
「last step」形态。

本模块在**快照装配阶段**（候选池刚成形、求解之前）给每个候选打上
`geo_cluster`：同城、按 `cluster_days`（最远点种子 + 10km 归属上限 +
同片区合并）分片；分片数 = 该城停留天数窗。CP-SAT 的同日粘合奖励
（`objectives._near_colocate_pairs`）直接消费该簇键：同簇 requested 对
放宽到簇半径（>5km 也算同片），地理聚类从候选阶段就参与求解，而不是
装配后再补。同址家族（街区 + 声明场次宴秀）另有更强的硬约束：
`inputs.same_venue` 在 enrich 入口统一打 `same_venue`，C-09 强制同日。

只做确定性几何聚类，不读网络/不依赖 LLM；无坐标候选不参与（保持
None），不影响旧语料。
"""

from __future__ import annotations

from typing import Iterable, Optional

from app.services.itinerary.geo import cluster_days

#: 聚类分片键分隔符：`city#cid`（重编号后的簇号）。
CLUSTER_KEY_SEP = "#"


def _candidate_xy(cand) -> Optional[tuple[float, float]]:
    lon = getattr(cand, "lon", None)
    lat = getattr(cand, "lat", None)
    if lon is None or lat is None:
        return None
    try:
        return (float(lon), float(lat))
    except (TypeError, ValueError):
        return None


def _norm_city(city: object) -> str:
    return str(city or "").strip().removesuffix("市")


def assign_geo_clusters(
    candidates: Iterable,
    city_spans: dict[str, int],
) -> dict[str, str]:
    """候选 cid → 地理簇键 `city#cid`（无坐标候选不返回）。

    `city_spans`：规范城名 → 该城停留天数（= 聚类分片数 k）。缺省 1。
    每城独立聚类；`cluster_days` 的 None（超 10km 归属上限的离群点）在
    本层各自成为单点簇（不与其他点同簇，下游目标层对单点簇零奖励）。
    """
    cands = list(candidates)
    by_city: dict[str, list] = {}
    for cand in cands:
        if _candidate_xy(cand) is None:
            continue
        city = _norm_city(getattr(cand, "city", None))
        by_city.setdefault(city, []).append(cand)

    out: dict[str, str] = {}
    for city, group in by_city.items():
        span = int(city_spans.get(city) or city_spans.get(city + "市") or 1)
        entries = [{"location": _candidate_xy(cand)} for cand in group]
        cluster_ids = cluster_days(entries, max(1, span))
        for cand, cid in zip(group, cluster_ids):
            cid_str = str(getattr(cand, "cid", "") or "")
            if not cid_str:
                continue
            # None = 超限离群点：给单点簇键（city#solo-<cid>），不跨点成簇。
            token = str(cid) if cid is not None else f"solo-{cid_str}"
            out[cid_str] = f"{city}{CLUSTER_KEY_SEP}{token}"
    return out
