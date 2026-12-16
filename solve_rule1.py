"""SOLVE ERRORS — 铁律 1 (rule 1) 时间区间重叠修复器.

针对 validate_plan / H5「规则 1 [error] 时间区间重叠」报错，对一份行程
plan JSON 做最小修复并复验：

1. **嵌套豁免复位**：占位餐卡（晚饭（自由安排）/晚饭/food-dinner-ph-*、
   meal-dinner-*…）时间已完全包含在同址非餐非酒店宿主窗内时，补锚
   anchor_location=宿主坐标——rules.is_same_venue_food_pair 据此判同址，
   rule 1 嵌套豁免（2026-11-14 拍板「街区时间包含餐厅时间」）生效。
2. **最小挪动**：真重叠（含部分溢出宿主窗尾=双订）把后一卡挪到前一卡
   结束之后，保持时长，不动 pinned 卡、不动同址嵌套餐；当日排序复查，
   不越界 23:59，无法安置则报告。
3. **复验**：用 app 真实 `validate_plan` 重新校验，输出剩余违规。

用法：
    python solve_rule1.py plan.json [out.json]
    python solve_rule1.py plan.json -        # 修复结果打到 stdout

plan JSON 形态：{"plan": {...ItineraryPlan...}} 或裸 ItineraryPlan。
仅动内存副本；不读不写数据库。与 fix_itinerary.py（Postgres 版）互补。
"""

from __future__ import annotations

import io
import json
import sys

sys.path.insert(0, r"D:\CHINATRIP\CHINATRIP CODES")

from app.services.itinerary.models import ItineraryPlan, VisitItem  # noqa: E402
from app.services.itinerary.rules import validate_plan  # noqa: E402
from app.services.itinerary.solver import SAME_VENUE_KM, fusion_food_nested  # noqa: E402

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

DAY_END = 23 * 60 + 59

#: 占位餐卡 id 前缀（restaurants.py 口径：legacy + CP-SAT 引擎）
PLACEHOLDER_FOOD_PREFIXES = (
    "food-dinner-ph",
    "food-lunch-ph",
    "meal-dinner-",
    "meal-lunch-",
)


def _m(t) -> int | None:
    return None if t is None else t.hour * 60 + t.minute


def _set(item: VisitItem, start: int, end: int) -> None:
    from datetime import time

    item.start_time = time(start // 60, start % 60)
    item.end_time = time(end // 60, end % 60)
    item.duration_minutes = end - start


def _is_placeholder_food(item: VisitItem) -> bool:
    return (item.category or "") == "food" and item.item_id.startswith(
        PLACEHOLDER_FOOD_PREFIXES
    )


def _nested_pair(prev: VisitItem, cur: VisitItem) -> bool:
    return fusion_food_nested(
        prev,
        cur,
        (_m(prev.start_time), _m(prev.end_time)),
        (_m(cur.start_time), _m(cur.end_time)),
    )


def _haversine_km(a, b) -> float:
    from app.services.itinerary.rules import haversine_km

    return haversine_km(a, b)


def reanchor_nested_placeholder_food(day_items: list[VisitItem]) -> int:
    """嵌套占位餐卡补锚到容纳宿主（同址可证→rule1 嵌套豁免）。返回补锚数。"""
    n = 0
    timed = sorted(
        (
            i
            for i in day_items
            if isinstance(i, VisitItem) and i.start_time and i.end_time
        ),
        key=lambda i: (i.start_time, i.end_time),
    )
    hosts = [i for i in timed if (i.category or "") != "food"]
    for it in timed:
        if not _is_placeholder_food(it) or getattr(it, "pinned", False):
            continue
        fs, fe = _m(it.start_time), _m(it.end_time)
        for host in hosts:
            if (host.category or "") == "hotel" or host.location is None:
                continue
            hs, he = _m(host.start_time), _m(host.end_time)
            if hs is None or he is None or not (hs <= fs and fe <= he):
                continue
            loc = it.location or it.anchor_location
            if loc is not None and _haversine_km(loc, host.location) <= SAME_VENUE_KM:
                break  # 已同址
            it.anchor_location = host.location
            it.anchor_from_prev = True
            n += 1
            break
    return n


def solve_day(day_items: list[VisitItem]) -> tuple[list[str], list[str]]:
    """对一天做 rule-1 最小修复。返回 (已应用修复, 未能安置告警)。"""
    fixes: list[str] = []
    unplaced: list[str] = []
    reanchor = reanchor_nested_placeholder_food(day_items)
    if reanchor:
        fixes.append(
            f"re-anchored {reanchor} nested placeholder meal card(s) to containing host"
        )

    def ordered() -> list[VisitItem]:
        return sorted(
            (
                i
                for i in day_items
                if isinstance(i, VisitItem)
                and i.start_time is not None
                and i.end_time is not None
            ),
            key=lambda i: (i.start_time, i.end_time, i.item_id),
        )

    changed = True
    guard = 0
    while changed and guard < 1000:
        changed = False
        guard += 1
        seq = ordered()
        for prev, cur in zip(seq, seq[1:]):
            ps, pe = _m(prev.start_time), _m(prev.end_time)
            cs, ce = _m(cur.start_time), _m(cur.end_time)
            if pe is None or cs is None or pe <= cs:
                continue
            if _nested_pair(prev, cur):
                continue  # 同址嵌套餐豁免
            if getattr(cur, "pinned", False):
                unplaced.append(
                    f"{cur.name}({cur.item_id}) overlaps "
                    f"{prev.name}({prev.item_id}) but is pinned"
                )
                continue
            dur = (
                (ce - cs)
                if (ce is not None and ce > cs)
                else (cur.duration_minutes or 60)
            )
            new_start = pe
            new_end = new_start + dur
            if new_end > DAY_END:
                # 挪不下：尝试把 cur 提到 prev 之前
                alt_start = ps - dur if ps is not None else None
                if alt_start is not None and alt_start >= 0:
                    _set(cur, alt_start, ps)
                    fixes.append(
                        f"moved {cur.name}({cur.item_id}) earlier to "
                        f"{alt_start // 60:02d}:{alt_start % 60:02d}"
                    )
                    changed = True
                    break
                unplaced.append(f"{cur.name}({cur.item_id}) cannot fit without overlap")
                continue
            _set(cur, new_start, new_end)
            ce_s = ce if ce is not None else cs
            old = f"{cs // 60:02d}:{cs % 60:02d}-{ce_s // 60:02d}:{ce_s % 60:02d}"
            fixes.append(
                f"moved {cur.name}({cur.item_id}) to "
                f"{new_start // 60:02d}:{new_start % 60:02d}"
                f"-{new_end // 60:02d}:{new_end % 60:02d} (was {old})"
            )
            changed = True
            break  # re-sort after each move
    return fixes, unplaced


def solve_plan(plan: ItineraryPlan) -> tuple[ItineraryPlan, list[str], list[str]]:
    plan = plan.model_copy(deep=True)
    all_fixes: list[str] = []
    all_unplaced: list[str] = []
    for day in plan.days:
        # 只动可动卡；pinned 永不移动（铁律 19）
        fixes, unplaced = solve_day(day.items)  # type: ignore[arg-type]
        all_fixes += [f"day {day.day}: {f}" for f in fixes]
        all_unplaced += [f"day {day.day}: {u}" for u in unplaced]
    return plan, all_fixes, all_unplaced


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    src = argv[1]
    out_path = argv[2] if len(argv) > 2 else None

    with open(src, encoding="utf-8") as f:
        raw = json.load(f)
    inner = raw.get("plan", raw) if isinstance(raw, dict) else raw
    plan = ItineraryPlan.model_validate(inner)

    before = validate_plan(plan, poi_hours=[])
    before_r1 = [v for v in before.violations if v.rule_id == 1]

    fixed, fixes, unplaced = solve_plan(plan)
    after = validate_plan(fixed, poi_hours=[])
    after_r1 = [v for v in after.violations if v.rule_id == 1]

    print(f"== rule-1 before: {len(before_r1)} ==")
    for v in before_r1:
        print(f"  [{v.severity}] {v.message} ids={v.item_ids} day={v.day}")
    print(f"== applied fixes: {len(fixes)} ==")
    for f in fixes:
        print(f"  {f}")
    if unplaced:
        print(f"== NOT PLACEABLE: {len(unplaced)} ==")
        for u in unplaced:
            print(f"  {u}")
    print(f"== rule-1 after: {len(after_r1)} ==")
    for v in after_r1:
        print(f"  [{v.severity}] {v.message} ids={v.item_ids} day={v.day}")
    other = [v for v in after.violations if v.rule_id != 1]
    if other:
        print(f"== other (non rule-1) violations after: {len(other)} ==")
        for v in other:
            print(f"  rule {v.rule_id} [{v.severity}] {v.message} day={v.day}")

    if out_path:
        payload = fixed.model_dump(mode="json")
        if out_path == "-":
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            print(f"wrote {out_path}")
    return 1 if after_r1 or unplaced else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
