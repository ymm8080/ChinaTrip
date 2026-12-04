# -*- coding: utf-8 -*-
"""R56（2026-11-29 用户令「如果信息是属于M50 那应该放在M50下。而不是TRANSPORTATION
LEG下」）：🎫 预约行 / 🎭 票务行 / 回退图标行是本卡自身信息，visit 块内必须渲染在
地址/时刻 meta 行之后、页脚交通腿行与接驳块之前——此前排在交通腿之下，用户会把
本卡预约信息误读成「挂在交通腿下」。appendChild 按源码序执行，源码序即渲染序。"""

import re
from pathlib import Path

H5 = Path(__file__).resolve().parents[1] / "app" / "static" / "index.html"
SW = Path(__file__).resolve().parents[1] / "app" / "static" / "sw.js"

_META = "if (metaParts.length) {"
_RESV = "if (it.reservation_hint) { blk.appendChild("
_SHOW = 'else if (it.booking_url || it.category === "entertainment"'
_FB = "if (!fbRowMerged && fbShow) blk.appendChild("
# 页脚交通腿行：条件项会随轮次增删（R55/R57 加过 !isTaxiCard 等），锚用正则
_LEG_RE = re.compile(r"if \(hasKm[^\n]*!trivialLeg\(it\)\) \{")
_HOP = "if (hasKm || isSynth) {"


def _src() -> str:
    return H5.read_text(encoding="utf-8")


def _one(src: str, marker: str, what: str) -> int:
    n = src.count(marker)
    assert n == 1, f"{what} 出现 {n} 次（期望 1）：{marker}"
    return src.index(marker)


def test_resv_row_renders_above_leg_row_and_hop_block() -> None:
    src = _src()
    meta = _one(src, _META, "meta 行")
    resv = _one(src, _RESV, "🎫 预约行")
    show = _one(src, _SHOW, "🎭 票务行")
    fb = _one(src, _FB, "回退图标行")
    legs = [m.start() for m in _LEG_RE.finditer(src)]
    assert len(legs) == 1, f"页脚交通腿行出现 {len(legs)} 次（期望 1）"
    leg = legs[0]
    hop = _one(src, _HOP, "接驳块")
    assert meta < resv, "🎫 行须在 meta 行（地址/时刻）之后（身份信息先行）"
    assert resv < leg, "🎫 行不得排在页脚交通腿行之下（R56）"
    assert resv < hop, "🎫 行不得排在接驳块之下（R56）"
    assert fb < leg, "回退图标行不得排在交通腿行之下（R56）"
    assert resv < show < fb, "预约链内序：hint 行 → 票务行 → 回退图标行"


def test_sw_bumped_with_changelog() -> None:
    sw = SW.read_text(encoding="utf-8")
    m = re.search(r"const VERSION = 'v(\d+)'", sw)
    assert m, sw[:400]
    assert int(m.group(1)) >= 174, (
        "R56 起至少 v174（下限断言，并行会话继续 bump 不受限）"
    )
    assert "// v174 2026-11-29:" in sw
