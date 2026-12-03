"""慢车道异步任务队列（design §6.12 ③：结构性重排/批量解析 → 入队 +
「已受理」<3s + H5 轮询 GET /tasks/{id} 拿结果）。

设计书写 Redis 队列；本仓库 MVP 无 Redis——照 call_store / state_persist
模式落 SQLite（settings.task_db_url，默认 data/tasks.db，测试传
":memory:"），进程内 asyncio worker 轮询消化。取舍：
- 单实例 FastAPI（§2 无状态横扩之前）不引入新中间件；
- 任务状态落库、重启可见：worker 启动 requeue_running() 把上次进程
  崩溃遗留的 running 拉回 queued 继续消化（不丢任务）；
- 将来上 Redis / PG worker：TaskStore 换实现，TaskWorker 协议不变。
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, Field

from app.services.trip_orchestrator.session import ChatMessage

logger = logging.getLogger(__name__)

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_FAILED = "failed"

# R20③ 异步重排基线：连续因盘面漂移而丢弃重投的次数上限。用户连续拖卡时
# 每次都会让 rev 前进，无上限会造成重排任务风暴；超上限即放弃本次重排并
# 明确告知用户（盘面已被手排改动，重排意图不丢失但需用户稍后重试）。
_REPLAN_MAX_REBASE = 3

# 批量解析上限（§6.12 慢车道「批量任务」是有界的，不是无限吞吐承诺）
BULK_EXTRACT_MAX_TEXTS = 10

# 任务看门狗：单条跑过该秒数即告警并 dump 协程栈。2026-11-11 事故——
# 重排任务 running 15+ 分钟无任何日志/CPU/网络连接，三态（烧 CPU / 挂
# 网络 / 冻同步锁）全不沾，无栈可察只能盲猜；此后每超一个周期留一份栈。
_WATCHDOG_SECONDS = 120

_SCHEMA = """
CREATE TABLE IF NOT EXISTS async_tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    device_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    payload TEXT NOT NULL DEFAULT '{}',
    result TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_async_tasks_owner ON async_tasks(device_id);
CREATE INDEX IF NOT EXISTS idx_async_tasks_status ON async_tasks(status);
"""


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


class TaskRecord(BaseModel):
    task_id: str
    kind: str
    device_id: str
    status: str
    payload: dict = Field(default_factory=dict)
    result: dict | None = None
    error: str | None = None
    created_at: str
    updated_at: str
    finished_at: str | None = None


class TaskStore:
    """SQLite 队列状态（单连接 + threading.Lock，call_store 模式）。"""

    def __init__(self, db_path: str) -> None:
        self._lock = threading.Lock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        # 双进程共享库文件同款（2026-11-17 并发排查）：WAL 文件级持久属性，
        # busy_timeout 连接级；:memory: 无锁竞争，跳过 journal_mode。
        if db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    @staticmethod
    def _to_record(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=row["id"],
            kind=row["kind"],
            device_id=row["device_id"],
            status=row["status"],
            payload=json.loads(row["payload"] or "{}"),
            result=json.loads(row["result"]) if row["result"] else None,
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            finished_at=row["finished_at"],
        )

    def enqueue(self, kind: str, payload: dict, *, device_id: str) -> TaskRecord:
        task_id = uuid.uuid4().hex
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO async_tasks (id, kind, device_id, status, payload,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    kind,
                    device_id,
                    STATUS_QUEUED,
                    json.dumps(payload),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return TaskRecord(
            task_id=task_id,
            kind=kind,
            device_id=device_id,
            status=STATUS_QUEUED,
            payload=payload,
            created_at=now,
            updated_at=now,
        )

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM async_tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def list_for_device(self, device_id: str, *, limit: int = 20) -> list[TaskRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM async_tasks WHERE device_id = ?"
                " ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (device_id, max(1, min(limit, 100))),
            ).fetchall()
        return [self._to_record(row) for row in rows]

    def claim_next(self) -> TaskRecord | None:
        """最旧的 queued → running（原子 UPDATE，为多 worker 留余地）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT id FROM async_tasks WHERE status = ?"
                " ORDER BY created_at, rowid LIMIT 1",
                (STATUS_QUEUED,),
            ).fetchone()
            if row is None:
                return None
            cur = self._conn.execute(
                "UPDATE async_tasks SET status = ?, updated_at = ?"
                " WHERE id = ? AND status = ?",
                (STATUS_RUNNING, _now(), row["id"], STATUS_QUEUED),
            )
            self._conn.commit()
            if cur.rowcount != 1:
                return None
            taken = self._conn.execute(
                "SELECT * FROM async_tasks WHERE id = ?", (row["id"],)
            ).fetchone()
        return self._to_record(taken) if taken is not None else None

    def finish(self, task_id: str, result: dict) -> dict:
        """落库并返回实际写入的 JSON 串。result 可能带 datetime/time 实例
        （plan.model_dump() 默认 mode="python"），json.dumps 会抛 TypeError
        ——该异常发生在 handler 成功之后、状态翻转之前：任务永远卡在
        running、finish 前的静默版还会顺带杀死整个 worker（2026-11-11
        事故：插卡命令「受理后无任何变化」的根因）。按 str 强制兜住并
        留痕（与 /message 响应的 FastAPI 序列化口径一致，"12:39" 字符串）。"""
        try:
            blob = json.dumps(result, ensure_ascii=False)
        except TypeError:
            logger.warning(
                "async_tasks: result 含非 JSON 类型，按 str 强制序列化",
                exc_info=True,
            )
            blob = json.dumps(result, ensure_ascii=False, default=str)
        with self._lock:
            self._conn.execute(
                "UPDATE async_tasks SET status = ?, result = ?, updated_at = ?,"
                " finished_at = ? WHERE id = ?",
                (STATUS_DONE, blob, _now(), _now(), task_id),
            )
            self._conn.commit()
        return json.loads(blob)

    def fail(self, task_id: str, error: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE async_tasks SET status = ?, error = ?, updated_at = ?,"
                " finished_at = ? WHERE id = ?",
                (STATUS_FAILED, error[:500], _now(), _now(), task_id),
            )
            self._conn.commit()

    def requeue_running(self) -> int:
        """进程启动时的崩溃恢复：上次遗留 running 拉回 queued。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE async_tasks SET status = ?, updated_at = ? WHERE status = ?",
                (STATUS_QUEUED, _now(), STATUS_RUNNING),
            )
            self._conn.commit()
        return cur.rowcount


TaskHandler = Callable[[dict, TaskRecord], Awaitable[dict]]


class TaskWorker:
    """进程内 asyncio worker：claim 一条跑一条，空转 sleep。"""

    def __init__(self, store: TaskStore, *, poll_seconds: float = 0.5) -> None:
        self._store = store
        self._poll_seconds = poll_seconds
        self._handlers: dict[str, TaskHandler] = {}
        # R87: 任务失败的用户回执钩子（kind -> async hook(task, exc)）。
        # 类级机制：worker 不认识任何具体任务类型，谁注册 kind 谁负责
        # 把失败翻译给用户；异常吞掉，绝不影响 fail() 落库与 worker 存活。
        self._failure_hooks: dict[
            str, Callable[[TaskRecord, BaseException], Awaitable[None]]
        ] = {}

    def register(self, kind: str, handler: TaskHandler) -> None:
        self._handlers[kind] = handler

    def register_failure_hook(
        self, kind: str, hook: Callable[[TaskRecord, BaseException], Awaitable[None]]
    ) -> None:
        self._failure_hooks[kind] = hook

    @property
    def kinds(self) -> list[str]:
        return sorted(self._handlers)

    async def tick(self) -> bool:
        """处理至多一条任务；返回是否干了活（供测试与 run_forever）。"""
        task = self._store.claim_next()
        if task is None:
            return False
        handler = self._handlers.get(task.kind)
        try:
            if handler is None:
                raise ValueError(f"unsupported_kind:{task.kind}")
            result = await self._run_with_watchdog(task, handler)
        except Exception as exc:  # noqa: BLE001 — 单任务失败不拖垮 worker
            logger.warning(
                "slow-lane task %s (%s) failed: %s", task.task_id, task.kind, exc
            )
            self._store.fail(task.task_id, str(exc) or type(exc).__name__)
            hook = self._failure_hooks.get(task.kind)
            if hook is not None:
                try:
                    await hook(task, exc)
                except Exception:  # noqa: BLE001 — 回执失败不掩盖原始失败
                    logger.warning(
                        "slow-lane task %s (%s) failure hook errored",
                        task.task_id,
                        task.kind,
                        exc_info=True,
                    )
        else:
            self._store.finish(task.task_id, result or {})
            logger.info("slow-lane task %s (%s) done", task.task_id, task.kind)
        return True

    async def _run_with_watchdog(self, task: TaskRecord, handler: TaskHandler) -> dict:
        """跑 handler 并周期留栈：卡死任务的唯一可诊断证据是协程栈。"""
        run = asyncio.create_task(handler(task.payload, task))
        elapsed = 0
        try:
            while not run.done():
                try:
                    await asyncio.wait_for(asyncio.shield(run), _WATCHDOG_SECONDS)
                except TimeoutError:
                    elapsed += _WATCHDOG_SECONDS
                    logger.warning(
                        "slow-lane task %s (%s) still running after %ds, stack:",
                        task.task_id,
                        task.kind,
                        elapsed,
                    )
                    for frame in run.get_stack():
                        logger.warning(
                            "  %s:%s in %s",
                            frame.f_code.co_filename,
                            frame.f_lineno,
                            frame.f_code.co_name,
                        )
            return run.result()
        except BaseException:
            if not run.done():
                run.cancel()
            raise

    async def run_forever(self) -> None:
        self._store.requeue_running()
        while True:
            try:
                did_work = await self.tick()
            except Exception as exc:  # noqa: BLE001 — 存储层异常不能杀循环
                # tick 只兜 handler 异常；claim/finish/fail 抛错（如 sqlite
                # 瞬时锁）会让本协程整体死亡且无任何日志——进程照常服务
                # HTTP，队列却永远停摆（2026-11-11 实探测到 queued 任务
                # 滞留 11 分钟无人认领）。照面错误、继续轮询。
                logger.warning(
                    "slow-lane worker tick failed (store-level), keep polling: %s",
                    exc,
                )
                did_work = False
            if not did_work:
                await asyncio.sleep(self._poll_seconds)


async def _bulk_extract_handler(payload: dict, _task: TaskRecord) -> dict:
    """批量文本/链接解析（§6.12 慢车道示例任务）：逐条走既有
    ExtractionService，聚合 POI 候选。"""
    from app.config import get_settings
    from app.services.extraction import ExtractionService
    from app.services.llm import get_llm_adapter

    texts = [
        t for t in (payload.get("texts") or []) if isinstance(t, str) and t.strip()
    ][:BULK_EXTRACT_MAX_TEXTS]
    if not texts:
        raise ValueError("no_texts")
    lang = payload.get("lang") or "zh"
    service = ExtractionService(get_llm_adapter(get_settings()))
    items: list[dict] = []
    for text in texts:
        result = await service.run(text, lang=lang)
        items.extend(
            {
                "name": cand.name,
                "city": cand.city,
                "category": cand.category,
                "confidence": cand.confidence,
            }
            for cand in result.candidates
        )
    return {"count": len(items), "items": items}


async def _replan_handler(payload: dict, _task: TaskRecord) -> dict:
    """结构性重排：后台跑完整 agent.message 管线并落库；H5 轮询任务
    结果拿 reply/change。懒加载——task_queue 被 app.api.plan 导入，
    反向 import 只能在函数体内。

    R20③ 基线锁（乐观锁、无阻塞、handler 内 bounded 重跑）：
    - 窗口 A（排队期）：执行前重读会话，rev 已前进 → 盘面被用户改过，
      对齐到最新基线再跑（还没花 LLM 成本，不消耗重跑额度）；
    - 窗口 B（执行期）：agent.message 是深拷贝+异步，期间用户手排推进
      rev，落盘前再读比对，变了就丢弃这张过期快照、按最新基线重跑。
    重跑用同一 task_id——H5 轮询不变、无需改前端；次数封顶防重投风暴。
    无 baseline_rev 的旧 payload 跳过全部校验，向后兼容存量任务/测试。
    """
    from app.api.plan import get_plan_sessions, get_planning_agent
    from app.services.agent.plan import current_violations

    session_id = payload.get("session_id") or ""
    device_id = payload.get("device_id") or ""
    text = payload.get("text") or ""
    if not (session_id and device_id and text):
        raise ValueError("missing_payload_fields")
    baseline_rev = payload.get("baseline_rev")

    sessions = get_plan_sessions()
    agent = get_planning_agent()
    # 从 payload 起算，避免旧的手动重投 payload 绕过次数上限。
    rebase_count = int(payload.get("rebase_count") or 0)

    for _ in range(_REPLAN_MAX_REBASE + 1 - rebase_count):
        session = sessions.get(session_id, device_id=device_id)
        if session is None:
            raise ValueError("session_not_found")

        # 窗口 A：排队期间用户已操作 → 当前 rev 即最新基线，就地对齐。
        if baseline_rev is not None and session.rev != baseline_rev:
            logger.warning(
                "replan %s: baseline drift before start (%s -> %s), "
                "re-running on latest",
                _task.task_id,
                baseline_rev,
                session.rev,
            )
            baseline_rev = session.rev

        start_rev = session.rev
        session, reply, change = await agent.message(session, text)
        # 2026-10-30 用户拍板「加入/减少 SITE，距离/步数重新从 API 算」：慢车道
        # 后台重排与主车道同款——变更后实测腿刷新（缓存对零网络回放，新对走
        # 图商链，配额死降级估算）。
        if session.plan is not None:
            await agent.refresh_legs(session)

        # 窗口 B：异步管线跑完后重读权威会话——期间用户若拖卡/点选，rev 前进，
        # 本张快照已过期，丢弃、按最新基线重跑，绝不覆盖用户最新手排状态。
        if baseline_rev is not None:
            latest = sessions.get(session_id, device_id=device_id)
            if latest is None or latest.rev != start_rev:
                rebase_count += 1
                baseline_rev = latest.rev if latest is not None else start_rev
                logger.warning(
                    "replan %s: baseline drift during execution (%s -> %s), "
                    "re-run %d/%d",
                    _task.task_id,
                    start_rev,
                    latest.rev if latest is not None else "?",
                    rebase_count,
                    _REPLAN_MAX_REBASE,
                )
                continue
        break
    else:
        raise ValueError(
            f"replan_rebase_exhausted after {_REPLAN_MAX_REBASE} re-runs "
            "(session kept changing)"
        )

    sessions.save(session)
    change_payload = (
        change.model_dump(mode="json")
        if hasattr(change, "model_dump")
        else (change or None)
    )
    # H5 轮询完成后用 planRenderSafe 渲染——字段与 /message 响应同构。
    # worker 落库走 json.dumps：pydantic 模型须显式 model_dump；mode="json"
    # 产出 JSON-safe 值（time→"12:39" 串），与 FastAPI 响应序列化同口径。
    result: dict = {"reply": reply, "change": change_payload, "state": session.state}
    if session.plan is not None:
        result["plan"] = session.plan.model_dump(mode="json")
        result["violations"] = [
            v.model_dump(mode="json") for v in current_violations(session)
        ]
    return result


def _failure_user_note(exc: BaseException) -> str:
    """把慢车道失败翻译成用户可懂的双语附言（类级映射，按异常类型不按
    任务/POI 名）。配额死照实给恢复时间（与主车道 conversation 口径一致）。"""
    from app.services.llm import LLMQuotaError

    if isinstance(exc, LLMQuotaError):
        recover = getattr(exc, "recover_at", None)
        if recover:
            return (
                f"模型额度已用尽（服务商预计 {recover} 恢复），"
                "恢复后再发一次即可。"
                f" The model quota is exhausted (recovers at {recover}); "
                "please send your request again after that time."
            )
        return (
            "模型额度已用尽，请稍后再发一次。"
            " The model quota is exhausted; please try again later."
        )
    return (
        "后台处理出了点问题，这次没有改动行程，可换个说法再试。"
        " Something went wrong in the background; the itinerary is "
        "unchanged — please try again."
    )


async def _replan_failure_note(task: TaskRecord, exc: BaseException) -> None:
    """R87: 慢车道重排失败 → 往会话历史写一条用户可见回执。

    此前失败只有 GET /tasks/{id} 的 error 字段——用户关页/超时/换设备
    就永远看不到失败（2026-12-03 「ADD 慕田峪长城」无响应案的残留面）。
    回执落 session.history（双语一条），与配额死主车道回复同形态，
    下次打开会话即可见。会话已不在（重启清内存）时静默跳过。
    """
    from app.api.plan import get_plan_sessions

    session_id = (task.payload or {}).get("session_id") or ""
    device_id = (task.payload or {}).get("device_id") or ""
    if not (session_id and device_id):
        return
    sessions = get_plan_sessions()
    session = sessions.get(session_id, device_id=device_id)
    if session is None:
        return
    note = _failure_user_note(exc)
    session.history.append(ChatMessage(role="assistant", content=note))
    sessions.save(session)


def register_default_handlers(worker: TaskWorker) -> None:
    worker.register("bulk_extract", _bulk_extract_handler)
    worker.register("replan", _replan_handler)
    worker.register_failure_hook("replan", _replan_failure_note)


_store_singleton: TaskStore | None = None
_worker_singleton: TaskWorker | None = None


def get_task_store() -> TaskStore:
    global _store_singleton
    if _store_singleton is None:
        from app.config import get_settings
        from app.services.state_persist import db_path_from_url

        _store_singleton = TaskStore(db_path_from_url(get_settings().task_db_url))
    return _store_singleton


def get_task_worker() -> TaskWorker:
    global _worker_singleton
    if _worker_singleton is None:
        from app.config import get_settings

        settings = get_settings()
        _worker_singleton = TaskWorker(
            get_task_store(), poll_seconds=settings.task_worker_poll_seconds
        )
        register_default_handlers(_worker_singleton)
    return _worker_singleton
