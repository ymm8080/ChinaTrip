"""R86d：测试进程的会话库必须与生产库隔离。

背景（2026-12-04 实测）：用真 app 的用例没有 override get_plan_sessions，
就落到进程级单例，按 settings.state_db_url=sqlite:///data/h5_state.db 建库——
即生产会话库。单跑
tests/test_plan_api.py::test_restart_seam_no_stale_intake_carry 一次，
生产库多 2 行；生产库 2859 行里 2252 行是 d-r13k / probe-* 这类探针设备。

本文件的断言只认「测试期单例指向临时库」，不读生产库文件（CI 上没有它）。
"""

import sqlite3
from pathlib import Path

from app.api.plan import get_plan_sessions
from app.services.trip_orchestrator.session import PlanSession


def _store_db_path() -> Path:
    """从后端连接里取实际落盘路径（PRAGMA 是唯一真值，别猜配置）。"""
    store = get_plan_sessions()
    row = store._backend._conn.execute("PRAGMA database_list").fetchone()
    return Path(row[2])


def test_plan_session_store_is_isolated_from_production():
    """测试期单例必须指向临时库，而不是 data/h5_state.db。"""
    path = _store_db_path()
    posix = path.as_posix()
    assert path.name != "h5_state.db" or "plan_state" in posix, posix
    assert not posix.endswith("CHINATRIP CODES/data/h5_state.db"), posix
    assert path.parent.exists()


def test_saved_session_lands_in_isolated_db_not_production():
    """经单例保存的会话，必须能在临时库文件里查到（证明确实写的是临时库）。"""
    store = get_plan_sessions()
    path = _store_db_path()
    session = PlanSession(
        session_id="ts-r86d-isolation",
        device_id="d-r86d",
        cities=["北京"],
        days=2,
        start_date="2026-12-07",
    )
    store.save(session)

    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        n = conn.execute(
            "select count(*) from plan_sessions where session_id=?",
            ("ts-r86d-isolation",),
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 1, "save() 没落到测试临时库"


def test_conftest_isolates_plan_session_store():
    """源码门：隔离 fixture 被删掉时这条会红（否则污染会静默回来）。"""
    src = (Path(__file__).resolve().parent.parent / "conftest.py").read_text(
        encoding="utf-8"
    )
    assert "_isolate_plan_session_store" in src
    assert "_sessions_singleton" in src
