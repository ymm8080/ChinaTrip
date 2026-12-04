# -*- coding: utf-8 -*-
"""H5 静态文件响应必须带 Cache-Control: no-cache（2026-11-29）。

此前 /h5/ 静态响应只有 ETag/Last-Modified、没有 Cache-Control，浏览器按启发式
新鲜度复用旧副本：发布后首开出现「新 index.html + 旧 i18n.js」的中英混版，
并行开发期间还命中过写盘中途的残缺快照（整段脚本不执行）。no-cache = 每次
协商校验（没变 304），发布即生效。
"""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app

STATIC_PATHS = (
    "/h5/",
    "/h5/index.html",
    "/h5/i18n.js",
    "/h5/sw.js",
    "/h5/manifest.webmanifest",
)


def test_h5_static_is_always_revalidated():
    client = TestClient(create_app())
    for path in STATIC_PATHS:
        res = client.get(path)
        assert res.status_code == 200, path
        assert res.headers.get("cache-control") == "no-cache", path
        # 协商校验的依据仍在（ETag / Last-Modified 至少一个）
        assert res.headers.get("etag") or res.headers.get("last-modified"), path


def test_h5_static_not_modified_keeps_directive():
    client = TestClient(create_app())
    res = client.get("/h5/index.html")
    headers = {}
    if res.headers.get("etag"):
        headers["if-none-match"] = res.headers["etag"]
    else:
        headers["if-modified-since"] = res.headers["last-modified"]
    again = client.get("/h5/index.html", headers=headers)
    assert again.status_code == 304
    assert again.headers.get("cache-control") == "no-cache"


def test_mount_uses_the_revalidating_static_class():
    """守门：挂载处必须用带 no-cache 的静态类（防止回退成裸 StaticFiles）。"""
    src = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(
        encoding="utf-8"
    )
    # 与换行无关：挂载实参用的是带 no-cache 的子类，裸 StaticFiles 不得回潮
    assert "_RevalidatedStaticFiles(directory=static_dir, html=True)" in src
    assert re.search(r"(?<![A-Za-z_])StaticFiles\(directory=static_dir", src) is None
    assert src.count('resp.headers["Cache-Control"] = "no-cache"') == 1
