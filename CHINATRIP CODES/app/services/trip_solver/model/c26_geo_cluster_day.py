"""C-26: 同地理簇同日；超大簇按真实容量拆成多个簇日。

`inputs.geo_clusters.assign_geo_clusters` 在快照装配期给候选打
`geo_cluster`（同城 + 2km 物理紧凑簇）。本约束只限制「已排入」的点：
普通簇最多占一天；超大簇最多占容纳全部 MUST GO 所需的最低天数，
每天的具体成员、顺序和时刻仍由 CP-SAT 的容量、天气、场次、PIN 和
走行约束共同决定。

- MUST GO 与 PIN 都可换天换时；PIN 只防删除；明确 FixedPin 由 C-04 固定；
- wish / fill 不占 MUST GO 容量，满载时由覆盖层和填充目标优先不排；
- 单点簇（含 `solo-` 离群点）天然不产生约束；
- `relax_geo_cluster` 是带披露的最后兜底，不再对超大簇静默整簇豁免。
"""

from __future__ import annotations

import logging
from collections import defaultdict
from typing import TYPE_CHECKING

from .c09_c16 import (
    DAY_LOAD_BUDGET_MINUTES,
    NON_SIGHT_CATEGORIES,
    SIGHT_CAP_PER_DAY,
)

if TYPE_CHECKING:  # pragma: no cover
    from ..inputs.enrich import EnrichedSnapshot
    from .vars import VarBundle

logger = logging.getLogger(__name__)


def _safe_suffix(key: str) -> str:
    """CP-SAT 变量名只留安全字符（簇键形如 `上海#0` / `上海#solo-c3`）。"""
    return "".join(ch if ch.isalnum() or ch in "_-" else "_" for ch in key)


def _required_cluster_days(members: list, enriched: "EnrichedSnapshot") -> int:
    """返回装下簇内全部 MUST GO 所需的最低簇日数（保守下界）。

    C-16 的每日参访数帽、C-12 的每日总时长帽、C-11 的每日最多一场
    演出都是真实硬约束，因此三者都要进入下界。wish/fill 可以被不排，
    不增加这个下界。该值是「最多可占几天」而不是预分日：实际哪天、
    每天哪些点仍由求解器决定。
    """
    request = enriched.snapshot.request
    must_rids = {
        str(r.rid) for r in (getattr(request, "musts", ()) or ()) if r.kind == "must"
    }
    musts = [c for c in members if str(getattr(c, "rid", "") or "") in must_rids]
    if not musts:
        return 1

    sight_cap = max(
        1, int(getattr(request, "sight_cap_per_day", SIGHT_CAP_PER_DAY) or 1)
    )
    must_sights = [c for c in musts if c.category not in NON_SIGHT_CATEGORIES]
    by_count = (len(must_sights) + sight_cap - 1) // sight_cap

    budget = max(
        1,
        int(getattr(request, "day_load_budget_min", DAY_LOAD_BUDGET_MINUTES) or 1),
    )
    min_load = sum(max(0, int(enriched.tiers[c.cid][0])) for c in must_sights)
    by_duration = (min_load + budget - 1) // budget

    # C-11：同一天最多一场 show；两个 MUST GO 演出不能硬塞进一个簇日。
    by_shows = sum(
        1
        for c in musts
        if (getattr(c, "best_visit_time", None) or "").lower() == "show"
    )
    return max(1, by_count, by_duration, by_shows)


def add_c26_geo_cluster_day(
    bundle: "VarBundle",
    enriched: "EnrichedSnapshot",
    *,
    relax: bool = False,
) -> None:
    """普通簇同日；超大簇可拆分，但不得超过其最低所需簇日数。"""
    if relax:
        return
    model = bundle.model
    by_cluster: dict[str, list] = defaultdict(list)
    for cand in enriched.snapshot.candidates:
        key = getattr(cand, "geo_cluster", None)
        if key:
            by_cluster[str(key)].append(cand)

    bundle.multi_geo_clusters = sum(1 for m in by_cluster.values() if len(m) > 1)
    for key, members in by_cluster.items():
        if len(members) < 2:
            continue
        max_days = _required_cluster_days(members, enriched)
        if max_days > 1:
            logger.info(
                "C-26: oversized cluster %s may use up to %d days",
                key,
                max_days,
            )
        suffix = _safe_suffix(key)
        on_day: list = []
        for day in bundle.days:
            flag = model.NewBoolVar("gc26_%s_d%d" % (suffix, day))
            presences = [bundle.presence[(cand.cid, day)] for cand in members]
            for lit in presences:
                model.Add(lit <= flag)
            # 旗标是当天是否有成员的精确 OR，禁止无成员的幻影簇日消耗额度。
            model.Add(flag <= sum(presences))
            on_day.append(flag)
        model.Add(sum(on_day) <= max_days)
