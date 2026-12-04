# -*- coding: utf-8 -*-
"""Deterministic chunked escalation for long (>5 day) CP-SAT trips.

The single-solve escalation is capped at five days. Longer requests are
solved in route/day-window blocks of at most four days, shifted back to
absolute day numbers and assembled once against the original snapshot.
This is a gain path only: an unsupported shape or any inconsistent
sub-result returns ``None`` and the caller's disclosed fallback stands.
"""

from __future__ import annotations

import copy
import datetime
import logging
from dataclasses import dataclass, replace

from .types import FactSnapshot, Solution, validate_snapshot

logger = logging.getLogger(__name__)

CHUNK_MAX_DAYS = 4
# R83 墙帽悬崖（2026-12-04 实测）：每块的墙钟是 max_time_in_seconds，而搜索量
# 由 dtime 定档；块预算 45s/块（2 块）对 4.0 dtime 只有 ~2–3× 余量，机器一忙
# 墙帽就先于 dtime 触发，同一快照在空载/满载下解出不同行程。要彻底消掉这个
# 悬崖只有两条路，且都有代价——抬墙帽（最坏延迟翻倍）或降 dtime（少搜一点、
# 排得更松）。此处暂不动数字：先把「被墙帽啃掉一半的块」拦在承接之外
# （见 _solve_prepared），让负载只影响「能不能拿到增益」，不影响「拿到的增益
# 是不是残缺」。若线上 wall-capped 占比不可忽略，再按代价最低的那条调。
CHUNK_BUDGET_S = 45.0  # same ceiling as the single-solve escalation
CHUNK_MIN_BUDGET_S = 20.0
CHUNK_TIER_DET = 4.0
CHUNK_TIER2_DET = 4.0

#: 与 live._empty_plan_days 同口径：这些类别的行不算「当天有内容」。
_NON_PLACEMENT_CATEGORIES = ("food", "hotel", "transport", "transfer")


def _placement_count(solution) -> int:
    """一天/一块里真正落下去的景点数（食宿行不计）。"""
    return sum(
        1
        for item in (getattr(solution, "items", None) or ())
        if (getattr(item, "category", "") or "") not in _NON_PLACEMENT_CATEGORIES
    )


@dataclass(frozen=True)
class _Block:
    city: str
    start: int
    end: int

    @property
    def days(self) -> int:
        return self.end - self.start + 1


def _norm(city) -> str:
    return str(city or "").strip().removesuffix("市")


def _window(ranges: dict, city: str):
    win = ranges.get(city)
    if win is None:
        win = next((v for k, v in ranges.items() if _norm(k) == _norm(city)), None)
    return win


def _route_blocks(snapshot: FactSnapshot) -> list[_Block] | None:
    """Route-ordered, contiguous activity windows, split to <=4 days."""
    request = snapshot.request
    days = int(request.days or 0)
    cities = [c for c in request.cities if c]
    if days < 1 or not cities:
        return None
    origin_days = int(request.origin_days or 0)
    closed = len(cities) > 2 and _norm(cities[-1]) == _norm(cities[0])
    if closed and origin_days >= 1:
        # Origin and tail would share one window key: not block-representable.
        return None
    pairs: list[tuple[str, int, int]] = []
    if len(cities) == 1:
        pairs.append((cities[0], 1, days))
    else:
        try:
            # The authoritative route windows (legacy contract, C-17 shifts).
            from app.services.agent.plan import _city_day_ranges

            ranges = _city_day_ranges(
                cities,
                days,
                {str(k): int(v) for k, v in (request.city_days or ())},
                origin_days,
            )
        except Exception:
            logger.warning("trip_solver: chunk route windows failed", exc_info=True)
            return None
        if origin_days >= 1:
            pairs.append((cities[0], 1, min(origin_days, days - 1)))
        for pos, city in enumerate(cities[1:]):
            win = _window(ranges, city)
            if win is None:
                return None
            start, end = int(win[0]), int(win[1])
            is_tail = closed and pos == len(cities) - 2
            if is_tail and (start, end) == (days, days):
                continue  # pure return marker: the last real city owns day N
            pairs.append((city, start, end))

    cursor = 1
    for _city, start, end in pairs:
        if start != cursor or end < start:
            return None
        cursor = end + 1
    if cursor != days + 1:
        return None

    blocks: list[_Block] = []
    for city, start, end in pairs:
        while start <= end:
            block_end = min(end, start + CHUNK_MAX_DAYS - 1)
            blocks.append(_Block(city=city, start=start, end=block_end))
            start = block_end + 1
    return blocks or None


def _iso_offset(value: str | None, offset: int) -> str | None:
    if not value:
        return value
    day = datetime.date.fromisoformat(str(value)[:10])
    return (day + datetime.timedelta(days=offset)).isoformat()


def _shift_requested(items, block: _Block):
    out = []
    for item in items:
        hint = item.day_hint
        if hint is not None:
            if not block.start <= hint <= block.end:
                return None
            hint = hint - block.start + 1
        out.append(replace(item, day_hint=hint))
    return tuple(out)


def _prepare_blocks(snapshot: FactSnapshot, blocks: list[_Block]):
    """Assign each requested rid to one block and build sub-snapshots.

    Returns ``(prepared, forced_unplaced)`` or ``None``. Items whose
    candidates fit no block window (e.g. an origin-city wish while the
    origin has no activity days) are reported as unplaced -- exactly
    what the full model would do -- instead of aborting the attempt.
    """
    request = snapshot.request
    if request.pins:
        # NEVER_RELAX pins are safer in the single full model than in a merge.
        return None
    requested = tuple(request.musts) + tuple(request.wishes)
    candidates_by_rid: dict[str, list] = {}
    for cand in snapshot.candidates:
        if cand.rid:
            candidates_by_rid.setdefault(str(cand.rid), []).append(cand)

    rid_block: dict[str, int] = {}
    loads = [0] * len(blocks)
    forced_unplaced: list[dict] = []
    for item in requested:
        rid = str(item.rid)
        candidates = candidates_by_rid.get(rid, [])
        possible: set[int] = set()
        for cand in candidates:
            for idx, block in enumerate(blocks):
                if not cand.city or _norm(cand.city) == _norm(block.city):
                    possible.add(idx)
        if candidates and not possible:
            forced_unplaced.append({"rid": item.rid, "name": item.name})
            continue
        if item.day_hint is not None:
            hinted = {
                idx
                for idx, block in enumerate(blocks)
                if block.start <= item.day_hint <= block.end
            }
            possible = possible & hinted if possible else hinted
            if not possible:
                return None
        # A long same-city window may be split: spread requests over its
        # blocks instead of forcing every must into the first four days.
        chosen = min(possible, key=lambda idx: (loads[idx], idx)) if possible else 0
        previous = rid_block.get(rid)
        if previous is not None and previous != chosen:
            return None
        rid_block[rid] = chosen
        loads[chosen] += 1

    arrival_present = (
        any((request.arrival_time, request.arrival_no, request.arrival_mode))
        or request.arrival_day is not None
    )
    departure_present = (
        any((request.departure_time, request.departure_no, request.departure_mode))
        or request.departure_day is not None
    )
    arrival_day = request.arrival_day or 1
    departure_day = request.departure_day or int(request.days)
    prepared = []
    for idx, block in enumerate(blocks):
        musts = _shift_requested(
            [m for m in request.musts if rid_block.get(str(m.rid)) == idx], block
        )
        wishes = _shift_requested(
            [w for w in request.wishes if rid_block.get(str(w.rid)) == idx], block
        )
        if musts is None or wishes is None:
            return None

        candidates = []
        for cand in snapshot.candidates:
            if cand.kind == "requested":
                if rid_block.get(str(cand.rid)) != idx:
                    continue
                if cand.city and _norm(cand.city) != _norm(block.city):
                    continue
            elif cand.city and _norm(cand.city) != _norm(block.city):
                continue
            candidates.append(cand)

        has_arrival = arrival_present and block.start <= arrival_day <= block.end
        has_departure = departure_present and block.start <= departure_day <= block.end
        try:
            start_date = _iso_offset(request.start_date, block.start - 1)
            end_date = _iso_offset(start_date, block.days - 1) if start_date else None
        except (TypeError, ValueError):
            return None
        if snapshot.weather and not start_date:
            return None
        weather = tuple(
            row
            for row in snapshot.weather
            if start_date and end_date and start_date <= str(row[1])[:10] <= end_date
        )
        sub_request = replace(
            request,
            days=block.days,
            cities=(block.city,),
            start_date=start_date,
            musts=musts,
            wishes=wishes,
            arrival_time=request.arrival_time if has_arrival else None,
            arrival_no=request.arrival_no if has_arrival else None,
            arrival_mode=request.arrival_mode if has_arrival else None,
            departure_time=request.departure_time if has_departure else None,
            departure_no=request.departure_no if has_departure else None,
            departure_mode=request.departure_mode if has_departure else None,
            day1_start=request.day1_start if block.start == 1 else None,
            arrival_day=(arrival_day - block.start + 1) if has_arrival else None,
            departure_day=(departure_day - block.start + 1) if has_departure else None,
            pins=(),
            city_days=(),
            origin_days=0,
        )
        sub = replace(
            snapshot,
            request=sub_request,
            candidates=tuple(candidates),
            weather=weather,
        )
        if validate_snapshot(sub):
            return None
        prepared.append((block, sub))
    return prepared, forced_unplaced


def _block_budget(count: int, budget_s) -> float:
    """Per-block budget; the whole attempt stays within two single raises."""
    total = 2.0 * max(float(budget_s or 0.0), CHUNK_BUDGET_S)
    return max(CHUNK_MIN_BUDGET_S, min(CHUNK_BUDGET_S, total / float(count)))


def _solve_prepared(prepared, budget_s):
    from .entry import _flag_times_for
    from .inputs.enrich import enrich
    from .model.solve import solve_snapshot

    per_block = _block_budget(len(prepared), budget_s)
    solved = []
    used_fill: set[str] = set()
    for block, sub in prepared:
        candidates = tuple(
            c for c in sub.candidates if c.kind != "fill" or c.cid not in used_fill
        )
        sub = replace(sub, candidates=candidates)
        enriched = enrich(sub, flag_times=_flag_times_for(sub))
        solution = solve_snapshot(
            enriched,
            budget_s=per_block,
            tier_det=CHUNK_TIER_DET,
            tier2_det=CHUNK_TIER2_DET,
        )
        if solution.status not in ("OPTIMAL", "FEASIBLE"):
            return None
        if getattr(solution, "wall_capped", False):
            # 墙帽截断出来的 FEASIBLE 不是「引擎确定解」：可能整块只剩食宿行、
            # 一个落点都没排上。合并后它仍然「严格更优」于全空的原盘，于是
            # 用户会拿到一句「分 N 段重解」加几天连内容都没有的行程——这比
            # 不被升级更糟。增益路径只接完整块，不接被机器负载啃掉一半的块。
            if not _placement_count(solution):
                logger.warning(
                    "trip_solver: chunked block wall-capped with no placement; "
                    "abandon chunked block=%s days=%d-%d wall_ms=%r",
                    block.city,
                    block.start,
                    block.end,
                    getattr(solution, "wall_ms", None),
                )
                return None
            logger.info(
                "trip_solver: chunked block wall-capped but partly placed; "
                "serving partial block=%s days=%d-%d",
                block.city,
                block.start,
                block.end,
            )
        for item in solution.items:
            cand = next((c for c in sub.candidates if c.cid == item.cid), None)
            if cand is not None and cand.kind == "fill":
                if item.cid in used_fill:
                    return None
                used_fill.add(item.cid)
        solved.append((block, sub, solution))
    return solved


def _shift_dict(row, offset: int):
    out = dict(row)
    for key in ("day", "day_hint"):
        if isinstance(out.get(key), int):
            out[key] += offset
    return out


def _merge_solutions(solved) -> Solution:
    items = []
    unplaced = []
    disclosures = []
    certificate = []
    access_legs = []
    meal_anchors = []
    hotel_anchors = []
    objective_values: dict[str, int] = {}
    statuses = []
    for block, _sub, solution in solved:
        offset = block.start - 1
        statuses.append(solution.status)
        for item in solution.items:
            shifted = copy.copy(item)
            shifted.day += offset
            items.append(shifted)
        for row in solution.unplaced:
            unplaced.append(_shift_dict(row, offset))
        for row in solution.certificate:
            certificate.append(_shift_dict(row, offset))
        for row in solution.access_legs:
            access_legs.append(_shift_dict(row, offset))
        for row in solution.meal_anchors:
            meal_anchors.append(_shift_dict(row, offset))
        for row in solution.hotel_anchors:
            hotel_anchors.append(_shift_dict(row, offset))
        for text in solution.disclosures:
            if text not in disclosures:
                disclosures.append(text)
        for key, value in (solution.objective_values or {}).items():
            objective_values[key] = objective_values.get(key, 0) + int(value)

    walls = [s.wall_ms for _b, _sub, s in solved if s.wall_ms is not None]
    n_vars = [s.n_vars for _b, _sub, s in solved if s.n_vars is not None]
    n_cons = [s.n_cons for _b, _sub, s in solved if s.n_cons is not None]
    merged = Solution(
        status="OPTIMAL" if all(s == "OPTIMAL" for s in statuses) else "FEASIBLE",
        items=items,
        unplaced=unplaced,
        disclosures=disclosures,
        slack_level=max((s.slack_level for _b, _sub, s in solved), default=0),
        certificate=certificate,
        wall_ms=sum(walls) if walls else None,
        access_legs=access_legs,
        meal_anchors=meal_anchors,
        hotel_anchors=hotel_anchors,
        objective_values=objective_values,
        hint_used=any(s.hint_used for _b, _sub, s in solved),
        n_vars=sum(n_vars) if n_vars else None,
        n_cons=sum(n_cons) if n_cons else None,
        wall_capped=any(getattr(s, "wall_capped", False) for _b, _sub, s in solved),
        c06_yielded_to_day_plan=any(
            getattr(s, "c06_yielded_to_day_plan", False) for _b, _sub, s in solved
        ),
    )
    merged.budget_used_ms = sum(
        int(getattr(s, "budget_used_ms", 0) or 0) for _b, _sub, s in solved
    )
    return merged


def _strictly_better(new, old) -> bool:
    """Improve one degeneration axis without making the other one worse."""
    return (new[0] < old[0] and new[1] <= old[1]) or (
        new[0] <= old[0] and new[1] < old[1]
    )


def try_chunked_escalation(snapshot, outcome, budget_s):
    """Solve a long trip in blocks; return a served outcome or ``None``."""
    days = int(getattr(getattr(snapshot, "request", None), "days", 0) or 0)
    plan = getattr(outcome, "plan", None)
    if days <= 5 or plan is None:
        return None

    def skip(stage):
        logger.info("trip_solver: chunked escalation skipped stage=%s", stage)
        return None

    try:
        from .assembly import assemble
        from .entry import ENGINE_CPSAT, SolveOutcome
        from .live import _plan_day_signature

        blocks = _route_blocks(snapshot)
        if not blocks:
            return skip("route")
        prepared_result = _prepare_blocks(snapshot, blocks)
        if not prepared_result:
            return skip("prepare")
        prepared, forced_unplaced = prepared_result
        solved = _solve_prepared(prepared, budget_s)
        if not solved:
            return skip("solve")
        solution = _merge_solutions(solved)
        solution.unplaced.extend(forced_unplaced)

        # A requested rid may be placed or honestly unplaced, never disappear.
        cid_rid = {
            c.cid: str(c.rid)
            for c in snapshot.candidates
            if c.kind == "requested" and c.rid
        }
        placed = {cid_rid[i.cid] for i in solution.items if i.cid in cid_rid}
        unplaced = {str(row.get("rid")) for row in solution.unplaced if row.get("rid")}
        for must in snapshot.request.musts:
            if str(must.rid) not in placed | unplaced:
                logger.warning("trip_solver: chunk merge lost must rid=%r", must.rid)
                return None

        new_plan = assemble(
            solution, snapshot, lang=getattr(snapshot.request, "lang", "zh")
        )
        if len(getattr(new_plan, "days", ()) or ()) != days:
            return skip("shape")
        old_signature = _plan_day_signature(plan)
        new_signature = _plan_day_signature(new_plan)
        if not _strictly_better(new_signature, old_signature):
            return skip("no_gain")
        new_plan.assumptions = list(getattr(new_plan, "assumptions", None) or []) + [
            "行程较长，已按路线日窗分 %d 段重解并合并"
            "（每段≤%d天，引擎道，未回退顺序排列）" % (len(blocks), CHUNK_MAX_DAYS)
        ]
        logger.info(
            "trip_solver: chunked escalation served days=%d blocks=%d signature=%r->%r",
            days,
            len(blocks),
            old_signature,
            new_signature,
        )
        return SolveOutcome(
            engine=ENGINE_CPSAT,
            requested=getattr(outcome, "requested", ENGINE_CPSAT),
            solution=solution,
            plan=new_plan,
        )
    except Exception:
        logger.warning("trip_solver: chunked escalation failed", exc_info=True)
        return None
