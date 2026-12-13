"""2026-11-17 incident hotfix (session 24379abd, Beijing 2-day, 5 musts).

Three symptoms, three passes — all pure functions on ItineraryPlan, wired
into the api read gate (inside _audit_must_coverage) so both fresh
generations and old sessions self-heal on GET:

1. evict_fillers_when_must_unseated  (B-02): while a requested must is
   untimed/unplaced, unrequested fillers on its day yield (user rule:
   必去优先于未请求点).
2. evict_pre_remote_fillers  (B-03a): on a remote day nothing unrequested
   may sit before the remote visit — 天安门 → direct departure is the only
   legal shape (E-1).
3. retime_remote_day_from_access  (B-03b/c, conservative): remote-day card
   times are corrected only when inconsistent with the shuttle timetable;
   a user-chosen departure (access_chosen_depart) and already-consistent
   times are never overridden. Card ≡ leg by construction; the lunch
   placeholder anchors at the remote site (先午餐后游览).

Untimed must cards themselves are demoted by request_coverage.
demote_untimed_musts (B-01): a must either has concrete times or lands in
unplaced with a disclosure — a timeless grey card is not a state.

2026-11-17 慕田峪复验补刀：热修挪盘后腿字段要跟着重算——annotate 只在
生成期跑过，读闸撤掉的前补点会把旧腿留在卡上、去程接驳链无卡可挂
（api/plan.py 读闸在本模块任一 pass 有产出时重跑 annotate_legs）。
"""

from __future__ import annotations

from datetime import time as _time
from typing import TYPE_CHECKING, Optional

from .models import (
    DayPlan,
    TransferItem,
    UnplacedCandidate,
    VisitItem,
    day_time_sorter,
)

if TYPE_CHECKING:  # pragma: no cover
    from .models import ItineraryPlan

DEFAULT_GATEWAY_TAXI_MINUTES = 15
REMOTE_VISIT_END_LIMIT = 18 * 60 + 30  # don't retime into the evening band

# 名录本体线（2026-11-22 用户令「兵马俑 PRIORITY 最高，再怎么删也不会删
# 它」）：site_rank ≤ 10 = UNESCO 世界遗产本体（0：兵马俑/故宫/颐和园）
# 与 curated/国际精选（10：陕历博/华清宫）。让位/清场通道一律不许把它们
# 当凑数填充撤掉——撤掉「用户为什么来这座城」不是让位，是删行程。
# 品类闸：只护真实观光件；茶馆/演出/街区这类体验件（老舍茶馆 tea_experience
# 也是 curated、秩 10）仍按填充处理，否则远郊日清场会被它们卡住。
LANDMARK_SITE_RANK = 10
LANDMARK_SIGHT_CATS = frozenset(
    {
        "attraction",
        "museum",
        "historic",
        "park",
        "temple",
        "nature",
        "scenic",
        "sight",
        "garden",
        "monument",
        "landmark",
    }
)


def _is_landmark(item) -> bool:
    """名录本体档卡（UNESCO 本体/curated 精选的真实观光件）= 不可当填充让位。"""
    if not isinstance(item, VisitItem):
        return False
    cat = str(item.category or "").strip().lower()
    if cat in ("food", "hotel") or (cat and cat not in LANDMARK_SIGHT_CATS):
        return False
    rank = getattr(item, "site_rank", None)
    if rank is None:
        return False  # 无名录秩（占位/老数据/合成卡）不在此列
    try:
        return int(rank) <= LANDMARK_SITE_RANK
    except (TypeError, ValueError):
        return False


def _n(lang: str, zh: str, en: str) -> str:
    return en if (lang or "zh") == "en" else zh


def _mins(t: Optional[_time]) -> Optional[int]:
    if t is None:
        return None
    return t.hour * 60 + t.minute


def _hm(minutes: int) -> str:
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _hhmm_to_min(text: str) -> int:
    hh, mm = str(text).split(":")
    return int(hh) * 60 + int(mm)


def _is_filler(item) -> bool:
    """Unrequested fill only: engine-added, not user-owned. User items are
    pinned / must / soft_pin / created / curated; food & hotel are skeleton.

    名录本体（site_rank ≤ 10，兵马俑/故宫级）也不算填充（2026-11-22 用户令
    「兵马俑 PRIORITY 最高，再怎么删也不会删它」）——让位是凑数件的义务，
    不是本体的义务。"""
    return (
        isinstance(item, VisitItem)
        # R12 交通桥卡（leg-bridge-*）是渲染件不是填充活动——绝不当
        # filler 撤（远郊日清场/必去让位两 pass 都不动它）。
        # R19: render segments are not fill activities -- gap
        # bridges (leg-bridge-), engine outbound shuttle cards
        # (access-out-), return cards (access-return-*, incl.
        # meal-bound), taxi cards (taxi-board-). Evicting them
        # strands the access chain (live 07:30 pick: the return
        # card was evicted as a pre-remote filler).
        and not str(getattr(item, "item_id", "") or "").startswith(
            ("leg-bridge-", "access-out-", "access-return-", "taxi-board-")
        )
        and (item.category or "") not in ("food", "hotel")
        and not item.pinned
        and not getattr(item, "must", False)
        and not getattr(item, "soft_pin", False)
        and not getattr(item, "created", False)
        and not getattr(item, "curated", False)
        and not _is_landmark(item)
    )


def _is_remote(item) -> bool:
    if not isinstance(item, VisitItem):
        return False
    # 餐/酒店骨架卡不算远郊点：它们会携带相邻接驳腿的字段（如午饭挂出
    # 班腿、晚饭挂回城腿），误判会把餐卡当远郊点重排（24379abd 复验
    # 发现的噪音源）。
    if (item.category or "") in ("food", "hotel"):
        return False
    if getattr(item, "remote", False):
        return True
    if getattr(item, "access_mode", None):
        return True
    return getattr(item, "access_ride_minutes", None) is not None


def _untimed_musts(plan: "ItineraryPlan") -> list[VisitItem]:
    """无时刻必去卡（must 标记）——用户手钉卡（铁律 19）不算：钉住是
    用户自己的安排，不得因它触发让位/降级（test_untimed_response_strip
    出站口径：钉住卡保留在行程里）。"""
    return [
        v
        for d in plan.days
        for v in d.items
        if isinstance(v, VisitItem)
        and v.start_time is None
        and getattr(v, "must", False)
        and (v.category or "") not in ("food", "hotel")
    ]


def evict_fillers_when_must_unseated(
    plan: "ItineraryPlan",
    *,
    must_names: list[str] | None = None,
    lang: str = "zh",
    evicted: list[tuple[int, int, object]] | None = None,
) -> list[str]:
    """B-02: unrequested fillers yield on days where a requested must is
    unseated (untimed card in days, or in unplaced with a day hint).

    2026-11-22 上海→西安→北京案：让位必须能反悔——`evicted` 传入列表时把
    (天号, 原序号, 卡) 记下来，调用方在「让位没换来必去落座」时用
    restore_evicted_fillers 原样放回，不许撤完就空转（D2 只剩华清宫、
    兵马俑/秦俑情被当凑数件撤掉、下午空 5 小时就是这条路）。"""
    notes: list[str] = []
    unseated_days: set[int] = set()
    for v in _untimed_musts(plan):
        unseated_days.add(v.day)
    names = {str(n or "").strip() for n in (must_names or [])}
    # R12-E：引擎卡不带 must 标记——无时刻卡名字命中必去名册同判
    # （入场闸剥掉的必去也要让填充让位，live 实锤天坛/景山案）。
    for day in plan.days:
        for v in day.items:
            if (
                isinstance(v, VisitItem)
                and v.start_time is None
                and str(v.name or "").strip() in names
            ):
                unseated_days.add(day.day)
    for u in plan.unplaced or []:
        if names and str(u.name or "").strip() in names and u.day_hint:
            unseated_days.add(u.day_hint)
    if not unseated_days:
        return notes
    for day in plan.days:
        if day.day not in unseated_days:
            continue
        for item in list(day.items):
            if not _is_filler(item):
                continue
            # R12-F 补刀（test_audit_gate_sets_unarranged_musts 实证）：引擎
            # 卡不带 must 标，触发面靠名册命中补——同一批卡在让位循环里也
            # 会被 _is_filler 误判成填充，必去本体自己把自己撤了。点名必去
            # 永远不是 filler：让位是未请求填充的义务。
            if str(item.name or "").strip() in names:
                continue
            idx = day.items.index(item)
            day.items.remove(item)
            if evicted is not None:
                evicted.append((day.day, idx, item))
            notes.append(
                _n(
                    lang,
                    f"必去优先：第{day.day}天有必去未排上，「{item.name}」"
                    "已让位移出——必去排上或另行指定后再补",
                    f"Day {day.day}: must-visit first — filler "
                    f"'{item.name}' gave way while a requested must "
                    "is unseated",
                )
            )
    return notes


def restore_evicted_fillers(
    plan: "ItineraryPlan",
    evicted: list[tuple[int, int, object]],
    *,
    lang: str = "zh",
    restored_out: list | None = None,
) -> list[str]:
    """让位没换来必去落座 → 把撤掉的件按原位置放回（幂等）。

    「先撤后补」只有在补上了才算让位；补不上还把用户的看点撤走，就是净损失
    （2026-11-22 用户令：兵马俑 PRIORITY 最高，宁可必去落想去，也不许拿本
    体/看点填坑）。已被别处放回（同 item_id 在场）的跳过；同时受远郊日清场
    口径（_pre_remote_violation）约束——放回不等于破例。
    """
    notes: list[str] = []
    for day_no, idx, item in evicted:
        day = next((d for d in plan.days if d.day == day_no), None)
        if day is None:
            continue
        if any(
            getattr(it, "item_id", None) == getattr(item, "item_id", None)
            for it in day.items
        ):
            continue
        if _pre_remote_violation(day, item):
            continue
        pos = max(0, min(int(idx), len(day.items)))
        day.items.insert(pos, item)
        if restored_out is not None:
            restored_out.append(item)
        notes.append(
            _n(
                lang,
                f"第{day_no}天「{getattr(item, 'name', '')}」让位后必去仍未"
                "排上，已放回原时段",
                f"Day {day_no}: '{getattr(item, 'name', '')}' restored — the "
                "must it yielded for could not be seated",
            )
        )
    return notes


def _pre_remote_violation(day: DayPlan, item) -> bool:
    """填充件是否排在当天远郊点之前（远郊日「晨锚后直接出发」口径）。

    唯一定义点：evict_pre_remote_fillers 撤件与 restore_evicted_fillers 放回
    共用——放回不许把「远郊点之前的凑数件」再塞回来。
    """
    if not _is_filler(item):
        return False
    remote = [v for v in day.items if _is_remote(v) and v.start_time is not None]
    if not remote:
        return False
    first_start = min(_mins(v.start_time) for v in remote)
    item_end = _mins(item.end_time) or _mins(item.start_time) or 0
    return item_end <= first_start


def evict_pre_remote_fillers(plan: "ItineraryPlan", *, lang: str = "zh") -> list[str]:
    """B-03a: on a remote day, no unrequested item may precede the remote
    visit (its outbound access leg). 天安门 → direct departure (E-1).

    判定与放回通道共用 _pre_remote_violation（唯一定义点）。"""
    notes: list[str] = []
    for day in plan.days:
        for item in list(day.items):
            if not _pre_remote_violation(day, item):
                continue
            day.items.remove(item)
            notes.append(
                _n(
                    lang,
                    f"第{day.day}天远郊出发优先：「{item.name}」在远郊点之前"
                    "已移出——晨锚后直接出发去远郊",
                    f"Day {day.day}: remote departure first — "
                    f"'{item.name}' removed from before the remote visit",
                )
            )
    return notes


def _gateway_taxi_minutes(day: DayPlan, visit_idx: int) -> int:
    """Taxi to the boarding gateway: prefer the outbound access detail
    attached to the item right before the remote visit; else default."""
    for back in range(visit_idx - 1, -1, -1):
        prev = day.items[back]
        detail = getattr(prev, "next_leg_detail", None)
        if isinstance(detail, dict) and detail.get("mode") == "access":
            taxi = detail.get("taxi_minutes")
            if isinstance(taxi, int) and taxi >= 0:
                return taxi
        if isinstance(prev, VisitItem) and (prev.category or "") not in (
            "food",
            "hotel",
        ):
            break
    return DEFAULT_GATEWAY_TAXI_MINUTES


def retime_remote_day_from_access(
    plan: "ItineraryPlan", *, lang: str = "zh"
) -> list[str]:
    """B-03b/c（保守版）：远郊日时刻只在「不一致」时纠正，绝不重选班次。

    合法形态 = 班次表推出的到站 +（先午餐时长的）午饭；判定顺序：
    ①用户点名班次（access_chosen_depart）→ 以它为准；
    ②当前游览开始时刻已与某班次一致 → 只对齐午饭（时刻/锚点）；
    ③都不一致（事故形态：午饭锚在城里、卡时刻=午饭结束零车程）→
      从前站结束+打车推最早可乘班次重排，卡时刻=班次时刻（卡≡腿）。
    骑窗/游后午饭是合法形态不搬（b909d60 拍板口径）；幂等。
    """
    notes: list[str] = []
    for day in plan.days:
        for idx, visit in enumerate(day.items):
            if not _is_remote(visit) or visit.start_time is None:
                continue
            # R19: access-chain render cards are legs, not visits;
            # the card-time==bus-time semantics below belongs to
            # the scenic card only.
            if str(getattr(visit, "item_id", "") or "").startswith(
                ("leg-bridge-", "access-out-", "access-return-", "taxi-board-")
            ):
                continue
            deps = [
                _hhmm_to_min(d)
                for d in (getattr(visit, "access_depart_times", None) or [])
            ]
            ride = getattr(visit, "access_ride_minutes", None)
            last_mile = getattr(visit, "access_last_mile_minutes", None) or 0
            if not deps or not ride:
                continue
            visit_start_now = _mins(visit.start_time)
            visit_dur = visit.duration_minutes or 120
            lunch = next(
                (
                    v
                    for v in day.items
                    if isinstance(v, VisitItem)
                    and (v.item_id or "").startswith("food-lunch-ph")
                    and v is not visit
                ),
                None,
            )
            lunch_before = bool(
                lunch is not None
                and _mins(lunch.start_time) is not None
                and _mins(lunch.start_time) <= visit_start_now
            )
            lunch_dur = (lunch.duration_minutes or 60) if lunch_before else 0
            legal = {d + int(ride) + int(last_mile) + lunch_dur for d in deps}
            chosen = getattr(visit, "access_chosen_depart", None)
            target: int | None = None
            if chosen:
                try:
                    target = (
                        _hhmm_to_min(chosen) + int(ride) + int(last_mile) + lunch_dur
                    )
                except ValueError:
                    target = None
            elif visit_start_now in legal:
                target = visit_start_now  # 已一致：只对齐午饭，不动班次
            else:
                prev_end = 0
                for back in range(idx - 1, -1, -1):
                    prev = day.items[back]
                    if isinstance(prev, TransferItem):
                        prev_end = _mins(prev.end_time) or 0
                        break
                    if isinstance(prev, VisitItem) and (prev.category or "") != "food":
                        prev_end = _mins(prev.end_time) or _mins(prev.start_time) or 0
                        break
                earliest = prev_end + _gateway_taxi_minutes(day, idx)
                dep = next((d for d in sorted(deps) if d >= earliest), None)
                if dep is None:
                    continue
                target = dep + int(ride) + int(last_mile) + lunch_dur
            if target is None or target + visit_dur > REMOTE_VISIT_END_LIMIT:
                continue
            changed = False
            if (
                lunch is not None
                and lunch_before
                and _mins(lunch.start_time) != target - lunch_dur
            ):
                ls = target - lunch_dur
                lunch.start_time = _time(ls // 60, ls % 60)
                lunch.end_time = _time((ls + lunch_dur) // 60, (ls + lunch_dur) % 60)
                if visit.location is not None:
                    lunch.anchor_location = visit.location
                    lunch.address = visit.address or lunch.address
                changed = True
            if visit_start_now != target:
                visit.start_time = _time(target // 60, target % 60)
                visit.end_time = _time(
                    (target + visit_dur) // 60, (target + visit_dur) % 60
                )
                changed = True
            if changed:
                arrive = target - lunch_dur
                dep_txt = _hm(arrive - int(ride) - int(last_mile))
                lunch_note = (
                    f"，先午餐 {_hm(arrive)}-{_hm(target)} 在{visit.name}"
                    if (lunch is not None and lunch_before)
                    else ""
                )
                notes.append(
                    _n(
                        lang,
                        f"第{day.day}天接驳对齐：{dep_txt} 班 → "
                        f"{_hm(arrive)} 到{visit.name}{lunch_note}，"
                        f"游览 {_hm(target)}-{_hm(target + visit_dur)}"
                        "（卡时刻=班次时刻）",
                        f"Day {day.day}: card times aligned to the shuttle "
                        f"timetable ({dep_txt}); visit {_hm(target)}-"
                        f"{_hm(target + visit_dur)}",
                    )
                )
    return notes


# ---------- R12-C: restaurant visit cards fold into meal cards ----------


def _is_restaurant_visit(item) -> bool:
    """真餐馆以「观光卡」形态出现（R12-M 之前的存量/回退形态，live 实锤
    2026-11-19 会话 6259415f：四季民福 [v4] 11:02 观光卡与午餐占位并列）：
    food 品类、有时刻、既非占位餐卡（engine meal-* 无 poi / legacy
    food-*-ph*）也非引擎命名餐卡（meal-lunch/dinner-* 带 poi）。"""
    from app.services.restaurants import is_dinner_placeholder, is_lunch_placeholder

    if not isinstance(item, VisitItem) or (item.category or "") != "food":
        return False
    iid = str(getattr(item, "item_id", "") or "")
    if iid.startswith(("meal-lunch", "meal-dinner")):
        return False  # 引擎餐卡（占位或命名顶卡）——不是孤儿观光卡
    if is_lunch_placeholder(item) or is_dinner_placeholder(item):
        return False
    return item.start_time is not None


def fold_restaurant_visit_cards(plan, *, lang: str = "zh") -> list[str]:
    """R12-C（2026-11-19 用户拍板「烤鸭店这类餐厅可以进行程、非常推荐进
    行程，但放在午餐/晚餐卡上」）：读闸自愈——把以观光卡形态出现的真餐馆
    折进当日对应时段的占位餐卡：占位卡顶替成命名餐卡（名字/坐标/POI/营业
    时间/时刻全取餐馆卡——R8-S2b 同形态），观光卡撤除。午段（<15:00）折
    午餐、晚段（≥15:00）折晚餐；对应槽无占位时不折（不发明新槽）。幂等。
    """
    from app.services.restaurants import is_dinner_placeholder, is_lunch_placeholder

    notes: list[str] = []
    for day in plan.days:
        orphans = [v for v in day.items if _is_restaurant_visit(v)]
        if not orphans:
            continue
        items = list(day.items)
        changed = False
        for orphan in orphans:
            start = _mins(orphan.start_time)
            if start is None:
                continue
            slot = "lunch" if start < 15 * 60 else "dinner"
            is_ph = is_lunch_placeholder if slot == "lunch" else is_dinner_placeholder
            target = next((v for v in items if v is not orphan and is_ph(v)), None)
            if target is None:
                continue
            # 占位卡顶替成命名餐卡：本体=餐馆卡，槽位 id 保留（餐卡身份）
            target.name = orphan.name
            target.name_en = getattr(orphan, "name_en", None)
            target.poi_id = orphan.poi_id
            if orphan.location is not None:
                target.location = orphan.location
            if getattr(orphan, "address", None):
                target.address = orphan.address
            target.opening_hours = orphan.opening_hours
            target.start_time = orphan.start_time
            target.end_time = orphan.end_time
            target.duration_minutes = orphan.duration_minutes
            target.anchor_from_prev = False
            if orphan.location is not None:
                target.anchor_location = orphan.location
            items.remove(orphan)
            changed = True
            notes.append(
                _n(
                    lang,
                    f"第{day.day}天「{orphan.name}」已折进{slot}餐卡"
                    "（餐厅进餐卡，不再与占位餐卡并列）",
                    f"Day {day.day}: '{orphan.name}' folded into the {slot} meal card",
                )
            )
        if changed:
            day.items = items
            day.items.sort(key=day_time_sorter(day.items))
    return notes


# ---------- R12-E: entry-gated must rescue ----------


def rescue_entry_gated_musts(
    plan,
    *,
    must_names: list[str] | None = None,
    lang: str = "zh",
    priority_order: list[str] | None = None,
    must_go_names: list[str] | None = None,
) -> list[str]:
    """R12-E（2026-11-19 用户令「指定的天坛为什么漏了，而没指定的景山插进
    去了」）：入场闸/读闸 heal 把**已排上的必去**推过入场闸剥成无时刻后，
    当天未请求的填充卡必须让位——必去顶进让出的窗口（入场时刻 ≤ 闸 +
    不与邻卡重叠）。营救不了的（无填充可让/窗放不下）保持无时刻，由
    evict_fillers_when_must_unseated 清场兜底。幂等：有时刻的必去不再触发。

    让位分档（2026-12-13 用户确认「本轮手动选择上海中心大厦 大于默认的
    东方明珠」+「东方明珠不是必去」）：卡面 must 不等于必去——心愿行被
    系统吸收进 must_visits 后卡也带 must 标（东方明珠即此形态）。给
    ``priority_order`` + ``must_go_names``（真必去= must_visits 减吸收
    心愿）时按档让位：真必去 > 已点名心愿/默认候选（含名录本体） >
    未请求填充；同档按手排序位置、严格靠后者让位。心愿/默认的本体卡
    （东方明珠 site_rank=10）不得以本体身份压过手选卡。已点名卡让位
    成功后落 plan.unplaced 并渲染冲突原因（仅真必去进
    unarranged_musts），绝不静默消失；填充卡照旧只移出+披露行。
    """
    from app.services.itinerary.solver import (
        generic_entry_cap,
        sightseeing_day_end_cap,
    )

    names = {str(n or "").strip() for n in (must_names or [])}
    # R91（2026-12-05，会话 it-fc76fdeb4b1c）：出站闸现在对所有有闸必去
    # 清时刻，不只 session.must_visits 里点名的那批——链接确认的必去
    # （景山公园等）只在卡片上带 must=True。把卡面必去并进营救名单，
    # 否则这些点会直接被 demote_untimed_musts 打成 unplaced，而不是
    # 顶进白天窗口。
    for day in plan.days:
        for v in day.items:
            if isinstance(v, VisitItem) and getattr(v, "must", False):
                names.add(str(v.name or "").strip())
    # 手排序（2026-12-13）：序数越小越优先；匹配口径与容量闸同源
    # （request_coverage 双胞胎互含，认 name/name_en）。
    ordered_names = [
        str(n or "").strip() for n in (priority_order or []) if str(n or "").strip()
    ]
    if ordered_names:
        from .request_coverage import _name_matches

        def _manual_index(item) -> int | None:
            for idx, wanted in enumerate(ordered_names):
                if _name_matches(wanted, item.name, getattr(item, "name_en", None)):
                    return idx
            return None
    else:

        def _manual_index(item) -> int | None:  # noqa: F811
            return None

    must_go_set = (
        None
        if must_go_names is None
        else {str(n or "").strip() for n in must_go_names if str(n or "").strip()}
    )

    def _is_must_go(item) -> bool:
        """真必去判定：给了 must_go_names 按其名册（吸收心愿不在册）；
        未给时回退旧口径（卡面 must 且命中 must_names）。"""
        if must_go_set is None:
            return bool(
                getattr(item, "must", False) and str(item.name or "").strip() in names
            )
        if str(item.name or "").strip() in must_go_set:
            return True
        if ordered_names:
            return any(
                _name_matches(w, item.name, getattr(item, "name_en", None))
                for w in must_go_set
            )
        return False

    def _listed_yielder(item, victim) -> bool:
        """分档让位（2026-12-13）：手建/钉/餐宿/交通/渲染件绝对保护；
        未点名卡不进本通道。真必去压已点名心愿/默认（含本体）；同档
        按手排序、严格靠后者让位给靠前者。"""
        if not isinstance(item, VisitItem):
            return False
        if (
            item.pinned
            or getattr(item, "created", False)
            or (item.category or "") in ("food", "hotel", "transport", "transfer")
            or str(getattr(item, "item_id", "") or "").startswith(
                ("leg-bridge-", "access-out-", "access-return-", "taxi-board-")
            )
        ):
            return False
        idx = _manual_index(item)
        if idx is None:
            return False
        cand_mg = _is_must_go(item)
        vic_mg = _is_must_go(victim)
        if vic_mg and not cand_mg:
            return True  # 先清心愿/默认，再动必去
        if vic_mg != cand_mg:
            return False  # 心愿不得挤掉真必去
        victim_idx = _manual_index(victim)
        return victim_idx is not None and idx > victim_idx

    notes: list[str] = []
    for day in plan.days:
        stripped = [
            v
            for v in day.items
            if isinstance(v, VisitItem)
            and v.start_time is None
            and str(v.name or "").strip() in names
        ]
        if not stripped:
            continue
        timed = sorted(
            (
                v
                for v in day.items
                if isinstance(v, VisitItem) and v.start_time is not None
            ),
            key=lambda v: (
                v.start_time.hour * 60 + v.start_time.minute,
                str(v.item_id or ""),
            ),
        )
        for must in stripped:
            dur = int(must.duration_minutes or 120)
            cap = generic_entry_cap(must, None)
            # 观光最晚开场闸（2026-12-09，12-10 明确为开场时刻）：营救同样
            # 不得把日间观光顶到 21:00 后才开场（开场在 21:00 前可玩到晚上）。
            day_end = sightseeing_day_end_cap(must)
            placed = False
            # 候选让位卡：未请求填充优先；其次手排严格靠后的已点名卡
            # （含名录本体，2026-12-13 用户确认手排序压过本体保护），
            # 靠后者中序数越大越先让（最低优先先走）。
            listed_yielders = [v for v in timed if _listed_yielder(v, must)]
            listed_yielders.sort(
                key=lambda v: (
                    -(_manual_index(v) or 0),
                    str(v.item_id or ""),
                )
            )
            candidates = []
            seen_ids: set[int] = set()
            for cand in [v for v in timed if _is_filler(v)] + listed_yielders:
                if id(cand) not in seen_ids:
                    seen_ids.add(id(cand))
                    candidates.append(cand)
            for fill in candidates:
                if fill not in day.items:
                    continue
                was_filler = _is_filler(fill)
                fs = fill.start_time.hour * 60 + fill.start_time.minute
                if cap is not None and fs > cap:
                    continue
                # 前一卡收尾 + 走行地板 = 最早可入
                prev_end = 0
                for v in timed:
                    if v is fill:
                        continue
                    ve = (v.end_time.hour * 60 + v.end_time.minute) if v.end_time else 0
                    if ve <= fs and ve > prev_end:
                        prev_end = ve
                start = max(fs, prev_end + 30)
                if cap is not None and start > cap:
                    continue
                if day_end is not None and start >= day_end:
                    continue
                # 后一卡开场 = 最晚须收
                next_start = 24 * 60
                for v in timed:
                    if v is fill:
                        continue
                    vs = v.start_time.hour * 60 + v.start_time.minute
                    if vs >= fs and vs < next_start:
                        next_start = vs
                if start + dur + 30 > next_start:
                    continue
                day.items.remove(fill)
                must.start_time = _time(start // 60 % 24, start % 60)
                end = start + dur
                must.end_time = _time(end // 60 % 24, end % 60)
                placed = True
                if was_filler:
                    notes.append(
                        _n(
                            lang,
                            f"必去优先：第{day.day}天「{must.name}」入场闸内改排 "
                            f"{_hm(start)}-{_hm(end)}，未请求的「{fill.name}」让位",
                            f"Day {day.day}: must-visit '{must.name}' rescheduled to "
                            f"{_hm(start)}-{_hm(end)} inside its entry gate; "
                            f"unrequested '{fill.name}' gave way",
                        )
                    )
                else:
                    # 已点名卡让位：落想去并渲染冲突原因（绝不静默消失），
                    # 其接驳渲染卡随宿主一起走，不留孤儿卡。
                    fill_name = str(fill.name or fill.item_id)
                    known = {str(u.name or "").strip() for u in (plan.unplaced or [])}
                    if fill_name.strip() not in known:
                        from app.services.trip_solver.model.certificate import (
                            render_reason,
                        )

                        plan.unplaced = list(plan.unplaced or []) + [
                            UnplacedCandidate(
                                name=fill_name,
                                name_en=getattr(fill, "name_en", None),
                                poi_id=getattr(fill, "poi_id", None),
                                category=getattr(fill, "category", None),
                                tier=getattr(fill, "tier", None),
                                duration_minutes=getattr(
                                    fill, "duration_minutes", None
                                ),
                                location=getattr(fill, "location", None),
                                city=getattr(fill, "city", None),
                                day_hint=day.day,
                                best_visit_time=getattr(fill, "best_visit_time", None),
                                opening_hours=getattr(fill, "opening_hours", None),
                                must=_is_must_go(fill),
                                reason=render_reason(
                                    "day_capacity_conflict", lang, name=fill_name
                                ),
                            )
                        ]
                    if _is_must_go(fill) and fill_name not in (
                        plan.unarranged_musts or []
                    ):
                        plan.unarranged_musts = list(plan.unarranged_musts or []) + [
                            fill_name
                        ]
                    from .pipeline import (
                        _drop_dependent_render_cards,
                        drop_orphan_render_cards,
                    )

                    _drop_dependent_render_cards(plan, getattr(fill, "item_id", None))
                    drop_orphan_render_cards(plan)
                    notes.append(
                        _n(
                            lang,
                            f"必去优先：第{day.day}天「{must.name}」入场闸内改排 "
                            f"{_hm(start)}-{_hm(end)}；按必去/手排顺序，"
                            f"「{fill.name}」让位，已列入想去",
                            f"Day {day.day}: must-visit '{must.name}' rescheduled to "
                            f"{_hm(start)}-{_hm(end)} inside its entry gate; "
                            f"later-listed '{fill.name}' gave way per manual order "
                            "and moved to the wishlist",
                        )
                    )
                break
            if not placed:
                # 营救不了：让给 evict pass 清场（该必去仍无时刻）
                continue
        if notes and day.items:
            day.items.sort(key=day_time_sorter(day.items))
    return notes


# ---------- 2026-12-13 慕田峪落单案（会话 8ce9ed1f）：远郊必去回座 ----------
#
# 用户「WHY MUTIANYU IS IN HIGHEST PRIORITY AND TIER, YET NOT ARRANGED?」。
# 事故链：远郊日（慕田峪班车日）午餐占位卡被物化成离景区最近的城区店
# （那家小馆·798艺术区店，~50km；见 assembly/meal_fill.py 的就近闸）→
# 卡上坐标造出「798 → 慕田峪打车 188 分钟」假腿 → heal_leg_gaps 按时刻顺延
# 修不动（越闭园），转清晚点卡=把名录秩 0 的慕田峪清成无时刻 → 兜底重排
# 排不回（午餐仍占着 12:00 前的窗）→ demote_untimed_musts 落想去。
# 结果：第 3 天只剩孤儿班车卡 + 名录秩 10 的老北京胡同游坐在 11:38。
# 两道收口（判定唯一定义点都在本模块）：
#   ① 落单餐厅让位——餐馆卡不得让必去让位（heal_leg_gaps 调用）；
#   ② 远郊必去落单回座——无时刻远郊必去卡 / 落 unplaced 而当天班车卡还在
#      （孤儿 access-out-*）时，按班次回座、其后卡顺延（读闸调用，存量自愈）。

#: 「落单餐厅」判据：餐卡到冲突站所需腿 ≥ 此分钟数 = 餐厅不在当天动线上
#: （798 艺术区店 → 慕田峪 188 分钟）。城区正常餐腿（≤20km ≈ 37 分钟）不
#: 触发，仍走既有「顺延晚点卡」口径。
STRANDED_MEAL_LEG_MIN = 60

#: 接驳/桥/打车渲染件（与 _is_filler 的渲染件口径同）：不是远郊点本体。
_RENDER_CARD_PREFIXES = ("leg-bridge-", "access-out-", "access-return-", "taxi-board-")

#: 回座后餐卡的通用占位名（engine meals.py 同名：午餐/晚饭）。
_PLACEHOLDER_NAMES = {"lunch": ("午餐", "Lunch"), "dinner": ("晚饭", "Dinner")}


def _is_auto_restaurant_card(item) -> bool:
    """系统推荐的真餐馆卡：food 类、带坐标，且不是用户自己的安排。

    用户手钉/手建/心愿（must）/精选宴秀卡都不算——那是用户要的店，
    它与必去冲突时留给既有时刻顺延口径，绝不被退回占位。"""
    if not isinstance(item, VisitItem) or (item.category or "") != "food":
        return False
    if (
        item.pinned
        or getattr(item, "created", False)
        or getattr(item, "curated", False)
        or getattr(item, "must", False)
    ):
        return False
    return item.location is not None


def stranded_meal_yields(earlier, later) -> bool:
    """违规对 (earlier, later) 是否属于「落单餐厅挡了必去」。

    成立条件：earlier 是系统推荐的真餐馆卡；later 是必去或名录本体观光件
    （非餐宿/交通）；且两站所需腿 ≥ STRANDED_MEAL_LEG_MIN。后卡只是普通
    可选件、或只是城区正常餐腿时返回 False——照旧按时刻顺延。"""
    if not _is_auto_restaurant_card(earlier):
        return False
    if not isinstance(later, VisitItem) or (later.category or "") in (
        "food",
        "hotel",
        "transfer",
        "transport",
    ):
        return False
    if not (getattr(later, "must", False) or _is_landmark(later)):
        return False
    from .rules import travel_gap_needed

    need = travel_gap_needed(earlier, later)
    return bool(need) and int(need) >= STRANDED_MEAL_LEG_MIN


def neutralize_stranded_restaurant(item) -> bool:
    """落单的真餐馆卡退回无坐标占位餐卡：卡号/槽位保留，实体、坐标与时刻
    清空（占位卡随后由兜底排程按 flex 餐流重落）。幂等：无坐标卡不触发。"""
    if not _is_auto_restaurant_card(item):
        return False
    iid = str(item.item_id or "")
    is_lunch = "lunch" in iid or (
        "dinner" not in iid
        and item.start_time is not None
        and item.start_time.hour * 60 + item.start_time.minute < 15 * 60
    )
    item.name, item.name_en = _PLACEHOLDER_NAMES["lunch" if is_lunch else "dinner"]
    item.poi_id = None
    item.address = None
    item.address_en = None
    item.opening_hours = None
    item.opening_hours_en = None
    item.location = None
    item.anchor_location = None
    item.anchor_from_prev = False
    item.start_time = None
    item.end_time = None
    item.return_hint = None
    for field in (
        "distance_to_next_km",
        "next_walk_minutes",
        "next_leg_minutes",
        "next_leg_mode",
        "next_leg_cost_cny",
        "next_leg_cost_note",
        "next_leg_detail",
    ):
        setattr(item, field, None)
    item.next_leg_hotel_missing = False
    return True


def _same_city(a, b) -> bool:
    return str(a or "").strip().removesuffix("市") == str(b or "").strip().removesuffix(
        "市"
    )


def _is_stranded_remote_must(item, names: set[str]) -> bool:
    return (
        isinstance(item, VisitItem)
        and not str(getattr(item, "item_id", "") or "").startswith(
            _RENDER_CARD_PREFIXES
        )
        and _is_remote(item)
        and item.start_time is None
        and (getattr(item, "must", False) or str(item.name or "").strip() in names)
    )


def _restore_remote_card(cand, visit_id: str, day: DayPlan) -> VisitItem | None:
    """unplaced 必去 → 远郊点卡，并按库内档案挂接驳链（attach_access 同源：
    只喂一张卡的单日临时盘，不碰行程里的其它卡）。挂不上班次档案=None
    （不是班次点，不属于本通道）。"""
    from ..poi_access import attach_access, city_profiles
    from .models import ItineraryPlan

    card = VisitItem(
        item_id=visit_id,
        name=str(cand.name or ""),
        poi_id=getattr(cand, "poi_id", None),
        category=getattr(cand, "category", None) or "attraction",
        city=getattr(cand, "city", None) or day.base_city,
        day=day.day,
        duration_minutes=int(getattr(cand, "duration_minutes", 0) or 0) or None,
        location=getattr(cand, "location", None),
        opening_hours=getattr(cand, "opening_hours", None),
        best_visit_time=getattr(cand, "best_visit_time", None),
        must=True,
    )
    if not card.location:
        return None  # 无坐标=无从落位（与绑定不到城市的骨架必去同口径）
    try:
        attach_access(
            ItineraryPlan(
                itinerary_id="remote-must-seat",
                cities=[card.city],
                days=[DayPlan(day=day.day, base_city=day.base_city, items=[card])],
            ),
            city_profiles(card.city),
        )
    except Exception:  # noqa: BLE001 - 档案不可用=按无班次处理
        return None
    if not _is_remote(card):
        return None
    card.remote = True
    return card


def _visit_fits_hours(card: VisitItem, start: int, end: int) -> bool:
    """游览段整段落在营业窗内（无营业数据=不拦，口径同铁律 2）。"""
    from app.services.meal_periods import parse_opening_windows

    windows = parse_opening_windows(getattr(card, "opening_hours", None))
    if not windows:
        return True
    return any(open_m <= start and end <= close_m for open_m, close_m in windows)


def _day_is_consistent(day: DayPlan) -> bool:
    """回座后的当天盘自检：无时间重叠、无零车程贴排（与校验器同口径）。"""
    from .rules import _check_time_conflicts, travel_gap_violations

    visits = [v for v in day.items if isinstance(v, VisitItem)]
    return not _check_time_conflicts(day.day, visits) and not travel_gap_violations(
        day.day, visits
    )


def _drop_unseated_disclosures(plan: "ItineraryPlan", name: str) -> None:
    """回座后撤掉「该必去没排上」的存量披露：点名降级行 + 超容量建议行
    （建议行由 _audit_must_coverage 按新名册重算重挂，旧的不留着打架）。"""
    import re

    advice_re = re.compile(r"^\d+ (?:个必去排不下|must-visits could not be arranged)")
    stale = (f"「{name}」暂未排上时刻", f"'{name}' could not be timed today")
    plan.assumptions = [
        line
        for line in list(getattr(plan, "assumptions", None) or [])
        if not (
            any(s in line for s in stale) or advice_re.match(str(line or "").strip())
        )
    ]


def reseat_stranded_remote_musts(
    plan: "ItineraryPlan",
    *,
    must_names: list[str] | None = None,
    avoid_names: list[str] | None = None,
    lang: str = "zh",
) -> list[str]:
    """远郊必去落单 → 当天回座（2026-12-13 慕田峪落单案）。

    触发（每天独立判定，幂等——远郊点已带时刻在场即零动作）：
      ① 当天有落单的远郊必去卡（无时刻、must 或点名必去）；
      ② 当天的班车去程卡（access-out-*）还在、它服务的远郊点卡却不在了，
         而该必去正躺在 unplaced（day_hint=当天）——孤儿班车卡就是签名。
    动作：必去按班次到站时刻回座（无去程卡时交兜底排程按班次表落位）；
    班车发车之后的卡让开——系统推荐的落单餐厅退回占位、其余非钉卡清时刻
    交兜底排程顺延（排不下的留无时刻，由 demote 如实披露：让位的永远是
    低优先卡，不是名录秩最高的远郊必去）。只动当天盘；自检不过整日回滚。
    用户点掉的（avoid）不回魂；钉卡与回座窗冲突时不动（铁律 19）。"""
    from copy import deepcopy

    from .models import ItineraryPlan

    names = {str(n or "").strip() for n in (must_names or [])}
    avoid = {str(n or "").strip() for n in (avoid_names or [])}
    notes: list[str] = []
    for day in plan.days:
        visits = [i for i in day.items if isinstance(i, VisitItem)]
        remote = [
            v
            for v in visits
            if not str(v.item_id or "").startswith(_RENDER_CARD_PREFIXES)
            and _is_remote(v)
        ]
        if any(v.start_time is not None for v in remote):
            continue  # 远郊点在场带时刻：没有落单
        stranded = [
            v
            for v in remote
            if _is_stranded_remote_must(v, names) and v.name not in avoid
        ]
        out_card = next(
            (
                i
                for i in visits
                if str(i.item_id or "").startswith("access-out-")
                and i.start_time is not None
                and i.end_time is not None
            ),
            None,
        )
        cand = None
        # 回滚快照须在回座卡插入之前取（2026-12-14）：插入后取的快照含无时刻的
        # 回座卡，回滚整日会把一张落单卡留在盘上（钉卡挡窗案实录）。
        snapshot = deepcopy(day.items)
        if not stranded:
            if out_card is None:
                continue
            visit_id = str(out_card.item_id)[len("access-out-") :]
            if any(
                str(getattr(i, "item_id", "") or "") == visit_id
                for d in plan.days
                for i in d.items
            ):
                continue  # 去程卡有主：不属于孤儿签名
            cand = next(
                (
                    u
                    for u in plan.unplaced or []
                    if u.day_hint == day.day
                    and (u.must or str(u.name or "").strip() in names)
                    and str(u.name or "").strip() not in avoid
                    and (not u.city or _same_city(u.city, day.base_city))
                    and not any(
                        str(getattr(i, "name", "") or "").strip()
                        == str(u.name or "").strip()
                        for d in plan.days
                        for i in d.items
                    )
                ),
                None,
            )
            if cand is None:
                continue
            card = _restore_remote_card(cand, visit_id, day)
            if card is None:
                continue
            day.items.insert(day.items.index(out_card) + 1, card)
            stranded = [card]
        card = stranded[0]
        if len(stranded) > 1:
            continue  # 一天多个远郊必去落单：形态不明，不猜
        if card.duration_minutes is None:
            continue

        dur = int(card.duration_minutes)
        if out_card is not None and card.start_time is None:
            arrive = out_card.end_time.hour * 60 + out_card.end_time.minute
            if not _visit_fits_hours(card, arrive, arrive + dur):
                day.items = snapshot
                continue  # 到站太晚，游览段出不了营业窗：不造假排期
            card.start_time = _time(arrive // 60, arrive % 60)
            card.end_time = _time((arrive + dur) // 60, (arrive + dur) % 60)
        window_lo = (
            out_card.start_time.hour * 60 + out_card.start_time.minute
            if out_card is not None and out_card.start_time is not None
            else 0
        )
        blocked = False
        for v in list(day.items):
            if not isinstance(v, VisitItem) or v is card or v is out_card:
                continue
            if str(v.item_id or "").startswith(_RENDER_CARD_PREFIXES):
                if str(v.item_id).startswith(("access-return-", "taxi-board-")):
                    day.items.remove(v)  # 回城/接驳打车是渲染件：出站副本按新时刻重挂
                continue
            if (v.category or "") == "hotel" or v.start_time is None:
                continue
            start = v.start_time.hour * 60 + v.start_time.minute
            end = (
                v.end_time.hour * 60 + v.end_time.minute
                if v.end_time is not None
                else start
            )
            if end <= window_lo:
                continue  # 班车发车之前就结束的卡不动（晨卡/升旗件照旧）
            if v.pinned:
                # 钉卡压在回座窗上（铁律 19）：不动，本日回座作废。
                blocked = card.end_time is None or start < (
                    card.end_time.hour * 60 + card.end_time.minute
                )
                break
            if (
                _is_auto_restaurant_card(v)
                and card.end_time is not None
                and start < (card.end_time.hour * 60 + card.end_time.minute)
            ):
                # 压在班车/游览窗里的系统推荐餐厅：旅行人此刻不在城区，
                # 坐标只会造出假腿——退回占位。窗外的餐厅只清时刻、由兜底
                # 排程顺延到回城之后，推荐照留。
                neutralize_stranded_restaurant(v)
            v.start_time = None
            v.end_time = None
        if blocked:
            day.items = snapshot
            continue

        # 只重排当天盘：兜底排程喂「只含本日的临时盘」，同一批卡对象就地
        # 改时刻，别的天零波及。
        from app.services.agent.plan import _fallback_sequence_times

        _fallback_sequence_times(
            ItineraryPlan(
                itinerary_id=plan.itinerary_id,
                cities=list(plan.cities or []),
                days=[day],
            )
        )
        if card.start_time is None or not _day_is_consistent(day):
            day.items = snapshot
            continue  # 回座失败（排不开/自检不过）：整日回滚，诚实留给披露
        if cand is not None:
            plan.unplaced = [u for u in plan.unplaced or [] if u is not cand]
        _drop_unseated_disclosures(plan, str(card.name or ""))
        start = _hm(_mins(card.start_time) or 0)
        notes.append(
            _n(
                lang,
                f"必去优先：第{day.day}天「{card.name}」已按班次回座 {start}-"
                f"{_hm(_mins(card.end_time) or 0)}，当天其余安排顺延",
                f"Day {day.day}: must-visit '{card.name}' reseated on its shuttle "
                f"day {start}-{_hm(_mins(card.end_time) or 0)}; the day's other "
                "stops shifted accordingly",
            )
        )
    return notes
