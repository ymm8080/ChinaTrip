# -*- coding: utf-8 -*-
"""R35 (2026-11-24): two guards close the outbound whack-a-mole that kept
demoting user-written must-visits.

Root chain (session 311c417, 景山公园): the solver (R31 yield mode, cap-escape
booleans unconstrained) placed 景山 17:11; the outbound meal reconciliation
(``_make_room_for_meal``) pushed it to 18:00 to fit a dinner card —
contrary to the gate's own documented rule "餐卡顺延无权推迟开场";
``enforce_entry_gate`` then cleared the time (41 min past cap+flex) and
``demote_untimed_musts`` demoted it to unplaced.

Fixes:
- ``_make_room_for_meal`` refuses any yielding chain that would push a card
  past ``generic_entry_cap`` + flex tolerance (R33 after-remote-return musts
  exempt — that slot is engine-sanctioned). The meal card relocates instead.
- R91 (2026-12-05, ``it-fc76fdeb4b1c``): the outbound gate no longer keeps
  gated must-visits at night. 景山公园 at 17:11/19:00 (bvt=any) is stripped to
  untimed and reseated into a daytime slot by ``rescue_entry_gated_musts``;
  night-attribute musts stay exempt via ``generic_entry_cap``.
"""

from datetime import time

from app.services.agent.plan import (
    _dinner_placeholder,
    _make_room_for_meal,
    enforce_entry_gate,
)
from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.itinerary.request_coverage import demote_untimed_musts


def _site(name, start, end, *, item_id="v1", must=True, hours="06:30-20:00"):
    return VisitItem(
        item_id=item_id,
        name=name,
        poi_id="poi-r35-%s" % item_id,
        category="attraction",
        city="北京",
        day=1,
        start_time=start,
        end_time=end,
        must=must,
        duration_minutes=120,
        opening_hours=hours,
        location=GeoPoint(lon=116.4, lat=39.9),
    )


def _dinner(start, end):
    day = DayPlan(day=1, base_city="北京", items=[])
    card = _dinner_placeholder(day, (start, end), city="北京")
    card.start_time = start
    card.end_time = end
    return card


def _day(*items):
    return DayPlan(day=1, base_city="北京", items=list(items))


def test_meal_yield_refuses_to_push_site_past_entry_cap():
    # 景山 17:11–19:11 overlaps a 17:00–18:00 dinner probe. The old chain
    # pushed 景山 to 18:00 (past the 16:30 cap + 30 min flex) — the gate then
    # cleared it and the audit demoted it. R35: the chain refuses.
    jingshan = _site("景山公园", time(17, 11), time(19, 11), item_id="v9")
    dinner = _dinner(time(17, 0), time(18, 0))
    day = _day(dinner, jingshan)
    ok = _make_room_for_meal(day, dinner, 17 * 60, 60)
    assert not ok
    assert jingshan.start_time == time(17, 11)
    assert jingshan.end_time == time(19, 11)


def test_meal_yield_still_pushes_small_daytime_overlap():
    # A push that keeps the site within cap+flex must still work — the guard
    # only blocks cap-breaching pushes, not yielding itself.
    site = _site(
        "小公园", time(15, 40), time(16, 20), item_id="v2", hours="08:00-20:00"
    )
    dinner = _dinner(time(16, 30), time(18, 0))
    day = _day(site, dinner)
    # site end 16:20 < dinner start: no overlap → nothing to move, returns True
    assert _make_room_for_meal(day, dinner, 16 * 60 + 30, 90)
    assert site.start_time == time(15, 40)


def test_meal_yield_allows_r33_after_return_must():
    # The engine-sanctioned after-remote-return slot is exempt: pushing a
    # must that already sits after the return card stays legal.
    ret = VisitItem(
        item_id="access-return-v1",
        name="回城",
        category="transfer",
        city="北京",
        day=1,
        start_time=time(14, 30),
        end_time=time(16, 8),
    )
    nest = _site("鸟巢", time(18, 23), time(19, 53), item_id="v3", hours="08:00-22:00")
    dinner2 = _dinner(time(18, 0), time(18, 40))
    day2 = _day(ret, dinner2, nest)
    ok = _make_room_for_meal(day2, dinner2, 18 * 60, 40)
    assert ok
    # 鸟巢 pushed after the dinner card but still after the return card.
    assert nest.start_time >= time(18, 40)


def test_gate_stops_non_evening_must_and_rescue_reseats():
    # R91: the outbound gate strips a gated must (景山 19:00, bvt=any) instead
    # of letting it sit past the daytime band; the rescue channel then reseats
    # it inside a legal daytime window by giving way to an unrequested filler.
    from app.services.itinerary.hotfix_1117 import rescue_entry_gated_musts

    jingshan = _site("景山公园", time(19, 0), time(21, 0), item_id="v9")
    filler = _site("补点", time(13, 0), time(15, 0), item_id="f9", must=False)
    plan = ItineraryPlan(
        itinerary_id="t35",
        cities=["北京"],
        days=[_day(filler, jingshan)],
    )
    notes = enforce_entry_gate(plan)
    assert jingshan.start_time is None
    assert notes and "景山公园" in notes[0] and "白天入场闸" in notes[0]
    rescue_notes = rescue_entry_gated_musts(plan, must_names=["景山公园"], lang="zh")
    assert rescue_notes
    assert jingshan.start_time is not None
    assert jingshan.start_time <= time(16, 30)
    assert plan.unplaced == []


def test_gate_demotes_honestly_when_no_daytime_slot():
    # No filler to give way → the must does not stay at 19:00; it lands in
    # unplaced with a reason instead of a fake evening slot.
    jingshan = _site("景山公园", time(19, 0), time(21, 0), item_id="v9")
    plan = ItineraryPlan(
        itinerary_id="t35c",
        cities=["北京"],
        days=[_day(jingshan)],
    )
    enforce_entry_gate(plan)
    demote_untimed_musts(plan, lang="zh")
    assert plan.unplaced and plan.unplaced[0].name == "景山公园"


def test_gate_still_clears_non_must():
    filler = _site("补点", time(18, 23), time(19, 53), item_id="f1", must=False)
    plan = ItineraryPlan(
        itinerary_id="t35b",
        cities=["北京"],
        days=[_day(filler)],
    )
    notes = enforce_entry_gate(plan)
    assert filler.start_time is None
    assert notes and "停止入场" in notes[0]
