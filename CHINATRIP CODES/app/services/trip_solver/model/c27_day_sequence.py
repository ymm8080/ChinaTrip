"""C-27：日内地理路径与真实 C-03/start 顺序硬连接。"""

from __future__ import annotations

from itertools import permutations
from typing import TYPE_CHECKING

from ..inputs.travel import haversine_km
from .c09_c16 import NON_SIGHT_CATEGORIES
from .vars import VarBundle

if TYPE_CHECKING:  # pragma: no cover
    from ..inputs.enrich import EnrichedSnapshot

_EXACT_PATH_LIMIT = 8

#: R96：双方当日不可能同时在场的配对——(order, both) 代入 presence=0 后的
#: 唯一解是常数 0；`_before` 读到 0，`_enforce_before` 整条跳过。
_NEVER_TOGETHER = (0, 0)


def _cost(path, distances) -> float:
    return sum(distances[a][b] for a, b in zip(path, path[1:]))


def _two_opt(path, distances):
    """大簇的确定性几何路径；小簇由精确枚举覆盖。"""
    path = list(path)
    improved = True
    while improved:
        improved = False
        for i in range(len(path) - 1):
            for j in range(i + 2, len(path)):
                candidate = path[:i] + path[i : j + 1][::-1] + path[j + 1 :]
                if (_cost(candidate, distances), candidate) < (
                    _cost(path, distances),
                    path,
                ):
                    path = candidate
                    improved = True
                    break
            if improved:
                break
    return path


def _geographic_path(candidates):
    """返回只由坐标决定的一条最短开放路径（大簇用确定性 2-opt）。"""
    ordered = sorted(candidates, key=lambda c: c.cid)
    count = len(ordered)
    distances = [[0.0] * count for _ in range(count)]
    for i, a in enumerate(ordered):
        for j, b in enumerate(ordered[i + 1 :], i + 1):
            km = haversine_km(a.lon, a.lat, b.lon, b.lat)
            distances[i][j] = distances[j][i] = km
    if count <= _EXACT_PATH_LIMIT:
        best = min(
            permutations(range(count)),
            key=lambda path: (_cost(path, distances), path),
        )
    else:
        # ponytail: 大簇精确 TSP 是指数成本；确定性最近邻 + 2-opt 控制建模开销。
        best = None
        for first in range(count):
            path = [first]
            remaining = set(range(count)) - {first}
            while remaining:
                last = path[-1]
                nxt = min(remaining, key=lambda j: (distances[last][j], j))
                path.append(nxt)
                remaining.remove(nxt)
            if best is None or (_cost(path, distances), path) < (
                _cost(best, distances),
                best,
            ):
                best = path
        best = _two_opt(best, distances)
    return [ordered[i] for i in best]


def _order_pair(bundle: VarBundle, a, b, day: int):
    """复用 C-03；其未覆盖的配对补一个等价的真实 start 全序。"""
    key = (a.cid, b.cid, day)
    if key in bundle.travel_order:
        return bundle.travel_order[key], bundle.travel_both[key]
    if not (bundle.can_attend(a.cid, day) and bundle.can_attend(b.cid, day)):
        # R96：至少一方当日必不在场（C-17 日窗/C-01 闭馆日/钉位/slack）→
        # both⇒双方在场、order≤在场 两式代入后 both=order=0：不建变量、
        # 不进模型。
        return _NEVER_TOGETHER
    model = bundle.model
    pa = bundle.presence[(a.cid, day)]
    pb = bundle.presence[(b.cid, day)]
    order = model.NewBoolVar("c27_o_%s_%s_%d" % (a.cid, b.cid, day))
    both = model.NewBoolVar("c27_both_%s_%s_%d" % (a.cid, b.cid, day))
    model.AddBoolAnd([pa, pb]).OnlyEnforceIf(both)
    model.AddBoolOr([pa.Not(), pb.Not()]).OnlyEnforceIf(both.Not())
    model.Add(order <= pa)
    model.Add(order <= pb)
    sa = bundle.start[(a.cid, day)]
    sb = bundle.start[(b.cid, day)]
    model.Add(sa < sb).OnlyEnforceIf([both, order])
    model.Add(sb < sa).OnlyEnforceIf([both, order.Not()])
    bundle.travel_order[key] = order
    bundle.travel_both[key] = both
    return order, both


def _before(relations, a, b):
    key = (a.cid, b.cid)
    if key in relations:
        return relations[key][0]
    order, both = relations[(b.cid, a.cid)]
    return both - order


def _enforce_before(bundle: VarBundle, relations, a, b, day: int, lit) -> None:
    if not (bundle.can_attend(a.cid, day) and bundle.can_attend(b.cid, day)):
        return  # R96：双方当日不可能同场，order 钉位恒空
    key = (a.cid, b.cid)
    if key in relations:
        order, _both = relations[key]
        wanted = 1
    else:
        order, _both = relations[(b.cid, a.cid)]
        wanted = 0
    bundle.model.Add(order == wanted).OnlyEnforceIf(
        [bundle.presence[(a.cid, day)], bundle.presence[(b.cid, day)], lit]
    )


def add_c27_day_sequence(bundle: VarBundle, enriched: "EnrichedSnapshot") -> None:
    """同簇在 site-only 序列连续；簇内仅几何路径及其反向。"""
    sites = [
        c
        for c in enriched.snapshot.candidates
        if (c.category or "") not in NON_SIGHT_CATEGORIES | {"transport", "transfer"}
    ]
    clusters: dict[str, list] = {}
    for cand in sites:
        cluster = getattr(cand, "geo_cluster", None)
        if cluster:
            clusters.setdefault(str(cluster), []).append(cand)
    clusters = {key: group for key, group in clusters.items() if len(group) > 1}
    if not clusters:
        return

    paths = {
        key: _geographic_path(group)
        for key, group in clusters.items()
        if all(c.lon is not None and c.lat is not None for c in group)
    }
    model = bundle.model
    count = len(sites)
    for day in bundle.days:
        relations = {}
        for i, a in enumerate(sites):
            for b in sites[i + 1 :]:
                relations[(a.cid, b.cid)] = _order_pair(bundle, a, b, day)

        # pos(c)=真实顺序中位于 c 前的在场观光点数。before 反向用
        # both-order，缺席时恒 0，不能把独立 pos 目标误当输出顺序。
        pos = {}
        for cand in sites:
            var = model.NewIntVar(0, count - 1, "c27_pos_%s_%d" % (cand.cid, day))
            if not bundle.can_attend(cand.cid, day):
                # R96：cand 当日必不在场 → 它参与的每一对 both/order 恒 0，
                # 原求和式的唯一解就是 0：直接钉死，不挂 N 项等式。
                model.Add(var == 0)
            else:
                # R96：当日必不在场的 other 在原式里同样恒贡献 0，不进求和。
                model.Add(
                    var
                    == sum(
                        _before(relations, other, cand)
                        for other in sites
                        if other.cid != cand.cid and bundle.can_attend(other.cid, day)
                    )
                )
            pos[cand.cid] = var

        for key, group in clusters.items():
            path = paths.get(key)
            if not any(bundle.can_attend(c.cid, day) for c in group):
                # R96：本簇当日无成员可能在场 → first/last 的 min/max 全由
                # 缺席占位（count / -count）决定，after/before 两支对任何
                # 外部点都不可满足（原式唯一解 after=before=0，且不反过来
                # 约束 first/last）。有几何路径的方向变量照建——目标层项数
                # 不变；无路径的簇原式也不建方向变量。
                if path:
                    forward = model.NewBoolVar("c27_forward_%d_%s" % (day, key))
                    bundle.geo_direction_terms.append(1 - forward)
                continue
            first = model.NewIntVar(0, count, "c27_first_%d_%s" % (day, key))
            last = model.NewIntVar(-count, count - 1, "c27_last_%d_%s" % (day, key))
            model.AddMinEquality(
                first,
                [
                    pos[c.cid] + count * (1 - bundle.presence[(c.cid, day)])
                    for c in group
                ],
            )
            model.AddMaxEquality(
                last,
                [
                    pos[c.cid] - count * (1 - bundle.presence[(c.cid, day)])
                    for c in group
                ],
            )
            members = {c.cid for c in group}
            # R96：当日必不在场的外部点 pos 恒 0——after 恒不可满足（0>first
            # 永假），before 只是 last>0 的指示位，两者都不反过来约束
            # first/last：整组不进模型。
            for outside in (
                c
                for c in sites
                if c.cid not in members and bundle.can_attend(c.cid, day)
            ):
                after = model.NewBoolVar("c27_after_%d_%s_%s" % (day, key, outside.cid))
                before = model.NewBoolVar(
                    "c27_before_%d_%s_%s" % (day, key, outside.cid)
                )
                model.Add(pos[outside.cid] > first).OnlyEnforceIf(after)
                model.Add(pos[outside.cid] <= first).OnlyEnforceIf(after.Not())
                model.Add(pos[outside.cid] < last).OnlyEnforceIf(before)
                model.Add(pos[outside.cid] >= last).OnlyEnforceIf(before.Not())
                model.Add(after + before <= 1)

            if not path:
                continue
            forward = model.NewBoolVar("c27_forward_%d_%s" % (day, key))
            # 覆盖所有路径对而非仅相邻对：中间点缺席时，前后在场点仍
            # 必须保持同一路径方向（等价于按 presence 过滤路径）。
            for i, a in enumerate(path):
                for b in path[i + 1 :]:
                    _enforce_before(bundle, relations, a, b, day, forward)
                    _enforce_before(bundle, relations, b, a, day, forward.Not())
            bundle.geo_direction_terms.append(1 - forward)
