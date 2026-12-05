"""CP-SAT 城际腿真实班次回填（R13q / gap #2 挂账项）。

R13o 起引擎装配在转场日日始插结构 TransferItem（方式/占位时刻，
train_no/flight_no 恒空）；用户可经 `/plan/{sid}/transfers/{id}/number`
手工回填。本模块在**引擎服务成功之后**用注入的 train/flight service
按 (from_city, to_city, 乘车日) 自动选当日最优班次回填真实号码与时刻，
复用 legacy 同一 pick_best_* 口径（火车 08:00 发车地板、有窗取窗内最早）。

设计约束：
- async（service.search 是 async），由 api 缝在 to_thread 之后 await，
  绝不把 IO 塞进 sync 的 solve/assemble 线程；
- 只填**引擎自己造的结构卡**（无号码 + xfer- item_id）——用户经
  intake/手工端点填的班次（有号码）一律不动，用户权威优先；
- 回填后走 `_reconcile_transfer_days` + `_fallback_sequence_times` +
  `annotate_legs`（legacy `_apply_transfer_schedule` 同款尾），保证腿时刻
  变化不带歪当天排期；失败降级为原结构卡 + 披露，绝不静默造号。
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import logging
import os
import re
from time import monotonic
from typing import Any, Optional

#: 生成期城际班次回填的墙钟预算（2026-12-05 用户令「生成超 2 分钟」）。
#: 逐腿查时刻表（12306 冷缓存 5s+/源、多源链）串行会把生成尾段拖长；
#: 预算内能填几条填几条，其余保留占位卡并披露，稍后刷新自动补齐。
LEG_NUMBERS_BUDGET_SECONDS = 8.0


def leg_numbers_budget_seconds() -> float:
    """回填预算（秒）：环境变量优先，非法值回落默认值。"""
    raw = os.environ.get("PLAN_LEG_NUMBERS_BUDGET_SECONDS")
    if raw is None or str(raw).strip() == "":
        return LEG_NUMBERS_BUDGET_SECONDS
    try:
        return max(0.0, float(raw))
    except ValueError:
        return LEG_NUMBERS_BUDGET_SECONDS


logger = logging.getLogger(__name__)

# 「第3天 北京→成都 自动选定flight MU1001（按当日时刻表）」——本模块自己
# 生成的披露行。重解/重填后旧行会与新班次并存（卡面已经换号、披露还写着
# 上一个号），所以要能认出来并撤掉。
_AUTO_NOTE_RE = re.compile(r"^第(\d+)天 (.+?)→(.+?) 自动选定\w+ (\S+)（按当日时刻表）$")


def _drop_superseded_auto_notes(plan, decided: set, extra=None) -> int:
    """撤掉本次「已重新定班」的腿在旧轮次留下的「自动选定」披露行（R86c）。

    只认自己生成的那一种行（正则全匹配 + (天, 出发城, 到达城) 命中本次重新
    定过的腿）——不做模糊匹配、不碰用户语境的既有披露。

    `decided` 含两类腿：①本次回填成功的（随后会追加新行，旧行由新行唯一
    代表）；②窗口内**确实无班**、按既有口径保留占位卡的（此刻旧行是假声称，
    卡面没有号、披露却写着上一轮选定的班次——正是用户报的「各说各话」）。
    查询异常（时刻表挂了）不计入 decided：那是没结论，不能拿它删披露。

    `extra` 是调用方真正 append 的那张表：会话级 assumptions 与
    plan.assumptions 是两张表（2026-12-04 实测：只清 plan 那张，卡面换了号、
    会话级旧行仍留在下发报文里）。返回撤掉的行数。
    """
    owners = []
    for cand in (getattr(plan, "assumptions", None), extra):
        if cand and all(cand is not seen for seen in owners):
            owners.append(cand)
    if not owners or not decided:
        return 0
    dropped = 0
    for notes in owners:
        kept: list[Any] = []
        for note in notes:
            m = _AUTO_NOTE_RE.match(str(note))
            if m:
                key = (int(m.group(1)), m.group(2), m.group(3))
                if key in decided:
                    dropped += 1
                    continue
            kept.append(note)
        if len(kept) != len(notes):
            notes[:] = kept
    return dropped


def _leg_date_iso(start_date: Optional[str], day: int) -> str:
    if not start_date:
        return ""
    try:
        base = _dt.date.fromisoformat(str(start_date)[:10])
    except ValueError:
        return ""
    return (base + _dt.timedelta(days=max(day, 1) - 1)).isoformat()


async def fill_structural_leg_numbers(
    plan,
    *,
    start_date: Optional[str],
    trains=None,
    flights=None,
    assumptions=None,
    deadline: Optional[float] = None,
) -> list[str]:
    """回填引擎结构腿的真实班次；返回用户可见披露列表（空=无变更）。

    纯 IO + 确定性回填，LLM 零参与；任一腿查询失败只跳过该腿（保留
    占位卡，不编造号码），其余腿照常回填。

    2026-12-05（用户令「生成超 2 分钟」）：串行逐腿查时刻表在 12306
    超时/冷缓存下会把生成尾段拖到几十秒。显式 ``deadline`` 时逐腿受
    墙钟约束——到点即停，剩余结构卡保留占位并披露，绝不静默。
    """
    from app.services.agent.plan import (
        _fallback_sequence_times,
        _normalize_city,
        _reconcile_transfer_days,
    )
    from app.services.flights import pick_best_flight
    from app.services.itinerary.legs import annotate_legs
    from app.services.itinerary.models import TransferItem, VisitItem
    from app.services.trains import pick_best_train

    if plan is None or (trains is None and flights is None):
        return []

    structural: list[tuple[Any, Any]] = []
    for dp in getattr(plan, "days", ()):
        for item in dp.items:
            if not isinstance(item, TransferItem):
                continue
            if item.train_no or item.flight_no:
                continue  # 用户权威（intake/手工端点）——引擎不覆盖
            if not str(item.item_id or "").startswith("xfer"):
                continue  # 只动引擎自造的结构卡
            structural.append((dp, item))

    if not structural:
        return []

    async def _bounded(awaitable):
        """预算内等待一次查询；到点取消并抛 TimeoutError。"""
        if deadline is None:
            return await awaitable
        rem = max(0.0, deadline - monotonic())
        return await asyncio.wait_for(awaitable, timeout=rem)

    changed: list[str] = []
    decided: set[tuple] = set()
    skipped = 0
    for leg_index, (dp, item) in enumerate(structural):
        if deadline is not None and monotonic() >= deadline:
            skipped = len(structural) - leg_index
            break
        iso = _leg_date_iso(start_date, dp.day)
        if not iso:
            continue
        key = (dp.day, item.from_city, item.to_city)
        try:
            # R84b（2026-12-04）：选班尊重腿自身窗口——装配层（R84）
            # 给腿的占位时刻就是窗口语义（上午腿 <12:00，R76 仅出发城
            # 有内容日 / 闭合返程腿 = 17:00 傍晚窗）；此前无窗挑全天最早
            # 班并无条件盖时刻，把 17:00 午后窗腿掰回 08:00 早班，窗口
            # 语义在班次回填层丢失。窗内无班诚实保留占位卡（pick_best_*
            # 窗外班返回 None 的既有口径）。闭合返程腿（落在末日后、回
            # 出发城）与宿主日不一致的腿只填班次号、不盖时刻——它们的
            # 时刻属于 dp.day 那一天，盖到 dp.day 会把卡片串天。
            origin_city = (getattr(plan, "cities", None) or [""])[0]
            leg_start = item.start_time
            if item.mode == "train" and trains is not None:
                window = None
                if leg_start is not None:
                    window = (
                        (_dt.time(8, 0), _dt.time(12, 0))
                        if leg_start < _dt.time(12, 0)
                        else (_dt.time(12, 0), _dt.time(21, 0))
                    )
                opt = await _bounded(
                    pick_best_train(
                        trains,
                        item.from_city,
                        item.to_city,
                        iso,
                        preferred_window=window,
                    )
                )
                if opt is None:
                    decided.add(key)  # 窗内确实无班：占位卡即结论
                    continue
                item.train_no = opt.train_no
                item.flight_no = None
                if item.day == dp.day:
                    item.start_time = opt.dep_time
                    item.end_time = opt.arr_time
                    item.duration_minutes = opt.duration_minutes
            elif item.mode == "flight" and flights is not None:
                if leg_start is None:
                    opt = await _bounded(
                        pick_best_flight(flights, item.from_city, item.to_city, iso)
                    )
                elif leg_start < _dt.time(12, 0):
                    opt = await _bounded(
                        pick_best_flight(
                            flights,
                            item.from_city,
                            item.to_city,
                            iso,
                            preferred_window=(_dt.time(8, 0), _dt.time(12, 0)),
                        )
                    )
                else:
                    # 傍晚窗（与读闸 _heal_intercity_evening_stubs 同口径）
                    opt = await _bounded(
                        pick_best_flight(
                            flights,
                            item.from_city,
                            item.to_city,
                            iso,
                            preferred_window=(_dt.time(12, 0), _dt.time(21, 0)),
                        )
                    )
                if opt is None:
                    decided.add(key)  # 窗内确实无班：占位卡即结论
                    continue
                item.flight_no = opt.flight_no
                item.train_no = None
                is_closing_return = (
                    item.day > max(d.day for d in plan.days)
                    and origin_city
                    and _normalize_city(item.to_city) == _normalize_city(origin_city)
                )
                if not is_closing_return and item.day == dp.day:
                    item.start_time = opt.dep_time
                    item.end_time = opt.arr_time
                    item.duration_minutes = opt.duration_minutes
            else:
                continue
            no = item.train_no or item.flight_no
            if no:
                decided.add(key)
            changed.append(
                f"第{dp.day}天 {item.from_city}→{item.to_city} "
                f"自动选定{item.mode} {no}（按当日时刻表）"
            )
        except asyncio.TimeoutError:
            # 预算到点：本腿与其后所有腿保留占位卡，披露后稍后刷新补齐。
            skipped = len(structural) - leg_index
            break
        except Exception:
            logger.warning(
                "leg_numbers: %s→%s day %d lookup failed; keeping structural card",
                item.from_city,
                item.to_city,
                dp.day,
            )

    # R86c（2026-12-04）：卡面换了号（或确认窗内无班只剩占位），披露却还
    # 留着上一轮「自动选定 X」——编辑重解/读闸自愈都是「重新定班」，旧行
    # 必然作废。撤掉本次定过班的腿的旧行：填上的由新追加行唯一代表；窗内
    # 无班的直接撤（卡面没有号，披露不该还声称选定过），避免「3 旧 + 3 新」
    # 各说各话。这一步必须在 `if not changed` 之前——只有撤行、没有填号
    # 的那一类（占位卡）否则永远轮不到。
    _dropped = _drop_superseded_auto_notes(plan, decided, extra=assumptions)
    if _dropped:
        logger.info("leg_numbers: dropped %d superseded auto note(s)", _dropped)

    skipped_notes: list[str] = []
    if skipped:
        logger.warning(
            "leg_numbers: budget hit, %d structural leg(s) left as placeholder",
            skipped,
        )
        skipped_notes.append(
            f"本次为控制等待时长，{skipped} 条城际班次未回填"
            "（保留占位卡，稍后刷新自动补齐）"
        )

    if not changed:
        return skipped_notes

    # legacy `_apply_transfer_schedule` 同款尾（不查库、不 LLM）——
    # 时刻变化后清时重排受影响天、保 pinned、重标腿。必去卡按铁律
    # 「必须去不可被自动删」传 protect，绝不让班次回填反噬覆盖度。
    protected = frozenset(
        str(v.name)
        for dp in getattr(plan, "days", ())
        for v in dp.items
        if isinstance(v, VisitItem) and bool(getattr(v, "must", False))
    )
    notes = _reconcile_transfer_days(plan, protect=protected, user_edit=False)
    _fallback_sequence_times(plan, keep_list_order=False)
    # R87：真实班次盖过腿时刻后按装配口径重收口——腿窗内卡（含钉卡）
    # 落地重排 + 铁律 7 间隔顺延（与 assemble 同一对函数，幂等）；
    # 此前回填只 reconcile 离城侧，到达侧窗内卡/贴排原样交付。
    from .assembly.materialize import enforce_travel_gaps, push_after_intercity

    plan = push_after_intercity(plan)
    gap_notes = enforce_travel_gaps(plan)
    if gap_notes:
        plan.assumptions = list(getattr(plan, "assumptions", []) or []) + gap_notes
    annotate_legs(plan)
    return changed + list(notes or []) + skipped_notes


async def enrich_measured_legs_if_enabled(agent, plan) -> None:
    """生成期实测腿回填（R13q 挂账「配额/时延决策」的可选落在）。

    默认关（config.plan_measured_legs_at_generation_enabled=False）——
    legacy 在生成期跑 `_enrich_parallel`（12-30s 冷启），CP-SAT 缝此前
    不跑、读侧 GET 的 `refresh_legs` 兜。开=生成期跑同一有界回填
    （LEG_ENRICH_MAX_PAIRS=24 / AMAP_CONCURRENCY=6，全用 legacy 常量），
    缓存同时暖好，读侧命中零重复外呼。失败静默保留直线估算。
    """
    from app.config import get_settings

    if not get_settings().plan_measured_legs_at_generation_enabled:
        return
    if agent is None or getattr(agent, "_amap", None) is None:
        return
    from app.services.agent.plan import LEG_ENRICH_MAX_PAIRS

    if LEG_ENRICH_MAX_PAIRS <= 0:
        return  # 显式 0 = 关闭配额（运维旋钮），零网络
    await agent._enrich_legs(plan)
