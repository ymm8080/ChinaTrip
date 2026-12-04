"""夜游/游船晚档收尾回归（2026-11-29 上海黄浦江游览案）。

游船行类别漂移（theme_park/attraction）让演出级晚档保障三张类表全失明：
黄浦江游览（东方明珠码头，池 #16、quality=0）沉 sight 梯子档尾，被远腿/
片区连贯闸挤掉（线上实录「第1天超出日终已让位→距主片区较远未排入」）。
本轮把「名含水上/夜游语素且带夜档信号」的行与演出同桶——城市晚档收尾位
（末日钉日+预算预扣+每城一场），solver 侧同步豁免 16:30 白天入场闸。
"""

import asyncio
from datetime import time

from app.services.agent.plan import PlanningAgent, _cand_is_night_cruise
from app.services.itinerary.models import PoiHours, VisitItem
from app.services.itinerary.solver import generic_entry_cap, is_night_cruise_item


def run(coro):
    return asyncio.run(coro)


class NoLLM:
    """候选闸不需要 LLM；任何调用都是测试哨兵。"""

    name = "no-llm"

    async def chat(self, messages, *, temperature: float = 0.3, max_tokens=None):
        raise AssertionError("candidate gate must not call the LLM")


def _cruise(**kw):
    base = dict(
        name="黄浦江游览（东方明珠码头）",
        city="上海",
        category="attraction",
        location=(121.50, 31.24),
        rating=None,
        address="滨江大道1832-1836号",
        opening_hours=None,
        best_visit_time="evening",
        suggested_duration_min=120,
        tags=[],
    )
    base.update(kw)
    return base


def _filler(city: str, n: int = 6) -> list[dict]:
    # 两个远距簇（距游船 >5km）：钉日不被近簇重排干扰，末日收尾可断言。
    rows: list[dict] = []
    for i in range(n):
        if i < 3:
            loc = (121.20 + (i % 3) * 0.01, 31.20)
        else:
            loc = (121.70 + (i % 3) * 0.01, 31.26)
        rows.append(
            {
                "name": f"景点{i:02d}",
                "city": city,
                "category": "attraction",
                "location": loc,
                "rating": 4.2,
                "tags": [],
                "opening_hours": "周一至周日 09:00-17:00",
                "best_visit_time": "any",
                "suggested_duration_min": 90,
            }
        )
    return rows


def test_night_cruise_predicate_truth_table():
    # 上海两行实录形态：东方明珠码头（bvt=evening、hours 空）✓
    assert _cand_is_night_cruise(_cruise())
    # 十六铺码头（bvt=any、hours 班次文本含夜游段）✓——名不含「船」字，
    # 靠「黄浦江游」词素命中
    assert _cand_is_night_cruise(
        _cruise(
            name="黄浦江游览(十六铺码头)",
            best_visit_time="any",
            opening_hours="日游11:00-17:45，夜游18:00-21:00",
        )
    )
    # 重庆两江夜游（名含「夜游」直认）✓
    assert _cand_is_night_cruise(_cruise(name="两江夜游", best_visit_time="evening"))
    # bvt=evening + hours 在场但含 ≥18 点时刻佐证 ✓（武汉船长9号实录形态）
    assert _cand_is_night_cruise(
        _cruise(
            name="船长9号游船(夜游长江)",
            opening_hours="周一至周日 17:30-21:30",
        )
    )
    # 白天湖泊游船不命中（北海公园游船：bvt=any、hours 无夜档段）
    assert not _cand_is_night_cruise(
        _cruise(name="北海公园游船", category="entertainment", best_visit_time="any")
    )
    # 裸「黄浦江」河流行不命中（名短于「黄浦江游」词素）
    assert not _cand_is_night_cruise(
        _cruise(name="黄浦江", category="other", best_visit_time="any")
    )
    # 演出走自己的通道（演出行不重复入桶）
    assert not _cand_is_night_cruise(
        _cruise(name="夜游长江演艺", category="entertainment", best_visit_time="show")
    )
    # 反例（库值噪声）：西湖外事游船 bvt=evening 而营业 08:00-17:00——
    # 日间船不收，仍走常规 sight 梯
    assert not _cand_is_night_cruise(
        _cruise(
            name="西湖外事游船",
            best_visit_time="evening",
            opening_hours="今天08:00-17:00开放",
        )
    )
    # 普通夜景地标（外滩）不命中——收尾桶只收游船/夜游体验本体
    assert not _cand_is_night_cruise(
        _cruise(name="外滩", category="nature", best_visit_time="evening")
    )


def test_selection_pins_cruise_as_city_night_finale():
    """上海 2 天：游船行不再沉 sight 梯子被挤掉，钉城市末日晚档收尾
    （修复前实录「超出日终让位→距主片区较远未排入」）。"""

    candidates = _filler("上海") + [_cruise()]
    picked = PlanningAgent._deterministic_selection(candidates, 2, {"上海": (1, 2)})
    by_name = {p["name"]: p for p in picked}
    assert "黄浦江游览（东方明珠码头）" in by_name
    assert by_name["黄浦江游览（东方明珠码头）"]["day"] == 2


def test_window_rescue_carries_night_cruise_into_candidates():
    """窗口满员（>30）时窗外夜游行与演出同享保位（≤3 行）。"""

    class _Store:
        def top_pois_in_city(self, city, limit, *, exclude_food=True):
            rows = _filler(city, n=32)
            rows.append(_cruise())
            return rows[:limit]

    agent = PlanningAgent(NoLLM(), amap_client=None, poi_details=_Store())
    candidates, _ = run(agent._collect_candidates(["上海"]))
    names = {c["name"] for c in candidates}
    assert "黄浦江游览（东方明珠码头）" in names


def _item(**kw):
    base = dict(
        item_id="v",
        name="点",
        city="上海",
        day=1,
        duration_minutes=60,
        category="attraction",
        best_visit_time="any",
    )
    base.update(kw)
    return VisitItem(**base)


def test_entry_cap_exempts_night_cruise_item():
    """solver 侧：夜游/游船条目不吃 16:30 白天开场闸（班次制营业文本的
    夜段不是封闭景区日间入场语义）；日间船照常吃闸。"""
    cruise = _item(
        name="黄浦江游览(十六铺码头)",
        opening_hours="周一至周日 11:00-17:45，夜游18:00-21:00",
    )
    assert is_night_cruise_item(cruise)
    assert generic_entry_cap(cruise, None) is None
    win = PoiHours(poi_id="cruise", opens=time(11, 0), closes=time(21, 0))
    assert generic_entry_cap(cruise, win) is None
    boat = _item(name="北海公园游船", best_visit_time=None, opening_hours=None)
    assert not is_night_cruise_item(boat)
    assert generic_entry_cap(boat, None) == 16 * 60 + 30
