import asyncio
import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response

from app import __version__
from app.api.amap import router as amap_router
from app.api.app_ready import router as app_ready_router
from app.api.asr import router as asr_router
from app.api.auth import router as auth_router
from app.api.backfill import router as backfill_router
from app.api.booking_auto import router as booking_auto_router
from app.api.bookings import router as bookings_router
from app.api.call import router as call_router
from app.api.extract import router as extract_router
from app.api.feedback import router as feedback_router
from app.api.health import router as health_router
from app.api.hotels import router as hotels_router
from app.api.itineraries import router as itineraries_router
from app.api.metrics import router as metrics_router
from app.api.navigation import router as navi_router
from app.api.offers import router as offers_router
from app.api.payments import router as payments_router
from app.api.plan import router as plan_router
from app.api.pois import router as pois_router
from app.api.profile import links_router, profile_router
from app.api.share import router as share_router
from app.api.tasks import router as tasks_router
from app.api.translate import router as translate_router
from app.api.travelers import router as travelers_router
from app.api.trip_items import router as trip_items_router
from app.api.visa import router as visa_router
from app.api.weather import router as weather_router
from app.config import get_settings
from app.middleware.lang import LangMiddleware
from app.middleware.ratelimit import RateLimitMiddleware
from app.middleware.usage import TraceIdMiddleware

logger = logging.getLogger(__name__)

# Dev/live db lives in WSL, which idle-sleeps ~1min without traffic and
# takes PG (and the whole plan pipeline) with it (2026-10-25 placeholder
# incident). A 30s ping keeps the VM awake and clears the store's
# down-latch the moment PG answers again.
_PG_KEEPALIVE_INTERVAL_SECONDS = 30.0


def _pg_keepalive(stop: threading.Event) -> None:
    from app.services.poi_details import get_poi_detail_store

    store = get_poi_detail_store()
    last_ok: bool | None = None
    while True:
        ok = store.ping()
        if ok != last_ok:
            if ok:
                logger.info("pg keepalive: db up (latch cleared)")
            else:
                logger.warning("pg keepalive: db unreachable")
            last_ok = ok
        if stop.wait(_PG_KEEPALIVE_INTERVAL_SECONDS):
            return


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # 2026-12-05 事故：Docker 挂掉后 WSL 旧 PG 抢占 5432，H5 静默连到
    # 10-29 快照——天气不显示、POI 只有 4.7k。指纹闸从「只写日志」升级为
    # 「启动即拒绝」：连到的不是生产库就 fail-fast，宁可不服务旧快照。
    # 测试/CI 用 DB_GUARD_DISABLE=1 逃生（conftest.py 已设）。
    from app.db import get_session_factory
    from app.services.db_guard import StaleDatabaseError, assert_production_db

    try:
        await asyncio.to_thread(assert_production_db, get_session_factory())
    except StaleDatabaseError as exc:
        logger.critical("main: 生产库指纹闸未通过，拒绝启动——%s", exc)
        raise

    # 2026-10-30 事故：.env 被改成 LLM_BACKEND=mock 后重启，会话编辑轮
    # （mock chat 永远回 mock-chat:原文，无 JSON）100% 解析失败，用户端
    # 表现为「刚才模型回复没能解析」。boot 时大声示警，别再静默降级。
    if get_settings().llm_backend == "mock":
        logger.warning(
            "main: LLM_BACKEND=mock —— 对话/抽取走 Mock 适配器，"
            "会话编辑轮必然解析失败（生产环境应配 zhipu）"
        )
    stop = threading.Event()
    threading.Thread(
        target=_pg_keepalive, args=(stop,), daemon=True, name="pg-keepalive"
    ).start()
    # 2026-11-14（用户拍板「没保存行程，心愿单不该保存」）：心愿草稿只在
    # 库里短暂停留等「保存行程」转正——启动时清掉超期未保存的草稿行，
    # 别让放弃的规划无限堆积。
    try:
        from app.api.trip_items import get_trip_item_service

        await asyncio.to_thread(get_trip_item_service().purge_stale_drafts)
    except Exception:
        logger.warning("main: 心愿草稿过期清理失败", exc_info=True)
    # §6.12 慢车道 worker：进程内 asyncio 任务，逐条消化队列（空转 sleep）。
    from app.services.task_queue import get_task_worker

    worker_task = asyncio.create_task(get_task_worker().run_forever())
    try:
        yield
    finally:
        stop.set()
        worker_task.cancel()


class _RevalidatedStaticFiles(StaticFiles):
    """H5 静态文件一律 ``Cache-Control: no-cache``（2026-11-29）。

    此前响应只有 ETag/Last-Modified、没有 Cache-Control，浏览器按启发式
    新鲜度复用旧副本：发布后首开会出现「新 index.html + 旧 i18n.js」的
    中英混版，并行开发期间还命中过写盘中途的残缺快照（整段脚本不执行）。
    no-cache=每次带 If-None-Match / If-Modified-Since 协商：没变走 304
    （照样快），变了立刻拿到新文件；Service Worker 的预缓存同样受益。
    只作用于 /h5/ 静态目录，不动 API 响应。"""

    def file_response(
        self, full_path, stat_result, scope, status_code: int = 200
    ) -> Response:
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def create_app() -> FastAPI:
    settings = get_settings()
    # settings.log_level existed but was never applied — the root
    # logger stayed at WARNING, so app INFO diagnostics (plan stage
    # timings, degrade warnings) never reached the console.
    # 2026-10-20: wire it once at app creation.
    logging.basicConfig(level=settings.log_level.upper(), force=True)
    app = FastAPI(
        title="自助景点规划助手 API",
        summary="ChinaTrip backend (设计文档 v2.0, 国内区先行 · MVP 最小成本)",
        version=__version__,
        lifespan=_lifespan,
    )

    # Starlette: last add_middleware = outermost. TraceIdMiddleware added last
    # so it measures everything, including 429s from the rate limiter.
    app.add_middleware(
        RateLimitMiddleware,
        per_minute=settings.rate_limit_per_minute,
        per_hour=settings.rate_limit_per_hour,
        exempt_paths=("/health", "/docs", "/redoc", "/openapi.json", "/robots.txt"),
    )
    app.add_middleware(TraceIdMiddleware, region=settings.region)
    app.add_middleware(LangMiddleware)

    app.include_router(health_router)
    app.include_router(extract_router)
    app.include_router(amap_router)
    app.include_router(asr_router)
    app.include_router(auth_router)
    app.include_router(translate_router)
    app.include_router(itineraries_router)
    app.include_router(plan_router)
    app.include_router(pois_router)
    from app.api.access_services import router as access_services_router

    app.include_router(access_services_router)
    app.include_router(navi_router)
    app.include_router(hotels_router)
    app.include_router(bookings_router)
    app.include_router(trip_items_router)
    app.include_router(share_router)
    app.include_router(backfill_router)
    app.include_router(offers_router)
    app.include_router(profile_router)
    app.include_router(links_router)
    app.include_router(weather_router)
    app.include_router(visa_router)
    app.include_router(feedback_router)
    app.include_router(booking_auto_router)
    app.include_router(payments_router)
    app.include_router(call_router)
    app.include_router(travelers_router)
    # R62 出行 App 注册流水线（app-catalog + 逐 App 就绪/状态回写）：
    # 模块与测试 011-24 已提交，但 create_app 一直没挂载，线上 404、
    # tests/test_app_ready.py 全红 —— 2026-12-05 补齐挂载。
    app.include_router(app_ready_router)
    app.include_router(tasks_router)
    app.include_router(metrics_router)

    static_dir = Path(__file__).resolve().parent / "static"
    app.mount(
        "/h5", _RevalidatedStaticFiles(directory=static_dir, html=True), name="h5"
    )
    return app


app = create_app()
