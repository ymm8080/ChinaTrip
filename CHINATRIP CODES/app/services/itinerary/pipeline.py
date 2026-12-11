"""Itinerary mutation pipeline (design §6.0/§6.4, iron rule 0).

One pipeline for every change source — LLM rerank, manual drag, snapshot
restore, solver output. apply -> validate (hard rules) -> summarize.
Pure functions only: no I/O, no LLM, no DB; inputs are never mutated.
"""

from collections.abc import Callable
from datetime import time

from app.services.itinerary.legs import annotate_legs
from app.services.itinerary.models import (
    ChangeSummary,
    CrowdProfile,
    DiffOp,
    ItineraryPlan,
    PoiHours,
    RuleSeverity,
    RuleViolation,
    TransferItem,
    ValidationReport,
    VisitItem,
)
from app.services.itinerary.rules import (
    _minutes,
    validate_change_scope,
    validate_pinned,
    validate_plan,
)
from app.services.lang_ctx import L

_MINUTES_PER_DAY = 24 * 60


class PipelineError(ValueError):
    """非法 diff op（铁律 0 管线入口直接拒绝）。"""


def _find_item(plan: ItineraryPlan, item_id: str | None) -> VisitItem | TransferItem:
    if item_id is None:
        raise PipelineError(L("op 缺少 item_id", "op is missing item_id"))
    for d in plan.days:
        for i in d.items:
            if i.item_id == item_id:
                return i
    raise PipelineError(L(f"item 不存在: {item_id}", f"item not found: {item_id}"))


def _recompute_end_times(plan: ItineraryPlan) -> None:
    """Refill end_time wherever start_time + duration_minutes are known."""
    for d in plan.days:
        for i in d.items:
            if i.start_time is not None and i.duration_minutes is not None:
                end = (_minutes(i.start_time) + i.duration_minutes) % _MINUTES_PER_DAY
                i.end_time = time(end // 60, end % 60)


def apply_diffs(plan: ItineraryPlan, diffs: list[DiffOp]) -> ItineraryPlan:
    """Apply diff ops onto a deep copy; the input plan is never touched."""
    new_plan = plan.model_copy(deep=True)
    day_by_no = {d.day: d for d in new_plan.days}
    for op in diffs:
        if op.op == "add":
            if op.item is None:
                raise PipelineError(L("add op 缺少 item", "add op is missing item"))
            target = day_by_no.get(op.item.day)
            if target is None:
                raise PipelineError(
                    L(
                        f"add op 目标第 {op.item.day} 天不存在",
                        f"add op target day {op.item.day} does not exist",
                    )
                )
            target.items.append(op.item.model_copy(deep=True))
        elif op.op == "remove":
            item = _find_item(new_plan, op.item_id)
            day_by_no[item.day].items.remove(item)
            # R93 级联（2026-12-04 圆明园重复腿案）：站点被移除时，它的去程/
            # 回城/打车接驳渲染卡（access-out-<id> / access-return-<id> /
            # taxi-board-<id>）必须随卡带走——否则留下幽灵班车卡（1520 会话
            # 实录：八达岭已删、Day1 仍挂 09:00「去程·前门发车中心→班车约
            # 110 分」），腿链跨幽灵卡重算 → 同一段回程打车三处显示、交通
            # 时长重复计入。
            _drop_dependent_render_cards(new_plan, op.item_id)
        elif op.op == "move":
            if op.new_day is None:
                raise PipelineError(
                    L("move op 缺少 new_day", "move op is missing new_day")
                )
            item = _find_item(new_plan, op.item_id)
            target = day_by_no.get(op.new_day)
            if target is None:
                raise PipelineError(
                    L(
                        f"move op 目标第 {op.new_day} 天不存在",
                        f"move op target day {op.new_day} does not exist",
                    )
                )
            if op.new_start_time is not None:
                item.start_time = op.new_start_time
            if op.new_day != item.day:
                day_by_no[item.day].items.remove(item)
                item.day = op.new_day
                target.items.append(item)
        elif op.op == "retime":
            if op.new_start_time is None:
                raise PipelineError(
                    L(
                        "retime op 缺少 new_start_time",
                        "retime op is missing new_start_time",
                    )
                )
            item = _find_item(new_plan, op.item_id)
            item.start_time = op.new_start_time
        else:  # pragma: no cover - DiffOp literal makes this unreachable
            raise PipelineError(L(f"未知 op: {op.op}", f"unknown op: {op.op}"))
    _recompute_end_times(new_plan)
    return new_plan


_RENDER_CARD_PREFIXES = ("access-out-", "access-return-", "taxi-board-")


def _render_card_owner_id(item_id: str | None) -> str | None:
    """'access-out-v1' / 'access-return-v1' / 'taxi-board-v1' → 'v1'。"""
    iid = str(item_id or "")
    for prefix in _RENDER_CARD_PREFIXES:
        if iid.startswith(prefix) and len(iid) > len(prefix):
            return iid[len(prefix) :]
    return None


def _drop_dependent_render_cards(plan: ItineraryPlan, owner_id: str | None) -> int:
    """站点 remove 的级联：删掉挂在该站点 id 上的接驳渲染卡。"""
    if not owner_id:
        return 0
    tails = {
        f"access-out-{owner_id}",
        f"access-return-{owner_id}",
        f"taxi-board-{owner_id}",
    }
    dropped = 0
    for day in plan.days:
        keep = [i for i in day.items if str(i.item_id or "") not in tails]
        dropped += len(day.items) - len(keep)
        day.items = keep
    return dropped


def drop_orphan_render_cards(plan: ItineraryPlan) -> int:
    """R93 孤儿接驳卡终闸（2026-12-04 圆明园重复腿案）：access-out- /
    access-return- / taxi-board- 卡的宿主站点已不在盘面（任何一天）即整卡
    移除。覆盖两类来源：①升级前旧 remove 链留下的幽灵卡（1520 会话实录：
    八达岭已删、Day1 仍挂 09:00 去程班车 110 分）；②任何旁路删除。幂等，
    只清渲染件不动真站点；返回移除张数。"""
    if plan is None:
        return 0
    # 宿主站点所在的天。接驳/打车卡必须与自己宿主同天（2026-12-05
    # it-665d00e2bea1 实录：上海 Day7 的 access-out-v7 被挪到北京 Day3，
    # 卡名写着前门发车中心却挂在「第3天·北京」——旧闸只看宿主是否还在
    # 盘面（在），看不见跨天漂移）。渲染件按天归属，跨天即孤儿。
    site_day = {
        i.item_id: d.day
        for d in plan.days
        for i in d.items
        if i.item_id and _render_card_owner_id(i.item_id) is None
    }
    dropped = 0
    for day in plan.days:
        keep = []
        for i in day.items:
            owner = _render_card_owner_id(i.item_id)
            if owner is not None and (
                owner not in site_day or site_day[owner] != day.day
            ):
                dropped += 1
                continue
            keep.append(i)
        day.items = keep
    return dropped


def _day_city_label(day) -> str:
    """Day 的实际活动城市：非渲染卡、非晨卡条目的多数城；空日回落 base_city。

    渲染卡（access-out-/access-return-/taxi-board-）本身是派生件，不能参与
    投票——恰恰是它们可能带着错的城标。
    """
    counts: dict[str, int] = {}
    for item in getattr(day, "items", None) or []:
        iid = str(getattr(item, "item_id", "") or "")
        if _render_card_owner_id(iid) is not None:
            continue
        if iid.startswith("hotel-morning-"):
            continue
        city = str(getattr(item, "city", "") or "").strip()
        if city:
            counts[city] = counts.get(city, 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: (kv[1], kv[0]))[0]
    return str(getattr(day, "base_city", "") or "").strip()


def align_render_card_cities(plan: ItineraryPlan) -> int:
    """接驳渲染卡的城标对齐当天实际城市（2026-12-05 it-35388ff7afd7）。

    症状：9 天 [北京, 西安, 上海] 行程 Day 3 的「去程/回城」班车卡城标是
    上海——H5 天头按「当天首张非晨卡的城市」出「第 3 天 · 上海」，用户看到
    北京行程被标成上海（day 3 上海 / day 4 西安 / day 7 上海）。根因是
    materialize._base_city 的朴素日-城索引（已改走 city_day_windows）；已
    入库的旧盘在这里读时自愈。

    只改 access-out-/access-return-/taxi-board- 卡的 city，不动站点/时刻；
    幂等，返回改动的卡数。
    """
    if plan is None:
        return 0
    changed = 0
    for day in plan.days:
        label = _day_city_label(day)
        if not label:
            continue
        for item in day.items:
            if _render_card_owner_id(item.item_id) is None:
                continue
            if str(getattr(item, "city", "") or "").strip() != label:
                item.city = label
                changed += 1
    return changed


def _item_name(item: VisitItem | TransferItem) -> str:
    if isinstance(item, VisitItem):
        return item.name
    return f"{item.from_city}→{item.to_city}"


def summarize_changes(
    diffs: list[DiffOp], *, plan: ItineraryPlan | None = None
) -> ChangeSummary:
    """Iron rule 19 output: one human-readable line per diff + affected count."""
    names: dict[str, str] = {}
    days: dict[str, int] = {}
    if plan is not None:
        for d in plan.days:
            for i in d.items:
                names[i.item_id] = _item_name(i)
                days[i.item_id] = i.day
    lines: list[str] = []
    seen: set[str] = set()
    for op in diffs:
        oid = op.item_id or (op.item.item_id if op.item is not None else None)
        if oid is not None:
            seen.add(oid)
        if op.op == "add" and op.item is not None:
            lines.append(
                L(
                    f"第{op.item.day}天 新增 {_item_name(op.item)}",
                    f"Day {op.item.day}: added {_item_name(op.item)}",
                )
            )
        elif op.op == "remove":
            day_part = f"第{days[oid]}天 " if oid in days else ""
            en_day_part = f"Day {days[oid]}: " if oid in days else ""
            lines.append(
                L(
                    f"{day_part}移除 {names.get(oid, oid)}",
                    f"{en_day_part}removed {names.get(oid, oid)}",
                )
            )
        elif op.op == "move":
            tm = (
                f" 到 {op.new_start_time.strftime('%H:%M')}"
                if op.new_start_time is not None
                else ""
            )
            tm_en = (
                f" to {op.new_start_time.strftime('%H:%M')}"
                if op.new_start_time is not None
                else ""
            )
            lines.append(
                L(
                    f"第{op.new_day}天 移动 {names.get(oid, oid)}{tm}",
                    f"Day {op.new_day}: moved {names.get(oid, oid)}{tm_en}",
                )
            )
        elif op.op == "retime":
            day_part = f"第{days[oid]}天 " if oid in days else ""
            en_day_part = f"Day {days[oid]}: " if oid in days else ""
            tm = (
                op.new_start_time.strftime("%H:%M")
                if op.new_start_time is not None
                else L("未指定", "unspecified")
            )
            lines.append(
                L(
                    f"{day_part}调整 {names.get(oid, oid)} 时间到 {tm}",
                    f"{en_day_part}adjusted {names.get(oid, oid)} time to {tm}",
                )
            )
    return ChangeSummary(change_summary=lines, affected_items_count=len(seen))


def mutate(
    plan: ItineraryPlan,
    diffs: list[DiffOp],
    *,
    poi_hours: list[PoiHours],
    crowd_profile: CrowdProfile = CrowdProfile.normal,
    from_day: int | None = None,
    old_plan: ItineraryPlan | None = None,
    post_apply: Callable[[ItineraryPlan], None] | None = None,
) -> tuple[ItineraryPlan, ValidationReport, ChangeSummary]:
    """Iron rule 0 one-shot pipeline: apply -> hard-validate -> summarize.

    When ``old_plan`` is given, scope (rule 10, needs ``from_day``) and pinned
    (rule 19) checks are stacked on top of the static plan validation.
    ``post_apply`` runs on the deep-copied candidate right after diffs are
    applied and before validation (agent edit path uses it to reanchor the
    nightly hotel card onto the day's new tail).
    """
    new_plan = apply_diffs(plan, diffs)
    if post_apply is not None:
        post_apply(new_plan)
    report = validate_plan(new_plan, poi_hours=poi_hours, crowd_profile=crowd_profile)
    extra = []
    if old_plan is not None and from_day is not None:
        extra += validate_change_scope(old_plan, new_plan, from_day=from_day).violations
    if old_plan is not None:
        extra += validate_pinned(old_plan, new_plan).violations
    if extra:
        combined = list(report.violations) + extra
        has_error = any(v.severity == RuleSeverity.error for v in combined)
        report = ValidationReport(ok=not has_error, violations=combined)
    # GAP-2 升级通道（2026-11-10 P4 摸底）：钉住的点闭馆/超时=铁律 2 与
    # 铁律 19 死锁（自动替换被 pin 拒死）——引擎拒绝是对的，但必须把
    # 「解钉后可自动修订」告知用户（warning 不污染 ok 口径）。
    _pinned_closed = [
        v
        for v in report.violations
        if v.rule_id == 2
        and v.severity == RuleSeverity.error
        and any(
            isinstance(i, VisitItem) and i.pinned and i.item_id in v.item_ids
            for d in new_plan.days
            for i in d.items
        )
    ]
    if _pinned_closed:
        _names = "、".join(
            i.name
            for d in new_plan.days
            for i in d.items
            if isinstance(i, VisitItem)
            and i.pinned
            and {i.item_id} & {iid for v in _pinned_closed for iid in v.item_ids}
        )
        report.violations.append(
            RuleViolation(
                rule_id=19,
                severity=RuleSeverity.warning,
                message=L(
                    f"「{_names}」超出营业时间/临时闭馆，但因被钉住无法自动"
                    "移除或替换——在行程卡上解钉后即可自动修订",
                    f'"{_names}" is outside opening hours / temporarily '
                    "closed, but it is pinned so it cannot be auto-removed "
                    "or swapped — unpin it on the itinerary card to allow "
                    "automatic repair",
                ),
            )
        )
    annotate_legs(new_plan)
    summary = summarize_changes(diffs, plan=old_plan or new_plan)
    return new_plan, report, summary
