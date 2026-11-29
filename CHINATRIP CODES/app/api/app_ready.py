# -*- coding: utf-8 -*-
"""出行 App 注册流水线 API（R62，2026-11-29）。

* ``GET  /api/v1/app-catalog``                        目录（唯一事实源 app_catalog.py）
* ``POST /api/v1/travelers/{id}/apps/{app_id}/start`` 去注册：就绪校验 → opened → 注册包
* ``PUT  /api/v1/travelers/{id}/apps/{app_id}``
  回写状态（registered / verified / pending）

鉴权与归属同 travelers.py：X-Device-ID 必填；Bearer 登录后归属自动切到账号。
本 API 不向任何第三方站点发请求——注册、验证码、隐私同意都由用户在官方页面完成。
"""

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app.api.itineraries import _account_from_auth
from app.api.travelers import _map_error, _owner_key, get_travelers_service
from app.services.app_catalog import STATUSES, catalog_payload
from app.services.travelers import TravelerError, TravelerNotReady, TravelerStore

router = APIRouter(prefix="/api/v1", tags=["app-ready"])


class AppStatusInput(BaseModel):
    status: str = Field(min_length=1, max_length=16)


@router.get("/app-catalog")
async def app_catalog() -> dict:
    return catalog_payload()


@router.post("/travelers/{traveler_id}/apps/{app_id}/start")
async def start_app(
    traveler_id: str,
    app_id: str,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    account: str | None = Depends(_account_from_auth),
    service: TravelerStore = Depends(get_travelers_service),
) -> dict:
    owner = _owner_key(x_device_id, account)
    try:
        return service.start_app(owner, traveler_id, app_id)
    except TravelerNotReady as exc:
        # detail 用对象：H5 detailText 取 msg 弹 toast，missing 供面板逐条提示
        raise HTTPException(
            status_code=422,
            detail={"msg": "app_not_ready", "missing": exc.missing},
        ) from exc
    except TravelerError as exc:
        raise _map_error(exc) from exc


@router.put("/travelers/{traveler_id}/apps/{app_id}")
async def set_app_status(
    traveler_id: str,
    app_id: str,
    body: AppStatusInput,
    x_device_id: str | None = Header(default=None, alias="X-Device-ID"),
    account: str | None = Depends(_account_from_auth),
    service: TravelerStore = Depends(get_travelers_service),
) -> dict:
    owner = _owner_key(x_device_id, account)
    if body.status not in STATUSES:
        raise HTTPException(status_code=422, detail="invalid_status")
    try:
        return service.set_app_status(owner, traveler_id, app_id, body.status)
    except TravelerError as exc:
        raise _map_error(exc) from exc
