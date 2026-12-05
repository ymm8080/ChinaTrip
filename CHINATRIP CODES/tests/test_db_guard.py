"""生产库指纹闸单测（2026-12-05 旧库抢 5432 事故防护）。"""

from __future__ import annotations

import pytest

from app.services import db_guard


class _FakeSession:
    def __init__(self, count):
        self.count = count

    def execute(self, _stmt):
        return type("R", (), {"scalar": lambda self, n=self.count: n})()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _factory(count):
    return lambda: _FakeSession(count)


def test_check_production_db_ok(monkeypatch):
    monkeypatch.delenv(db_guard._DISABLE_ENV, raising=False)
    ok, detail, count = db_guard.check_production_db(_factory(14388))
    assert ok and count == 14388 and "14388" in detail


def test_check_production_db_stale(monkeypatch):
    monkeypatch.delenv(db_guard._DISABLE_ENV, raising=False)
    ok, detail, count = db_guard.check_production_db(_factory(4700))
    assert not ok and count == 4700 and "旧库" in detail


def test_assert_raises_on_stale(monkeypatch):
    monkeypatch.delenv(db_guard._DISABLE_ENV, raising=False)
    with pytest.raises(db_guard.StaleDatabaseError):
        db_guard.assert_production_db(_factory(4700))


def test_assert_ok_on_production(monkeypatch):
    monkeypatch.delenv(db_guard._DISABLE_ENV, raising=False)
    assert db_guard.assert_production_db(_factory(14388)) == 14388


def test_disable_escape_hatch(monkeypatch):
    monkeypatch.setenv(db_guard._DISABLE_ENV, "1")
    assert db_guard.assert_production_db(_factory(0)) is None


def test_unreachable_db_fails(monkeypatch):
    monkeypatch.delenv(db_guard._DISABLE_ENV, raising=False)

    def broken():
        raise OSError("connection refused")

    ok, detail, count = db_guard.check_production_db(broken)
    assert not ok and count is None and "connection refused" in detail
