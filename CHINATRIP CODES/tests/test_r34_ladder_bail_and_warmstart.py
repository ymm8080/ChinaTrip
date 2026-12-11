# -*- coding: utf-8 -*-
"""R34: two solve-time fixes, both preserving plan semantics.

1) The minimal-drop ladder's k=0 probe uses a 0.1 deterministic-time cap.
   On large models that probe returns UNKNOWN (neither "all musts seated"
   nor "proven impossible"). Running the N single-drop probes that follow is
   pure waste — they share the same model and budget, so they also return
   UNKNOWN and lock nothing. Real profile: 13 x ~330ms = 4.28s, 72% of the
   whole solve. Now only a *proven* INFEASIBLE k=0 enters the sweep.

2) The R32 coverage retry cold-started even though a (suboptimal) first
   solution existed. It now warms up from that incumbent — but only on the
   coverage path; no-plan/shrunk retries must stay cold (hinting every
   presence to 0 would poison the search).
"""

from types import SimpleNamespace

from ortools.sat.python import cp_model

from app.services.itinerary.models import DayPlan, GeoPoint, ItineraryPlan, VisitItem
from app.services.trip_solver import entry, live
from app.services.trip_solver.entry import ENGINE_CPSAT
from app.services.trip_solver.model import solve as solve_mod


def _sight(cid):
    return VisitItem(
        item_id=cid,
        name=cid,
        category="sight",
        city="北京",
        day=1,
        duration_minutes=90,
        location=GeoPoint(lon=116.4, lat=39.9),
    )


def _plan(*cids):
    return ItineraryPlan(
        itinerary_id="t34",
        cities=["北京"],
        days=[DayPlan(day=1, base_city="北京", items=[_sight(c) for c in cids])],
    )


def _snapshot(n=2, days=1):
    return SimpleNamespace(
        candidates=[SimpleNamespace(cid=f"c{i}", rid=f"r{i}") for i in range(1, n + 1)],
        request=SimpleNamespace(
            musts=[SimpleNamespace(rid=f"r{i}") for i in range(1, n + 1)],
            days=days,
        ),
    )


def _outcome(*cids, days=1):
    return SimpleNamespace(
        engine=ENGINE_CPSAT,
        plan=_plan(*cids),
        solution=SimpleNamespace(items=[SimpleNamespace(cid=c) for c in cids]),
        days=days,
    )


def test_coverage_retry_passes_first_solution_as_hint(monkeypatch):
    seen = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        seen.append(hint)
        return _outcome("c1", "c2")

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    snap = _snapshot()
    first = _outcome(
        "c1",
    )
    out = live._recover_outcome(snap, first, budget_s=3.0)
    assert out is not first
    assert seen == [first.solution]  # warm-started from the incumbent


def test_no_plan_retry_stays_cold(monkeypatch):
    seen = []

    def fake_solve(snapshot, flag=None, budget_s=0, hint=None):
        seen.append(hint)
        return SimpleNamespace(engine=ENGINE_CPSAT, plan=_plan("c1"), solution=None)

    monkeypatch.setattr(entry, "solve_trip", fake_solve)
    first = SimpleNamespace(engine=ENGINE_CPSAT, plan=None, solution=None)
    out = live._recover_outcome(None, first, budget_s=20.0)
    assert out.plan is not None
    assert seen == [None]  # no incumbent -> do not hint all presences to 0


def _three_must_snapshot():
    from app.services.trip_solver.types import (
        CandidateItem,
        FactSnapshot,
        RequestedItem,
        TripRequest,
    )

    cands = tuple(
        CandidateItem(
            cid=f"c{i}",
            name=f"景点{i}",
            kind="requested",
            rid=f"r{i}",
            category="attraction",
            opening_hours="08:00-18:00",
            suggested_duration_min=90,
        )
        for i in range(1, 4)
    )
    return FactSnapshot(
        schema_version=2,
        request=TripRequest(
            days=1,
            cities=("北京",),
            musts=tuple(
                RequestedItem(rid=f"r{i}", name=f"景点{i}") for i in range(1, 4)
            ),
        ),
        candidates=cands,
        source="synthetic",
    )


def _probe_calls(monkeypatch, code):
    """Count ladder probe Solve() calls; tier solvers stay real."""
    calls = []
    real_solver = solve_mod.cp_model.CpSolver

    class DualSolver:
        def __init__(self):
            self._real = real_solver()
            self.parameters = self._real.parameters

        def Solve(self, model):
            dt = getattr(self.parameters, "max_deterministic_time", 0) or 0
            if abs(dt - 0.1) < 1e-9:
                calls.append(1)
                return code
            return self._real.Solve(model)

        def __getattr__(self, name):
            return getattr(self._real, name)

    from app.services.trip_solver.inputs.enrich import enrich
    from app.services.trip_solver.model.c01_c04 import build_model

    enr = enrich(_three_must_snapshot())
    monkeypatch.setattr(solve_mod.cp_model, "CpSolver", DualSolver)
    bundle = build_model(enr)
    solve_mod.solve(bundle, enr, budget_s=30.0)
    return calls


def test_ladder_bails_on_unknown_k0(monkeypatch):
    """k=0 UNKNOWN -> no single-drop probes at all."""
    assert len(_probe_calls(monkeypatch, cp_model.UNKNOWN)) == 1


def test_ladder_runs_sweep_on_proven_infeasible(monkeypatch):
    """k=0 INFEASIBLE -> the single-drop sweep is still attempted (R12-H19)."""
    assert len(_probe_calls(monkeypatch, cp_model.INFEASIBLE)) == 4


def test_unknown_pool_recovers_requested_only_with_disclosure(monkeypatch):
    """完整池 UNKNOWN 时，同一 CP-SAT 保留指定点、移除可选池后重解。"""
    from dataclasses import replace

    from app.services.trip_solver.inputs.enrich import enrich
    from app.services.trip_solver.types import CandidateItem, Solution

    snap = _three_must_snapshot()
    snap = replace(
        snap,
        candidates=snap.candidates
        + (CandidateItem(cid="fill", name="自动补点", category="attraction"),),
    )
    seen = []

    def fake_solve(bundle, enriched, *args, **kwargs):
        seen.append([c.cid for c in enriched.snapshot.candidates])
        if "fill" in seen[-1]:
            return Solution(status="UNKNOWN")
        return Solution(status="FEASIBLE")

    monkeypatch.setattr(solve_mod, "solve", fake_solve)
    sol = solve_mod.solve_snapshot(enrich(snap), budget_s=1.0)
    assert seen == [["c1", "c2", "c3", "fill"], ["c1", "c2", "c3"]]
    assert sol.status == "FEASIBLE"
    assert any("指定餐厅保留" in text for text in sol.disclosures)
