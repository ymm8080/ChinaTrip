"""F-50 edit re-solve + F-51 pin provenance (P4).

Edit vocabulary (``DiffOp``): ``move`` (cid → day), ``retime`` (explicit
fixed day/time), ``pin`` (protect from deletion; day/time remain movable),
``duration`` (cid → minutes, clamped into its tier), ``delete`` (fill →
absent; must → removed from the request, no unplaced obligation).

Semantics:
- user edits are FACTS: retime creates a C-04 fixed placement; pin only adds
  a must-coverage obligation; everything re-solves with the previous solution
  as hint (F-24) — deterministic (F-41);
- F-51 provenance: ``EditOutcome.user_pins`` records pin/retime provenance;
  explicit retime stays fixed, while protect-only PIN may change day/time;
- M12/Q7 envelope: ≤ 800 ms with hint. On overrun the CURRENT plan is kept
  and a bilingual 「重排中，稍后自动更新」 disclosure is returned instead —
  interactions never block on the solver.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

from .inputs.enrich import enrich
from .model.c01_c04 import build_model
from .model.solve import solve
from .types import FactSnapshot, FixedPin, Solution

EDIT_BUDGET_SECONDS = 0.8  # Q7/M12
# 编辑路径的确定性步预算：R1 目标项让 4 层全证超信封——hint 下每层
# 用小步预算取「已证最优前缀」；deterministic_time 跨机可复现，前缀
# 截断仍满足 F-41 确定性红线（这正是 M12 交互不阻塞的口径）
EDIT_TIER_DET = 0.08  # R4r4: big-first 对加重模型后 0.12 超信封

RETIMING_DISCLOSURE = {
    "zh": "重排中，稍后自动更新（编辑重解超出 800ms 预算）",
    "en": "Re-optimising, will update shortly (edit re-solve over the 800ms budget)",
}


@dataclass(frozen=True)
class DiffOp:
    kind: str  # move | retime | pin | duration | delete | days
    cid: str
    days: Optional[int] = None  # kind=days: 新总天数（跨管线对齐 2026-11-18）
    day: Optional[int] = None
    start_min: Optional[int] = None
    duration_min: Optional[int] = None


@dataclass
class EditOutcome:
    solution: Solution
    ops_applied: list[DiffOp] = field(default_factory=list)
    user_pins: list[dict] = field(default_factory=list)  # F-51 provenance
    status: str = "SOLVED"
    wall_ms: int = 0
    within_edit_budget: bool = True
    disclosure: Optional[dict] = None


def _apply_days_op(
    snapshot: FactSnapshot, ops: list[DiffOp]
) -> tuple[FactSnapshot, list[DiffOp]]:
    """kind=days：改总天数（legacy _fit_plan_day_count 的模型侧对应物）。
    扩展=新天留白重解；收缩=装不下的必去诚实落 unplaced（绝不静默删）。"""
    for op in ops:
        if op.kind != "days" or not op.days or op.days < 1:
            continue
        if op.days == snapshot.request.days:
            ops = [o for o in ops if o is not op]
            continue
        snapshot = replace(
            snapshot,
            request=replace(snapshot.request, days=int(op.days)),
        )
        ops = [o for o in ops if o is not op]
        break
    return snapshot, ops


def _apply_pin_ops(
    snapshot: FactSnapshot, ops: list[DiffOp]
) -> tuple[FactSnapshot, list[DiffOp]]:
    """retime 固定日/时刻；PIN 只保证保留，不固定日/时刻。

    PIN 会升格为 must（fill 也获得 rid），由覆盖约束保证不删除。明确的
    retime 才创建 C-04 FixedPin。返回修补后的快照和其余操作。
    """
    from .types import RequestedItem

    request = snapshot.request
    candidates = list(snapshot.candidates)
    pins = list(request.pins)
    remaining: list[DiffOp] = []
    for op in ops:
        if op.kind not in ("retime", "pin") or op.day is None or op.start_min is None:
            remaining.append(op)
            continue
        cand = next((c for c in candidates if c.cid == op.cid), None)
        if cand is None:
            remaining.append(op)  # unknown cid: surface downstream honestly
            continue
        pins = [p for p in pins if p.cid != op.cid and p.rid != (cand.rid or "")]
        if op.kind == "retime":
            pins.append(
                FixedPin(
                    rid=cand.rid or "", day=op.day, start_min=op.start_min, cid=op.cid
                )
            )
            continue

        rid = cand.rid or "pin-%s" % cand.cid
        if not cand.rid:
            cand = replace(cand, kind="requested", rid=rid)
            candidates = [cand if c.cid == op.cid else c for c in candidates]
        if not any(r.rid == rid for r in request.musts):
            request = replace(
                request,
                musts=tuple(request.musts)
                + (RequestedItem(rid=rid, name=cand.name, kind="must"),),
                wishes=tuple(w for w in request.wishes if w.rid != rid),
            )
    snapshot = replace(
        snapshot,
        request=replace(request, pins=tuple(pins)),
        candidates=tuple(candidates),
    )
    return snapshot, remaining


def _apply_delete_ops(
    snapshot: FactSnapshot, ops: list[DiffOp]
) -> tuple[FactSnapshot, list[DiffOp]]:
    remaining: list[DiffOp] = []
    deleted_cids: set[str] = set()
    for op in ops:
        if op.kind != "delete":
            remaining.append(op)
            continue
        deleted_cids.add(op.cid)
    if not deleted_cids:
        return snapshot, remaining
    cands = tuple(c for c in snapshot.candidates if c.cid not in deleted_cids)
    killed_rids = {
        c.rid for c in snapshot.candidates if c.cid in deleted_cids and c.rid
    }
    musts = tuple(m for m in snapshot.request.musts if m.rid not in killed_rids)
    wishes = tuple(w for w in snapshot.request.wishes if w.rid not in killed_rids)
    snapshot = replace(
        snapshot,
        candidates=cands,
        request=replace(snapshot.request, musts=musts, wishes=wishes),
    )
    return snapshot, [op for op in remaining if op.cid not in deleted_cids]


def _apply_bundle_ops(bundle, enriched, ops: list[DiffOp]) -> list[DiffOp]:
    """move/duration become model facts on the built bundle."""
    applied: list[DiffOp] = []
    for op in ops:
        cand = next((c for c in enriched.snapshot.candidates if c.cid == op.cid), None)
        if cand is None:
            continue  # unknown cid: ignored, not silently "applied"
        if op.kind == "move" and op.day is not None:
            for day in bundle.days:
                lit = bundle.presence.get((op.cid, day))
                if lit is None:
                    continue
                bundle.model.Add(lit == (1 if day == op.day else 0))
            applied.append(op)
        elif op.kind == "keep" and op.day is not None:
            # R10 编辑保形（day 钉）：未被动到的已排卡钉住所在日、时刻
            # 自由——比 FixedPin（时刻也钉）弱一档：不与引擎晨闸/餐锚/
            # 贴锚形状打架（live 实锤：时刻硬钉对 C-12c must 豁免面与
            # C-09 贴锚的组合会 INFEASIBLE），又守住「不换天」的用户预期
            for day in bundle.days:
                lit = bundle.presence.get((op.cid, day))
                if lit is None:
                    continue
                bundle.model.Add(lit == (1 if day == op.day else 0))
            applied.append(op)
        elif op.kind == "duration" and op.duration_min is not None:
            low, _typ, high, _clamped = enriched.tiers[op.cid]
            target = max(low, min(high, int(op.duration_min)))
            bundle.model.Add(bundle.dur[op.cid] == target)
            applied.append(op)
    return applied


def edit_resolve(
    snapshot: FactSnapshot,
    previous: Optional[Solution],
    ops: list[DiffOp],
    *,
    budget_s: float = 3.0,
    edit_budget_s: float = EDIT_BUDGET_SECONDS,
    _solve: Optional[Callable] = None,
) -> EditOutcome:
    """Apply user edits and re-solve with the previous solution as hint."""
    solve_fn = _solve or solve
    started = time.perf_counter()

    pin_ops = [op for op in ops if op.kind in ("retime", "pin")]
    snapshot, ops = _apply_days_op(snapshot, ops)
    snapshot, ops = _apply_pin_ops(snapshot, ops)
    snapshot, ops = _apply_delete_ops(snapshot, ops)

    user_pins = [
        {
            "cid": op.cid,
            "day": op.day,
            "start_min": op.start_min,
            "source": "user",  # F-51: the solver never moves these
        }
        for op in pin_ops
    ]

    enriched = enrich(snapshot)
    bundle = build_model(enriched)
    applied = _apply_bundle_ops(bundle, enriched, ops)

    solution = solve_fn(
        bundle, enriched, budget_s, hint=previous, tier_det=EDIT_TIER_DET
    )
    wall_ms = int((time.perf_counter() - started) * 1000)
    within = wall_ms <= int(edit_budget_s * 1000)

    if not within and previous is not None:
        # M12/Q7: never block the interaction — keep the current plan,
        # disclose, let the caller retry in the background.
        return EditOutcome(
            solution=previous,
            ops_applied=[],
            user_pins=user_pins,
            status="RETIMING",
            wall_ms=wall_ms,
            within_edit_budget=False,
            disclosure=dict(RETIMING_DISCLOSURE),
        )

    return EditOutcome(
        solution=solution,
        ops_applied=[*pin_ops, *applied],
        user_pins=user_pins,
        status=solution.status,
        wall_ms=wall_ms,
        within_edit_budget=within,
    )
