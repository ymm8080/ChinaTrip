"""Intraday leg annotation (v2.4.3 §5 行程时间轴, product rule 2026-10-19).

annotate_legs() fills each VisitItem's display-only leg fields:
distance_to_next_km = straight-line (haversine) distance to the NEXT visit
of the same day, next_walk_minutes = walk estimate for that leg (×1.3
detour factor at 80 m/min), leg_source = "estimate". An intercity
TransferItem breaks the chain — the transfer card already describes that
leg. Pure function: no I/O, no LLM; idempotent, so it can run after every
plan mutation (solver output and LLM reranks never carry the fields).

leg_pairs() exposes the same chain to the agent's amap enrichment
(/v3/direction/walking — the nav module's engine, with POI-id snapping —
replaces the estimate with measured walking legs; leg_source flips to
"amap").
"""

import json
from datetime import time as dt_time
from pathlib import Path

from app.services.itinerary.fares import (
    LONG_HAUL_NOTE_KM,
    TAXI_DETOUR_FACTOR,
    access_fare_estimate,
    estimate_taxi_fare,
)
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    TransferItem,
    VisitItem,
)
from app.services.itinerary.rules import (
    HOTEL_MISSING_LEG_MINUTES,
    MORNING_RUSH_EXTRA_MINUTES,
    SAME_VENUE_KM,
    SCHEDULED_ACCESS_MODES,
    SHUTTLE_BOARD_BUFFER_MINUTES,
    TAXI_HAIL_MINUTES,
    TAXI_WALK_MAX_KM,
    TRAVEL_MIN_PER_KM,
    _access_profile,
    _is_morning_hotel,
    access_breakdown,
    haversine_km,
    taxi_leg_min,
    travel_gap_needed,
)
from app.services.lang_ctx import L
from app.services.restaurants import is_dinner_placeholder, is_lunch_placeholder

DETOUR_FACTOR = 1.3  # straight-line -> walking-route correction
WALK_METERS_PER_MINUTE = 80.0  # ≈ 4.8 km/h sightseeing pace
MIN_LEG_KM = 0.05  # below this the two stops are effectively co-located


def _has_return_chain(item: VisitItem) -> bool:
    """卡上是否已挂回城明细（direction=return）。

    R39d：守卫不能用「next_leg_minutes 非空」——同址午饭/晚饭会先挂一条
    0.0 km 步行腿，把回城段整段挡掉（朱家角 40km 打车回城实报回归）。
    """
    detail = getattr(item, "next_leg_detail", None)
    return bool(isinstance(detail, dict) and detail.get("direction") == "return")


def _point(item: VisitItem) -> GeoPoint | None:
    """Leg math point: real POI coords, else a meal card's inherited anchor."""
    return item.location or item.anchor_location


# 占位卡随锚继承的窗口字段（2026-11-16「回城也是一样的接驳三段」）：
# 卡上没有就按 (city, name) 查一次班次库（wish 快路径不经过 attach_access，
# 只靠 profile 档案算链，窗口字段得在这里补——否则专线行没有线名/落点）。
_ACCESS_WINDOW_ATTRS = (
    "access_service_name",
    "access_boarding_stop",
    "access_alight_stop",
    "access_operator",
    "access_depart_first",
    "access_depart_last",
    "access_ride_minutes",
    "access_return_last",
    "access_fare_text",
    "access_depart_times",
    "access_return_times",
    "access_ticket_url",
    "access_official_url",
)


def _service_window(item: VisitItem) -> dict:
    """班次点窗口字段：卡上有就原样；没有就按 (city, name) 查班次库。

    返回的键都是 VisitItem 上的 access_* 名，值可直接 setattr 回卡。
    """
    window = {attr: getattr(item, attr, None) for attr in _ACCESS_WINDOW_ATTRS}
    if window.get("access_service_name"):
        return window
    try:
        from app.services import access_services

        svc = access_services.fastest_service(
            getattr(item, "city", None), item.name, arrive_boarding=9 * 60
        )
    except Exception:  # noqa: BLE001 - 班次库不可用=不挂窗口
        svc = None
    if svc is None:
        return window
    return {
        "access_service_name": svc.service_name,
        "access_boarding_stop": svc.boarding_stop,
        "access_alight_stop": svc.alight_stop,
        "access_operator": svc.operator,
        "access_depart_first": svc.first_departure(),
        "access_depart_last": svc.last_departure(),
        "access_ride_minutes": svc.ride_minutes,
        "access_return_last": svc.return_last,
        "access_fare_text": svc.fare_text(),
        "access_depart_times": [
            f for m in svc.departures() if (f := access_services.fmt_minutes(m))
        ],
        "access_return_times": [
            f for m in svc.returns() if (f := access_services.fmt_minutes(m))
        ],
        "access_ticket_url": svc.ticket_url or svc.official_url,
        "access_official_url": svc.official_url or svc.ticket_url,
    }


def resolve_meal_anchors(plan: ItineraryPlan) -> ItineraryPlan:
    """Re-anchor blank meal cards (午饭/晚饭自由安排) on the previous stop.


    2026-11-13 用户指令「BLANK LUNCH CARD 默认取上一站地址」：占位餐卡没有
    POI，卡面地址与「距下一站」腿都从当天前一落脚点继承。每次调用按当前
    顺序重算（幂等）——占位卡被拖到别处/其前面插入新条目，锚自动跟到新的
    前一站；跨城交通卡之后或当天首件没有可继承的落脚点则一律清空，绝不把
    出发城地址带过换乘卡。

    2026-11-16 晚饭例外（用户拍板「当晚餐没有地址取下一个景点的地址，那就是
    酒店」）：占位晚饭若前站是远郊班次点、后站是市区落脚点（酒店），锚改取
    后站——景区散场后的晚饭跟着回城走，回城腿才从景区卡起算。
    """
    for day in plan.days:
        items = day.items
        for idx, item in enumerate(items):
            if not isinstance(item, VisitItem) or not item.anchor_from_prev:
                continue
            prev_loc: VisitItem | None = None
            for back in range(idx - 1, -1, -1):
                cand = items[back]
                if isinstance(cand, TransferItem):
                    break  # 换乘卡断锚：绝不把出发城地址带过换乘卡
                if cand.location is not None:
                    prev_loc = cand
                    break
            anchor = prev_loc
            next_loc: VisitItem | None = None
            for fwd in range(idx + 1, len(items)):
                cand = items[fwd]
                if isinstance(cand, TransferItem):
                    break
                if _point(cand) is not None:
                    next_loc = cand
                    break
            # 晚饭占位默认跟着「下一站」吃（2026-11-16 用户拍板「当晚餐没有
            # 地址取下一个景点的地址，那就是酒店」）：景区散场后的晚饭不留在
            # 景区——锚到下一站（酒店），回城腿才会从景区散场起算。
            if (
                # R13m：占位晚饭判定改 is_dinner_placeholder（R12-M 同款双
                # id 族口径）——引擎占位卡 meal-dinner-<day> 此前不被
                # food-dinner-ph* 字面前缀认出，锚不到下一站（市区落脚点），
                # 散场后的晚饭错锚在远郊点上。
                is_dinner_placeholder(item)
                and prev_loc is not None
                and next_loc is not None
            ):
                mode_p, _tp, service_p, _wp, _lp = _access_profile(prev_loc)
                mode_n, _tn, service_n, _wn, _ln = _access_profile(next_loc)
                if (
                    mode_p in SCHEDULED_ACCESS_MODES
                    and service_p
                    and mode_n not in SCHEDULED_ACCESS_MODES
                ):
                    anchor = next_loc
            # 先午餐后游览（2026-11-17 用户拍板「到景区先吃午饭再游玩」）：
            # 换序后午饭占位排在同址观光卡前、前面又没有可继承的落脚点
            # （晨卡无坐标）——锚改取后站（观光卡），地址/接驳档案随锚，
            # 否则每次 annotate 都会把午饭地址清空。
            # 2026-11-17 慕田峪案：午饭排在远郊观光卡前时，锚一律取后站
            # （远郊点）——即使前面有市区落脚点（老舍茶馆），否则午饭
            # 地址/接驳档案被锚到城里，卡面与腿时刻脱节。
            # 2026-11-17 慕田峪案：午饭排在远郊观光卡前时，锚一律取后站
            # （远郊点）——即使前面有市区落脚点（老舍茶馆），否则午饭
            # 地址/接驳档案被锚到城里，卡面与腿时刻脱节。
            # 2026-12-05 回归：e629d200 曾在这里追加「and prev_loc is None」做
            # 「锚点判定收紧」，但那一收紧把 remote_next 这一支也一并否掉——
            # 前面有市内落脚点（老舍茶馆）时午饭不再锚到慕田峪，正是慕田峪案
            # 要修的形态（test_legs_lunch_anchor_prefers_remote_next_stop /
            # test_legs_pre_remote_lunch_transparent_outbound_shuttle_restored /
            # test_read_gate_reannotates_stale_legs_after_hotfix 三例转红）。
            # 「前站有落脚点就不改锚」已由 remote_next 判据表达，故删除该守卫。
            _mode_n, _t_n, _svc_n, _w_n, _l_n = (
                _access_profile(next_loc)
                if next_loc is not None
                else (None, None, None, None, None)
            )
            remote_next = bool(
                next_loc is not None
                and (
                    _mode_n in SCHEDULED_ACCESS_MODES
                    or getattr(next_loc, "remote", False)
                )
            )
            if (
                str(item.item_id or "").startswith("food-lunch-ph")
                and (anchor is None or remote_next)
                and next_loc is not None
                and item.start_time is not None
                and next_loc.start_time is not None
                and _clock_minutes(item.start_time)
                <= _clock_minutes(next_loc.start_time)
            ):
                anchor = next_loc
            # 2026-11-16 上海朱家角案：远郊末站之后的晚饭不留在景区（打车回城
            # 再吃）——前站离城市锚点 ≥ TAIL_RETURN_MIN_KM、后面又没有真实下一站
            # 时清锚，别把 19:00 的晚饭写在景区停车场地址上。
            if (
                str(item.item_id or "").startswith("food-dinner-ph")
                and anchor is not None
                and anchor is prev_loc
                and next_loc is None
            ):
                _prev_pt = _point(anchor)
                _city_pt, _city_name = _day_city_anchor(day)
                if (
                    _prev_pt is not None
                    and _city_pt is not None
                    and haversine_km(_prev_pt, _city_pt) >= TAIL_RETURN_MIN_KM
                ):
                    anchor = None
            anchor_pt = _point(anchor) if anchor is not None else None
            if anchor is not None and anchor_pt is not None:
                item.address = anchor.address
                item.address_en = anchor.address_en
                item.anchor_location = anchor_pt
                # 接驳档案随锚走：占位餐卡锚在班次点上时继承该站的返程链
                # 字段（2026-11-16「回城三段」）；档案优先用规则层解析值
                # （卡上没有也能吃 profile）。
                mode, boarding, service, wait, last_mile = _access_profile(anchor)
                item.access_mode = mode
                item.access_boarding = boarding
                item.access_service_minutes = service or None
                item.access_wait_minutes = wait
                item.access_last_mile_minutes = last_mile
                for attr, val in _service_window(anchor).items():
                    setattr(item, attr, val)
            else:
                item.address = None
                item.address_en = None
                item.anchor_location = None
                item.access_mode = None
                item.access_boarding = None
                item.access_service_minutes = None
                item.access_wait_minutes = None
                item.access_last_mile_minutes = None
                for attr in _ACCESS_WINDOW_ATTRS:
                    setattr(item, attr, None)
    return plan


def _next_point_after(items: list, idx: int) -> GeoPoint | None:
    """idx 之后第一张带坐标的非换乘卡的坐标（换乘卡断链 → None）。"""
    for cand in items[idx + 1 :]:
        if isinstance(cand, TransferItem):
            return None
        pt = _point(cand)
        if pt is not None:
            return pt
    return None


def _hotel_depart_point(item: VisitItem) -> GeoPoint | None:
    """酒店晨卡的城市锚（R39，2026-11-25 用户令「酒店到第一个景点也要有

    交通腿」）：占位晨卡没有坐标，按当天所在城市的中心点当出发点——晨卡
    city=当天 base_city（跨城日随宿主城落）。真酒店带坐标时照旧走
    :func:`_point` 的真坐标，不进这里。"""
    if not str(getattr(item, "item_id", "") or "").startswith("hotel-morning"):
        return None
    from app.services.weather_open_meteo import CITY_COORDS

    anchor = CITY_COORDS.get(str(getattr(item, "city", None) or "").removesuffix("市"))
    if anchor is None:
        return None
    return GeoPoint(lon=anchor[1], lat=anchor[0])


def _depart_point(last: VisitItem | None) -> GeoPoint | None:
    """出发卡的位置：普通卡/锚定餐卡取自身或锚点，酒店晨卡取城市锚。"""
    if last is None:
        return None
    return _point(last) or _hotel_depart_point(last)


def leg_pairs(plan: ItineraryPlan) -> list[tuple[VisitItem, VisitItem, float]]:
    """Adjacent same-day visit pairs worth measuring, with straight-line km.

    Untimed cards break the chain (2026-11-03 Day4 show→park case): a leg
    into an unscheduled item is meaningless and rendered as an absurd
    night travel (a 949-minute leg from a 19:30 show to a forest park).

    同址占位餐卡照常进链（2026-11-17 用户口径「从朱家角到豫园是午饭之后，
    距离下一站应该放在午饭后，而不是朱家角」）：锚在本站的午饭/晚饭卡成为
    新的出发卡——0 公里到锚不成腿，去下一站的腿挂在餐卡上（餐后出发）。
    无坐标卡（没锚的占位卡）仍不吃链：腿直接连到再下一个带地址的卡。
    「贴下一站」的午饭占位卡不吃链（2026-11-17 慕田峪复验案）：先午餐后
    游览把午饭锚到远郊点上、排在远郊卡之前——它在链上透明，去程腿直接连
    前站 → 远郊点（班次链照常）；不透明的话去程对是「前站 → 饭卡(=远郊点)」，
    占位卡不是合法目的地（access_breakdown 只肯给返向链）→ 退化成打车 59km
    去吃饭，专线整段消失。晚饭占位不在其列：远郊散场后的晚饭锚在回城
    下一站（酒店）上，2026-11-16 拍板的回城链 next_stop=晚饭 口径不动。"""
    out: list[tuple[VisitItem, VisitItem, float]] = []
    for day in plan.days:
        items = day.items
        last: VisitItem | None = None
        for idx, item in enumerate(items):
            if isinstance(item, TransferItem) or item.start_time is None:
                last = None
                continue
            last_pt = _depart_point(last)
            cur_pt = _point(item)
            if cur_pt is None:
                # R39：酒店晨卡=「从酒店出发」的出发卡，位置按城市锚回退；
                # 只当出发卡不当目的地（末站→夜卡的回程腿另有回城链口径，
                # 这里不抢——夜卡仍透明）。
                cur_pt = _hotel_depart_point(item)
                if cur_pt is not None:
                    # 写回卡上（anchor_location）——leg_pairs 的契约是「成对的卡
                    # 必有取值点」：读路径的图商实测回填 / 缓存回放 / H5 导航
                    # 起点都按 location 或 anchor_location 取点。只在链内算不写回，
                    # _enrich_legs 会对 None 取 .lon（R39 线上 500：带无坐标晨卡
                    # 的会话 GET 全挂）；写回后 access_breakdown 也算得出接驳链。
                    item.anchor_location = cur_pt
            if cur_pt is None:
                # 无坐标卡（占位餐卡没锚）不吃链：腿直接连到再下一个带地址
                # 的卡（2026-11-16 用户口径「餐卡没地址就取再下个景点的地址」）
                continue
            if is_lunch_placeholder(item) and getattr(item, "anchor_from_prev", False):
                nxt_pt = _next_point_after(items, idx)
                if nxt_pt is not None and haversine_km(cur_pt, nxt_pt) <= SAME_VENUE_KM:
                    continue  # 贴下一站：不吃链、也不当出发卡
            if last_pt is not None:
                km = haversine_km(last_pt, cur_pt)
                # R39d（2026-11-25 用户令「任何两个 SITES（包括午餐晚餐）之间
                # 都要有交通腿」）：餐卡与上一站同址（km≈0）也成对——腿行写
                # 「0.0 km · 步行约 1 分钟」。此前 MIN_LEG_KM 把两段整片吃掉：
                # ①卡内午饭（12:00 落在 13:32 收尾的游览里，颐和园实报）；
                # ②同址晚饭（圆明园 14:47 散场 → 18:59 晚饭同一坐标）。
                # 「贴下一站」的午饭（锚在下一站上）已在上面 continue 掉，
                # 远端专线链不会被这里改写成打车；班次卡本身无坐标不吃链。
                # 但上一站是班次点/远郊时不许抢链（2026-11-17 慕田峪三案）：
                # 回城三段挂在景区卡上，0km 步行会把它顶掉（test_leg_fares
                # 回城链 5 测当场抓红）。
                _last_sched = (
                    last is not None
                    and _access_profile(last)[0] in SCHEDULED_ACCESS_MODES
                )
                # 餐↔餐不成 0km 对（远郊日午饭与回城后的晚饭同锚时会连出
                # 「午饭步行到晚饭」的假腿——2026-11-25 test_leg_fares 抓红）。
                _prev_is_food = getattr(last, "category", "") == "food"
                _same_venue_meal = (
                    (is_lunch_placeholder(item) or is_dinner_placeholder(item))
                    and not _last_sched
                    and not _prev_is_food
                )
                if (
                    is_lunch_placeholder(item) or is_dinner_placeholder(item)
                ) and _last_sched:
                    _same_venue_meal = False
                if km >= MIN_LEG_KM or _same_venue_meal:
                    out.append((last, item, km))
            last = item
    return out


def _has_leg(item: VisitItem) -> bool:
    """卡上是否已有腿（实测或估计）——only_missing 模式据此跳过。"""
    return (
        getattr(item, "distance_to_next_km", None) is not None
        or getattr(item, "next_leg_mode", None) is not None
    )


def _honor_chosen_return(plan: ItineraryPlan) -> None:
    """点选返程班次优先（2026-11-26 用户令「远郊回程腿应该放在 17:08 前」）。

    用户在接驳卡上点选返程班次后，游览必须在该班次前结束（离场 = 班次 −
    走回乘车点），锚在同址、排在游览之后的占位餐不可能再吃——挪到游览之前
    （先午餐后游览，2026-11-17 用户口径）。否则同址簇「散场最晚」是餐卡，
    board 被推到末班之后，回程班次选不出来、回城卡丢时刻被排到全天最后
    （实报：选 15:30 回城，回程卡跑到 19:23 之后）。
    """
    for day in plan.days:
        for site in day.items:
            if not isinstance(site, VisitItem):
                continue
            chosen = _clock_minutes(
                _parse_clock_text(getattr(site, "access_chosen_return", None))
            )
            if chosen is None:
                continue
            mode, _terminal, service, _wait, last = _access_profile(site)
            if mode not in SCHEDULED_ACCESS_MODES or not service:
                continue
            front = int(getattr(site, "access_last_mile_minutes", None) or last or 0)
            latest_end = chosen - front
            site_start = _clock_minutes(site.start_time)
            site_end = _clock_minutes(site.end_time)
            if site_start is None or latest_end <= site_start:
                continue
            if site_end is not None and site_end > latest_end:
                site.end_time = _time_of(latest_end)
                site.duration_minutes = max(0, latest_end - site_start)
                plan.assumptions.append(
                    L(
                        f"第{day.day}天 {site.name} 按 "
                        f"{site.access_chosen_return} 返程班次"
                        f"离场，游览收尾提前到 {site.end_time:%H:%M}",
                        f"Day {day.day}: {site.name} now ends at {site.end_time:%H:%M} "
                        f"to catch the {site.access_chosen_return} return shuttle",
                    )
                )
                site_end = latest_end
            site_pt = _point(site)
            # 游后同址占位餐 → 挪到游览之前
            for m in list(day.items):
                if not isinstance(m, VisitItem) or m is site:
                    continue
                if not (is_lunch_placeholder(m) or is_dinner_placeholder(m)):
                    continue
                m_start = _clock_minutes(m.start_time)
                if m_start is None or site_end is None or m_start < site_end:
                    continue
                m_pt = _point(m)
                if site_pt is None or m_pt is None:
                    continue
                if haversine_km(site_pt, m_pt) > SAME_VENUE_KM:
                    continue
                dur = int(m.duration_minutes or 60)
                new_start = site_start - dur
                if new_start < 0:
                    continue
                # 前一张卡的收尾不能压住（留 10 分钟缓冲）
                prev_end = 0
                for other in day.items:
                    if other is m or other is site or not isinstance(other, VisitItem):
                        continue
                    o_end = _clock_minutes(other.end_time)
                    o_start = _clock_minutes(other.start_time)
                    if o_end is None or o_start is None or o_start >= site_start:
                        continue
                    prev_end = max(prev_end, o_end)
                if new_start < prev_end + 10:
                    continue
                m.start_time = _time_of(new_start)
                m.end_time = _time_of(new_start + dur)
                plan.assumptions.append(
                    L(
                        f"第{day.day}天 {m.name} 挪到游览之前（{m.start_time:%H:%M}）"
                        f"——按 {site.access_chosen_return} 返程班次离场，游后无法用餐",
                        f"Day {day.day}: {m.name} moved before the visit "
                        f"({m.start_time:%H:%M}) — the "
                        f"{site.access_chosen_return} return shuttle "
                        "leaves right after",
                    )
                )


def _heal_return_card_details(plan: ItineraryPlan) -> None:
    """R70b（2026-11-30）：库存裸回城卡的班次明细自愈。

    回城卡已是响应渲染件（R70b 起全量 annotate 跳清），但历史盘面上被
    旧 annotate 清成裸卡（明细 None）的卡没人补——明细只挂在被投影景区
    卡上（direction=return）。按 card_id 后缀找回属站点镜像重建（与
    attach_return_cards 的 card_detail 同构）；已有明细的卡一律不覆盖
    （引擎卡/投影卡自己的明细最权威）。幂等。
    """
    for day in plan.days:
        by_id = {
            str(getattr(i, "item_id", "") or ""): i
            for i in day.items
            if isinstance(i, VisitItem)
        }
        for item in day.items:
            if (
                not isinstance(item, VisitItem)
                or item.next_leg_detail is not None
                or not str(getattr(item, "item_id", "") or "").startswith(
                    RETURN_CARD_PREFIX
                )
            ):
                continue
            site = by_id.get(str(item.item_id)[len(RETURN_CARD_PREFIX) :])
            detail = (site.next_leg_detail or {}) if site is not None else {}
            if detail.get("direction") != "return":
                continue
            card_detail = dict(detail)
            card_detail["owner_item_id"] = site.item_id
            card_detail["to_city"] = True
            item.next_leg_detail = card_detail


def _engine_outbound_owned_sites(plan: ItineraryPlan) -> set[int]:
    """R85 去程接驳链单例闸的站点集合（按对象身份键控）。

    当日存在引擎去程卡（``access-out-<景区卡id>``，R13-#3）且景区卡带
    班次档案（与 :func:`_attach_engine_outbound_legs` 的挂链闸同口径）
    时，该站的去程链明细由去程卡独家持有——晨卡/前站不得再挂第二份
    （2026-12-03 用户实报「慕田峪去程连续两个 SHUTTLE BUS ARRANGEMENT，
    一个 8:30 一个 9:30」：晨卡链按最早可乘班 8:30、去程卡按求解器
    选定班 9:30，两块两时刻同屏）。legacy 盘无去程卡=集合为空=零影响。
    """
    owned: set[int] = set()
    for day in plan.days:
        by_id = {
            str(getattr(i, "item_id", "") or ""): i
            for i in day.items
            if isinstance(i, VisitItem) and i.item_id
        }
        for item in day.items:
            iid = str(getattr(item, "item_id", "") or "")
            if not iid.startswith(OUTBOUND_CARD_PREFIX):
                continue
            site = by_id.get(iid[len(OUTBOUND_CARD_PREFIX) :])
            if site is None or site is item:
                continue
            if (getattr(site, "access_mode", None) or "") not in (
                SCHEDULED_ACCESS_MODES
            ):
                continue  # 无档案/非班次点：去程卡挂不了链，前站链仍是唯一块
            owned.add(id(site))
    return owned


def measured_walk_unwalkable(route_km: float) -> bool:
    """R87（2026-12-04 用户实报「上海中心大厦 步行 1.2公里 19分钟 到黄浦江
    IT IS WRONG」）：实测步行里程超出步行域——直线 ≤TAXI_WALK_MAX_KM 但
    路网绕行（跨江/绕桥）远超步行半径——该腿不应按步行展示。阈值与
    annotate 选路同源。"""
    return route_km > TAXI_WALK_MAX_KM


def flip_leg_to_taxi_estimate(a: VisitItem, b: VisitItem, route_km: float) -> None:
    """R87：实测步行不可达 → 腿改判打车（估算口径，单一权威）。

    分钟/费用与 annotate 打车分支同式，但计价里程用实测路线里程（已是
    路网距离，不再乘 TAXI_DETOUR_FACTOR）；后续 enrich/replay 的驾车实测
    缓存链（R58）会用真值覆盖。next_walk_minutes 不动——诚实保留
    「走过去要多久」的实测记录。
    """
    a.next_leg_mode = "taxi"
    a.distance_to_next_km = round(route_km, 2)
    need = travel_gap_needed(a, b)
    a.next_leg_minutes = int(need) if need is not None else taxi_leg_min(route_km)
    a.next_leg_cost_cny = estimate_taxi_fare(a.city or b.city or "", route_km)
    a.next_leg_cost_note = None


def annotate_legs(plan: ItineraryPlan, *, only_missing: bool = False) -> ItineraryPlan:
    """Fill/clear the leg fields of every day in ``plan`` (in place).

    ``only_missing=True``：只给「当前没有任何腿」的卡补直线腿，已有腿
    （尤其 refresh_legs 的高德实测 leg_source=amap）原样保留——读路径补
    卡后补算是为了新卡有腿，不是把实测覆盖成估计（R39d 回归）。
    """
    # R50（2026-11-26 用户令「远郊回程腿应该放在 17:08 前。它有步行，车程，
    # 订票。普通的市区内TAXI不是这个 FORMAT」）：点选返程班次优先——游览截到
    # 班次前、游后同址餐挪到游前，回程不再被餐卡推到末班之后。
    _honor_chosen_return(plan)
    # 空餐卡先贴前一站（地址 + 锚点），腿链才能算出「餐 → 下一站」
    resolve_meal_anchors(plan)
    _heal_return_card_details(plan)  # R70b：库存裸回城卡补明细（幂等）
    outbound_owned = _engine_outbound_owned_sites(plan)  # R85 单例闸
    for day in plan.days:
        for item in day.items:
            if not isinstance(item, TransferItem):
                if only_missing and _has_leg(item):
                    continue
                if str(getattr(item, "item_id", "") or "").startswith(
                    _RESPONSE_RENDER_PREFIXES
                ):
                    # R57（2026-11-29 用户令「交通腿统一成一种形式」线上实报根因）：
                    # 出站口 heal_free_meal_cards 在真填进餐厅后，会对已挂好桥卡/
                    # 打车卡的响应副本再跑一遍全量 annotate。这两族是
                    # VisitItem(category=transfer) 而非 TransferItem，此前照常
                    # 清腿；leg_pairs 又不以它们成对——清了就补不回来，下发时
                    # 距离/方式/分钟/费用全空，H5 只能回落裸卡名
                    # 「🚕 乘车前往下一站·约 N 分钟」（用户实报的第二种形式）。
                    continue
                # R66b 曾在此加「仅 owner_item_id 投影卡豁免」分支；R70b（a2a0b399）把
                # access-return- 并入上面的全量豁免，本分支不可达，2026-12-01 删。
                # 引擎/投影回城卡明细都由该豁免保留；裸卡由 annotate 开头自愈重建。
                _clear_leg(item)
    for a, b, km in leg_pairs(plan):
        if only_missing and _has_leg(a):
            continue
        a.distance_to_next_km = round(km, 2)
        meters = km * 1000.0 * DETOUR_FACTOR
        a.next_walk_minutes = max(1, round(meters / WALK_METERS_PER_MINUTE))
        a.leg_source = "estimate"
        # 2026-11-16 用户拍板「网页正确显示时间和成本预估」：腿的时间用后端
        # 统一口径（含景区专线接驳链），成本按城市价目表估；前端只展示。
        city = a.city or b.city or ""

        # Same-venue exemption (2026-11-14 用户拍板 ‘街区+同址宴‘）：
        # 两可计项目坐标均存在且直线距离≤SAME_VENUE_KM（0.5km），免接驳链，
        # 按直线距离 walk 模式，不记行（如长安十二时辰主题街区↔唐宴约0.1km）。
        if a.location is not None and b.location is not None:
            if km <= SAME_VENUE_KM:
                a.next_leg_mode = "walk"
                a.next_leg_minutes = max(1, round(km * TRAVEL_MIN_PER_KM))
                a.next_leg_cost_cny = 0
                # distance_to_next_km already set above at line 600
                continue

        br = access_breakdown(a, b)
        if br is not None:
            a.next_leg_mode = "access"
            a.next_leg_minutes = int(br["minutes"])
            _fare = br.get("fare_cny")
            a.next_leg_cost_cny = estimate_taxi_fare(city, float(br["taxi_km"])) + (
                float(_fare) if _fare is not None else access_fare_estimate(br["mode"])
            )
            a.next_leg_cost_note = L(
                "含接驳票价估算", "includes an estimated shuttle fare"
            )
            if br.get("direction") == "return":
                a.next_leg_detail = _access_return_detail(a, b, br)
            elif id(b) in outbound_owned:
                # R85（2026-12-03 用户实报「慕田峪去程连续两个 SHUTTLE BUS
                # ARRANGEMENT，一个 8:30 一个 9:30」）：引擎去程卡是该站去程
                # 接驳链的唯一权威——晨卡/前站不再挂第二份去程链明细（双链
                # 各选一班：晨卡链=最早可乘班、去程卡=求解器选定班，同屏两
                # 块两时刻）。腿字段（mode/分钟/费用）照常保留，页脚统一腿
                # 行不受影响；legacy 盘无去程卡=owned 空集=零影响。
                pass
            else:
                a.next_leg_detail = _access_detail(a, b, br)
        elif km <= TAXI_WALK_MAX_KM:
            a.next_leg_mode = "walk"
            a.next_leg_minutes = max(1, round(km * TRAVEL_MIN_PER_KM))
            a.next_leg_cost_cny = 0
        else:
            a.next_leg_mode = "taxi"
            need = travel_gap_needed(a, b)
            a.next_leg_minutes = int(need) if need is not None else taxi_leg_min(km)
            # R84：直线 km × 车行绕行系数 = 计价里程（fares 文档口径）；
            # 远途档在估价函数内生效，长途腿附议价/专线提示。
            _bill_km = km * TAXI_DETOUR_FACTOR
            a.next_leg_cost_cny = estimate_taxi_fare(city, _bill_km)
            if _bill_km > LONG_HAUL_NOTE_KM:
                a.next_leg_cost_note = L(
                    "远郊/跨城长途，建议议价或专线",
                    "long-haul trip — consider a shuttle or negotiated fare",
                )
    _lift_return_over_placeholders(plan)
    _attach_leg_returns(plan)
    _attach_engine_outbound_legs(plan)  # R13m: 引擎去程卡班次显示链
    _attach_hotel_gap_legs(plan)  # 酒店未验证：出发/回酒店腿改上限口径（2026-12-04）
    _gate_item_links(plan)
    _scrub_board_day_taxi_fields(plan)
    return plan


#: 回城段最低距离（2026-11-16 上海朱家角案）：当天最后一个真实站点离城市锚点
#: （酒店夜卡 / 晨卡 / 城心）超过这个距离、后面又只剩同址占位餐卡和没坐标的
#: 酒店卡时，就算没有班次档案（朱家角走地铁 17 号线或打车回）也要出一条
#: 「回城」——用户实报「从朱家角回去回程又没了」。
TAIL_RETURN_MIN_KM = 10.0
#: 上限：再远就不是同城日归（跨城由换乘卡负责，2026-11-16 脏坐标案）。
TAIL_RETURN_MAX_KM = 120.0


#: 酒店锚点离本城城心的最大合理距离：超过视为过期锚（跨城改点后晨卡还挂着
#: 上一座城的城心，2026-11-16 杭州天里上海锚案），改用城心。
CITY_ANCHOR_MAX_KM = 80.0


def _city_center(day: DayPlan) -> GeoPoint | None:
    city = str(day.base_city or "").removesuffix("市")
    try:
        from app.services.weather_open_meteo import CITY_COORDS

        xy = CITY_COORDS.get(city)
    except Exception:  # noqa: BLE001 — 城心表不可用=不出回城段
        xy = None
    if xy is None:
        return None
    return GeoPoint(lon=float(xy[1]), lat=float(xy[0]))


def _day_city_anchor(day: DayPlan) -> tuple[GeoPoint | None, str]:
    """回城段的目的地代理：酒店夜卡真坐标 → 晨卡锚点 → 城心（过期锚丢弃）。"""
    center = _city_center(day)

    def _sane(point: GeoPoint | None) -> bool:
        if point is None:
            return False
        return center is None or haversine_km(point, center) <= CITY_ANCHOR_MAX_KM

    morning: GeoPoint | None = None
    for item in day.items:
        if not isinstance(item, VisitItem):
            continue
        iid = str(item.item_id or "")
        if iid.startswith("hotel-night"):
            pt = _point(item)
            if _sane(pt):
                return pt, item.name or L("酒店", "hotel")
        elif iid.startswith("hotel-morning") and morning is None:
            pt = _point(item)
            if _sane(pt):
                morning = pt
    if morning is not None:
        return morning, L("市区", "city centre")
    if center is None:
        return None, ""
    return center, L("市区", "city centre")


def _trim_band(dur: int) -> tuple[int, int]:
    if dur >= 120:
        return 15, 60
    if dur >= 90:
        return 15, 30
    if dur > 60:
        return 1, 15
    return 0, 0


def _next_start_after(day: DayPlan, site: VisitItem) -> int | None:
    """site **散场之后**第一张有时刻的卡的开始分钟（回城段要让路的那张）。

    必须从 site.end 起算：嵌在景点里的同址占位餐卡（anchor_from_prev，午饭
    11:30 站在 11:00-15:00 的景区卡上）不是「下一张卡」——按 site.start 找
    会把午饭当成下一站，回城段一算就「超时 270 分钟」，白缩 60 分钟。
    """
    s_min = _clock_minutes(site.start_time)
    end_min = _clock_minutes(site.end_time)
    if s_min is None:
        return None
    floor = end_min if end_min is not None else s_min
    best: int | None = None
    for item in day.items:
        if item is site or getattr(item, "anchor_from_prev", False):
            continue
        st = _clock_minutes(getattr(item, "start_time", None))
        if st is None or st < floor:
            continue
        if best is None or st < best:
            best = st
    return best


def _trim_site_for_return(plan: ItineraryPlan, day: DayPlan) -> None:
    """回城段压住下一张卡 → 缩短景点，绝不把回城/晚饭往后顶。

    2026-11-17 用户「SHRINK SITES' DURATION」「duration of 汽车 CAN BE
    REDUCED HALF HOUR OR MORE TO ADOPT THE NEXT CARD」：汽车乐园 240 分钟
    14:40-18:40 时回城段落到 18:30-19:27，压住 19:10 的晚饭——按档缩短
    景点让回城段落在下一张卡之前。
    """
    timed = [
        i for i in day.items if isinstance(i, VisitItem) and i.start_time is not None
    ]
    site = next(
        (
            i
            for i in reversed(timed)
            if (i.next_leg_detail or {}).get("direction") == "return"
        ),
        None,
    )
    if site is None:
        return
    detail = site.next_leg_detail or {}
    arrive = _parse_clock_text(detail.get("arrive_time"))
    if arrive is None:
        return
    nxt = _next_start_after(day, site)
    if nxt is None:
        return
    over = (_clock_minutes(arrive) or 0) - nxt
    if over <= 0:
        return
    # ① 先试「顺延下一张卡」（2026-11-17 用户「先看看 postpone 行不行」）：
    # 下一张是晚饭占位卡且顺延后仍 ≤19:30 开场 → 挪卡，景点时长不动。
    nxt_item = next(
        (
            i
            for i in day.items
            if i is not site and _clock_minutes(getattr(i, "start_time", None)) == nxt
        ),
        None,
    )
    # 只治「当天收尾」这一段（2026-11-17 用户口径）：下一张必须是晚饭占位卡
    # 或酒店卡，才是「回城段压住晚饭」的形状；后面还有真实景点时不动——
    # 那是普通腿链的事，硬缩景点会把白天行程改形（太平森林公园 180→120 案）。
    _tail_ok = nxt_item is not None and (
        is_dinner_placeholder(nxt_item)
        or str(getattr(nxt_item, "item_id", "") or "").startswith("hotel-night")
        or str(getattr(nxt_item, "category", "") or "") == "hotel"
    )
    if not _tail_ok:
        return
    if nxt_item is not None and is_dinner_placeholder(nxt_item):
        moved = _clock_minutes(arrive) or 0
        if moved <= 19 * 60 + 30:
            dur = int(nxt_item.duration_minutes or 90)
            nxt_item.start_time = _time_of(moved)
            nxt_item.end_time = _time_of(moved + dur)
            plan.assumptions.append(
                L(
                    f"晚饭为接上回城段顺延到 {nxt_item.start_time:%H:%M}",
                    f"Dinner moved to {nxt_item.start_time:%H:%M} "
                    "so the return leg fits",
                )
            )
            return
    lo, hi = _trim_band(int(site.duration_minutes or 0))
    cut = min(over, hi)
    if hi <= 0 or cut < lo:
        return
    end_min = (_clock_minutes(site.end_time) or 0) - cut
    start_min = _clock_minutes(site.start_time) or 0
    if end_min <= start_min:
        return
    before_dur = int(site.duration_minutes or 0)
    span = int(detail.get("service_minutes") or detail.get("taxi_minutes") or 0)
    new_end = end_min
    site.end_time = _time_of(new_end)
    site.duration_minutes = max(30, int(site.duration_minutes or 0) - cut)
    # 打车回城：发车=散场、到达=散场+车程，直接按新散场重写时刻（班次回城
    # 是时刻表铆钉，不在这里动）。
    if span and not detail.get("departures"):
        upd = dict(detail)
        upd["board_time"] = _clock(new_end)
        upd["depart_time"] = _clock(new_end)
        upd["arrive_time"] = _clock(new_end + span)
        site.next_leg_detail = upd
    plan.assumptions.append(
        L(
            f"「{site.name}」为接上回城段缩短 "
            f"{before_dur}→{site.duration_minutes} 分钟",
            f'"{site.name}" shortened {before_dur}→'
            f"{site.duration_minutes} min so the return leg fits",
        )
    )


def _attach_leg_returns(plan: ItineraryPlan) -> None:
    """当天收口：班次点三段回城链 + 远郊末站打车回城段（每天各一次）。"""
    for day in plan.days:
        timed = [
            item
            for item in day.items
            if isinstance(item, VisitItem) and item.start_time is not None
        ]
        _attach_tail_return(day, timed)
        _attach_plain_tail_return(day, timed)
        _trim_site_for_return(plan, day)


def _attach_plain_tail_return(day: DayPlan, timed: list[VisitItem]) -> None:
    """末站是远郊点、后面没有真实下一站：按打车口径补「回城」段（2026-11-16）。

    班次点（慕田峪那种专线）走 :func:`_attach_tail_return` 的接驳三段链；
    朱家角这类「地铁/打车去、打车回」的远郊点没有班次档案，旧逻辑一条腿都
    不出——景区卡下面空着，用户看不到任何回程。这里只管「当天最后一个真实
    站点 → 城市锚点」这一条：够远（≥ TAIL_RETURN_MIN_KM）、后面没有真下一站、
    自己也还没有腿时才挂；detail 标 ``direction=return`` + ``to_city``，出站
    装配会把它投影成独立的「回城」卡。
    """
    anchor_pt, anchor_name = _day_city_anchor(day)
    if anchor_pt is None:
        return
    last: VisitItem | None = None
    for item in timed:
        if getattr(item, "anchor_from_prev", False):
            continue  # 占位餐卡不是真实站点
        if _is_morning_hotel(item):
            continue
        if str(item.item_id or "").startswith("hotel-night"):
            continue
        if _point(item) is None:
            continue
        last = item
    if last is None or _has_return_chain(last):
        return
    last_pt = _point(last)
    if last_pt is None:
        return
    # 后面还有真实下一站（有坐标且不同址）：普通腿链负责，不重复出回城段。
    # R13m：引擎计划当天已带排定的回城卡（access-return-*，materialize 落
    # 卡、annotate 期在场）——回城段已有投影，不再出打车尾巴（引擎占位晚
    # 餐锚在远郊点时「真实下一站」探不到，午餐卡上会误挂一张打车回城假
    # 块，与真回城班卡并列）。legacy 会话计划 annotate 期没有回城卡（响应
    # 层才挂），此守卫对 legacy 零行为变化。
    for after in timed[timed.index(last) + 1 :]:
        if str(after.item_id or "").startswith(RETURN_CARD_PREFIX):
            return
        after_pt = _point(after)
        if after_pt is None:
            continue
        if haversine_km(last_pt, after_pt) > SAME_VENUE_KM:
            return
    if last.city and day.base_city and last.city != day.base_city:
        return  # 跨城串号（上海天里塞杭州件）：换乘卡负责，不挂回城段
    km = haversine_km(last_pt, anchor_pt)
    if km < TAIL_RETURN_MIN_KM or km > TAIL_RETURN_MAX_KM:
        return
    start_min = _clock_minutes(last.end_time or last.start_time)
    # R13o⑨（R13n 审计）：同址嵌套餐（F-22 引擎餐锚）收尾晚于餐卡时，
    # 回城段从宿主散场起算——此前按餐卡散场出回城，宿主还在游（798
    # 16:46-20:16 套晚饭 17:58-19:28，回城卡 19:28 与 798 结束 20:16
    # 矛盾）。向前吃同址簇的最大结束时刻。
    for prev in reversed(timed[: timed.index(last)]):
        prev_pt = _point(prev)
        if prev_pt is None:
            continue
        if haversine_km(last_pt, prev_pt) > SAME_VENUE_KM:
            break
        prev_end = _clock_minutes(prev.end_time)
        if prev_end is not None:
            start_min = max(start_min, prev_end)
    minutes = taxi_leg_min(km)
    if minutes is None:
        return
    last.distance_to_next_km = round(km, 2)
    last.next_walk_minutes = max(
        1, round(km * 1000.0 * DETOUR_FACTOR / WALK_METERS_PER_MINUTE)
    )
    last.leg_source = "estimate"
    last.next_leg_mode = "taxi"
    last.next_leg_minutes = int(minutes)
    # R84：直线 km × 车行绕行系数计价；长途回城附议价/专线提示。
    _tail_bill_km = km * TAXI_DETOUR_FACTOR
    last.next_leg_cost_cny = estimate_taxi_fare(
        last.city or day.base_city, _tail_bill_km
    )
    last.next_leg_cost_note = (
        L(
            "远郊/跨城长途，建议议价或专线",
            "long-haul trip — consider a shuttle or negotiated fare",
        )
        if _tail_bill_km > LONG_HAUL_NOTE_KM
        else None
    )
    # R49：纯打车回城不伪造接驳空槽——统一 schema 曾把 gateway/alight/
    # service_name/operator/departures/returns/fare_text 写成空串/空表、
    # access_cost 写成 0，线上无法区分「没有接驳段」和「有一段 ¥0 接驳」，
    # 前端渲染出「🎟 购票 / 打车约 ¥29 + 接驳约 ¥0」无信息退化块（用户实报
    # 会话 f19b103f day3 鸟巢卡）。槽位一律发 None；回城链信号
    # direction/to_city/时刻/打车字段原样保留（回城卡投影/散场压缩/回城日
    # 补点亲和闸/桥卡信号都只依赖这些，逐一核对过）。存量会话已持久化的
    # 空槽由前端 hasShuttle 渲染闸兜住（only_missing 读路径不会重算它们）。
    last.next_leg_detail = {
        "mode": "taxi",
        "direction": "return",
        "to_city": True,
        "taxi_km": round(km, 2),
        "taxi_minutes": int(minutes),
        "taxi_rush_note": "",
        "wait_minutes": 0,
        "service_minutes": int(minutes),
        "walk_minutes": 0,
        "gateway": None,
        "alight": None,
        "next_stop": anchor_name,
        "service_name": None,
        "operator": None,
        "departures": None,
        "returns": None,
        "fare_text": None,
        "board_time": _clock(start_min),
        "next_item_id": None,
        "depart_time": _clock(start_min),
        "arrive_time": (
            _clock(start_min + int(minutes)) if start_min is not None else None
        ),
        "taxi_cost": estimate_taxi_fare(
            last.city or day.base_city, km * TAXI_DETOUR_FACTOR
        ),
        "access_cost": None,
        "booking_url": None,
        "official_url": None,
    }


def _attach_tail_return(day: DayPlan, timed: list[VisitItem]) -> None:
    """当天最后一站是班次点：没有真实下一站时也出「回城段」（2026-11-16）。

    用户实报（行程 it-17867636：Day1 只有慕田峪；另一形状是午饭/晚饭都锚在
    景区、夜卡没坐标）：散场后怎么回城在卡上完全看不到。这里按返程链补
    「步行回乘车点 → 返程班 → 到市区落点」，detail 标 ``to_city``，前端腿行
    前缀「回城」。
    """
    if not timed:
        return
    last = None
    for item in reversed(timed):
        if getattr(item, "anchor_from_prev", False):
            continue  # 占位卡只是站在景区上，不是班次点
        mode_i, terminal_i, service_i, _w_i, _l_i = _access_profile(item)
        if mode_i in SCHEDULED_ACCESS_MODES and service_i and terminal_i is not None:
            last = item
            break
    if last is None or _has_return_chain(last):
        return
    last_pt = _point(last)
    if last_pt is None:
        return
    same_site = [last]
    for after in timed[timed.index(last) + 1 :]:
        after_pt = _point(after)
        if after_pt is None:
            continue
        if haversine_km(last_pt, after_pt) > SAME_VENUE_KM:
            return  # 后面有真实下一站：正常腿链负责
        same_site.append(after)
    mode, terminal, service, _wait, _last = _access_profile(last)
    home = VisitItem(
        item_id="__city-terminal__",
        name="市区",
        city=last.city,
        day=day.day,
        duration_minutes=0,
        location=terminal,
    )
    # board 基逐档试：景点散场 → 同址占位卡散场（午饭/晚饭），取「仍有返程
    # 班的最后一档」——晚饭 19 点在景区时不该拿 20:30 去赶 16:30 的末班。
    best: tuple[VisitItem, dict] | None = None
    fallback: tuple[VisitItem, dict] | None = None
    # R13q：同址簇按「散场最晚」优先逐档试（嵌套午餐占位散场早于宿主
    # 时，按列表序取基会把回城班拨回中位幽灵时刻）——散场最晚的基有
    # 班即取，无班再向更早的基逐档回落（原「仍有返程班的最后一档」
    # 语义不变，只换遍历序）。
    for base in sorted(
        same_site,
        key=lambda it: (
            _clock_minutes(it.end_time) is None,
            _clock_minutes(it.end_time) or 0,
        ),
        reverse=True,
    ):
        proxy = last.model_copy(
            update={"start_time": base.start_time, "end_time": base.end_time}
        )
        br = access_breakdown(proxy, home)
        if br is None or br.get("direction") != "return":
            continue
        if fallback is None:
            fallback = (proxy, br)
        if br.get("depart") is None:
            continue
        best = (proxy, br)
        break
    if best is None:
        best = fallback
    if best is None:
        return
    proxy, br = best
    km = haversine_km(last_pt, terminal)
    last.distance_to_next_km = round(km, 2)
    last.next_walk_minutes = max(
        1, round(km * 1000.0 * DETOUR_FACTOR / WALK_METERS_PER_MINUTE)
    )
    last.leg_source = "estimate"
    last.next_leg_mode = "access"
    last.next_leg_minutes = int(br["minutes"])
    _fare = br.get("fare_cny")
    _taxi_km = float(br["taxi_km"])
    last.next_leg_cost_cny = (
        estimate_taxi_fare(last.city, _taxi_km) if _taxi_km > 0.05 else 0
    ) + (float(_fare) if _fare is not None else access_fare_estimate(br["mode"]))
    last.next_leg_cost_note = L("含接驳票价估算", "includes an estimated shuttle fare")
    detail = _access_return_detail(proxy, home, br)
    detail["next_stop"] = detail.get("alight") or ""
    detail["to_city"] = True
    last.next_leg_detail = detail


def _lift_return_over_placeholders(plan: ItineraryPlan) -> ItineraryPlan:
    """回城腿挂回景区卡（2026-11-16 用户实报「NO BACK ARRANGEMENT」）。

    景区散场后紧跟着同址占位卡（午饭/晚饭锚在本站）时，腿对是 0 公里不成腿，
    回城链会挂在占位卡上或干脆没有。这里找「景区卡 → 第一个真实下一站」的
    返向链（board 按最后一张同址占位卡的散场时刻起算），明细挂回景区卡；占
    位卡上的同一段隐藏（同一段回城不重复显示）。幂等：annotate 每轮先清腿字
    段，本函数按当前布局重算。
    """
    for day in plan.days:
        timed = [
            item
            for item in day.items
            if isinstance(item, VisitItem) and item.start_time is not None
        ]
        for pos, a in enumerate(timed):
            if getattr(a, "anchor_from_prev", False):
                continue  # 占位卡不是回城起点：挂回真实景区卡
            if _has_return_chain(a):
                continue
            mode, _terminal, service, _wait, _last = _access_profile(a)
            if mode not in SCHEDULED_ACCESS_MODES or not service:
                continue
            a_pt = _point(a)
            if a_pt is None:
                continue
            board_item = a
            c: VisitItem | None = None
            for nxt in timed[pos + 1 :]:
                nxt_pt = _point(nxt)
                if nxt_pt is None:
                    continue
                if haversine_km(a_pt, nxt_pt) > SAME_VENUE_KM:
                    c = nxt
                    break
                # R13q：同址簇取「散场最晚」为 board 基——嵌套同址占位
                # （F-22 午餐嵌在游览窗内）按列表序会拿午餐散场当基，
                # 宿主还在游时回城班次被拨回中位幽灵时刻（点选更晚去程
                # 班后实锤 14:30 vs 真班 15:30）。
                nxt_end = _clock_minutes(nxt.end_time)
                base_end = _clock_minutes(board_item.end_time)
                if nxt_end is not None and (base_end is None or nxt_end > base_end):
                    board_item = nxt  # 同址占位卡：回城从它的散场时刻起算
            c_pt = _point(c) if c is not None else None
            if c is None or c_pt is None:
                continue
            proxy = a.model_copy(
                update={
                    "start_time": board_item.start_time,
                    "end_time": board_item.end_time,
                }
            )
            br = access_breakdown(proxy, c)
            if br is None or br.get("direction") != "return":
                continue
            km = haversine_km(a_pt, c_pt)
            a.distance_to_next_km = round(km, 2)
            a.next_walk_minutes = max(
                1, round(km * 1000.0 * DETOUR_FACTOR / WALK_METERS_PER_MINUTE)
            )
            a.leg_source = "estimate"
            a.next_leg_mode = "access"
            a.next_leg_minutes = int(br["minutes"])
            _fare = br.get("fare_cny")
            a.next_leg_cost_cny = estimate_taxi_fare(
                a.city or c.city, float(br["taxi_km"])
            ) + (
                float(_fare) if _fare is not None else access_fare_estimate(br["mode"])
            )
            a.next_leg_cost_note = L(
                "含接驳票价估算", "includes an estimated shuttle fare"
            )
            a.next_leg_detail = _access_return_detail(proxy, c, br)
            # 同址占位卡上的同一段隐藏（不重复显示）
            for item in timed[pos + 1 :]:
                if item is c:
                    break
                if str(getattr(item, "item_id", "") or "").startswith(
                    RETURN_CARD_PREFIX
                ):
                    # R70d（2026-11-30 会话 222e47ff day3 实录）：回城卡是响应渲染件，
                    # 明细自成本体——景点与下一站之间夹着真回城卡时，「隐藏同址占位
                    # 卡上的同一段」不得把它一并清掉（清了班次明细无人补回：R70b 的
                    # 自愈在 annotate 开头，先于本步）。豁免只给回城卡：桥卡/打车卡在
                    # 这里被清是下游按卡面时刻重推导的前置，一并豁免会留下过时字段
                    # （实测打车卡「约 61 分钟 · ¥0」顶掉「约 31 分钟 · ¥38」）。
                    continue
                item.distance_to_next_km = None
                item.next_walk_minutes = None
                item.next_leg_mode = None
                item.next_leg_minutes = None
                item.next_leg_cost_cny = None
                item.next_leg_cost_note = None
                item.next_leg_detail = None
    return plan


RETURN_CARD_PREFIX = "access-return-"
# R13m：引擎去程接驳卡前缀（materialize.OUTBOUND_CARD_PREFIX 的镜像常量，
# 同 RETURN_CARD_PREFIX 的既定镜像模式——itinerary 层不 import 引擎装配层）。
OUTBOUND_CARD_PREFIX = "access-out-"

# R14：引擎去程打车段渲染卡前缀（响应副本渲染件，attach_outbound_taxi_cards
# 幂等挂载；会话本体零打车卡——同 leg-bridge-/access-return- 渲染件家族）。
TAXI_BOARD_PREFIX = "taxi-board-"
# R57：桥卡 id 前缀镜像（bridges.BRIDGE_ID_PREFIX；itinerary 层不 import
# 引擎装配层，同 RETURN/OUTBOARD 前缀的镜像常量模式）。
_BRIDGE_ID_PREFIX = "leg-bridge-"
# 响应副本合成渲染卡（会话本体恒零这两族）：腿字段自成本体，
# annotate 的清腿循环对它们豁免。access-return-* 不在其列——引擎日
# 会话盘里也有回城卡，尾段腿由 annotate 自己推导。
# R70b（2026-11-30）：access-return-* 并入——回城卡的班次明细/尾段腿是
# attach_return_cards/引擎物化的产物，leg_pairs 不以回城卡成对，全量
# annotate 清了永远没人补（库存裸卡实录）；响应副本每轮幂等重建不受影响。
_RESPONSE_RENDER_PREFIXES = (
    _BRIDGE_ID_PREFIX,
    TAXI_BOARD_PREFIX,
    RETURN_CARD_PREFIX,
)


def _clock_minutes(value) -> int | None:
    """time → 当天分钟数（None 透传）。"""
    if value is None:
        return None
    return value.hour * 60 + value.minute


def _time_of(minutes: int) -> dt_time:
    """当天分钟数 → time（夹在 00:00..23:59）。"""
    minutes = max(0, min(23 * 60 + 59, int(minutes)))
    return dt_time(minutes // 60, minutes % 60)


def _parse_clock_text(text) -> dt_time | None:
    """'14:30' → time；空值/坏值 None。"""
    if not text:
        return None
    try:
        hh, mm = str(text)[:5].split(":")
        return dt_time(int(hh), int(mm))
    except (TypeError, ValueError):
        return None


def _return_card_name(detail: dict) -> tuple[str, str]:
    service = (detail.get("service_name") or "").strip()
    service_en = (detail.get("service_name_en") or "").strip()
    if service:
        return (
            L(f"🚌 回城 · {service}", f"🚌 Return · {service_en or service}"),
            f"🚌 Return · {service_en or service}",
        )
    return (L("🚌 回城（打车回市区）", "🚌 Return to city (taxi)"), "")


def _return_hint_source(detail: dict) -> dict:
    """R93（2026-12-04 圆明园重复腿案）：hint 文案的口径源。纯打车回程
    （无 service_name）时 detail 的 taxi_minutes/next_stop 就是回程打车
    本身（next_stop=「市区」）——hint 再拼「打车约N分 → 市区」等于同一段
    说两遍（与回城卡页脚腿行三处同屏）。班车回程（service_name 在）的
    taxi_minutes 是「落点 → 下一站」真尾段，保留。"""
    if not (detail.get("service_name") or "").strip():
        return {
            k: v for k, v in detail.items() if k not in ("taxi_minutes", "next_stop")
        }
    return detail


def _return_hint_text(detail: dict) -> str:
    depart = detail.get("depart_time") or ""
    arrive = detail.get("arrive_time") or ""
    alight = detail.get("alight") or ""
    if not (depart or arrive):
        return ""
    zh = "🚌 回城" + (f" {depart}" if depart else "")
    en = "🚌 Return" + (f" {depart}" if depart else "")
    if arrive:
        zh += f" · 约 {arrive} 到 {alight}" if alight else f" · 约 {arrive}"
        en += f" · arrives {arrive}" + (f" at {alight}" if alight else "")
    elif alight:
        zh += f" · 到 {alight}"
        en += f" at {alight}"
    # R38：回城落点 → 下一站的尾段打车是链的一部分——不写出来，用户看到
    # 「回城 18:08 到前门」后直接跳下一站卡，中间车程凭空消失（day3 慕田
    # 峪案「回城到下一个点的交通腿没有」）。
    _tail = detail.get("taxi_minutes")
    _stop = detail.get("next_stop")
    if isinstance(_tail, int) and _tail > 0 and _stop:
        zh += f" · 打车约{_tail}分 → {_stop}"
        en += f" · taxi ~{_tail} min to {_stop}"
    return L(zh, en)


def attach_return_cards(plan: ItineraryPlan) -> ItineraryPlan:
    """把回城段投影成一张独立卡（2026-11-16 用户拍板）。

    用户口径：①回城卡开始=游玩结束时间，有 SHUTTLE 就取最近的返程班次发车；
    ②回城卡落在午饭/晚饭同址占位卡之后——按时间排序（回城 14:30 晚于午饭
    14:08，不能排在午饭前面）。

    做法：读 ``annotate_legs`` 已经算好的返程链（景区卡 next_leg_detail,
    direction=return），在响应副本上生成 ``access-return-<景区卡>`` 卡：
    开始=班次发车（无时刻表用上一段结束），结束=到市区落点；插到「最后一张
    开始时间 ≤ 发车时刻」的条目之后；景区卡清腿、只留一行 ``return_hint``。
    ``detail.owner_item_id`` 指回景区卡，前端点班次仍按景区卡重排。

    只在 ``_plan_for_response`` 出站副本上调用——session/DB 不落卡，求解器、
    编辑链、心愿单同步都不受影响（幂等：每轮先按前缀摘掉旧卡）。
    """
    if plan is None:
        return plan
    out = plan.model_copy(deep=True)
    for day in out.days:
        day.items = [
            i for i in day.items if not (i.item_id or "").startswith(RETURN_CARD_PREFIX)
        ]
        site = None
        for item in day.items:
            if not isinstance(item, VisitItem):
                continue
            detail = item.next_leg_detail or {}
            if detail.get("direction") == "return":
                site = item
                break
        if site is None:
            continue
        detail = dict(site.next_leg_detail or {})
        start = _parse_clock_text(detail.get("depart_time"))
        if start is None:
            start = site.end_time
        if start is None:
            continue
        # 回城不得早于末站散场（2026-11-16 用户拍板「回城开始时间肯定是最后
        # 一个景点的结束时间」）：腿明细可能在上游补点/顺延之前算好，
        # depart_time 会落后于卡面 end_time（上海 D1 回城 16:00 vs 汽车乐园
        # 16:46 实拍）——出站投影时按卡面钳一次。
        site_end_min = _clock_minutes(site.end_time)
        start_min = _clock_minutes(start)
        clamped_return_start = False
        if site_end_min is not None and (start_min is None or start_min < site_end_min):
            start = _time_of(site_end_min)
            start_min = site_end_min
            clamped_return_start = True
        arrive = _parse_clock_text(detail.get("arrive_time"))
        if arrive is None or clamped_return_start:
            spent = detail.get("service_minutes")
            if spent is None:
                spent = site.next_leg_minutes or 0
            walk = int(detail.get("walk_minutes") or 0)
            arrive = _time_of((start_min or 0) + walk + int(spent))
        # 2026-11-22 大足石刻案：同址餐占位排在游后（午饭 14:00-15:00 锚在
        # 景区旁），班次 depart_time 恰好=散场时刻 → 回城卡与午饭完全重叠。
        # 用户拍板「回程腿给午饭让位、顺延到 15:00-16:47」：开始让到同址
        # 占位结束之后，到达时刻整体顺延。只认景区旁（≤SAME_VENUE_KM）的
        # 游后占位——市区晚饭与回城段重叠是正常抵达后用餐，不让。
        # R50：用户点选过返程班次时，回程必须按点选班次发车——游后同址餐
        # 不能把回程顺延到末班之后（那天选 15:30，餐卡把回程推到 17:08 后，
        # 回城卡丢了时刻、被排到全天最后）。让位规则只对默认班次生效。
        _chosen_ret = _clock_minutes(
            _parse_clock_text(getattr(site, "access_chosen_return", None))
        )
        site_pt = site.location or site.anchor_location
        meal_end_candidates: list[int] = []
        for m in day.items:
            if _chosen_ret is not None:
                break  # R50：点选班次优先，不让位
            if not isinstance(m, VisitItem) or m is site:
                continue
            if not (is_lunch_placeholder(m) or is_dinner_placeholder(m)):
                continue
            m_start = _clock_minutes(m.start_time)
            m_end = _clock_minutes(m.end_time)
            if m_start is None or m_end is None or site_end_min is None:
                continue
            if m_start < site_end_min - 5:  # 已吃过的饭不挡回程
                continue
            if m_start >= (_clock_minutes(arrive) or 0):  # 不与回程窗重叠
                continue
            m_pt = m.anchor_location or m.location
            if site_pt is None or m_pt is None:
                continue
            if haversine_km(site_pt, m_pt) > SAME_VENUE_KM:
                continue
            meal_end_candidates.append(m_end)
        if meal_end_candidates:
            hold = max(meal_end_candidates)
            if hold > (start_min or 0):
                arrive = _time_of(
                    (_clock_minutes(arrive) or 0) + hold - (start_min or 0)
                )
                start = _time_of(hold)
                start_min = hold
                clamped_return_start = True
        name, name_en = _return_card_name(detail)
        card = VisitItem(
            item_id=f"{RETURN_CARD_PREFIX}{site.item_id}",
            name=name,
            name_en=name_en or None,
            category="transfer",
            city=site.city,
            day=day.day,
            start_time=start,
            end_time=arrive,
            duration_minutes=max(
                0, (_clock_minutes(arrive) or 0) - (_clock_minutes(start) or 0)
            ),
            address=detail.get("gateway") or None,
            synthetic=True,
        )
        card_detail = dict(detail)
        card_detail["owner_item_id"] = site.item_id
        card_detail["to_city"] = True
        # 钳过的回城时刻同步回明细，前端腿行与卡片一致
        if clamped_return_start:
            card_detail["depart_time"] = _clock(start_min)
            card_detail["board_time"] = _clock(start_min)
            card_detail["arrive_time"] = _clock(_clock_minutes(arrive))
        card.next_leg_detail = card_detail
        # R38：回城卡带「落点 → 下一站」尾段腿——此前回城卡是裸 transfer
        # 卡，下一站无来路，时间线上「回城 → 下一站」的交通段整段不可见
        # （day3 慕田峪案）。卡上腿字段与 H5 导航/CALL TAXI 共用；响应副
        # 本渲染件，幂等重建、不入库。
        # R93（2026-12-04 用户实报「回城打车 REPEAT THREE TIMES，还把同一段
        # 重复计入交通时长」）：尾段腿只对班车回程成立——纯打车回程（无
        # service_name）的 taxi_minutes 就是回程本身（next_stop=「市区」），
        # 再挂卡上腿字段=卡面 14:10-14:40 这段车程又在页脚重复一行「距下一
        # 站 13.5 km · 打车约30分」，且时长被算两遍。卡本身就是这段腿。
        _tail_min = detail.get("taxi_minutes")
        _tail_km = float(detail.get("taxi_km") or 0.0)
        if (
            isinstance(_tail_min, int)
            and _tail_min > 0
            and detail.get("next_stop")
            and (detail.get("service_name") or "").strip()
        ):
            card.distance_to_next_km = round(_tail_km, 2)
            card.next_walk_minutes = max(
                1, round(_tail_km * 1000.0 * DETOUR_FACTOR / WALK_METERS_PER_MINUTE)
            )
            card.leg_source = "estimate"
            card.next_leg_mode = "taxi"
            card.next_leg_minutes = _tail_min
            card.next_leg_cost_cny = detail.get("taxi_cost")
        # R93：hint 从同步后的 card_detail 出文案——钳时刻/让位顺延后 hint
        # 与卡面时刻一致（此前用原始 detail，1520 会话实报 hint「回城
        # 14:49 · 约 16:01」与卡面 15:35-16:47 同屏冲突）。
        hint = _return_hint_text(_return_hint_source(card_detail))
        # 明细留在景区卡上（下一轮装配还要用它重算回城卡，幂等）；
        # 摘要行清掉，前端按 return_hint 跳过这整段块（不重复显示）。
        site.return_hint = hint or None
        site.distance_to_next_km = None
        site.next_walk_minutes = None
        site.next_leg_mode = None
        site.next_leg_minutes = None
        site.next_leg_cost_cny = None
        site.next_leg_cost_note = None
        cut = 0
        for pos, item in enumerate(day.items):
            start_min = _clock_minutes(getattr(item, "start_time", None))
            if start_min is None:
                continue
            if start_min <= (_clock_minutes(start) or 0):
                cut = pos + 1
        day.items.insert(cut, card)
    return out


def reconcile_return_projection(plan: ItineraryPlan) -> None:
    """R66（2026-11-30 用户实报 DAY8「回城 60 公里·接驳 142 分钟」与
    「15:30 回城 98 分钟」同屏 = DATA CONFLICT）：attach_return_cards
    投影时已把被投影景区卡的腿行清掉，但出站填充管线（heal 真填进
    餐厅后的**全量** annotate_legs——plan 里任何一天填进餐厅即触发）
    会把回城腿行在出站副本上重算回魂——同一回程两行两个口径（链合计
    142 = 步行+候车+车程+尾段打车 vs 卡面 98 = 步行+车程）同时可见。
    fast_turn 快路径不重投影时，引擎落盘的 access-return-* 卡与景区
    卡腿行同屏同理。此对账在 annotate 之后跑：当天已有 access-return-*
    卡（投影卡或引擎落卡）时，任何非投影条目不再携带可见 return 腿行；
    next_leg_detail 明细原样保留——投影重建、点选返程班次重排都还要
    用它（同 attach_return_cards 只清展示行不动明细的契约）。
    """
    for day in plan.days:
        cards: dict[str, VisitItem] = {}
        for i in day.items:
            iid = str(getattr(i, "item_id", "") or "")
            if iid.startswith(RETURN_CARD_PREFIX):
                cards[iid[len(RETURN_CARD_PREFIX) :]] = i
        if not cards:
            continue
        by_id = {
            str(getattr(i, "item_id", "") or ""): i
            for i in day.items
            if isinstance(i, VisitItem)
        }

        def _clear_visible(item: VisitItem) -> None:
            """清展示腿行（明细保留，投影重建/班次重排还要用）。"""
            item.distance_to_next_km = None
            item.next_walk_minutes = None
            item.next_leg_mode = None
            item.next_leg_minutes = None
            item.next_leg_cost_cny = None
            item.next_leg_cost_note = None
            # R96：上限腿标记也清——前端 hasKm 认它（公里未知也出腿行），
            # 不清则清完公里字段页脚照样渲染。
            item.next_leg_hotel_missing = False

        for item in day.items:
            iid = str(getattr(item, "item_id", "") or "")
            if iid.startswith(RETURN_CARD_PREFIX):
                continue
            if not isinstance(item, VisitItem):
                continue
            detail = getattr(item, "next_leg_detail", None)
            card = cards.get(iid)
            # R96（2026-12-05 it-35388ff7afd7 Day3 用户实报「DUPLICATE
            # TRANSPORTATION LEG STILL EXIST」）：宿主判据=当天有认领它的
            # 回城卡（access-return-<item_id>），不再只认 detail.direction。
            # 出站填充管线的全量 annotate 会把宿主腿从「回城链」重算成
            # 「回酒店」（酒店未验证 → 上限定 60 分钟 + next_leg_hotel_missing，
            # direction 丢失），旧判据漏判 → 宿主页脚「回酒店最多约 1 小时」
            # 与回城卡「打车 11.6 km · 约 28 分钟」同屏两段。
            if card is None and not (
                isinstance(detail, dict) and detail.get("direction") == "return"
            ):
                continue
            _clear_visible(item)
            if not getattr(item, "return_hint", None):
                # R93：hint 时刻以当天实际回城卡为准（单一样式单一来源），
                # 明细里的 depart/arrive 可能落后于卡面钳值；纯打车回程不拼
                # 尾段（同 _return_hint_source 契约）。宿主 detail 已被
                # annotate 改写成回酒店腿时，回城文案从卡上明细出（R96）。
                hint_src = detail if isinstance(detail, dict) else {}
                if card is not None and isinstance(card.next_leg_detail, dict):
                    hint_src = card.next_leg_detail
                hint_src = _return_hint_source(hint_src)
                if card is not None and card.start_time:
                    hint_src = dict(hint_src)
                    hint_src["depart_time"] = card.start_time.strftime("%H:%M")
                    hint_src["arrive_time"] = (
                        card.end_time.strftime("%H:%M") if card.end_time else None
                    )
                item.return_hint = _return_hint_text(hint_src) or None
        # R96b（2026-12-05 it-665d00e2bea1 Day6 二次实报：20:35「回酒店最多
        # 约 1 小时」+ 21:05「回城（打车回市区）」同屏）：宿主窗口里嵌套的
        # 占位餐（晚饭 19:05-20:35 ⊂ 长安十二时辰 18:05-21:05）也会挂
        # 「去酒店」腿（next_leg_detail.to_hotel=True；酒店未验证 → 上限 60
        # 分），与回城卡重复。嵌套件本身不承担回程——回城卡就是这段路。
        # 只认宿主时间窗内的嵌套件：回城后另去景点（Day1 南锣鼓巷）里的
        # 晚餐才是真·最后一段车程，不动。
        for owner_id in cards:
            owner = by_id.get(owner_id)
            if owner is None:
                continue
            o_start = _clock_minutes(owner.start_time)
            o_end = _clock_minutes(owner.end_time)
            if o_start is None or o_end is None:
                continue
            for item in day.items:
                if not isinstance(item, VisitItem) or item is owner:
                    continue
                detail = getattr(item, "next_leg_detail", None)
                if not (isinstance(detail, dict) and detail.get("to_hotel") is True):
                    continue
                s = _clock_minutes(item.start_time)
                e = _clock_minutes(item.end_time)
                if s is None or e is None:
                    continue
                if s >= o_start and e <= o_end:
                    _clear_visible(item)


def _attach_engine_outbound_legs(plan: ItineraryPlan) -> None:
    """R13m（2026-11-20 用户令「之前做的默认 SHUTTLE BUS 时刻显示、并且
    可以选择，现在没了，FIX」）：引擎去程接驳卡（access-out-*，R13-#3）
    挂班次显示链——打车到乘车点 / 专线段（发车+车程）/ 购票与官网行 +
    去程/返程班次 chips 数据（departures / returns / 当前班 depart_time）。

    legacy 的同类块挂在晨卡上（hotel-morning → 班次件锚定，6b4786c）；
    引擎日没有晨卡，去程卡自己就是班次段卡——把 detail 挂在它身上：
    owner_item_id=去程卡（点选去程按它重排当天）；next_item_id=景区卡
    （返程行按景区卡回推离场，d8ba13c 同契约）。班次窗口读景区卡的
    access_* 字段（引擎装配期盖卡，R13m，与 legacy attach_access 同口径）；
    当前班=去程卡排期时刻（求解器选定的那班，到点即发车、无候车）。
    幂等：annotate 每轮先清腿字段，本函数按当前布局重推导。
    """
    for day in plan.days:
        by_id = {
            i.item_id: i for i in day.items if isinstance(i, VisitItem) and i.item_id
        }
        for item in list(day.items):
            iid = item.item_id or ""
            if not iid.startswith(OUTBOUND_CARD_PREFIX):
                continue
            if not isinstance(item, VisitItem) or item.start_time is None:
                continue
            site = by_id.get(iid[len(OUTBOUND_CARD_PREFIX) :])
            if site is None or site is item:
                continue
            if (getattr(site, "access_mode", None) or "") not in (
                SCHEDULED_ACCESS_MODES
            ):
                continue  # 无档案/非班次点：普通腿链负责（打车模型）
            anchor_pt, _anchor_name = _day_city_anchor(day)
            boarding = getattr(site, "access_boarding", None)
            depart_min = _clock_minutes(item.start_time)
            if depart_min is None:
                continue
            ride = int(getattr(site, "access_ride_minutes", None) or 0)
            last = int(getattr(site, "access_last_mile_minutes", None) or 0)
            km = 0.0
            taxi_minutes = 0
            if anchor_pt is not None and boarding is not None:
                km = haversine_km(anchor_pt, boarding)
                taxi_minutes = taxi_leg_min(km) or 0
            br = {
                "mode": site.access_mode,
                "minutes": taxi_minutes + ride + last,
                "taxi_km": round(km, 2),
                "taxi_minutes": taxi_minutes,
                "rush": 0,
                # R16：到点缓冲进候车行（强约束班车前 15 分到乘车点）
                "wait": SHUTTLE_BOARD_BUFFER_MINUTES,
                "service": ride,
                "last": last,
                "board": depart_min,
                "depart": depart_min,
            }
            # R20②（2026-11-23 展示平权）：legacy 的 access_breakdown 会调
            # service_options 把「同站接驳车/火车等多种方式」填进 br["options"]，
            # _access_detail 据此出多候选并排块。引擎去程卡此前手工构造 br 漏了
            # 这一步 → 只走单服务分支（八达岭只有 877 路一块）。这里补齐同一
            # 构造链：以求解器选定的发车时刻（depart_min）为 board 锚，各候选
            # 乘车点坐标交给 _options_detail 重算 taxi 段，口径与 legacy 一致。
            try:
                from app.services import access_services

                br["options"] = access_services.service_options(
                    site.city or item.city,
                    site.name,
                    board_minutes=depart_min,
                    ride_fallback=ride,
                    last_fallback=last,
                    wait_fallback=SHUTTLE_BOARD_BUFFER_MINUTES,
                    taxi_minutes=lambda coords: 0,  # 打车段已拆独立卡，不叠加
                )
            except Exception:  # noqa: BLE001 - 班次库不可用=保留单服务块
                pass
            detail = _access_detail(item, site, br)
            # 引擎口径：班次=求解器选定的那班（到点即发车）；owner=去程卡
            # （点选重排），返程行按景区卡（detail.next_item_id=景区卡）。
            detail["owner_item_id"] = item.item_id
            item.leg_source = "estimate"
            item.next_leg_mode = "access"
            item.next_leg_minutes = ride
            item.next_leg_cost_cny = estimate_taxi_fare(
                item.city or site.city, float(km)
            ) + access_fare_estimate(site.access_mode)
            item.next_leg_cost_note = L(
                "含接驳票价估算", "includes an estimated shuttle fare"
            )
            item.next_leg_detail = detail


def attach_outbound_taxi_cards(plan: ItineraryPlan) -> ItineraryPlan:
    """R14（2026-11-21 用户令「打车应该在酒店和去程之间」FIX）：引擎远郊日
        去程卡 detail 里的打车段（酒店/城心锚 → 市区乘车点）拆成独立 🚕 卡，
        插在晨卡与去程卡之间——时间线上先「打车到乘车点」再「班车发车」，
        打车不再顶在班车卡里。与回城卡/交通桥卡同契约：响应副本渲染件
    （api._plan_for_response 幂等挂载），会话本体与持久快照零打车卡——
        点选班次/编辑重排机器面零变化（session 侧 detail 保留 taxi 字段，
        仅下发副本清零防双显）。legacy 零变化（打车行挂晨卡上）。
    重推导从景区卡 canonical 字段读（不依赖副本上已剥的 detail）。
    幂等：先清 taxi-board-* 再按当前形状重挂（点选班次后 board 跟随新时刻）。
    """
    for day in plan.days:
        day.items = [
            i
            for i in day.items
            if not str(getattr(i, "item_id", "") or "").startswith(TAXI_BOARD_PREFIX)
        ]
    for day in plan.days:
        by_id = {
            i.item_id: i for i in day.items if isinstance(i, VisitItem) and i.item_id
        }
        anchor_pt, _anchor_name = _day_city_anchor(day)
        if anchor_pt is None:
            continue
        for item in list(day.items):
            iid = str(item.item_id or "")
            if not iid.startswith(OUTBOUND_CARD_PREFIX) or not isinstance(
                item, VisitItem
            ):
                continue
            if item.start_time is None:
                continue
            site = by_id.get(iid[len(OUTBOUND_CARD_PREFIX) :])
            if site is None or site is item:
                continue
            if (getattr(site, "access_mode", None) or "") not in (
                SCHEDULED_ACCESS_MODES
            ):
                # 非班次档案：普通腿链负责（同 _attach_engine_outbound_legs 闸）
                continue
            boarding = getattr(site, "access_boarding", None)
            if boarding is None:
                continue
            km = haversine_km(anchor_pt, boarding)
            # R16（2026-11-21 用户拍板「所有出租车含 15 分钟叫车；接强约束班次再
            # 加 15 分钟硬缓冲」）：打车卡跨度=叫车 15+车程（档案值优先，无档案
            # 按几何估——几何值已含叫车）；卡尾=班次前 15 分（到点缓冲，去程卡
            # 候车行同值），晨卡离店同式（materialize R16）。
            drive = int(getattr(site, "access_taxi_minutes", 0) or 0)
            if drive:
                taxi_min = drive + TAXI_HAIL_MINUTES
            else:
                taxi_min = taxi_leg_min(km) or 0
            if km <= 0.05 or taxi_min <= 0:
                continue  # 乘车点就在脚下：无打车段（与前端打车行同闸）
            board = _clock_minutes(item.start_time)
            if board is None or board <= 0:
                continue
            board_arrive = board - SHUTTLE_BOARD_BUFFER_MINUTES
            if board_arrive <= 0:
                continue
            idx = day.items.index(item)
            prev_end = None
            for prev in day.items[:idx]:
                if isinstance(prev, VisitItem) and prev.end_time is not None:
                    m = _clock_minutes(prev.end_time)
                    if m is not None:
                        prev_end = m if prev_end is None else max(prev_end, m)
            start_min = board_arrive - taxi_min
            if prev_end is not None and prev_end > start_min:
                if prev_end >= board_arrive:
                    continue  # 前卡已顶到到点缓冲线：窗口不够，绝不硬塞
                start_min = prev_end
            span = board_arrive - start_min
            if span <= 0:
                continue
            gateway = str(getattr(site, "access_boarding_stop", "") or "")
            taxi = VisitItem(
                item_id=TAXI_BOARD_PREFIX + iid[len(OUTBOUND_CARD_PREFIX) :],
                name="🚕 打车前往%s · 约%d分钟" % (gateway or "乘车点", span),
                name_en="🚕 Taxi to %s (~%d min)"
                % (gateway or "the shuttle stop", span),
                category="transfer",
                city=item.city or site.city,
                day=item.day or day.day,
                start_time=_time_of(start_min),
                end_time=_time_of(board_arrive),
                duration_minutes=span,
                synthetic=True,
            )
            # R56（2026-11-29 用户令「交通腿统一成『距下一站 X km · 车程约 N 分 ·
            # ¥Y』一种形式，点击按方式分流」）：打车卡带统一腿字段——H5 用同一
            # legRowParts 渲染成「↓ 距乘车点 X km · 车程约 N 分钟（含叫车） · 约
            # ¥Y」，不再裸出「🚕 打车前往乘车点」卡名；打车终点=乘车点（taxi_to），
            # 前端整卡/腿行点击都分流到高德打车（起点=当前位置）。距离/分钟/费用
            # 与晨卡页脚同源（锚点→乘车点直线距离 + 档案车程或几何估 + 城市价目），
            # 不编造；字段随响应副本派发（幂等重挂），会话本体与存量快照零变化。
            taxi.next_leg_mode = "taxi"
            taxi.distance_to_next_km = round(km, 2)
            taxi.next_walk_minutes = max(
                1, round(km * 1000.0 * DETOUR_FACTOR / WALK_METERS_PER_MINUTE)
            )
            taxi.next_leg_minutes = taxi_min
            taxi.next_leg_cost_cny = estimate_taxi_fare(
                item.city or site.city, float(km)
            )
            taxi.leg_source = "estimate"
            taxi.next_leg_detail = {
                "taxi_to": {
                    "name": gateway or L("乘车点", "the shuttle stop"),
                    "lon": boarding.lon,
                    "lat": boarding.lat,
                }
            }
            day.items.insert(idx, taxi)
            # 下发副本剥掉去程卡的打车行（打车信息由独立卡自明，防双显）；
            # 车费行同步去掉打车份。session 侧 detail 不动（机器面零变化）。
            detail = item.next_leg_detail or {}
            stripped = dict(detail)
            stripped["taxi_km"] = 0.0
            stripped["taxi_minutes"] = 0
            stripped["taxi_cost"] = 0
            item.next_leg_detail = stripped
            item.next_leg_cost_cny = access_fare_estimate(site.access_mode)
    return plan


#: 酒店信息缺失的腿上限分钟（2026-12-04 用户令「first transportation leg
#: from hotel in the morning is not able to calculate due to missing hotel
#: information ... show as <maximum 1 hour estimation due to missing hotel
#: information>, then have that transportation leg click into 高德 in the
#: same way as others」；同令「last transportation leg back to hotel is the
#: same」）：酒店卡没验证（无真坐标）时，晨卡出发腿与末站回酒店腿两端缺
#: 一端，距离/车程/费用全失真——按「最多约 1 小时」上限口径出腿，不报
#: 假公里数假费用；前端统一腿行照常渲染、点击照常进高德（起点=我的位置，
#: 不依赖酒店坐标）。酒店验证后有真坐标，annotate 每轮全量重算即恢复
#: 真实测算。
#: （常量本体在 rules.HOTEL_MISSING_LEG_MINUTES，排期与展示同口径；
#: 此处再导出保持 legs.HOTEL_MISSING_LEG_MINUTES 读法。）


def _hotel_gap_leg_fields(item: VisitItem, *, to_hotel: bool) -> None:
    """把一条腿改写成「酒店信息缺失·最多约 1 小时」上限口径。"""
    item.next_leg_mode = "taxi"
    item.distance_to_next_km = None  # 酒店未知：公里数失真，宁缺毋假
    item.next_walk_minutes = None
    item.leg_source = "estimate"
    item.next_leg_minutes = HOTEL_MISSING_LEG_MINUTES
    item.next_leg_cost_cny = None
    item.next_leg_cost_note = L(
        "酒店信息缺失，按最多约 1 小时估算",
        "hotel not set — capped at ~1 hour",
    )
    # detail 不写 direction=return：出站 attach_return_cards 按该标投影
    # 「回城」卡——酒店缺失没有真实落点，不投影成卡，只出统一腿行。
    item.next_leg_detail = {
        "mode": "taxi",
        "hotel_missing": True,
        "to_hotel": to_hotel,
    }
    item.next_leg_hotel_missing = True


def _attach_hotel_gap_legs(plan: ItineraryPlan) -> None:
    """晨卡出发 / 末站回酒店：酒店没验证时的上限腿（2026-12-04 用户令）。

    酒店卡有真坐标 → 常规腿链照旧（真距离真车程）；酒店卡没坐标 → 这两条
    腿的两端缺一端，此前要么完全不出（回酒店腿整段消失）、要么按城市锚点
    报一个失真的「精确」车程——统一改挂「最多约 1 小时」上限腿。放在
    _attach_leg_returns / _attach_engine_outbound_legs 之后跑：真实回城链
    与班次接驳链是档案数据，优先保留，本函数只补缺口。
    """
    for day in plan.days:
        # ① 晨卡出发腿：hotel-morning 无真坐标且腿不是接驳链（班次链=真档案
        # 数据不动）→ 上限腿。跨城/换乘日晨卡的下一站是机场/车站（换乘卡
        # 负责），只认同城的带坐标下一站。
        for item in day.items:
            if not isinstance(item, VisitItem) or not _is_morning_hotel(item):
                continue
            if item.location is not None or item.next_leg_mode == "access":
                break  # 酒店已验证或已挂班次链：真实测算在场，不动
            nxt_ok = False
            for cand in day.items:
                if (
                    cand is item
                    or not isinstance(cand, VisitItem)
                    or cand.start_time is None
                ):
                    continue
                if getattr(cand, "category", "") == "transfer":
                    continue  # 桥卡/去程卡是渲染件，不是落脚点
                if cand.city != item.city or _point(cand) is None:
                    continue
                nxt_ok = True
                break
            if nxt_ok:
                _hotel_gap_leg_fields(item, to_hotel=False)
            break  # 每天最多一张晨卡
        # ② 回酒店腿：夜卡无真坐标（或夜卡缺坐标）→ 当天最后一张停靠卡挂上限腿。
        night = None
        for item in day.items:
            if isinstance(item, VisitItem) and str(item.item_id or "").startswith(
                "hotel-night"
            ):
                night = item
                break
        if night is None or night.location is not None:
            continue  # 无夜卡（离境日等）没有「回酒店」；酒店已验证=真测算照旧
        last: VisitItem | None = None
        for item in day.items:
            if not isinstance(item, VisitItem) or item.start_time is None:
                continue
            if _is_morning_hotel(item) or str(item.item_id or "").startswith(
                "hotel-night"
            ):
                continue
            if getattr(item, "category", "") == "transfer":
                continue  # 桥卡/回城卡/去程卡是渲染件，不是停靠点
            # 没坐标的占位餐卡也作锚点：回酒店腿的终点本来就是未知酒店，
            # 前端上限分支不用坐标（高德路线页自填终点），不能因为它算不出
            # 坐标就让这最后一段整段消失（2026-12-04 D7 上海午饭后无腿案）。
            last = item
        if last is None:
            continue
        # 末站在另一座城（D7 上海落地日：午饭还在西安、随后换乘卡飞上海）：
        # 「回酒店」是落地后的那段，由换乘卡负责，不能挂在西安的午饭卡上。
        if (
            night.city
            and getattr(last, "city", None)
            and str(last.city) != str(night.city)
        ):
            continue
        if _has_return_chain(last) or last.next_leg_mode == "access":
            continue  # 真回城链/班次链在场：那是档案数据，不覆盖
        if last.distance_to_next_km is not None:
            continue  # 已有到真实下一站（带坐标卡）的腿：那条腿负责
        # 回城链若就起自「最后一站」同一地点（人还站在那儿，如全天在慕田峪、
        # 晚饭锚在景区），这最后一段已由链负责，不叠上限腿（test_leg_fares
        # 回归口径）。链起自别处、且中间已有回城卡（远郊回城后又在城里吃
        # 晚饭，D1 北京真实形状）→ 回酒店这最后一段仍缺，照挂上限腿。
        idx_last = day.items.index(last)
        chain_idx = None
        for j in range(idx_last - 1, -1, -1):
            prev_item = day.items[j]
            if isinstance(prev_item, VisitItem) and _has_return_chain(prev_item):
                chain_idx = j
                break
        if chain_idx is not None:
            chain_item = day.items[chain_idx]
            # 链挂在回城渲染卡上（或链与末站之间已有回城卡）=回城已经走完，
            # 人回到城里，回酒店这最后一段仍缺 → 照挂上限腿。
            returned = getattr(chain_item, "category", "") == "transfer" or any(
                isinstance(x, VisitItem) and getattr(x, "category", "") == "transfer"
                for x in day.items[chain_idx + 1 : idx_last]
            )
            if not returned:
                continue
        _hotel_gap_leg_fields(last, to_hotel=True)


def _gate_item_links(plan: ItineraryPlan) -> None:
    """行程卡预约按钮的链接也过白名单闸（2026-11-16 用户拍板「链接先验证」）。

    卡面 🎫 预约按钮用的就是 VisitItem.booking_url，与腿行链接同源同风险
    （景山公园 bjgyol.com.cn 这类死链同样会从卡面出去）；幂等。
    """
    for day in plan.days:
        for item in day.items:
            if not isinstance(item, VisitItem):
                continue
            raw_value = getattr(item, "booking_url", None)
            if not raw_value:
                continue
            item.booking_url = _url(raw_value) or None


#: 规划页外链白名单（2026-11-16 用户拍板「post 出去的链接必须先验证」）。
#: 由 app/jobs/verify_access_links.py 实检生成；不在白名单 / verdict=dead 的
#: 链接一律不出——宁缺勿滥，不再把死链或没核实的页面贴到行程卡上。
_VERIFIED_LINKS_FILE = (
    Path(__file__).resolve().parents[2] / "data" / "verified_links.json"
)
_LINK_CACHE: dict = {"mtime": None, "links": {}}


def _verified_links() -> dict:
    """读白名单（按 mtime 热更新；文件缺失=全部拒发，不出未验证链接）。"""
    try:
        mtime = _VERIFIED_LINKS_FILE.stat().st_mtime
    except OSError:
        return {}
    if _LINK_CACHE["mtime"] == mtime:
        return _LINK_CACHE["links"]
    links: dict = {}
    try:
        payload = json.loads(_VERIFIED_LINKS_FILE.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("links"), dict):
            links = payload["links"]
    except (OSError, ValueError):
        links = {}  # 白名单损坏=不出链（宁可没有链接，也不贴未验证页面）
    _LINK_CACHE["mtime"] = mtime
    _LINK_CACHE["links"] = links
    return links


def _url(raw) -> str:
    """库里的链接先归一成绝对地址，再按实检白名单放行（2026-11-16 用户拍板）。

    旧实现只补 https 就贴出去：八达岭「购票/预约」指向 ticket.badaling.cn，
    实测 TLS 握手失败 + http 404 = 死链。现在只发 app/data/verified_links.json
    里实检通过的（ok / ok_http_only / ok_retry / blocked_bot）；ok_http_only
    用 http 展示地址（站点本身不支持 TLS）。未在白名单=未验证，一并拒发。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    if not text.startswith(("http://", "https://")):
        text = "https://" + text.lstrip("/")
    # 双 scheme 候选：库里可能存 http（站点不支持 TLS），调用方也可能给裸域名
    links = _verified_links()
    matched = text
    entry = links.get(text)
    if not isinstance(entry, dict):
        alt = (
            "http://" + text[len("https://") :]
            if text.startswith("https://")
            else "https://" + text[len("http://") :]
        )
        entry = links.get(alt)
        if isinstance(entry, dict):
            matched = alt
    if not isinstance(entry, dict):
        return ""
    verdict = str(entry.get("verdict") or "").strip().lower()
    if verdict in ("", "dead", "unknown"):
        return ""
    display = str(entry.get("display_url") or "").strip()
    return display or matched


def _clock(minutes) -> str | None:
    """570 → '09:30'；空值/越界回 None（前端只当补充信息）。"""
    try:
        value = int(minutes)
    except (TypeError, ValueError):
        return None
    if not (0 <= value < 24 * 60):
        return None
    return f"{value // 60:02d}:{value % 60:02d}"


def _options_detail(
    a: VisitItem,
    b: VisitItem,
    br: dict,
    opts: list[dict],
    _from,
    city: str,
) -> dict:
    """多方式候选块明细：推荐项平铺为顶层字段（兼容旧读法），全量进 options。"""
    _rush = MORNING_RUSH_EXTRA_MINUTES if _is_morning_hotel(a) else 0
    for o in opts:
        if (
            o.get("boarding_lon") is not None
            and o.get("boarding_lat") is not None
            and _from is not None
        ):
            km = haversine_km(
                _from,
                GeoPoint(lon=float(o["boarding_lon"]), lat=float(o["boarding_lat"])),
            )
            o["taxi_km"] = round(km, 2)
            o["taxi_minutes"] = taxi_leg_min(km) + _rush
        else:
            o.setdefault("taxi_km", br.get("taxi_km"))
            o.setdefault("taxi_minutes", br.get("taxi_minutes"))
        # R63：0 距离打车段（taxi-board 插卡后字段清零又被全量重算捞回）
        # 按 legs.py 同款 0.05m 闸清零——真实短途起步价口径不变。
        _r63_km = float(o.get("taxi_km") or 0.0)
        o["taxi_cost"] = estimate_taxi_fare(city, _r63_km) if _r63_km > 0.05 else 0
        _fare = o.get("fare_cny")
        o["access_cost"] = (
            float(_fare) if _fare is not None else access_fare_estimate(o.get("mode"))
        )
        # 购票优先景点自身预约入口（与旧口径一致），官网用班次行/景点官网
        o["booking_url"] = _url(getattr(b, "booking_url", None)) or _url(
            o.get("ticket_url")
        )
        o["official_url"] = (
            _url(o.get("official_url"))
            or _url(o.get("ticket_url"))
            or _url(getattr(b, "website", None))
        )
    rec = opts[0]
    return {
        "mode": "access",
        "taxi_km": round(float(br.get("taxi_km") or 0.0), 2),
        "taxi_minutes": int(br.get("taxi_minutes") or 0),
        "taxi_rush_note": (
            L("含早高峰 15′", "incl. 15' rush-hour traffic")
            if int(br.get("rush") or 0) > 0
            else ""
        ),
        "wait_minutes": int(rec.get("wait_minutes") or 0),
        "service_minutes": int(rec.get("ride_minutes") or 0),
        "walk_minutes": int(rec.get("last_mile_minutes") or 0),
        "gateway": rec.get("boarding_stop") or "乘车点",
        "alight": rec.get("alight_stop"),
        "service_name": rec.get("service_name") or "",
        "operator": rec.get("operator"),
        "departures": rec.get("departures") or [],
        "returns": rec.get("returns") or [],
        "fare_text": rec.get("fare_text"),
        "board_time": _clock(br.get("board")),
        # 下一站卡 id：去程卡上点「返程班次」时按它回推离场（2026-11-16）
        "next_item_id": getattr(b, "item_id", None),
        "depart_time": rec.get("depart"),
        "arrive_time": rec.get("arrive"),
        "taxi_cost": rec.get("taxi_cost"),
        "access_cost": rec.get("access_cost"),
        "booking_url": rec.get("booking_url"),
        "official_url": rec.get("official_url"),
        "options": opts,
    }


def _access_detail(a: VisitItem, b: VisitItem, br: dict) -> dict:
    """接驳腿拆分（2026-11-16 用户拍板：网页要看清楚打车段/专线/步行/预约）。

    数据优先用卡上已挂的官方班次（w12_0039）；没有就现场查一次
    ``access_services``（读不到就只给打车+时长，不编 URL）。
    2026-11-16 二拍：同站有接驳车/火车等多种方式时，``options`` 出
    多个候选块（换乘少+时间短者 recommended），乘车点按方式各显清晰站名。
    """
    _from = a.location or getattr(a, "anchor_location", None)
    city = a.city or b.city or ""
    opts = [
        dict(o)
        for o in (br.get("options") or [])
        if isinstance(o, dict) and o.get("service_name")
    ]
    if opts:
        return _options_detail(a, b, br, opts, _from, city)

    window = _service_window(b)

    def _pick(attr: str, fallback=None):
        val = getattr(b, attr, None)
        if val not in (None, "", []):
            return val
        got = window.get(attr)
        return got if got not in (None, "", []) else fallback

    details = {
        "mode": "access",
        "taxi_km": round(float(br.get("taxi_km") or 0.0), 2),
        "taxi_minutes": int(br.get("taxi_minutes") or 0),
        "taxi_rush_note": (
            L("含早高峰 15′", "incl. 15' rush-hour traffic")
            if int(br.get("rush") or 0) > 0
            else ""
        ),
        "wait_minutes": int(br.get("wait") or 0),
        "service_minutes": int(br.get("service") or 0),
        "walk_minutes": int(br.get("last") or 0),
        "gateway": _pick("access_boarding_stop") or "乘车点",
        "alight": _pick("access_alight_stop"),
        "service_name": _pick("access_service_name") or "",
        "operator": _pick("access_operator"),
        "departures": _pick("access_depart_times") or [],
        "returns": _pick("access_return_times") or [],
        "fare_text": _pick("access_fare_text"),
        "board_time": _clock(br.get("board")),
        # 下一站卡 id：去程卡上点「返程班次」时按它回推离场（2026-11-16）
        "next_item_id": getattr(b, "item_id", None),
        "depart_time": _clock(br.get("depart")),
        "arrive_time": _clock(
            (br.get("depart") or 0)
            + int(br.get("service") or 0)
            + int(br.get("last") or 0)
            if br.get("depart") is not None
            else None
        ),
        "taxi_cost": (
            estimate_taxi_fare(a.city or b.city, float(br.get("taxi_km") or 0.0))
            if float(br.get("taxi_km") or 0.0) > 0.05
            else 0
        ),
        "access_cost": access_fare_estimate(br.get("mode")),
        # 购票优先用景点自己的预约入口（比线路页更贴近下单动作），
        # 官网用官方时刻表/说明页；两个都缺才留空，前端不出死链。
        "booking_url": _url(getattr(b, "booking_url", None))
        or _url(_pick("access_ticket_url")),
        "official_url": _url(_pick("access_official_url"))
        or _url(getattr(b, "website", None)),
    }
    return details


def _access_return_detail(a: VisitItem, b: VisitItem, br: dict) -> dict:
    """回城腿拆分（2026-11-16 用户拍板「回城也是一样的接驳三段」）。

    段序与去程镜像：步行回乘车点 → 返程专线 → 市区落点打车到下一站；
    班次/票价/预约读 a 的返程档案（锚定占位餐卡已随锚继承），购票/官网
    仍优先景点自己的预约入口。
    """

    window = _service_window(a)

    def _pick(attr: str, fallback=None):
        val = getattr(a, attr, None)
        if val not in (None, "", []):
            return val
        got = window.get(attr)
        return got if got not in (None, "", []) else fallback

    depart = br.get("depart")
    ride = int(br.get("service") or 0)
    return {
        "mode": "access",
        "direction": "return",
        "taxi_km": round(float(br.get("taxi_km") or 0.0), 2),
        "taxi_minutes": int(br.get("taxi_minutes") or 0),
        "taxi_rush_note": (
            L("含早高峰 15′", "incl. 15' rush-hour traffic")
            if int(br.get("rush") or 0) > 0
            else ""
        ),
        "wait_minutes": int(br.get("wait") or 0),
        "service_minutes": ride,
        "walk_minutes": int(br.get("last") or 0),
        "gateway": _pick("access_alight_stop") or "返程乘车点",
        "alight": _pick("access_boarding_stop"),
        "next_stop": b.name,
        "service_name": _pick("access_service_name") or "",
        "operator": _pick("access_operator"),
        "departures": _pick("access_return_times") or [],
        "returns": [],
        "fare_text": _pick("access_fare_text"),
        "board_time": _clock(br.get("board")),
        # 下一站卡 id：去程卡上点「返程班次」时按它回推离场（2026-11-16）
        "next_item_id": getattr(b, "item_id", None),
        "depart_time": _clock(depart),
        # R38：到达口径与 materialize 卡面对齐（含下客步行）——此前少算
        # last 分量，hint「约 18:00」与回城卡面「18:08」双口径打架。
        "arrive_time": _clock(
            depart + ride + int(br.get("last") or 0) if depart is not None else None
        ),
        "taxi_cost": estimate_taxi_fare(
            a.city or b.city, float(br.get("taxi_km") or 0.0)
        ),
        "access_cost": access_fare_estimate(br.get("mode")),
        "booking_url": _url(getattr(a, "booking_url", None))
        or _url(_pick("access_ticket_url")),
        "official_url": _url(_pick("access_official_url"))
        or _url(getattr(a, "website", None)),
    }


def _scrub_board_day_taxi_fields(plan: ItineraryPlan) -> None:
    """R62 收口（2026-11-29「同一段打车显示三遍」的Backend 半边）。

    当日存在 ``taxi-board-*``（去程打车卡）时，打车段由打车卡的统一腿行
    独家呈现——同日其它卡出向接驳明细（``next_leg_detail``，mode=access
    且非回城）里的打车段字段清零，避免 R14 清零被出站前全量 annotate
    重算回来后留下「无显示消费方的双写数据」。回城明细
    （direction=return）与打车卡自身字段不动；
    ``estimate_taxi_fare(city, 0)`` 返回起步价，故清零为 0 值而非 None。
    """
    for day in plan.days:
        has_board = any(
            str(getattr(i, "item_id", "") or "").startswith("taxi-board-")
            for i in day.items
        )
        if not has_board:
            continue
        # R57c 续：仅当去程接驳链真实在场（access-out-* 明细带 service_name，
        # 与前端 chainOnOutboundCard 同口径）才清——legacy 盘面（无去程卡、
        # 晨卡自出整块链）的晨卡打车行仍有消费方，不清。
        has_out_chain = any(
            str(getattr(i, "item_id", "") or "").startswith("access-out-")
            and isinstance(getattr(i, "next_leg_detail", None), dict)
            and (i.next_leg_detail or {}).get("service_name")
            for i in day.items
        )
        if not has_out_chain:
            continue
        for item in day.items:
            if str(getattr(item, "item_id", "") or "").startswith("taxi-board-"):
                continue
            detail = getattr(item, "next_leg_detail", None)
            if not isinstance(detail, dict):
                continue
            if detail.get("mode") != "access" or detail.get("direction") == "return":
                continue
            detail["taxi_km"] = 0.0
            detail["taxi_minutes"] = 0
            detail["taxi_cost"] = 0
            for o in detail.get("options") or []:
                if isinstance(o, dict):
                    o["taxi_km"] = 0.0
                    o["taxi_minutes"] = 0
                    o["taxi_cost"] = 0
            try:
                item.next_leg_cost_cny = float(detail.get("access_cost") or 0)
            except (TypeError, ValueError):
                item.next_leg_cost_cny = 0


def _clear_leg(item: VisitItem) -> None:
    item.distance_to_next_km = None
    item.next_walk_minutes = None
    item.leg_source = None
    item.next_leg_minutes = None
    item.next_leg_mode = None
    item.next_leg_cost_cny = None
    item.next_leg_cost_note = None
    item.next_leg_hotel_missing = False  # 酒店缺失上限腿每轮重推导（幂等）
    item.next_leg_detail = None
