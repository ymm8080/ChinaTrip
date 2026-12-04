"""R87: slow-lane task failure -> user-visible receipt in session history.

Before R87 a failed slow-lane replan only surfaced via GET /tasks/{id}
(polling). If the user left the page, hit the poll timeout, or switched
device, the failure left no trace anywhere user-visible (2026-12-03
「ADD 慕田峪长城」no-response case residue). The worker now runs a
per-kind failure hook; the replan hook appends a bilingual, user-facing
note to the owning session history. Class-level: error mapping keys off
exception type (LLMQuotaError -> recovery time), never task/POI names.
"""

import asyncio

from app.services.task_queue import (
    STATUS_FAILED,
    TaskRecord,
    TaskStore,
    TaskWorker,
    _failure_user_note,
    _replan_failure_note,
)


def _task(payload=None):
    return TaskRecord(
        task_id="t-1",
        kind="replan",
        status=STATUS_FAILED,
        payload=payload
        if payload is not None
        else {"session_id": "s1", "device_id": "d1"},
        result=None,
        error=None,
        device_id="d1",
        created_at="",
        updated_at="",
        finished_at=None,
    )


def test_failure_note_quota_with_recovery_time():
    from app.services.llm import LLMQuotaError

    note = _failure_user_note(LLMQuotaError("dead", recover_at="2026-12-14 08:00:00"))
    assert "2026-12-14 08:00:00" in note
    assert "额度" in note and "quota" in note.lower()


def test_failure_note_quota_without_recovery_time():
    from app.services.llm import LLMQuotaError

    note = _failure_user_note(LLMQuotaError("dead"))
    assert "额度" in note and "quota" in note.lower()


def test_failure_note_generic_error():
    note = _failure_user_note(ValueError("boom"))
    assert "没有改动行程" in note and "unchanged" in note


def test_worker_runs_failure_hook_on_task_failure():
    store = TaskStore(":memory:")
    worker = TaskWorker(store)
    seen = []

    async def boom(_payload, _task):
        raise ValueError("kaput")

    async def hook(task, exc):
        seen.append((task.task_id, type(exc).__name__))

    worker.register("replan", boom)
    worker.register_failure_hook("replan", hook)
    store.enqueue("replan", {"session_id": "s1", "device_id": "d1"}, device_id="d1")
    assert asyncio.run(worker.tick()) is True
    assert seen and seen[0][1] == "ValueError"
    rec = store.list_for_device("d1")[0]
    assert rec.status == STATUS_FAILED


def test_worker_failure_hook_exception_does_not_break_fail():
    store = TaskStore(":memory:")
    worker = TaskWorker(store)

    async def boom(_payload, _task):
        raise ValueError("kaput")

    async def bad_hook(_task, _exc):
        raise RuntimeError("hook itself broke")

    worker.register("replan", boom)
    worker.register_failure_hook("replan", bad_hook)
    store.enqueue("replan", {"session_id": "s1", "device_id": "d1"}, device_id="d1")
    assert asyncio.run(worker.tick()) is True
    rec = store.list_for_device("d1")[0]
    assert rec.status == STATUS_FAILED


class _FakeSessions:
    def __init__(self, session):
        self._session = session
        self.saved = None

    def get(self, session_id, device_id=None):
        return self._session

    def save(self, session):
        self.saved = session


def test_replan_failure_note_appends_to_session_history(monkeypatch):
    from app.services.trip_orchestrator.session import ChatMessage, PlanSession

    session = PlanSession(session_id="s1", device_id="d1")
    fake = _FakeSessions(session)
    monkeypatch.setattr("app.api.plan.get_plan_sessions", lambda: fake)
    asyncio.run(_replan_failure_note(_task(), ValueError("x")))
    assert fake.saved is session
    assert session.history, "failure note must land in session history"
    last = session.history[-1]
    assert isinstance(last, ChatMessage) and last.role == "assistant"
    assert "没有改动行程" in last.content


def test_replan_failure_note_missing_session_is_silent(monkeypatch):
    fake = _FakeSessions(None)
    monkeypatch.setattr("app.api.plan.get_plan_sessions", lambda: fake)
    # Must not raise; nothing to write to.
    asyncio.run(_replan_failure_note(_task(), ValueError("x")))
    assert fake.saved is None


def test_replan_failure_note_missing_payload_fields_is_silent(monkeypatch):
    fake = _FakeSessions(object())
    monkeypatch.setattr("app.api.plan.get_plan_sessions", lambda: fake)
    asyncio.run(_replan_failure_note(_task(payload={}), ValueError("x")))
    assert fake.saved is None
