# -*- coding: utf-8 -*-
"""R56d 守门测试（v2）：只保留 D7 两刀的守卫（pass3 已由并行会话的
_reseat_arrival_hotel_after_intercity 认领，其测试在其自身文件）。"""

from pathlib import Path

H5 = Path(r"D:\CHINATRIP\CHINATRIP CODES\app\api\plan.py")


def content() -> str:
    return H5.read_text(encoding="utf-8")


def test_heal_guard_and_revert_wiring():
    src = content()
    assert src.count("R56d 守卫") == 1
    assert src.count("R56d 回改通道") == 1
    assert src.count("R56d 到达后重排") == 0, "pass3 已撤出（归并行会话 reseat）"
    # 守卫：目的地钉住卡早于傍晚到达 → 保留上午桩
    assert "保留上午班" in src
    # 回改：钉住冲突的已改傍晚腿 → 改回最早上午班
    assert "改回最早上午班" in src
    # 回改选上午窗
    assert "preferred_window=(time(8, 0), time(12, 0))" in src
    # 幂等重扫结构在位
    assert "for _round in range(4):" in src


def test_heal_guard_uses_fresh_plan_after_chain_replace():
    src = content()
    # 改乘链会整体替换 session.plan——守卫不得读旧 plan 对象
    guard = src.index("R56d 守卫")
    revert = src.index("R56d 回改通道")
    seg = src[guard:revert]
    assert (
        "next(\n            (d for d in session.plan.days if d.day == day_no), None\n        )"
        in src
    )
    assert seg.find("session.plan.days") != -1
