"""P4 edit re-solve tests (F-50/F-51, M12/Q7).

User edits are facts (retime → immovable C-04 pin), everything else
re-solves freely with the previous solution as hint; edits stay inside the
800 ms envelope on corpus snapshots and are deterministic; overruns keep
the current plan + the 「重排中」 disclosure.
"""

from __future__ import annotations

import os

from app.services.trip_solver.edit import (
    EDIT_BUDGET_SECONDS,
    DiffOp,
    edit_resolve,
)
from app.services.trip_solver.inputs.enrich import enrich
from app.services.trip_solver.model.solve import solve_snapshot
from app.services.trip_solver.shadow.corpus import default_corpus_dir, load_scenario
from app.services.trip_solver.snapshot import load_golden


def _g01():
    return load_golden(os.path.join(default_corpus_dir(), "g01.json"))[0]


def _base_solution(snapshot):
    return solve_snapshot(enrich(snapshot), budget_s=3.0)


def test_retime_creates_immovable_user_pin():
    snap = _g01()
    prev = _base_solution(snap)
    out = edit_resolve(
        snap,
        prev,
        [DiffOp(kind="retime", cid="c7", day=2, start_min=9 * 60)],
    )
    assert out.status == "OPTIMAL"
    yihy = next(i for i in out.solution.items if i.cid == "c7")
    assert (yihy.day, yihy.start_min) == (2, 9 * 60)  # immovable (iron rule 19)
    assert out.user_pins == [
        {"cid": "c7", "day": 2, "start_min": 540, "source": "user"}
    ]  # F-51 provenance
    assert out.ops_applied and out.ops_applied[0].kind == "retime"


def test_move_places_candidate_on_requested_day():
    snap = _g01()
    prev = _base_solution(snap)
    moved = next(i for i in prev.items if i.cid == "c1")
    target_day = 2 if moved.day == 1 else 1
    out = edit_resolve(snap, prev, [DiffOp(kind="move", cid="c1", day=target_day)])
    c1 = next(i for i in out.solution.items if i.cid == "c1")
    assert c1.day == target_day


def test_delete_fill_removes_and_delete_must_drops_obligation():
    snap = _g01()
    prev = _base_solution(snap)
    out = edit_resolve(snap, prev, [DiffOp(kind="delete", cid="c2")])  # 老舍茶馆 fill
    assert not any(i.cid == "c2" for i in out.solution.items)
    # deleting a requested must removes its unplaced obligation entirely
    out2 = edit_resolve(snap, prev, [DiffOp(kind="delete", cid="c5")])  # 天坛 r4
    assert not any(u.get("name") == "天坛" for u in out2.solution.unplaced)
    assert not any(i.cid == "c5" for i in out2.solution.items)


def test_duration_op_clamps_into_tier():
    snap = _g01()
    prev = _base_solution(snap)
    # R12-H：颐和园（c7）在新规则下可能诚实弃排——改靶已排的 c5 天坛
    low, typ, high, _ = enrich(snap).tiers["c5"]  # 天坛 tier
    target = min(high, max(low, 999))  # op asks 999 → clamped to tier high
    out = edit_resolve(
        snap, prev, [DiffOp(kind="duration", cid="c5", duration_min=999)]
    )
    yihy = next(i for i in out.solution.items if i.cid == "c5")
    assert yihy.end_min - yihy.start_min == target  # clamped, never beyond tier


def test_edit_resolve_is_deterministic():
    snap = _g01()
    prev = _base_solution(snap)
    ops = [DiffOp(kind="retime", cid="c1", day=1, start_min=430)]
    a = edit_resolve(snap, prev, list(ops))
    b = edit_resolve(snap, prev, list(ops))
    assert [(i.cid, i.day, i.start_min) for i in a.solution.items] == [
        (i.cid, i.day, i.start_min) for i in b.solution.items
    ]


def test_edit_within_q7_envelope_on_corpus():
    """编辑重解的交互预算契约（Q7/M12 + Q3 放宽）。

    小语料（≤20 候选）必须落在 800ms 交互信封内——编辑即时生效。

    大语料（>20 候选，如 g11_trip_scale）走 Q3 拍板的披露式放宽：预算
    提到 ~5.8s，墙钟可能超 800ms。此时 edit_resolve 不得静默应用超预算
    解，必须按 M12 契约退化为 RETIMING——保留现计划 + 披露「重排中」，
    让交互不阻塞。旧断言对所有语料一律要求 within_edit_budget 是 2026-
    11-18 12:39 写的，8h 后 a15b487 才引入 Q3 放宽，故大语料分支过时。
    """
    for stem in ("g01", "g11_trip_scale"):
        scenario = load_scenario(os.path.join(default_corpus_dir(), "%s.json" % stem))
        prev = _base_solution(scenario.snapshot)
        out = edit_resolve(
            scenario.snapshot,
            prev,
            [DiffOp(kind="retime", cid="c1", day=1, start_min=430)],
        )
        is_large = len(scenario.snapshot.candidates) > 20
        if is_large and not out.within_edit_budget:
            # Q3 慢路径：超预算 = 保留计划 + 披露，绝不静默应用超预算解
            assert out.solution is prev, (stem, "over-budget must keep plan")
            assert out.status == "RETIMING", (stem, out.status)
            assert out.disclosure and "重排中" in out.disclosure["zh"]
        else:
            # 小语料 / 恰好落在信封内：编辑即时生效
            assert out.within_edit_budget, (stem, out.wall_ms)
            assert out.status != "RETIMING", (stem, out.status)


def test_overrun_keeps_plan_and_discloses():
    snap = _g01()
    prev = _base_solution(snap)

    def _slow(*args, **kwargs):  # force the M12 branch deterministically
        import time as _t

        _t.sleep(EDIT_BUDGET_SECONDS + 0.05)
        return solve_snapshot(enrich(snap), budget_s=3.0)

    out = edit_resolve(snap, prev, [DiffOp(kind="move", cid="c2", day=2)], _solve=_slow)
    assert out.status == "RETIMING"
    assert out.solution is prev  # current plan kept
    assert out.disclosure and "重排中" in out.disclosure["zh"]
    assert out.user_pins == []


def test_reopen_preserves_user_pins():
    # B-09 reopen shape: a no-op re-solve keeps user pins byte-identical
    snap = _g01()
    prev = _base_solution(snap)
    pinned = edit_resolve(
        snap, prev, [DiffOp(kind="retime", cid="c7", day=2, start_min=9 * 60)]
    )
    again = edit_resolve(
        snap,
        pinned.solution,
        [DiffOp(kind="retime", cid="c7", day=2, start_min=9 * 60)],
    )
    a = next(i for i in again.solution.items if i.cid == "c7")
    assert (a.day, a.start_min) == (2, 9 * 60)


def test_pin_protects_from_deletion_without_locking_day_or_time():
    """PIN 只加覆盖保护；明确 retime 才创建 FixedPin。"""
    from app.services.trip_solver.edit import _apply_pin_ops

    snap = _g01()
    patched, remaining = _apply_pin_ops(
        snap, [DiffOp(kind="pin", cid="c7", day=2, start_min=9 * 60)]
    )
    assert patched.request.pins == ()
    assert remaining == []
    rid = next(c.rid for c in patched.candidates if c.cid == "c7")
    assert any(r.rid == rid for r in patched.request.musts)
    out = edit_resolve(
        snap, None, [DiffOp(kind="pin", cid="c7", day=2, start_min=9 * 60)]
    )
    assert any(i.cid == "c7" for i in out.solution.items)
    assert out.user_pins[0]["source"] == "user"
