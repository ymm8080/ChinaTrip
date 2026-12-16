# -*- coding: utf-8 -*-
"""R41b：自由安排午/晚餐卡 → 就近推荐真餐厅（读路径自愈）。

用户 2026-11-25 复测「no restrant is recommended on the plan」+「keep（按写明
日程）也应该走 CP-SAT」：keep 盘每天被必去景点压满，引擎/legacy 都挤不出独立
餐块，餐卡留「午饭/晚饭（自由安排）」——本闸把占位卡的身份换成就近真餐馆
（打分与引擎同源：评分 × 评分数 × 距离），不动任何景点与时刻。
"""

from __future__ import annotations

from datetime import time
from types import SimpleNamespace

from app.services.agent.plan import heal_free_meal_cards
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.rules import travel_gap_needed


def _sight(item_id, name, lon, lat, start, dur=150):
    end = time(
        (start.hour * 60 + start.minute + dur) // 60 % 24, (start.minute + dur) % 60
    )
    return VisitItem(
        item_id=item_id,
        name=name,
        category="temple",
        city="北京",
        day=1,
        location=GeoPoint(lon=lon, lat=lat),
        start_time=start,
        end_time=end,
        duration_minutes=dur,
    )


def _placeholder(item_id, name, start, dur=60):
    end = time(
        (start.hour * 60 + start.minute + dur) // 60 % 24, (start.minute + dur) % 60
    )
    return VisitItem(
        item_id=item_id,
        name=name,
        category="food",
        city="北京",
        day=1,
        start_time=start,
        end_time=end,
        duration_minutes=dur,
    )


def _row(name, lon, lat, rating, count=None):
    return {
        "name": name,
        "category": "food",
        "location": (lon, lat),
        "rating": rating,
        "rating_count": count,
        "source_poi_id": "poi-" + name,
    }


class _Store:
    def __init__(self, rows):
        self._rows = list(rows)

    def restaurant_rows_in_city(self, city):
        return list(self._rows)


def _session(days):
    plan = ItineraryPlan(itinerary_id="it1", cities=["北京"], days=days)
    return SimpleNamespace(plan=plan, session_id="s1")


# 天坛 (116.4128, 39.8836)。1.11km 外的高评论数店 vs 1.9km 外的小样本满分店。
_ROWS = [
    _row("南门涮肉(天坛店)", 116.4120, 39.8840, 4.5, 106),
    _row("提督·TIDU(北京坊店)", 116.4010, 39.8790, 4.5, 60),
    _row("一条评论满分店", 116.4129, 39.8837, 5.0, 1),
    _row("远郊满分店", 117.2000, 40.3000, 5.0, 999),
]


def _day_one():
    return DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "天坛", 116.4128, 39.8836, time(9, 0)),
            _placeholder("meal-lunch-1", "午餐", time(12, 10)),
            _placeholder("meal-dinner-1", "晚饭", time(18, 30)),
        ],
    )


def test_free_cards_fill_with_nearby_restaurants_by_score():
    session = _session([_day_one()])
    notes = heal_free_meal_cards(session, store=_Store(_ROWS))
    items = {i.item_id: i for i in session.plan.days[0].items}
    lunch = items["meal-lunch-1"]
    dinner = items["meal-dinner-1"]
    # 评分数把「5.0×1 条」压下去：午餐落 4.5×106 的天坛店
    assert lunch.name == "南门涮肉(天坛店)"
    assert lunch.location is not None and lunch.poi_id
    assert lunch.start_time == time(12, 10)  # 卡号/时刻不动
    # 晚餐拿第二家（同日不重复）
    assert dinner.name == "提督·TIDU(北京坊店)"
    # 一条评论的 5.0 分店：评分数闸挡下，绝不进卡
    assert all(i.name != "一条评论满分店" for i in session.plan.days[0].items)
    assert len(notes) == 2 and "南门涮肉" in notes[0]
    # 幂等：填完的卡不再是占位件
    assert heal_free_meal_cards(session, store=_Store(_ROWS)) == []


def test_card_outside_meal_window_is_left_alone():
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "天坛", 116.4128, 39.8836, time(9, 0)),
            _placeholder("meal-lunch-1", "午餐", time(9, 30)),  # 早餐时段的「午餐」
        ],
    )
    session = _session([day])
    assert heal_free_meal_cards(session, store=_Store(_ROWS)) == []
    assert session.plan.days[0].items[1].name == "午餐"


def test_no_nearby_restaurant_leaves_placeholder():
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "慕田峪长城", 116.5598, 40.4267, time(10, 0)),
            _placeholder("meal-dinner-1", "晚饭", time(18, 30)),
        ],
    )
    session = _session([day])
    assert heal_free_meal_cards(session, store=_Store(_ROWS)) == []
    assert session.plan.days[0].items[1].name == "晚饭"


def test_existing_named_meal_card_is_not_replaced():
    named = VisitItem(
        item_id="meal-dinner-2",
        name="四季民福烤鸭店（故宫店）",
        category="food",
        city="北京",
        day=1,
        start_time=time(18, 0),
        end_time=time(19, 0),
        duration_minutes=60,
    )
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[_sight("v1", "天坛", 116.4128, 39.8836, time(9, 0)), named],
    )
    session = _session([day])
    assert heal_free_meal_cards(session, store=_Store(_ROWS)) == []
    assert session.plan.days[0].items[1].name == "四季民福烤鸭店（故宫店）"


def test_remote_day_early_lunch_is_filled():
    # 远郊日回城前的午餐开场 11:08：与引擎 R41 时段窗同口径（≥11:00）应填，
    # 不能再被 legacy 卡窗（11:30）挡掉。
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _placeholder("meal-lunch-3", "午餐", time(11, 8)),
            _sight("v8", "天坛", 116.4128, 39.8836, time(12, 8), dur=240),
        ],
    )
    session = _session([day])
    assert heal_free_meal_cards(session, store=_Store(_ROWS))
    assert session.plan.days[0].items[0].name == "南门涮肉(天坛店)"


def test_card_nested_inside_sight_block_is_left_free():
    # 卡整体嵌在景点块内（游览途中就地用餐）：同址语义，不塞 2km 外的店。
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "天坛", 116.4128, 39.8836, time(9, 0), dur=240),
            _placeholder("meal-lunch-1", "午餐", time(12, 0)),
        ],
    )
    session = _session([day])
    assert heal_free_meal_cards(session, store=_Store(_ROWS)) == []
    assert session.plan.days[0].items[1].name == "午餐"


def test_only_thin_evidence_nearby_keeps_placeholder_and_discloses():
    # 用户 D1 形态：颐和园 2km 无店、圆明园 2km 只有一家 5.0×1 条 → 留占位，
    # 并在 assumptions 披露「附近只有评论数不足的餐馆」。
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "颐和园", 116.2749, 39.9987, time(9, 0), dur=240),
            _sight("v2", "圆明园", 116.3137, 40.0021, time(13, 37), dur=45),
            _placeholder("meal-dinner-1", "晚饭", time(18, 30)),
        ],
    )
    session = _session([day])
    thin_rows = [_row("天厨妙香素食餐厅(清华店)", 116.3100, 40.0100, 5.0, 1)]
    notes = heal_free_meal_cards(session, store=_Store(thin_rows))
    assert session.plan.days[0].items[2].name == "晚饭"  # 保持占位
    assert notes and "评论数不足" in notes[0]
    assert "天厨妙香" in notes[0]
    # 披露进 assumptions
    assert any("评论数不足" in a for a in session.plan.assumptions)


class _TwoTableStore(_Store):
    """restaurants 表为空、pois 荐点行有一家——两表都得查。"""

    def __init__(self, rows, rec_rows):
        super().__init__(rows)
        self._rec_rows = list(rec_rows)

    def recommendation_food_in_city(self, city):
        return list(self._rec_rows)


def test_both_tables_are_searched():
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "天坛", 116.4128, 39.8836, time(9, 0)),
            _placeholder("meal-lunch-1", "午餐", time(12, 10)),
        ],
    )
    session = _session([day])
    store = _TwoTableStore(
        [], [_row("四季民福烤鸭店(天坛店)", 116.4120, 39.8840, 4.9, 300)]
    )
    notes = heal_free_meal_cards(session, store=store)
    assert session.plan.days[0].items[1].name == "四季民福烤鸭店(天坛店)"
    assert notes


def test_same_name_in_both_tables_is_not_duplicated():
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "天坛", 116.4128, 39.8836, time(9, 0)),
            _placeholder("meal-lunch-1", "午餐", time(12, 10)),
            _placeholder("meal-dinner-1", "晚饭", time(18, 30)),
        ],
    )
    session = _session([day])
    same = _row("南门涮肉(天坛店)", 116.4120, 39.8840, 4.5, 106)
    store = _TwoTableStore([same], [dict(same, rating_count=90)])
    heal_free_meal_cards(session, store=store)
    names = [
        i.name for i in session.plan.days[0].items if i.item_id.startswith("meal-")
    ]
    # 两表同一家：并池后同名校验只留一条，不会同日两卡都是它
    assert names.count("南门涮肉(天坛店)") == 1


def test_pois_curated_row_fills_free_card():
    """读路径两表并池 × R41g 豁免：restaurants 空表时，pois 荐点行（无评
    分数）也能填卡——人工精选不受最小样本量闸限制。"""
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v1", "故宫博物院", 116.3970, 39.9160, time(9, 0), dur=240),
            _placeholder("meal-lunch-1", "午餐", time(12, 30)),
        ],
    )
    session = _session([day])
    curated = _row("四季民福烤鸭店（故宫店）", 116.4028, 39.9146, 5.0, None)
    curated["rec_tagged"] = True
    store = _TwoTableStore([], [curated])
    notes = heal_free_meal_cards(session, store=store)
    assert session.plan.days[0].items[1].name == "四季民福烤鸭店（故宫店）"
    assert notes and "四季民福" in notes[0]


def _transfer(item_id, name, start, dur):
    end = time(
        (start.hour * 60 + start.minute + dur) // 60 % 24, (start.minute + dur) % 60
    )
    return VisitItem(
        item_id=item_id,
        name=name,
        category="transfer",
        city="北京",
        day=1,
        start_time=start,
        end_time=end,
        duration_minutes=dur,
    )


def test_remote_shuttle_day_lunch_stays_free():
    """用户实报（2026-11-26）：D3 班车 11:08 到慕田峪，午餐卡却被绑城区的
    小吊梨汤(新奥店)（0.7km 近鸟巢），产出 49km/186 分假接驳腿。锚不得跨过
    班次卡——午餐的前邻是班车（无坐标）、后邻是慕田峪（2km 内无店）→ 宁留
    「自由安排」。"""
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _transfer("access-out-v8", "🚌 去程", time(9, 30), 98),
            _placeholder("meal-lunch-3", "午餐", time(11, 8)),
            _sight("v8", "慕田峪长城", 116.5598, 40.4267, time(12, 8), dur=240),
            _sight("v9", "北京奥林匹克公园", 116.3900, 39.9930, time(18, 35), dur=45),
        ],
    )
    session = _session([day])
    rows = [_row("小吊梨汤(新奥店)", 116.3970, 39.9900, 4.4, 53)]  # 0.7km 近奥园
    notes = heal_free_meal_cards(session, store=_Store(rows))
    lunch = session.plan.days[0].items[1]
    assert lunch.name == "午餐"  # 跨班次的锚无效：保持占位
    assert notes == []


def test_dinner_after_return_shuttle_fills_near_city_sight():
    # 回城班车之后的晚餐：后邻是城内景点（有坐标）→ 正常就近推荐。
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v8", "慕田峪长城", 116.5598, 40.4267, time(12, 8), dur=240),
            _transfer("access-return-v8", "🚌 回城", time(16, 30), 98),
            _placeholder("meal-dinner-1", "晚饭", time(19, 30)),
            _sight("v9", "北京奥林匹克公园", 116.3900, 39.9930, time(18, 35), dur=45),
        ],
    )
    session = _session([day])
    rows = [_row("小吊梨汤(新奥店)", 116.3970, 39.9900, 4.4, 53)]
    notes = heal_free_meal_cards(session, store=_Store(rows))
    dinner = session.plan.days[0].items[2]
    assert dinner.name == "小吊梨汤(新奥店)"
    assert notes and "小吊梨汤" in notes[0]


def test_filled_meal_retimes_next_site_with_travel_leg():
    """用户实报 Day2（2026-12-05）：12:00 午餐 45 分钟 → 12:45 钟鼓楼，
    换店后 7.9km 车程没算进下一站开幕（钟鼓楼仍 12:45）。

    占位卡换店前锚在上一站（同址 0 腿），换到新址后才出现「午餐→钟鼓楼」
    的真实车程；换店只 annotate 不改时刻，下一站必须按铁律 7 顺延。
    """
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            # 天坛 09:30-12:00；午餐 12:00-12:45（锚在上一站/天坛）；
            # 钟鼓楼 12:45 紧贴午餐收尾、本该再加车程。
            _sight("v3", "天坛", 116.4128, 39.8836, time(9, 30), dur=150),
            _placeholder("meal-lunch-2", "午餐", time(12, 0), dur=45),
            _sight("v4", "钟鼓楼", 116.3968, 39.9443, time(12, 45), dur=90),
            _sight("v5", "故宫博物院", 116.4096, 39.9255, time(14, 15), dur=130),
        ],
    )
    session = _session([day])
    notes = heal_free_meal_cards(session, store=_Store(_ROWS))
    assert notes and "南门涮肉" in notes[0]
    lunch = session.plan.days[0].items[1]
    zg = session.plan.days[0].items[2]
    gugong = session.plan.days[0].items[3]
    assert lunch.name == "南门涮肉(天坛店)"
    # 换店契约：卡自己的时刻不动
    assert lunch.start_time == time(12, 0)

    def _min(t):
        return t.hour * 60 + t.minute

    need = travel_gap_needed(lunch, zg)
    assert need, "午餐→钟鼓楼应有车程"
    # 下一站开幕必须包含这段腿——修复前 12:45 == 午餐收尾，腿被吞掉
    assert _min(zg.start_time) >= _min(lunch.end_time) + need
    assert _min(zg.start_time) > _min(time(12, 45))
    # 后续卡链随之后移，仍保留钟鼓楼→故宫的腿
    assert _min(gugong.start_time) >= _min(zg.end_time) + (
        travel_gap_needed(zg, gugong) or 0
    )
    # 顺延有披露
    assert any("按车程间隔顺延" in a for a in session.plan.assumptions)


def test_filled_dinner_retimes_next_site_with_travel_leg():
    """晚饭卡同源复现（用户追问「do we have same error for dinner card?」）：
    17:00 故宫收尾 → 17:00 晚饭（锚在故宫，占位）→ 18:00 钟鼓楼。换店后
    「晚饭→钟鼓楼」2.36km 的车程同样要计入下一站开幕，不能只修午饭。
    """
    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v5", "故宫博物院", 116.4096597, 39.9254957, time(14, 30), dur=150),
            _placeholder("meal-dinner-2", "晚饭", time(17, 0), dur=60),
            _sight("v4", "钟鼓楼", 116.3968826, 39.9443324, time(18, 0), dur=60),
        ],
    )
    session = _session([day])
    # 晚饭锚在最近的上一站（故宫）→ 推荐故宫旁的真店
    rows = [_row("四季民福烤鸭店(故宫店)", 116.4090, 39.9250, 4.6, 300)]
    notes = heal_free_meal_cards(session, store=_Store(rows))
    assert notes and "晚餐" in notes[0]
    dinner = session.plan.days[0].items[1]
    nxt = session.plan.days[0].items[2]
    assert dinner.name == "四季民福烤鸭店(故宫店)"
    assert dinner.start_time == time(17, 0)  # 换店契约：卡自己的时刻不动

    def _min(t):
        return t.hour * 60 + t.minute

    need = travel_gap_needed(dinner, nxt)
    assert need, "晚饭→钟鼓楼应有车程"
    assert _min(nxt.start_time) >= _min(dinner.end_time) + need
    assert _min(nxt.start_time) > _min(time(18, 0))


def _rule7_errors(plan):
    from app.services.itinerary.rules import validate_plan

    return [
        v
        for v in validate_plan(plan, poi_hours=[]).violations
        if v.rule_id == 7 and v.severity.value == "error"
    ]


def test_keep_path_fill_leaves_leg_to_outbound_closeout():
    """2026-12-09 用户实报 Day8 的完整链路回归：keep/both 盘「只换店不重排」
    （retime=False，`enforce_travel_gaps` 刻意不跑），换店后餐卡新址到下一站
    才出现的车程必须由出站收口（close_out_response）兜底——不能把「名字换了、
    腿没人算」的 0 分钟贴排交付出去。

    实报原文：弦月窗LUNETTE BY AMANDA(复兴路店) 21:37 散场到 M50创意园
    21:37 开场仅 0 分钟（打车约需 30 分钟）。
    """
    from app.services.itinerary.closeout import close_out_response

    day = DayPlan(
        day=1,
        base_city="北京",
        items=[
            _sight("v3", "天坛", 116.4128, 39.8836, time(9, 0), dur=120),
            _placeholder("meal-lunch-2", "午餐", time(11, 15), dur=60),
            # 换店后「午餐→颐和园」才是真车程（~17km，34 分钟）；12:40 开场
            # 只留 25 分钟，腿被吞掉
            _sight("v9", "颐和园", 116.2720, 39.9990, time(12, 40), dur=120),
        ],
    )
    session = _session([day])
    heal_free_meal_cards(session, store=_Store(_ROWS), retime=False)
    lunch = session.plan.days[0].items[1]
    assert lunch.name == "南门涮肉(天坛店)"
    # keep 契约：换店不跳时刻（错位留给下一道闸）
    assert (lunch.start_time, lunch.end_time) == (time(11, 15), time(12, 15))
    assert _rule7_errors(session.plan), "换店后应有 0 分钟贴排等收口"
    close_out_response(session.plan)
    assert _rule7_errors(session.plan) == []
