"""用户输入观光点的纯地理紧凑聚簇（CP-SAT 第一现场）。

只使用用户输入观光候选的坐标，不读 MUST GO、PRIORITY/TIER、天气、
单日容量或远郊标记。自动补点、普通餐卡、酒店和交通不参与聚簇，避免
它们改变用户已确认景点的分组；用户指定餐厅（带 rid）除外，保留其
指定关系与午晚餐时间约束，普通餐厅仍在观光排序后按附近逻辑选择。

固定 2km 紧凑簇。旅游天数不是簇数上限：一天可组合多个相邻小簇；不再
为凑「簇数 ≤ 天数」扩大到 5/7km，把十几张市中心卡合成巨型簇。超大簇
是否拆分、小簇如何组合到各天，交给后续 CP-SAT 选日和容量裁决。
"""

from __future__ import annotations

from typing import Iterable, Optional

from app.services.itinerary.geo import TIGHT_CLUSTER_KM, cluster_tight

CLUSTER_KEY_SEP = "#"
NON_GEO_CATEGORIES = frozenset({"hotel", "transport", "transfer"})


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
    city_spans: dict[str, int] | None = None,
) -> dict[str, str]:
    """用户输入观光候选 cid → `city#cluster`，只按 2km 几何紧凑度聚簇。

    `city_spans` 为旧调用方兼容保留，刻意不参与聚簇。无坐标、自动补点、
    普通餐卡及酒店/交通均不返回；用户指定餐厅带 rid，可以参与。MUST GO
    与否只决定覆盖保护，不改变几何分组。
    """
    del city_spans  # 防止未来再把旅游天数误用作聚簇半径/容量依据。
    by_city: dict[str, list] = {}
    for cand in candidates:
        if not getattr(cand, "rid", None):
            continue
        if str(getattr(cand, "category", "") or "") in NON_GEO_CATEGORIES:
            continue
        if _candidate_xy(cand) is None:
            continue
        city = _norm_city(getattr(cand, "city", None))
        by_city.setdefault(city, []).append(cand)

    out: dict[str, str] = {}
    for city, group in by_city.items():
        entries = [{"location": _candidate_xy(cand)} for cand in group]
        cluster_ids = cluster_tight(entries, TIGHT_CLUSTER_KM)
        for cand, cid in zip(group, cluster_ids):
            cid_str = str(getattr(cand, "cid", "") or "")
            if not cid_str:
                continue
            token = str(cid) if cid is not None else f"solo-{cid_str}"
            out[cid_str] = f"{city}{CLUSTER_KEY_SEP}{token}"
    return out
