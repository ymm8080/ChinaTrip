# -*- coding: utf-8 -*-
"""R56d 守门测试（v3，format 稳定锚）：城际傍晚自愈的目的地守卫与冲突回改。

真实会话 c89b6e81 实锤：D7 什刹海/鸟巢（pin+must）排在傍晚到达前（先游目的地
再登机）、t90 已被持久化成傍晚班（存量损伤需回改）。钉住铁律 19 > 傍晚到达
偏好。改乘链会整体替换 session.plan——守卫必须读 fresh session.plan。
"""

import re
from pathlib import Path

API = Path(__file__).resolve().parents[1] / "app" / "api" / "plan.py"


def _src() -> str:
    return API.read_text(encoding="utf-8")


def test_heal_guard_and_revert_wiring():
    src = _src()
    assert src.count("R56d 守卫") == 1
    assert src.count("R56d 回改通道") == 1
    assert src.count("R56d 到达后重排") == 0, "pass3 已撤出（归并行会话 reseat）"
    # 守卫：目的地钉住卡早于傍晚到达 → 保留上午桩
    assert "保留上午班" in src
    # 回改：钉住冲突的已改傍晚腿 → 改回最早上午班
    assert "改回最早上午班" in src
    # 回改选上午窗（正则锚：容忍格式化折叠/换行）
    assert re.search(r"preferred_window=\(time\(8, 0\),\s*time\(12, 0\)\)", src)
    # 幂等重扫结构在位
    assert "for _round in range(4):" in src


def test_heal_guard_reads_fresh_plan_and_pass4_morning_reset():
    src = _src()
    guard = src.index("R56d 守卫")
    revert = src.index("R56d 回改通道")
    seg = src[guard:revert]
    # 改乘链会整体替换 session.plan——守卫不得读旧 plan 对象（format 稳定锚）
    assert re.search(r"session\.plan\.days if d\.day == day_no", seg), (
        "守卫必须读 fresh session.plan"
    )
    # pass4：傍晚班日（最早城际腿 ≥12:00）出发城晨卡回日始窗口
    p4 = src.index("R56d pass4")
    assert "min(_leg_starts) < time(12, 0)" in src[p4:]
    assert re.search(r'startswith\("hotel-morning"\)', src[p4:])
    assert "time(8, 30)" in src[p4:]
