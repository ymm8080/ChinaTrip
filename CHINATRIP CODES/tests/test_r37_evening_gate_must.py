# -*- coding: utf-8 -*-
"""R37→R91 (2026-12-05): gated must-visits no longer keep evening slots.

R37 (2026-11-24) extended R35's "must-visits outrank the daytime entry band"
rule to the evictor. R91 reverses it for gated sights: the user reported
景山公园 scheduled at 19:00 in ``it-fc76fdeb4b1c`` even though its
best_visit_time is not evening. The evictor now strips their times (keeping
them in the plan) so the rescue channel can reseat them in a daytime window;
night-attribute musts are still exempt upstream via ``generic_entry_cap``.
Non-must breachers keep getting evicted to unplaced.
"""

from datetime import time

from app.services.agent.plan import _evict_evening_gate_breachers
from app.services.itinerary.models import (
    DayPlan,
    GeoPoint,
    ItineraryPlan,
    VisitItem,
)


def _v(item_id, name, start, end, *, cat="attraction", **kw):
    dur = (end.hour * 60 + end.minute) - (start.hour * 60 + start.minute)
    return VisitItem(
        item_id=item_id,
        name=name,
        city="北京",
        day=1,
        category=cat,
        duration_minutes=kw.pop("dur", dur),
        location=GeoPoint(lon=116.4, lat=39.9),
        start_time=start,
        end_time=end,
        **kw,
    )


def _plan(items):
    return ItineraryPlan(
        itinerary_id="t37",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=items)],
        assumptions=[],
    )


def test_gated_must_is_stripped_not_kept_at_night():
    # 鸟巢 live shape: 90min, closed window, 16:35 start. R91: the daytime
    # gate wins over must priority; the card stays in the plan but untimed
    # so the rescue channel can reseat it inside a legal daytime window.
    plan = _plan(
        [
            _v(
                "nest",
                "鸟巢(国家体育场)",
                time(16, 35),
                time(18, 5),
                poi_id="ct_15",
                opening_hours="周一至周日 08:00-22:00",
                must=True,
            )
        ]
    )
    notes = _evict_evening_gate_breachers(plan)
    item = plan.days[0].items[0]
    assert item.name == "鸟巢(国家体育场)"
    assert item.start_time is None and item.end_time is None
    assert not plan.unplaced
    assert notes and "鸟巢(国家体育场)" in notes[0]
    assert "白天入场闸" in notes[0]


def test_non_must_still_evicted_evening_gate():
    plan = _plan(
        [
            _v(
                "jas",
                "静安寺",
                time(16, 35),
                time(18, 5),
                poi_id="jas",
                opening_hours="周一至周日 08:00-22:00",
            )
        ]
    )
    notes = _evict_evening_gate_breachers(plan)
    assert notes
    assert plan.unplaced and plan.unplaced[0].reason == "evening_gate"
    assert plan.days[0].items == []


def test_second_run_appends_no_new_note():
    plan = _plan(
        [
            _v(
                "nest",
                "鸟巢(国家体育场)",
                time(16, 35),
                time(18, 5),
                poi_id="ct_15",
                opening_hours="周一至周日 08:00-22:00",
                must=True,
            )
        ]
    )
    first = _evict_evening_gate_breachers(plan)
    assert first
    plan.assumptions = list(first)
    second = _evict_evening_gate_breachers(plan)
    assert second == []
    assert plan.days[0].items and plan.days[0].items[0].must is True
