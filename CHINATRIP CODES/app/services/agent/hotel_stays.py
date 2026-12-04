# -*- coding: utf-8 -*-
"""落地首停·酒店入住模块（2026-11-01 用户拍板「行程里应该有 HOTEL」）。

规则（用户原话口径）：从火车或飞机落地到目的地，下一站默认是酒店——
① 行程含酒店（默认插入住卡）：卡摆在落地 +90 分钟（铁律 4 衔接缓冲
   =出站+去酒店，即「到达酒店」的默认估计），休整 1 小时后出发去当天
   首个行程（= 落地 +150）；
② 没有酒店卡（用户删除/深夜放不下）：当天首个观光同样 ≥ 落地 +150
   （2.5 小时）——solver CP/插入两条主路与 plan 兜底三处同口径。

入住卡=系统软锚件（pinned=False + soft_pin=True，与午餐占位同构）：
solver 锚定落位、用户可拖/可改时/可删（删后即走 ② 口径）。仅初次排程
插入；编辑/修复路径不复活已删卡。卡无 poi/坐标——地址/营业时间回填
与走行链自动跳过。回程末段（落地即回家，无过夜）不插。

到达后每天出发点是 HOTEL（2026-11-13 用户拍板「到达后每天出发点是
HOTEL. 加酒店卡」）：前一晚住店（当天有 hotel-night 卡）的次日开头
插「🏨 从酒店出发」晨卡——卡占 30 分钟（早餐/退房），卡尾到当天首个
行程预留 30 分钟起程；酒店身份随夜卡 set-hotel 双向同步（夜卡 ↔
次日晨卡），点 ✏️ 同样可验证酒店名。首日=落地日（有入住卡/城际腿）
不插；整天待在城里的首日同样以酒店为起点（2026-11-15 用户拍板）。
同段住宿=同城连续夜：一次 ✏️ 把尚未验证的夜卡/晨卡全段铺开；夜卡被
删/移走 → 次日晨卡在编辑/删除回合自动清理（2026-11-13 续）。
"""

from datetime import time

from app.services.itinerary.legs import OUTBOUND_CARD_PREFIX
from app.services.itinerary.models import (
    HOTEL_SETTLE_MINUTES,
    INTERCITY_BUFFER_MINUTES,
    DayPlan,
    GeoPoint,
    TransferItem,
    VisitItem,
    departure_buffer_minutes,
)
from app.services.itinerary.rules import (
    morning_departure_anchor,
    travel_gap_needed,
)
from app.services.itinerary.stay_city import (
    apply_stay_cities,
    is_intercity_transfer,
    last_stop,
    stay_city,
)
from app.services.lang_ctx import L
from app.services.restaurants import is_dinner_placeholder, is_lunch_placeholder

HOTEL_CHECKIN_ID_PREFIX = "hotel-checkin"


def is_hotel_checkin(item: object) -> bool:
    """系统酒店入住卡识别（item_id 前缀，与 is_lunch_placeholder 同构）。"""
    return isinstance(item, VisitItem) and item.item_id.startswith(
        HOTEL_CHECKIN_ID_PREFIX
    )


# 每晚酒店卡（2026-11-07 用户指令「CREATE NEW SLOT FOR HOTEL IN THE LAST
# OF THE DAY. SAME EITHER PICK UP FROM 飞猪，携程，美团。OR INPUT MANUALLY
# BY USER」）：每天末尾系统插「回酒店·夜间休息」卡——订酒店走渠道卡
# （携程/美团/飞猪，铁律 22/23 退改闸），手输酒店名走 set-hotel 验证写回。
HOTEL_NIGHT_ID_PREFIX = "hotel-night"
HOTEL_NIGHT_MINUTES = 60  # 夜卡默认时长（回店休整到就寝）
HOTEL_NIGHT_GAP_MINUTES = 30  # 末件结束 → 回到酒店的默认衔接（铁律 4 同源）


def is_hotel_night(item: object) -> bool:
    """系统每晚酒店卡识别（item_id 前缀，与 is_hotel_checkin 同构）。"""
    return isinstance(item, VisitItem) and item.item_id.startswith(
        HOTEL_NIGHT_ID_PREFIX
    )


def _city_key(city: str | None) -> str:
    return (city or "").strip().removesuffix("市")


def _transfer_end_minutes(t: TransferItem) -> int | None:
    if t.start_time is None:
        return None
    end = t.end_time
    if end is None and t.duration_minutes is not None:
        total = t.start_time.hour * 60 + t.start_time.minute + t.duration_minutes
        if total < 24 * 60:
            end = time(total // 60, total % 60)
    if end is None:
        return None
    return end.hour * 60 + end.minute


def _card_window(land: int) -> tuple[int, int] | None:
    """入住卡 [start, end)（分钟）。常规=落地+90 起 60 分钟；深夜落地
    缓冲越日时贴落地压缩时长（保底 30）；放不下（>23:29 落地）None。"""
    start = land + INTERCITY_BUFFER_MINUTES
    if start + HOTEL_SETTLE_MINUTES <= 23 * 60 + 59:
        return start, start + HOTEL_SETTLE_MINUTES
    if land + 30 > 23 * 60 + 59:
        return None
    return land, min(land + HOTEL_SETTLE_MINUTES, 23 * 60 + 59)


def attach_hotel_stays(day_plans: list[DayPlan]) -> list[str]:
    """初次排程时给「火车/飞机落地过夜城」的日子插酒店入住卡。

    过夜城判定：到达城必须是某个更晚日子的 base_city（末段回家不算
    ——落地即旅程结束）。幂等：已有入住卡的天不重复插。返回假设区
    备注（双语）。
    """
    inserted_days: list[int] = []
    for dp in day_plans:
        if any(is_hotel_checkin(i) for i in dp.items):
            continue
        done_cities: set[str] = set()
        for t in sorted(
            (i for i in dp.items if isinstance(i, TransferItem)),
            key=lambda x: x.seq,
        ):
            if t.mode not in ("train", "flight"):
                continue
            to_key = _city_key(t.to_city)
            if not to_key or to_key in done_cities:
                continue
            arrives_stay = any(
                later.day > dp.day and _city_key(later.base_city) == to_key
                for later in day_plans
            )
            if not arrives_stay:
                continue
            land = _transfer_end_minutes(t)
            if land is None:
                continue
            window = _card_window(land)
            if window is None:
                continue
            s, e = window
            card = VisitItem(
                item_id=f"{HOTEL_CHECKIN_ID_PREFIX}-d{dp.day}",
                name=L(
                    "🏨 酒店入住（放行李·休整）",
                    "🏨 Hotel check-in (drop bags & settle in)",
                ),
                category="hotel",
                city=(t.to_city or "").strip(),
                day=dp.day,
                start_time=time(s // 60, s % 60),
                end_time=time(e // 60, e % 60),
                duration_minutes=e - s,
                pinned=False,
                soft_pin=True,
            )
            dp.items.insert(dp.items.index(t) + 1, card)
            done_cities.add(to_key)
            inserted_days.append(dp.day)
    if not inserted_days:
        return []
    uniq = sorted(set(inserted_days))
    return [
        L(
            "第{}天落地后默认先到酒店安顿（落地约1.5小时到店、休整1小时），"
            "当天首个行程不早于落地2.5小时；无需酒店可删除该卡".format(
                "、".join(str(d) for d in uniq)
            ),
            "Day(s) {} default to hotel check-in after landing "
            "(~1.5h to the hotel, 1h to settle in); the first visit starts "
            "no earlier than 2.5h after landing — delete the card if you "
            "don't need a hotel".format(", ".join(str(d) for d in uniq)),
        )
    ]


def _minutes_of(t: time) -> int:
    return t.hour * 60 + t.minute


def _last_timed_end_minutes(dp: DayPlan) -> int | None:
    """当天最晚收尾（分钟），与条目列表顺序无关；夜卡/晨卡自身不计。"""
    last_end: int | None = None
    for item in dp.items:
        if is_hotel_night(item) or is_hotel_morning(item):
            continue
        end: int | None = None
        if isinstance(item, VisitItem):
            if item.end_time is not None:
                end = _minutes_of(item.end_time)
            elif item.start_time is not None and item.duration_minutes is not None:
                total = _minutes_of(item.start_time) + item.duration_minutes
                if total < 24 * 60:
                    end = total
        elif isinstance(item, TransferItem):
            end = _transfer_end_minutes(item)
        if end is not None:
            last_end = end if last_end is None else max(last_end, end)
    return last_end


def _night_window(last_end: int | None) -> tuple[int, int]:
    """夜卡 [start, end)（分钟）：末件结束 +30 分钟起、60 分钟时长；
    空天 21:00 起；越过 23:00 贴 23:00 开卡（末件本身晚于 23:00 则贴
    末件），收尾封顶 23:59（与入住卡 _card_window 同款兜底口径）。"""
    if last_end is None:
        start = 21 * 60
    else:
        start = min(last_end + HOTEL_NIGHT_GAP_MINUTES, 23 * 60)
        if start < last_end:  # 末件晚于 23:00：贴末件，不回拨
            start = last_end
    return start, min(start + HOTEL_NIGHT_MINUTES, 23 * 60 + 59)


def attach_hotel_nights(day_plans: list[DayPlan]) -> list[str]:
    """初次排程时给每一天末尾插「回酒店·夜间休息」卡（2026-11-07 用户
    指令「CREATE NEW SLOT FOR HOTEL IN THE LAST OF THE DAY」）。

    调用时点=v0 排程收口之后（solver/兜底/清算全部完成）——末件时刻
    已定，窗口按最终时链推；绝不挂排程期插（早插的夜卡被当固定窗，
    当天下午 sequencing 全堵死——西湖 day1 排不上实录）。每天一张
    （末件为离程 transfer 的回家日不插，同入住卡「末段回家不插」口径）；
    幂等：已有夜卡的天不重复插。卡不带 poi/坐标/地址——回填与小时链按
    is_hotel_night 跳过（同入住卡口径，防「搜『回酒店』烧配额」）；手输
    酒店名经 set-hotel 端点验证后写回名称+地址+坐标。城=当天**实际睡在
    哪儿**（`itinerary.stay_city`：末段城际腿到达城优先，回落到时刻最晚的
    落脚点，再回落醒来城）——跨城日的夜卡恒落在到达城，不落出发城。
    仅初次排程插入；编辑/修复路径不复活已删卡。
    """
    inserted_days: list[int] = []
    for dp in day_plans:
        if any(is_hotel_night(i) for i in dp.items):
            continue
        # 末件=离程 transfer（到达城不再是任何更晚日子的宿城）：当晚在途/
        # 到家，不插夜卡（同入住卡「末段回家不插」口径）；反之夕发朝至
        # 落在宿城，则夜宿到达城。
        # 2026-11-22（用户实录「第四天西安→北京，酒店应该住北京，测试显示
        # 西安」）：末件按**时链**取（`last_stop` = 结束时刻最晚的非酒店落脚
        # 点），不再读 `items[-1]`——列表顺序是排程相位的副作用，跨城日能吃
        # 到出发城的卡；宿城口径统一走 `itinerary.stay_city`（末段到达城优先，
        # 离程腿不算落脚）。
        stay_scope = {
            _city_key(later.base_city)
            for later in day_plans
            if later.day > dp.day and _city_key(later.base_city)
        }
        last = last_stop(dp.items)
        if is_intercity_transfer(last):
            to_key = _city_key(getattr(last, "to_city", None))
            if not to_key or to_key not in stay_scope:
                continue
        city = stay_city(dp.items, dp.base_city, stay_cities=stay_scope or None)
        last_end = _last_timed_end_minutes(dp)
        s, e = _night_window(last_end)
        dp.items.append(
            VisitItem(
                item_id=f"{HOTEL_NIGHT_ID_PREFIX}-d{dp.day}",
                name=L("🏨 回酒店·夜间休息", "🏨 Return to hotel · night rest"),
                category="hotel",
                city=city,
                day=dp.day,
                start_time=time(s // 60, s % 60),
                end_time=time(e // 60, e % 60),
                duration_minutes=e - s,
                pinned=False,
                soft_pin=True,
            )
        )
        inserted_days.append(dp.day)
    if not inserted_days:
        return []
    return [
        L(
            "每天末尾默认加「回酒店·夜间休息」卡（末件结束约半小时后到店）；"
            "可拖动/改时/删除，点 ✏️ 可验证并填入真实酒店名，点 🏨 订酒店 "
            "走携程/美团/飞猪渠道卡",
            "A 'return to hotel · night rest' card is added at the end of "
            "every day (~30 min after the last stop); drag/retime/delete "
            "freely, tap ✏️ to verify and set a real hotel name, or tap 🏨 "
            "to book via Ctrip/Meituan/Fliggy channel cards",
        )
    ]


def reanchor_hotel_nights(
    day_plans: list[DayPlan], *, keep_ids: set[str] | None = None
) -> None:
    """编辑/修复路径上的夜卡顺延（2026-11-08 西湖 retime 16:00 撞 16:45
    夜卡 → selfrepair 修复链被二次硬冲突耗尽事故）。

    夜卡语义=「当天末件收尾后回酒店休息」，初始排程按末件推窗（见
    attach_hotel_nights）。编辑/修复改动末件时刻后，若末件收尾已越过
    卡面起点，卡须顺延到「末件+30 起 60 分钟」口径——只顺延不回拨
    （用户手拖更早的卡不动），keep_ids 内的卡（本回合被用户拖/改的
    目标）完全不动；不复活已删卡（同 attach 口径）。"""
    keep = keep_ids or set()
    touched: set[int] = set()
    for dp in day_plans:
        card = next((i for i in dp.items if is_hotel_night(i)), None)
        if card is None or card.item_id in keep:
            continue
        s, e = _night_window(_last_timed_end_minutes(dp))
        cur = _minutes_of(card.start_time) if card.start_time else None
        if cur is None or s > cur:
            card.start_time = time(s // 60, s % 60)
            card.end_time = time(e // 60, e % 60)
            card.duration_minutes = e - s
            touched.add(dp.day)
    return touched


# 到达后每天从酒店出发（2026-11-13 用户拍板「到达后每天出发点是 HOTEL.
# 加酒店卡」）：前一晚住店 → 次日开头一张「🏨 从酒店出发」软锚卡。卡占
# 30 分钟（早餐/退房），卡尾到当天首个非酒店件开场预留 30 分钟起程
# （首件提前/酒店坐标写入后由 reanchor_hotel_mornings 回拨）；空天
# 08:30–09:00（日始 9 点前离店）。酒店身份与夜卡双向同步（set-hotel）。
HOTEL_MORNING_ID_PREFIX = "hotel-morning"
HOTEL_MORNING_MINUTES = 30  # 出发卡默认时长（早餐/退房/整理）
HOTEL_MORNING_GAP_MINUTES = 30  # 离店 → 当天首站的路程预留（铁律 7 地板）
# 2026-11-13 用户拍板「早上从 8:30 开始」：从酒店出发的最早时刻。
# 首站 09:00 时卡=08:30–09:00（路程并入卡内，不再前推到 08:00）。
HOTEL_MORNING_EARLIEST_MINUTES = 8 * 60 + 30


#: 出发卡独占日始：08:30 离店 + 30 分钟路程 → 当天首站不早于 09:00
#: （2026-11-14 用户「酒店出发是 8:30」）。
HOTEL_MORNING_READY_MINUTES = HOTEL_MORNING_EARLIEST_MINUTES + HOTEL_MORNING_MINUTES


def _minutes_of(value: time | None) -> int:
    return value.hour * 60 + value.minute if value is not None else 0


def _day_overlaps(dp: DayPlan) -> bool:
    spans = sorted(
        (_minutes_of(i.start_time), _minutes_of(i.end_time))
        for i in dp.items
        if i is not None
        and not is_hotel_morning(i)
        and i.start_time is not None
        and i.end_time is not None
    )
    return any(spans[i][1] > spans[i + 1][0] for i in range(len(spans) - 1))


def _head_access_chain(dp: DayPlan) -> int:
    """当天首件的接驳链分钟（没有班次档案 / 首件是转场件时 0）。

    2026-11-15「TAXI + 引擎接驳腿」：慕田峪这类点从城心出发要 2 小时+，
    08:30 离店 09:00 到景区是假时刻——首件必须按链值顺移。
    """
    timed = sorted(
        [i for i in dp.items if i.start_time is not None and not is_hotel_morning(i)],
        key=lambda i: _minutes_of(i.start_time),
    )
    if not timed or isinstance(timed[0], TransferItem):
        return 0
    try:
        from app.services.poi_access import head_chain_minutes

        # 晨卡口径：08:30 出发 → 到乘车点后取最快一班（时刻表），
        # 与 access_breakdown 的腿值同源，免得卡上时间比腿短半小时。
        return (
            head_chain_minutes(
                timed[0],
                depart_minute=HOTEL_MORNING_EARLIEST_MINUTES,
                morning_rush=True,
            )
            or 0
        )
    except Exception:  # noqa: BLE001 — 档案不可用=维持旧排法
        return 0


def _open_morning_slot(dp: DayPlan, *, head_target: int | None = None) -> bool:
    """把当天首站让到 09:00 之后，给「08:30 离店」的出发卡腾出日始。

    只做纯算术平移（件间隔、营业窗判定、腿时长都不变）：日始 08:30 开场
    的件顺移到 09:00 起，被压住的后续件按「前件尾」最小顺推。07:00 这类
    早于日始的时刻=硬约束（早班车/用户手钉时刻），不挪——调用方回落到「卡贴
    首件」的旧窗口，绝不让卡压住硬时刻件。
    """
    if head_target is None:
        chain = _head_access_chain(dp)
        # 2026-11-16 用户拍板「从酒店出发 08:30」：出发时刻锚在 08:30（晨卡起点），
        # 首件按「08:30 + 接驳链」顺移（慕田峪 142 分钟 → 10:52 起）；晨卡 08:30-
        # 09:00 的 30 分钟是打包/退房窗口，接驳从 08:30 起算。
        head_target = HOTEL_MORNING_EARLIEST_MINUTES + chain
    fixed: list[VisitItem | TransferItem] = []
    early: list[VisitItem | TransferItem] = []
    for item in dp.items:
        if is_hotel_morning(item) or item.start_time is None:
            continue
        hard = (
            getattr(item, "pinned", False)
            and not getattr(item, "soft_pin", False)
            and not getattr(item, "must", False)
        )
        is_early = (
            HOTEL_MORNING_EARLIEST_MINUTES
            <= _minutes_of(item.start_time)
            < max(HOTEL_MORNING_READY_MINUTES, head_target)
        )
        if isinstance(item, TransferItem) or hard:
            if is_early:
                return False  # 早班车/手钉件占住日始：不挪，走旧窗口
            fixed.append(item)
        elif is_early:
            early.append(item)
    if not early:
        return True
    ordered = sorted(
        [i for i in dp.items if i.start_time is not None and not is_hotel_morning(i)],
        key=lambda i: _minutes_of(i.start_time),
    )
    snapshot = [(i, i.start_time, i.end_time) for i in ordered]
    delta = max(HOTEL_MORNING_READY_MINUTES, head_target) - _minutes_of(
        early[0].start_time
    )
    for item in early:
        s = _minutes_of(item.start_time) + delta
        e = (
            _minutes_of(item.end_time) + delta
            if item.end_time is not None
            else s + (item.duration_minutes or HOTEL_MORNING_MINUTES)
        )
        item.start_time = time(s // 60, s % 60)
        item.end_time = time(e // 60, e % 60)
    # 顺推消冲突：前面件被推后压住了后面件，就把后面件抬到前件尾
    for i in range(len(ordered) - 1):
        prev, cur = ordered[i], ordered[i + 1]
        if prev.end_time is None or cur.start_time is None:
            continue
        gap = _minutes_of(prev.end_time) - _minutes_of(cur.start_time)
        if gap <= 0:
            continue
        if (
            getattr(cur, "pinned", False)
            and not getattr(cur, "soft_pin", False)
            and not getattr(cur, "must", False)
        ):
            for it, st, en in snapshot:
                it.start_time, it.end_time = st, en
            return False
        if isinstance(cur, TransferItem):
            for it, st, en in snapshot:
                it.start_time, it.end_time = st, en
            return False
        s = _minutes_of(cur.start_time) + gap
        e = (
            _minutes_of(cur.end_time) + gap
            if cur.end_time is not None
            else s + (cur.duration_minutes or HOTEL_MORNING_MINUTES)
        )
        if e >= 24 * 60:
            for it, st, en in snapshot:
                it.start_time, it.end_time = st, en
            return False
        cur.start_time = time(s // 60, s % 60)
        cur.end_time = time(e // 60, e % 60)
    if _day_overlaps(dp):
        for it, st, en in snapshot:
            it.start_time, it.end_time = st, en
        return False
    return True


def is_hotel_morning(item: object) -> bool:
    """系统每日出发酒店卡识别（item_id 前缀，与 is_hotel_night 同构）。"""
    return isinstance(item, VisitItem) and item.item_id.startswith(
        HOTEL_MORNING_ID_PREFIX
    )


def hotel_morning_label(hotel_name: str | None) -> str:
    """晨卡名：有已验证酒店名时带上店名，否则「今日起点」占位。"""
    hotel = (hotel_name or "").strip()
    if hotel and not hotel.startswith("🏨"):
        return L(f"🏨 从酒店出发（{hotel}）", f"🏨 Depart from hotel ({hotel})")
    return L("🏨 从酒店出发（今日起点）", "🏨 Depart from hotel (today's start)")


def _copy_hotel_identity(src: VisitItem, dst: VisitItem) -> None:
    """酒店身份五件套（poi/地址/营业时间/坐标）整段复制。"""
    dst.poi_id = src.poi_id
    dst.address = src.address
    dst.address_en = src.address_en
    dst.opening_hours = src.opening_hours
    dst.opening_hours_en = src.opening_hours_en
    dst.location = src.location.model_copy() if src.location is not None else None


def _first_timed_item(
    dp: DayPlan, *, skip_placeholders: bool = False
) -> VisitItem | TransferItem | None:
    """当天首个有时刻的行程件（夜卡/晨卡自身不计；无时刻件跳过）。

    skip_placeholders=True 时跳过「午饭/晚饭（自由安排）」占位卡：餐卡不是
    铆钉卡（2026-11-16 用户「餐卡不能算铆钉卡」），晨卡不能从一张可挪可删的
    占位卡倒推出「10:30 才出发」。
    """
    best: VisitItem | TransferItem | None = None
    best_min: int | None = None
    for item in dp.items:
        if is_hotel_morning(item) or is_hotel_night(item):
            continue
        if skip_placeholders and (
            is_lunch_placeholder(item) or is_dinner_placeholder(item)
        ):
            continue
        if item.start_time is None:
            continue
        m = _minutes_of(item.start_time)
        if best_min is None or m < best_min:
            best, best_min = item, m
    return best


def _morning_window(
    first_start: int | None,
    *,
    transfer: bool = False,
    transfer_mode: str | None = None,
    chain: int = 0,
) -> tuple[int, int] | None:
    """晨卡 [start, end)（分钟）：首件开场前预留起程时间，卡占前
    _MINUTES 分钟；空天 08:30–09:00。首件是跨城交通时按铁律 4 的
    90 分钟衔接缓冲预留（否则晨卡贴 17:00 航班会被缓冲闸判硬违规），
    普通行程件按 30 分钟路程预留。放不下（首件过早）None。"""
    gap = (
        departure_buffer_minutes(transfer_mode)
        if transfer
        else HOTEL_MORNING_GAP_MINUTES
    )
    # 酒店没坐标时 travel_gap_needed 算不出腿：用首件的头部接驳链兜底，
    # 否则「2 小时 22 分的慕田峪」会被当成 30 分钟车程，晨卡落到 09:52。
    gap = max(gap, chain)
    end = first_start - gap if first_start is not None else 9 * 60
    # 2026-11-16 上海案（用户「FIRST CARD STARTS AT 10:30 WHICH SHOLD B 8:30」）：
    # 首件晚（11:45 午饭）时旧逻辑把卡贴到首件前 30 分钟 → 10:30 才「出发」。
    # 出发卡是当天起点，不是首件倒推：晚于 09:00 的窗口一律收回 08:30-09:00。
    # 跨城交通日除外——那天卡要贴航班/车次的值机进站缓冲。
    if not transfer and end > HOTEL_MORNING_READY_MINUTES:
        end = HOTEL_MORNING_READY_MINUTES
    start = end - HOTEL_MORNING_MINUTES
    if first_start is not None and start < HOTEL_MORNING_EARLIEST_MINUTES <= end:
        # 最早 08:30 出发：卡压到 08:30 起，与首站贴排（路程并入卡内）。
        start = HOTEL_MORNING_EARLIEST_MINUTES
        end = min(first_start, max(end, start + HOTEL_MORNING_MINUTES))
    if end <= 0 or start < 0:
        return None
    return start, end


def _is_arrival_day(dp: DayPlan) -> bool:
    """首日是否「落地日」：当天有酒店入住卡，或有飞机/火车的城际腿。

    2026-11-15 用户「plan two whole days，start card should be hotel card」：
    整天待在城里的首日既没有落地腿、也没有入住卡——它就是从酒店出发的
    一天，不能再被「首日=落地日」的旧闸整日跳过出发卡。
    """
    if any(is_hotel_checkin(i) for i in dp.items):
        return True
    return any(
        isinstance(i, TransferItem)
        and getattr(i, "mode", None) in ("train", "flight")
        and bool((i.to_city or "").strip())
        for i in dp.items
    )


def _stay_night_card(by_day: dict[int, DayPlan], day: int) -> VisitItem | None:
    """某天「出发点酒店」对应的夜卡：首日=当晚夜卡（前一晚在行程外），
    其余天=前一晚夜卡（没住店/夜车=当天没有出发点）。"""
    if day <= 1:
        return _night_card_of(by_day.get(day))
    return _night_card_of(by_day.get(day - 1))


def _morning_anchor_for(
    dp: DayPlan,
    first: VisitItem,
    from_point: GeoPoint | None,
    city: str | None,
    chosen: str | None = None,
) -> dict | None:
    """晨卡→首站班次锚定（2026-11-16 用户拍板「拿班次时间当硬铆钉，回算出酒店时间」）。

    打车起点与 access_breakdown 同源（a.location or a.anchor_location）：
    已验证酒店=夜卡/晨卡真坐标；占位卡=城心锚（CITY_COORDS，与晨卡兜底锚同源）。
    返回 dict(hotel_start/depart/first_start/...)；非班次件/无时刻表返回 None
    （调用方走旧窗口，绝不让锚定挡排期）。
    """
    if from_point is None:
        try:
            from app.services.weather_open_meteo import CITY_COORDS

            xy = CITY_COORDS.get(str(city or dp.base_city or "").removesuffix("市"))
            if xy:
                from_point = GeoPoint(lon=float(xy[1]), lat=float(xy[0]))
        except Exception:  # noqa: BLE001 — 锚表缺失不影响旧窗口
            from_point = None
    if from_point is None:
        return None
    try:
        return morning_departure_anchor(first, from_point=from_point, chosen=chosen)
    except Exception:  # noqa: BLE001 — 档案/班次库不可用=走旧窗口
        return None


def attach_hotel_mornings(day_plans: list[DayPlan]) -> list[str]:
    """每天以酒店为出发点：给「当晚/前一晚住店」的那天开头插晨卡。

    判定=当天有出发用的夜卡（首日=当晚夜卡，其余天=前一晚夜卡；没住
    酒店/夜车/末段回家不插）；首日若本身是落地日（有入住卡或城际腿）
    不插——那天从落地开始，另有入住卡兜住（2026-11-15 用户拍板：整天
    在城里的两天行程，第1天开头也要是酒店卡）。窗口=当天首个非酒店件
    开场前预留起程（跨城交通按铁律 4 的 90 分钟缓冲）、卡占 30 分钟；
    空天 08:30–09:00。酒店名/地址/坐标从夜卡继承（set-hotel 后由
    sync_hotel_pair 双向续写）。幂等：已有晨卡的天不重复插；编辑/修复
    路径不复活已删卡（同夜卡口径）。
    """
    inserted: list[int] = []
    by_day = {dp.day: dp for dp in day_plans}
    for dp in day_plans:
        if any(is_hotel_morning(i) for i in dp.items):
            continue
        if dp.day <= 1 and _is_arrival_day(dp):
            continue
        night = _stay_night_card(by_day, dp.day)
        if night is None:
            continue
        first = _first_timed_item(dp)
        anchor = None
        if first is not None and not isinstance(first, TransferItem):
            # 首站让到 09:00 之后，卡才能落 08:30-09:00（2026-11-14）
            anchor = _morning_anchor_for(dp, first, night.location, night.city)
            _open_morning_slot(
                dp, head_target=anchor["first_start"] if anchor else None
            )
            first = _first_timed_item(dp)
        if anchor is not None and (
            first is None or _minutes_of(first.start_time) < anchor["first_start"]
        ):
            # 首件是硬钉/固定场次，推不到锚定开场：回落旧窗口（卡贴首件）
            anchor = None
        if anchor is not None:
            # 班次硬铆钉（2026-11-16 用户拍板「拿班次时间当硬铆钉，回算出酒店
            # 时间」）：晨卡起点=班次−打车(含早高峰)，恒准点赶上、候车归零；
            # 首站开场已由 _open_morning_slot 推到「班次+车上+落客」。
            s = anchor["hotel_start"]
            e = s + HOTEL_MORNING_MINUTES
        else:
            window = _morning_window(
                _minutes_of(first.start_time) if first is not None else None,
                transfer=isinstance(first, TransferItem),
                transfer_mode=getattr(first, "mode", None),
                chain=(
                    0 if isinstance(first, TransferItem) else _head_access_chain(dp)
                ),
            )
            if window is None:
                continue
            s, e = window
        card = VisitItem(
            item_id=f"{HOTEL_MORNING_ID_PREFIX}-d{dp.day}",
            name=hotel_morning_label(night.name),
            category="hotel",
            city=(night.city or dp.base_city or "").strip(),
            day=dp.day,
            start_time=time(s // 60, s % 60),
            end_time=time(e // 60, e % 60),
            duration_minutes=e - s,
            pinned=False,
            soft_pin=True,
        )
        _copy_hotel_identity(night, card)
        if card.location is None:
            # 酒店占位卡没有坐标时，给一个城心锚（与 head_chain_minutes 同源）：
            # 「距下一站」腿/接驳时间与成本才显示得出来（2026-11-16 用户拍板）。
            try:
                from app.services.weather_open_meteo import CITY_COORDS

                xy = CITY_COORDS.get(
                    str(card.city or dp.base_city or "").removesuffix("市")
                )
                if xy:
                    card.anchor_location = GeoPoint(lon=float(xy[1]), lat=float(xy[0]))
            except Exception:  # noqa: BLE001 - 锚表缺失不影响主流程
                pass
        dp.items.insert(0, card)
        inserted.append(dp.day)
    if not inserted:
        return []
    uniq = sorted(set(inserted))
    return [
        L(
            "到达后每天从酒店出发：第{}天开头默认加「🏨 从酒店出发」卡"
            "（前一晚住店→次日以酒店为起点，出发前预留约30分钟到首站；"
            "可拖动/改时/删除，点 ✏️ 可验证酒店名）".format(
                "、".join(str(d) for d in uniq)
            ),
            "From arrival onward every day starts at the hotel: a "
            "'🏨 Depart from hotel' card is added at the start of day(s) {} "
            "(the default departure point after a hotel night, with ~30 min "
            "reserved for the ride to the first stop; drag/retime/delete "
            "freely, tap ✏️ to verify the hotel name)".format(
                ", ".join(str(d) for d in uniq)
            ),
        )
    ]


def sync_stay_cities(day_plans: list[DayPlan]) -> int:
    """交付边界保险闸：夜卡/晨卡城市拨回「实际睡哪儿」（2026-11-22 用户实录
    「第四天西安→北京，酒店应该住北京，测试显示西安。第五天早上也是从北京
    酒店出发，测试结果是从西安酒店出发」）。

    引擎缝物化的酒店卡在排程期就落了城（当日多数城，跨城日=出发城），
    `attach_hotel_nights` 因「已有夜卡」幂等跳过、改不到它；本闸在夜卡/晨卡
    都落定后统一收口：夜卡城=当天晚宿城，晨卡城=前一晚夜卡城。只改占位卡
    （无 poi/地址/坐标）；用户手输验证过的真实酒店一律不动。返回改写卡数，
    幂等（干净盘面 0）。

    2026-11-22 二拍（用户「D5 晨卡时刻仍是 05:15（慕田峪远郊锚，reanchor 只
    回拨不后移）」）：城一变，晨卡上的**时刻**就是旧城算出来的——05:15 =
    「08:30 班车 − 西安酒店→前门打车 195 分」。换城后 reanchor 只回拨不后移，
    这张早于日始的卡再也回不到 08:30，只能一直挂着 05:15。故拨正城市的晨卡
    同步把时刻复位到日始窗口（08:30-09:00），当天再走一次 reanchor：需要更早
    离店（班次锚）由它回拨，不需要就停在日始。
    """
    before = {
        m.item_id: m.city
        for dp in day_plans
        for m in dp.items
        if is_hotel_morning(m) and _hotel_placeholder(m)
    }
    fixed = apply_stay_cities(day_plans)
    if not fixed:
        return fixed
    for dp in day_plans:
        card = _morning_card_of(dp)
        if card is None or card.item_id not in before:
            continue
        if (card.city or "").strip() == (before[card.item_id] or "").strip():
            continue
        # 城变了=旧时刻作废：先复位日始窗口，再让当天 reanchor 按班次锚回拨。
        card.start_time = time(
            HOTEL_MORNING_EARLIEST_MINUTES // 60, HOTEL_MORNING_EARLIEST_MINUTES % 60
        )
        card.end_time = time(
            HOTEL_MORNING_READY_MINUTES // 60, HOTEL_MORNING_READY_MINUTES % 60
        )
        card.duration_minutes = HOTEL_MORNING_MINUTES
        reanchor_hotel_mornings([dp])
    return fixed


def _day_with(day_plans: list[DayPlan], day: int) -> DayPlan | None:
    return next((dp for dp in day_plans if dp.day == day), None)


def paired_hotel_card(day_plans: list[DayPlan], item: object) -> VisitItem | None:
    """同段住宿的另一端：夜卡 d ↔ 次日晨卡 d+1。"""
    if not isinstance(item, VisitItem):
        return None
    if is_hotel_night(item):
        nxt = _day_with(day_plans, item.day + 1)
        if nxt is None:
            return None
        return next((i for i in nxt.items if is_hotel_morning(i)), None)
    if is_hotel_morning(item):
        # 首日晨卡没有「前一晚」夜卡：配对当晚夜卡（整段的出发点酒店）
        src_day = item.day if item.day <= 1 else item.day - 1
        prev = _day_with(day_plans, src_day)
        if prev is None:
            return None
        return next((i for i in prev.items if is_hotel_night(i)), None)
    return None


def sync_hotel_pair(
    day_plans: list[DayPlan], item: object, *, hotel_name: str
) -> VisitItem | None:
    """set-hotel 写回后同步同段住宿的另一端（2026-11-13 每天出发点
    是 HOTEL）：夜卡写入 → 次日晨卡继承名称/地址/坐标；晨卡写入 →
    前一晚夜卡同步。晨卡名恒为「🏨 从酒店出发（酒店名）」，夜卡名=
    酒店名（两端一致，用户下次点 ✏️ 不会误把前缀当店名）。"""
    pair = paired_hotel_card(day_plans, item)
    if pair is None or not isinstance(item, VisitItem):
        return None
    _copy_hotel_identity(item, pair)
    pair.city = (item.city or pair.city or "").strip()
    if is_hotel_morning(item):
        pair.name = hotel_name.strip()
        item.name = hotel_morning_label(hotel_name)
    else:
        pair.name = hotel_morning_label(hotel_name)
    return pair


def _morning_window_exact(dp: DayPlan) -> bool:
    """当天晨窗是否「唯一解」——离店时刻不由用户偏好决定（2026-11-22）。

    首件是城际/班车转场件，或当天本来就是空天：离店要么贴着班次倒推
    （铁律 4 的缓冲），要么就是日始 08:30，没有「我想更早」的余地。
    """
    first = _first_timed_item(dp, skip_placeholders=True)
    return first is None or isinstance(first, TransferItem)


def _day_has_live_early_anchor(dp: DayPlan) -> bool:
    """当天是否还有「撑得住日始（08:30）前离店」的活锚。

    晨卡早于日始只在两类情况下成立：首件是转场件（离港值机缓冲）、或
    当天有早于 09:00 的官方场次（升旗 fixed_sessions——07:27 旗 →
    06:27 离店是设计内正确）。点选过班次 / 引擎接驳卡在场的天一律视为
    有锚（点选值是用户权威，残值复位不碰）。
    """
    first = _first_timed_item(dp, skip_placeholders=True)
    if first is None or isinstance(first, TransferItem):
        return True
    for it in dp.items:
        if getattr(it, "access_chosen_depart", None) or getattr(
            it, "access_chosen_return", None
        ):
            return True
        if str(getattr(it, "item_id", "") or "").startswith(OUTBOUND_CARD_PREFIX):
            return True
        sessions = getattr(it, "fixed_sessions", None)
        if sessions:
            try:
                earliest = min(_minutes_of(t) for t in sessions)
            except Exception:  # noqa: BLE001 — 场次脏值=保守当有锚
                return True
            if earliest - HOTEL_MORNING_GAP_MINUTES < HOTEL_MORNING_EARLIEST_MINUTES:
                return True
    return False


def _stale_early_morning(card: VisitItem, dp: DayPlan, cur_end: int, end: int) -> bool:
    """晨卡（占位或已验证）上「早于日始、又没有锚撑着」的时刻 = 旧锚残值，允许后移。

    2026-11-22 用户实录「D5 晨卡时刻仍是 05:15（慕田峪远郊锚，reanchor 只
    回拨不后移）」：05:15 = 「08:30 班车 − 西安酒店→前门打车 195 分」，是按
    **错城**算出来的离店时刻。城被拨正的那天由 `sync_stay_cities` 复位时刻，
    这里先兜「窗唯一」的天（首件是城际/班车转场件、或空天）：那种天离店
    没有偏好的余地，早于日始的占位卡只能是旧锚残值。

    2026-11-30 续（用户实录「DAY7 首站故宫，酒店出发 06:27」）：景点日也
    兜——06:27 = 「07:27 升旗 − 30 − 30」，升旗卡被移除后首站变故宫
    09:00，残值永挂（06:57 出发 + 33 分车程 = 07:30 到场空等 90 分钟）。
    景点日放行过用户权威三闸 + 活锚检查（`_day_has_live_early_anchor`）：
      ① 占位卡或已验证酒店卡皆放行（2026-11-30 二拍 用户拍板：残值时刻
         复位扩大到已验证酒店——只动时刻，身份/名称/坐标永不动）；
      ② 现时刻早于日始 08:30，且重算窗口更晚；
      ③ 卡未钉住（pinned）、未 depart_locked（用户改过离店时刻）、
         未 access_chosen_depart（点选过班次）；
      ④ 当天确无活锚（转场件 / 早于 09:00 的场次 / 点选班次 / 引擎接驳卡）。
    """
    # ① 拍板续（2026-11-30 二拍）：占位卡与已验证酒店卡皆放行——残值
    #    时刻复位只动时刻；身份/名称/坐标永不动（sync_stay_cities 契约
    #    不变）。已验证卡按真实坐标重算：真远郊的诚实早出发由数学保住
    #    （need 大 → 重算 end 不晚于现值 → 本函数首闸就挡住）。
    if end <= cur_end:
        return False
    if card.start_time is None:
        return False
    if _minutes_of(card.start_time) >= HOTEL_MORNING_EARLIEST_MINUTES:
        return False
    if _morning_window_exact(dp):
        return True
    if getattr(card, "pinned", False):
        return False
    if getattr(card, "depart_locked", False):
        return False
    if getattr(card, "access_chosen_depart", None):
        return False
    return not _day_has_live_early_anchor(dp)


def reanchor_hotel_mornings(
    day_plans: list[DayPlan], *, keep_ids: set[str] | None = None
) -> None:
    """编辑/设置酒店后的晨卡回拨（2026-11-13「每天出发点是 HOTEL」）。

    晨卡语义=「离店去当天首站」：首件开场或酒店坐标变化后，卡尾须
    回到「首件 − max(30, 实际打车腿)」（首件是跨城交通则按铁律 4 的
    90 分钟衔接缓冲），卡占前 30 分钟。只回拨不后移（用户手拖更早的
    卡不动）；例外=占位卡落在「窗唯一」的天（`_morning_window_exact`：
    首件是转场件/空天），早于日始的旧锚允许后移（2026-11-22 用户
    「D5 晨卡仍是 05:15」）；keep_ids 内的卡（本回合被用户拖/改的目标）
    完全不动；不复活已删卡（同夜卡 reanchor 口径）。
    """
    keep = keep_ids or set()
    touched: set[int] = set()
    for dp in day_plans:
        card = next((i for i in dp.items if is_hotel_morning(i)), None)
        if card is None or card.item_id in keep:
            continue
        # 餐占位不是铆钉（2026-11-16）：首件按真实件算，只有餐占位的天=08:30
        first = _first_timed_item(dp, skip_placeholders=True)
        anchor = None
        if first is not None and not isinstance(first, TransferItem):
            anchor = _morning_anchor_for(
                dp,
                first,
                card.location or getattr(card, "anchor_location", None),
                card.city,
                chosen=getattr(card, "access_chosen_depart", None),
            )
            if _open_morning_slot(
                dp, head_target=anchor["first_start"] if anchor else None
            ):
                touched.add(dp.day)
            first = _first_timed_item(dp)
        if anchor is not None and (
            first is None or _minutes_of(first.start_time) < anchor["first_start"]
        ):
            # 首件是硬钉/固定场次，推不到锚定开场：回落旧窗口（卡贴首件）
            anchor = None
        if anchor is not None:
            # 班次硬铆钉（2026-11-16 用户拍板）：晨卡起点=班次−打车(含早高峰)，
            # 卡占 30 分钟；幂等（已在锚定窗口则不再写）。
            start = anchor["hotel_start"]
            end = start + HOTEL_MORNING_MINUTES
            if (
                _minutes_of(card.start_time) == start
                and _minutes_of(card.end_time) == end
            ):
                continue
            card.start_time = time(start // 60, start % 60)
            card.end_time = time(end // 60, end % 60)
            card.duration_minutes = HOTEL_MORNING_MINUTES
            touched.add(dp.day)
            continue
        if first is None:
            # 空天（2026-11-13 续）：当天已无可排件，卡回日始前
            # 08:30–09:00——与初次插入的空天窗口同口径，不留在
            # 首件被挪走前的旧时刻。
            end = 9 * 60
        else:
            need = (
                departure_buffer_minutes(getattr(first, "mode", None))
                if isinstance(first, TransferItem)
                else HOTEL_MORNING_GAP_MINUTES
            )
            if (
                card.location is not None
                and isinstance(first, VisitItem)
                and first.location is not None
            ):
                gap = travel_gap_needed(card, first)
                if gap is not None:
                    need = max(need, gap)
            else:
                # 酒店卡没坐标（占位/未验证店名）：按首件头部接驳链兜底。
                need = max(need, _head_access_chain(dp))
            first_start = _minutes_of(first.start_time)
            end = first_start - need
            # 同 _morning_window（2026-11-16 上海案）：出发卡是当天起点，
            # 不从「晚首件 − 路程」倒推出一张 10:30 的卡。
            if not isinstance(first, TransferItem):
                end = min(end, HOTEL_MORNING_READY_MINUTES)
        start = end - HOTEL_MORNING_MINUTES
        if start < HOTEL_MORNING_EARLIEST_MINUTES <= end:
            # 最早 08:30 离店（2026-11-14）：卡压到日始，与首站贴排
            start = HOTEL_MORNING_EARLIEST_MINUTES
            end = max(end, start + HOTEL_MORNING_MINUTES)
        if end <= 0 or start < 0:
            continue
        cur_end = _minutes_of(card.end_time) if card.end_time is not None else None
        if cur_end is not None and cur_end <= end:
            # 只回拨不后移（保护手拖，2026-11-13）；占位卡的旧锚例外，见
            # `_stale_early_morning`（2026-11-22 用户「D5 晨卡仍是 05:15」）。
            if not _stale_early_morning(card, dp, cur_end, end):
                continue
        card.start_time = time(start // 60, start % 60)
        card.end_time = time(end // 60, end % 60)
        card.duration_minutes = HOTEL_MORNING_MINUTES
        touched.add(dp.day)
    return touched


# ---------------------------------------------------------------- 住宿段收口
# 2026-11-13「到达后每天出发点是 HOTEL. 加酒店卡」续（同日二拍）：
# ① 一次 ✏️ 铺开整段住宿——同城连续夜里的占位夜卡/晨卡一起写上同一家
#    酒店（验证过别家酒店的卡不动），不必逐晚重复输入；
# ② 夜卡被删/被移除后，次日「从酒店出发」不再成立——孤儿晨卡在编辑/
#    删除回合清理，不复活、不新建；
# ③ 编辑/删除回合统一顺延（夜卡贴末件、晨卡回拨首件），酒店卡作为软锚
#    不挡用户改时/挪卡。
def _night_card_of(dp: DayPlan | None) -> VisitItem | None:
    if dp is None:
        return None
    return next((i for i in dp.items if is_hotel_night(i)), None)


def _morning_card_of(dp: DayPlan | None) -> VisitItem | None:
    if dp is None:
        return None
    return next((i for i in dp.items if is_hotel_morning(i)), None)


def _same_hotel(a: VisitItem, b: VisitItem) -> bool:
    """同一家酒店判定：poi 优先、地址/坐标兜底（手工验证可能无 poi）。"""
    if a.poi_id and b.poi_id:
        return a.poi_id == b.poi_id
    if a.address and b.address:
        return a.address == b.address
    if a.location is not None and b.location is not None:
        return a.location.lon == b.location.lon and a.location.lat == b.location.lat
    return False


def _hotel_placeholder(card: VisitItem) -> bool:
    """系统占位卡（从未验证过真实酒店）：无 poi/地址/坐标。"""
    return not card.poi_id and not card.address and card.location is None


def hotel_stay_bounds(day_plans: list[DayPlan], night_day: int) -> tuple[int, int]:
    """同段住宿的夜卡日区间 [start, end]：连续日期 + 夜卡同城即同一段，
    换城/断日/某天没住店即分段。"""
    by_day = {dp.day: dp for dp in day_plans}
    night = _night_card_of(by_day.get(night_day))
    if night is None:
        return night_day, night_day
    city = _city_key(night.city)
    start = end = night_day
    while True:
        prev = _night_card_of(by_day.get(start - 1))
        if prev is None or _city_key(prev.city) != city:
            break
        start -= 1
    while True:
        nxt = _night_card_of(by_day.get(end + 1))
        if nxt is None or _city_key(nxt.city) != city:
            break
        end += 1
    return start, end


def sync_hotel_stay(
    day_plans: list[DayPlan], item: object, *, hotel_name: str
) -> tuple[VisitItem | None, int]:
    """set-hotel 写回后铺开整段住宿：先按夜卡↔晨卡对写回（sync_hotel_pair
    口径），再把同段住宿里所有占位夜卡/晨卡补上同一家酒店——一次 ✏️
    全段生效。已写入别家酒店（有 poi/地址/坐标）的卡一律不动。
    返回（配对卡, 额外铺开的卡数）。"""
    pair = sync_hotel_pair(day_plans, item, hotel_name=hotel_name)
    if not isinstance(item, VisitItem):
        return pair, 0
    night_day = item.day if is_hotel_night(item) else item.day - 1
    by_day = {dp.day: dp for dp in day_plans}
    if _night_card_of(by_day.get(night_day)) is None:
        return pair, 0
    start, end = hotel_stay_bounds(day_plans, night_day)
    filled = 0
    same_ids = {id(item)}
    for d in range(start, end + 1):
        night = _night_card_of(by_day.get(d))
        if night is not None and night is not item and _hotel_placeholder(night):
            _copy_hotel_identity(item, night)
            night.name = hotel_name.strip()
            same_ids.add(id(night))
            filled += 1
        # 晨卡跟随「它自己那一晚」的酒店：那一晚已写上同一家（本次铺开
        # 或原本就是同一 poi）才补晨卡——夜卡写过别家酒店的，次日晨卡
        # 不得被本段另一家酒店覆盖。
        same_hotel = bool(night is not None) and (
            id(night) in same_ids or (night is not item and _same_hotel(night, item))
        )
        if same_hotel and night is not None:
            # 首日晨卡没有「前一晚」夜卡：它归本段起点当晚的夜卡
            morning = _morning_card_of(by_day.get(d if d <= 1 else d + 1))
            if (
                morning is not None
                and morning is not item
                and _hotel_placeholder(morning)
            ):
                _copy_hotel_identity(item, morning)
                morning.name = hotel_morning_label(hotel_name)
                filled += 1
    return pair, filled


def drop_orphan_hotel_mornings(day_plans: list[DayPlan]) -> list[str]:
    """清理「前一晚没有夜卡」的晨卡：夜卡被删/被移除后，次日「从酒店
    出发」不再成立——只清系统卡，不复活、不新建。返回被移除的 item_id。"""
    by_day = {dp.day: dp for dp in day_plans}
    dropped: list[str] = []
    for dp in day_plans:
        if dp.day > 1:
            prev = by_day.get(dp.day - 1)
            if prev is None or _night_card_of(prev) is not None:
                continue
        elif _night_card_of(dp) is not None:
            continue  # 首日：出发点=当晚夜卡，夜卡还在就不清理
        for card in [i for i in dp.items if is_hotel_morning(i)]:
            dp.items.remove(card)
            dropped.append(card.item_id)
    return dropped


def reanchor_hotel_cards(
    day_plans: list[DayPlan], *, keep_ids: set[str] | None = None
) -> list[str]:
    """编辑/删除回合的酒店卡统一顺延：夜卡按末件顺延 → 孤儿晨卡清理 →
    晨卡按首件回拨（只回拨不后移，keep_ids 内的用户目标卡完全不动）。
    返回被清理的晨卡 id。"""
    reanchor_hotel_nights(day_plans, keep_ids=keep_ids)
    dropped = drop_orphan_hotel_mornings(day_plans)
    morning_days = reanchor_hotel_mornings(day_plans, keep_ids=keep_ids)
    # 晨卡时刻变了，展示位置要跟着变（当天第一张）——只挪晨卡本身，
    # 不动景点/夜卡的相对顺序：整日按时间重排会让相邻关系变化，把原本
    # 被夜卡隔开的跨城腿程暴露成硬违例（2026-11-13 沪→蓉 2 日夹具实录）。
    for dp in day_plans:
        if dp.day in morning_days:
            card = _morning_card_of(dp)
            if card is not None and dp.items and dp.items[0] is not card:
                dp.items.remove(card)
                dp.items.insert(0, card)
    return dropped
