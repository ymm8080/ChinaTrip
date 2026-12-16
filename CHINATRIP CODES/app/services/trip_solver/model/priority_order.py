"""R98（2026-12-13，it-ecb072686a07）：日内观光顺序必须服从优先级。

规则（用户令「WHEN A DAY'S SIGHTSEEING ORDER IS OPTIONAL, PUT THE
HIGHEST-PRIORITY SITES IN THE MORNING, AND PUT OPEN-BLOCK WALKING SITES
LAST」）：一天内观光卡的相对顺序不受硬约束（营业窗/入场帽/演出场次/
钉位/C-12c 晨间单点/C-27 簇连续性等）强制时，

- 排序键 = ``(late, rank)``：``late`` 为真者排当日最后；
- ``late`` = 开放形态观光点（无营业窗文本，或全天窗——``hours_caps``
  的 ``is_open_form`` 口径：窗口为 None，或开 ≤06:00 且关 ≥22:00），
  或 ``best_visit_time`` 为 evening/sunset（夜属性，语义上本就该晚）；
- ``rank`` = 优先级梯：请求卡（must/wish）先于填充卡；组内按
  ``site_rank``（0 UNESCO 本体 < 10 curated < 30 5A < 40 其它；串号
  子项 20 归一为 40，与覆盖层旧口径一致）→ ``quality`` 降序 →
  ``rating_count`` 降序 → 清单行序 → cid 确定性兜底。

目标 = 加权逆序数（weighted inversions）最小化：对每对同城观光点
(hi 应先于 lo)，计 ``weight(hi) × [lo 实际先于 hi]``；权重按城内梯
位置超递增赋值（``1 << (m-1-pos)``，指数封顶 20 防系数爆炸；梯尾
同权后只计数、不再严格分级）。于是晨间单点槽（C-12c）与簇方向
（C-27 正/反向）都会被目标推向「最高优先级在前、开放街区在后」；
几何/车程仍由其后的 travel 层与既有硬约束负责，geo_direction
末级平手破除不变。

实现复用 C-03 已建的 ``travel_order``/``travel_both`` 字面量（当日
双方在场且在场顺序的真实指示位），不新增任何变量；C-03 未建对
（跨城对、R96 必缺席槽位、接驳对等）贡献恒 0。本模块只产出目标
项与键口径，词典序插入点在 ``objectives.build_objectives``
（preference 之后、travel 之前）；大行程层级截断时由 ``solve``
的冻结分日打磨尾段消费同一套目标（见 solve._polish_priority_order）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..inputs.hours_caps import is_open_form, parse_first_window

if TYPE_CHECKING:  # pragma: no cover
    from ..types import CandidateItem, FactSnapshot
    from .vars import VarBundle

#: 超递增权重的指数封顶：城内梯尾（pos 距尾 >20）同权 1，只计数。
WEIGHT_EXPONENT_CAP = 20
#: 夜属性 best_visit_time（归 late 组；show 不进日内顺序口径）。
LATE_BEST_VISIT = frozenset({"evening", "sunset"})
#: 不进日内优先序的类别：餐/酒店/交通由 C-08/C-09 锚定，演出场次
#: 由 preference 的 SHOW_EARLY 罚项与 C-01/C-04 钉位管辖（口径同
#: C-27 的 sites 面：NON_SIGHT ∪ transport/transfer）。
NON_ORDER_CATEGORIES = frozenset(
    {"food", "hotel", "transport", "transfer", "entertainment"}
)


def is_participating(cand: "CandidateItem") -> bool:
    """该候选是否参与日内优先序（观光件口径）。"""
    return (cand.category or "") not in NON_ORDER_CATEGORIES


def is_late_sight(cand: "CandidateItem") -> bool:
    """开放形态（无窗/全天窗）或 evening/sunset 夜属性 → 当日殿后。"""
    if (cand.best_visit_time or "").lower() in LATE_BEST_VISIT:
        return True
    return is_open_form(parse_first_window(cand.opening_hours))


def _norm_site_rank(cand: "CandidateItem") -> int:
    try:
        sr = int(cand.site_rank if cand.site_rank is not None else 40)
    except (TypeError, ValueError):
        sr = 40
    # 串号子项（20）不单独抬档，与普通点同档比质量/点评（覆盖层旧口径）。
    return 40 if sr == 20 else sr


def ordering_keys(snapshot: "FactSnapshot") -> dict[str, tuple[int, int, int]]:
    """cid → (late 0/1, 城内梯位置 pos, 超递增权重)，仅含参与排序的观光件。

    同城内 pos 唯一：0 = 当城最应先排的点。跨城不比较（C-07 已禁
    跨城同日）。
    """
    pos_in_list: dict[str, int] = {}
    for i, r in enumerate(
        list(getattr(snapshot.request, "musts", ()) or ())
        + list(getattr(snapshot.request, "wishes", ()) or ())
    ):
        if getattr(r, "rid", None):
            pos_in_list.setdefault(str(r.rid), i)

    def ladder_key(c: "CandidateItem") -> tuple:
        try:
            quality = float(c.quality or 0.0)
        except (TypeError, ValueError):
            quality = 0.0
        try:
            rating_count = int(c.rating_count or 0)
        except (TypeError, ValueError):
            rating_count = 0
        return (
            0 if c.rid else 1,  # 用户输入点先于自动填充
            _norm_site_rank(c),
            -quality,
            -rating_count,
            pos_in_list.get(str(c.rid), 1 << 30) if c.rid else 1 << 30,
            c.cid,
        )

    by_city: dict[str, list] = {}
    for cand in snapshot.candidates:
        if is_participating(cand):
            by_city.setdefault(cand.city or "", []).append(cand)

    out: dict[str, tuple[int, int, int]] = {}
    for group in by_city.values():
        ordered = sorted(
            group, key=lambda c: (1 if is_late_sight(c) else 0,) + ladder_key(c)
        )
        m = len(ordered)
        for pos, cand in enumerate(ordered):
            weight = 1 << max(0, min(WEIGHT_EXPONENT_CAP, m - 1 - pos))
            out[cand.cid] = (1 if is_late_sight(cand) else 0, pos, weight)
    return out


def before_expr(bundle: "VarBundle", x_cid: str, y_cid: str, day: int):
    """线性式 == 1 ⇔ x、y 同日都在场且 x 先于 y（C-03 字面量复用）。

    对 (a, b) 建对时 order==1 表示 a 先于 b、both==1 表示双方在场；
    反向对走 both-order。不在 travel_order 里的对返回恒 0 字面量。
    """
    key = (x_cid, y_cid, day)
    if key in bundle.travel_order:
        return bundle.travel_order[key]
    rev = (y_cid, x_cid, day)
    if rev in bundle.travel_order:
        return bundle.travel_both[rev] - bundle.travel_order[rev]
    return 0


def build_violation_terms(
    bundle: "VarBundle",
    snapshot: "FactSnapshot",
    keys: dict[str, tuple[int, int, int]] | None = None,
) -> tuple[list, int]:
    """加权逆序数目标项 + 理论上界（供打磨的词典序系数定标）。

    每项 = weight(hi) × [lo 先于 hi]，逐日展开；跨城对跳过（同日
    不可共现）。返回 (terms, bound)，bound = Σ 各项权重（指示位
    ≤1 时逆序数 ≤ bound）。
    """
    if keys is None:
        keys = ordering_keys(snapshot)
    cands = [c for c in snapshot.candidates if c.cid in keys]
    terms: list = []
    bound = 0
    for i, a in enumerate(cands):
        for b in cands[i + 1 :]:
            if a.city and b.city and a.city != b.city:
                continue
            ka, kb = keys[a.cid], keys[b.cid]
            if ka[1] == kb[1]:
                continue  # 同城 pos 唯一，理论不可达
            hi, lo = (a, b) if ka[1] < kb[1] else (b, a)
            w = keys[hi.cid][2]
            for day in bundle.days:
                terms.append(w * before_expr(bundle, lo.cid, hi.cid, day))
                bound += w
    return terms, bound


def evaluate_linear(solver, expr) -> int:
    """在给定 solver 下求线性式整数值（目标式可能含 both-order 差式）。"""
    try:
        return int(round(solver.Value(expr)))
    except Exception:
        total = 0
        for var, coeff in expr.GetIntegerVarValueMap().items():
            total += coeff * solver.Value(var)
        for var, coeff in expr.GetBoolVarValueMap().items():
            total += coeff * solver.Value(var)
        return int(round(total))
