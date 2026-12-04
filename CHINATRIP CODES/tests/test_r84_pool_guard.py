# -*- coding: utf-8 -*-
"""R84 类级池底线闸（poi_pool_guard）单测（2026-12-04）。

纯函数闸 + 脚本化假 session 锁流程：破线回滚抛错、守线提交、空 ids
不触库、已在目标态的行不计改动。
"""

from types import SimpleNamespace

import pytest

from app.models import Poi
from app.services.poi_pool_guard import (
    MIN_CITY_ACTIVE_FLOOR,
    PoolFloorBreach,
    assert_pool_floor,
    flip_status_guarded,
)


def _row(pid, city="北京", status="active"):
    return SimpleNamespace(id=pid, city=city, status=status, updated_at=None)


def test_pure_gate():
    assert_pool_floor({"北京": MIN_CITY_ACTIVE_FLOOR})  # 压线放行
    assert_pool_floor({})  # 无受影响城市
    with pytest.raises(PoolFloorBreach):
        assert_pool_floor({"北京": MIN_CITY_ACTIVE_FLOOR - 1})


class _Query:
    def __init__(self, *, rows=None, scalar=None):
        self._rows = rows
        self._scalar = scalar

    def filter(self, *a, **k):
        return self

    def all(self):
        return list(self._rows or [])

    def scalar(self):
        return self._scalar


class _FakeSession:
    """脚本化假 session：query(Poi) 给被翻转行；计数查询按序弹出。"""

    def __init__(self, rows, counts):
        self._rows = rows
        self._counts = list(counts)
        self.committed = False
        self.rolled_back = False
        self.flushed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def query(self, *args, **kwargs):
        if args and args[0] is Poi:
            return _Query(rows=self._rows)
        assert self._counts, "unexpected count query"
        return _Query(scalar=self._counts.pop(0))

    def flush(self):
        self.flushed = True

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def test_flip_commits_when_floor_holds():
    rows = [_row("a"), _row("b")]
    sess = _FakeSession(rows, [600])
    n = flip_status_guarded(lambda: sess, ["a", "b"], "inactive")
    assert n == 2
    assert all(r.status == "inactive" for r in rows)
    assert sess.flushed and sess.committed and not sess.rolled_back


def test_flip_rolls_back_on_breach():
    rows = [_row("a", city="拉萨")]
    sess = _FakeSession(rows, [3])
    with pytest.raises(PoolFloorBreach):
        flip_status_guarded(lambda: sess, ["a"], "inactive")
    assert sess.rolled_back and not sess.committed


def test_flip_empty_ids_touches_nothing():
    def _boom():
        raise AssertionError("factory must not be called")

    assert flip_status_guarded(_boom, [], "inactive") == 0


def test_flip_skips_rows_already_in_target_status():
    rows = [_row("a", status="inactive")]
    sess = _FakeSession(rows, [500])
    n = flip_status_guarded(lambda: sess, ["a"], "inactive")
    assert n == 0 and sess.committed
