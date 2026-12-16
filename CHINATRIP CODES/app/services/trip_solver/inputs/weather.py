"""F-13 weather conditioning: forecast × indoor/rain_ok → per (cid, day)
penalty level + reason. Weather is input data, never model-internal inference.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

RAIN_OUTDOOR_PENALTY = 240  # legacy _MUST_RAIN_OUTDOOR_PENALTY
RAIN_INDOOR_PENALTY = 60  # legacy _MUST_RAIN_INDOOR_PENALTY (kept for musts)


def _cluster_anchors(candidates) -> dict[str, object]:
    """每个地理簇挑「最高 PRIORITY、同优先级里时长最长」的代表点
    （2026-12-08 用户令：选日子看簇里最高优先级景点的天气需求）。

    优先级键 = `site_rank`（tier：UNESCO 本体 0 < curated 10 < 5A 30
    < 其它 40；串号子项 20 按 2026-12-08 用户令「不用考虑」降为普通档）
    + `quality`（名录与评分数据分）；同优先级再比 `suggested_duration_min`。
    **remote 不进此键**——远郊不是高优先级，只按 C-06 独占日 + C-08
    早出发硬闸生效，不参与重要性排序。

    无簇键的候选（旧语料 / solo 离群点）不映射 → 各自按自身天气判定，
    与改动前完全一致。
    """
    by_cluster: dict[str, list] = defaultdict(list)
    for cand in candidates:
        key = getattr(cand, "geo_cluster", None)
        if key:
            by_cluster[str(key)].append(cand)
    anchors: dict[str, object] = {}
    for members in by_cluster.values():

        def rank(c):
            try:
                sr = int(getattr(c, "site_rank", None) or 40)
            except (TypeError, ValueError):
                sr = 40
            if sr == 20:  # 串号子项：2026-12-08 用户令「不用考虑」
                sr = 40
            try:
                q = float(getattr(c, "quality", None) or 0.0)
            except (TypeError, ValueError):
                q = 0.0
            try:
                dur = int(getattr(c, "suggested_duration_min", None) or 0)
            except (TypeError, ValueError):
                dur = 0
            # site_rank 越小越优先 → 取负号后用 max；quality 越大越优先。
            return (-sr, q, dur)

        anchor = max(members, key=rank)
        for cand in members:
            anchors[str(getattr(cand, "cid", ""))] = anchor
    return anchors


def is_rainy(condition: Optional[str]) -> bool:
    return bool(condition) and "rain" in condition.lower()


def is_heavy_rain(condition: Optional[str]) -> bool:
    return is_rainy(condition) and "heavy" in condition.lower()


def weather_conditions(
    weather: tuple[tuple[str, str, str], ...],
    candidates,
) -> dict[tuple[str, str], dict]:
    """weather: (poi_id, day_iso, condition) rows. Returns
    {(cid, day): {"penalty": int, "forbid": bool, "reason": str|None}}.
    Rainy + outdoor → heavy penalty; heavy rain forbids.

    2026-12-08 用户令「选日子看簇里最高优先级景点的天气需求，**且簇内所有
    景点的硬约束都要算**」，两者分开处理：
    - `penalty`（选日软偏好）只记在簇的最高优先级代表点上——C-26 已强制
      同簇同日，故整簇的日期由该点的天气偏好驱动，不被次要点各自拉扯；
    - `forbid`（硬闸）逐点判定，簇内任何室外点遇大雨都不可排——C-26 同日
      约束把单点硬闸升级为整簇硬约束；show time / best visit time 等其余
      硬闸同样逐点进入 CP-SAT，由同簇同日一并收敛到同一天。

    无簇键候选（旧语料 / solo 离群点）维持逐点判定，与改动前一致。
    """
    rain_by_poi_day = {(poi_id, day): cond for poi_id, day, cond in weather}
    anchors = _cluster_anchors(candidates)
    out: dict[tuple[str, str], dict] = {}
    for cand in candidates:
        cid = getattr(cand, "cid")
        poi_id = getattr(cand, "poi_id", None)
        if poi_id is None:
            continue
        anchor = anchors.get(str(cid), cand)
        is_anchor = getattr(anchor, "cid", None) == cid
        for (poi, day), cond in rain_by_poi_day.items():
            if poi != poi_id or not is_rainy(cond):
                continue
            # 硬闸：本点自身室外 + 大雨 → 禁排（不能由代表点覆盖）。
            outdoor_self = (
                getattr(cand, "rain_ok", None) == "no"
                or getattr(cand, "indoor", None) == "no"
            )
            if not outdoor_self:
                continue
            forbid = is_heavy_rain(cond)
            # 软罚：只看代表点的天气需求；其余成员带条目但零罚，避免重复计。
            outdoor_anchor = (
                getattr(anchor, "rain_ok", None) == "no"
                or getattr(anchor, "indoor", None) == "no"
            )
            out[(cid, day)] = {
                "penalty": (
                    RAIN_OUTDOOR_PENALTY if is_anchor and outdoor_anchor else 0
                ),
                "forbid": forbid,
                "reason": "rain_outdoor" + ("_heavy" if forbid else ""),
            }
    return out
