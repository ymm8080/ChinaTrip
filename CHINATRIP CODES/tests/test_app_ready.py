# -*- coding: utf-8 -*-
"""出行 App 注册流水线（R62，2026-11-29）。

覆盖：邮箱必填（服务层+API）；目录形状与双语；「去注册」的就绪校验（12306 要
+86 等手机号与护照证件）→ opened → 注册包（绝不含证件/手机明文）；状态机只许
前进或重置；跨重启持久化；存量行（无 apps）兼容；404/设备头。
"""

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app.api import travelers as tapi
from app.main import create_app
from app.services import travelers as tsvc
from app.services.app_catalog import (
    APPS,
    APPS_BY_ID,
    catalog_payload,
    connectivity_key,
)
from app.services.lang_ctx import set_lang

client = TestClient(create_app())
DEVICE = {"X-Device-ID": "dev-appready"}

_VALID = dict(
    label="本人护照",
    full_name_en="SMITH JOHN",
    doc_type="passport",
    doc_number="E12345678",
    nationality="US",
    phone="+12025550123",
    email="john@example.com",
    consent=True,
)
CN_PHONE = "+8613800138000"


def _patch_env(monkeypatch, tmp_path):
    class _S:
        travelers_db_url = f"sqlite:///{tmp_path / 't.db'}"

    monkeypatch.setattr(tsvc, "get_settings", lambda: _S())
    monkeypatch.setattr(tapi, "_get_travelers_service", tsvc.get_travelers_service)
    monkeypatch.setattr(tsvc, "_service_singleton", None)


@pytest.fixture()
def env(monkeypatch, tmp_path):
    _patch_env(monkeypatch, tmp_path)
    return tmp_path


def _create(**over):
    r = client.post("/api/v1/travelers", json={**_VALID, **over}, headers=DEVICE)
    assert r.status_code == 201, r.text
    return r.json()


def _start(tid, app_id):
    return client.post(f"/api/v1/travelers/{tid}/apps/{app_id}/start", headers=DEVICE)


def _set(tid, app_id, status):
    return client.put(
        f"/api/v1/travelers/{tid}/apps/{app_id}",
        json={"status": status},
        headers=DEVICE,
    )


# --- 邮箱必填 -----------------------------------------------------------------


def test_email_required_store_level(tmp_path):
    store = tsvc.TravelerStore(str(tmp_path / "t.db"))
    with pytest.raises(tsvc.InvalidTraveler) as exc:
        store.create("u1", tsvc.TravelerInput(**{**_VALID, "email": None}))
    assert str(exc.value) == "email_required"
    with pytest.raises(tsvc.InvalidTraveler) as exc:
        store.create("u1", tsvc.TravelerInput(**{**_VALID, "email": "not-an-email"}))
    assert str(exc.value) == "invalid_email"
    assert store.list_for_owner("u1") == []  # 半成品不落库


def test_email_required_api(env):
    body = {k: v for k, v in _VALID.items() if k != "email"}
    r = client.post("/api/v1/travelers", json=body, headers=DEVICE)
    assert r.status_code == 422 and r.json()["detail"] == "email_required"
    r = client.post("/api/v1/travelers", json={**_VALID, "email": "  "}, headers=DEVICE)
    assert r.status_code == 422 and r.json()["detail"] == "email_required"
    created = _create()
    r = client.put(
        f"/api/v1/travelers/{created['id']}",
        json={**_VALID, "email": "john(at)example.com"},
        headers=DEVICE,
    )
    assert r.status_code == 422 and r.json()["detail"] == "invalid_email"


# --- 目录 ---------------------------------------------------------------------


def test_catalog_shape_and_boundary():
    ids = [a["id"] for a in APPS]
    assert len(ids) == len(set(ids))
    assert {a["id"] for a in APPS if a["core"]} == {
        "trip",
        "railway12306",
        "amap",
        "alipay",
    }
    for app in APPS:
        zh, en = app["steps"]
        assert len(zh) == len(en) and len(zh) >= 3, app["id"]
        assert app["signup_url"].startswith("https://") and app["web"].startswith(
            "https://"
        )
        assert app["ios"].startswith("https://apps.apple.com/")
        assert app["english"] in ("full", "partial", "none")
        assert app["auth"] and app["verify"], app["id"]
    payload = catalog_payload()
    assert payload["statuses"] == ["pending", "opened", "registered", "verified"]
    assert (
        payload["automation"]["supported"] is False and payload["automation"]["reason"]
    )
    assert "evidence" not in json.dumps(payload)  # 取证备注不出站
    assert set(APPS_BY_ID) == set(ids)


def test_catalog_localized_en():
    set_lang("en")
    try:
        payload = catalog_payload()
    finally:
        set_lang("zh")
    trip = next(a for a in payload["apps"] if a["id"] == "trip")
    assert "Email" in trip["auth"] and "Flights" in trip["uses"]
    railway = next(a for a in payload["apps"] if a["id"] == "railway12306")
    assert "+86/+852/+853/+886" in railway["auth"]
    assert any("passport" in n.lower() for n in railway["need_labels"])


def test_catalog_api():
    r = client.get("/api/v1/app-catalog")
    assert r.status_code == 200
    body = r.json()
    assert len(body["apps"]) == len(APPS) and body["automation"]["supported"] is False


# --- 去注册：就绪校验 ----------------------------------------------------------


def test_start_12306_requires_cn_phone_and_passport(env):
    us = _create()  # 美国号码 + 护照
    r = _start(us["id"], "railway12306")
    assert r.status_code == 422
    assert r.json()["detail"] == {"msg": "app_not_ready", "missing": ["cn_phone"]}
    # 资料不缺时（邮箱注册类）不受影响
    assert _start(us["id"], "trip").status_code == 200
    mainland = _create(
        phone=CN_PHONE, doc_type="mainland_id", doc_number="110101199001011234"
    )
    r = _start(mainland["id"], "railway12306")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["passport"]
    # 校验不过 → 状态不落
    rows = client.get("/api/v1/travelers", headers=DEVICE).json()["travelers"]
    assert rows[1]["apps"] == {}


def test_start_marks_opened_and_returns_kit(env):
    created = _create(phone=CN_PHONE)
    r = _start(created["id"], "railway12306")
    assert r.status_code == 200, r.text
    kit = r.json()
    assert kit["status"] == "opened" and kit["status_at"]
    assert kit["signup_url"] == "https://kyfw.12306.cn/otn/regist/init"
    assert kit["copy"] == {"email": "john@example.com", "name": "SMITH JOHN"}
    assert kit["steps"] and "evidence" not in kit
    dump = json.dumps(kit, ensure_ascii=False)
    assert "E12345678" not in dump and CN_PHONE not in dump  # 证件/手机明文绝不出站
    listed = client.get("/api/v1/travelers", headers=DEVICE).json()["travelers"][0]
    assert listed["apps"]["railway12306"]["status"] == "opened"
    # 幂等：重复点「去注册」不改首次时间
    again = _start(created["id"], "railway12306").json()
    assert again["status"] == "opened" and again["status_at"] == kit["status_at"]
    # 落盘跨重启仍在 + 审计留痕（动作不含字段值）
    store2 = tsvc.TravelerStore(str(env / "t.db"))
    assert (
        store2.list_for_owner("device:dev-appready")[0]["apps"]["railway12306"][
            "status"
        ]
        == "opened"
    )
    conn = sqlite3.connect(str(env / "t.db"))
    actions = [row[0] for row in conn.execute("SELECT action FROM travel_data_audit")]
    assert "app_open:railway12306" in actions
    assert all("E12345678" not in a and CN_PHONE not in a for a in actions)


# --- 状态机 -------------------------------------------------------------------


def test_status_machine_forward_or_reset(env):
    created = _create()
    tid = created["id"]
    assert (
        _set(tid, "trip", "registered").json()["apps"]["trip"]["status"] == "registered"
    )
    assert _set(tid, "trip", "verified").json()["apps"]["trip"]["status"] == "verified"
    assert _set(tid, "trip", "registered").status_code == 422  # 不许倒退
    assert (
        client.put(
            f"/api/v1/travelers/{tid}/apps/trip",
            json={"status": "registered"},
            headers=DEVICE,
        ).json()["detail"]
        == "status_regression"
    )
    # 已登录后再点「去注册」不回退
    assert _start(tid, "trip").json()["status"] == "verified"
    assert _set(tid, "trip", "pending").json()["apps"]["trip"] == {
        "status": "pending"
    }  # 可重置


def test_status_guards(env):
    created = _create()
    tid = created["id"]
    assert _set(tid, "trip", "bogus").status_code == 422
    assert _set(tid, "trip", "bogus").json()["detail"] == "invalid_status"
    assert _set(tid, "nope", "registered").json()["detail"] == "unknown_app"
    assert _start(tid, "nope").json()["detail"] == "unknown_app"


# --- 归属 / 404 / 存量兼容 ----------------------------------------------------


def test_owner_isolation_and_not_found(env):
    created = _create()
    other = {"X-Device-ID": "dev-other"}
    assert _start(created["id"], "trip").status_code == 200
    # 另一设备看不到这条资料，也改不了它的状态
    r = client.post(f"/api/v1/travelers/{created['id']}/apps/trip/start", headers=other)
    assert r.status_code == 404 and r.json()["detail"] == "traveler_not_found"
    assert client.get("/api/v1/travelers", headers=other).json()["travelers"] == []


def test_missing_device_header(env):
    r = client.post("/api/v1/travelers/trv_x/apps/trip/start")
    assert r.status_code == 400 and r.json()["detail"] == "missing_device_id"


def test_delete_traveler_drops_app_status(env):
    created = _create()
    assert _set(created["id"], "trip", "verified").status_code == 200
    assert (
        client.delete(f"/api/v1/travelers/{created['id']}", headers=DEVICE).status_code
        == 204
    )
    assert _start(created["id"], "trip").status_code == 404
    conn = sqlite3.connect(str(env / "t.db"))
    assert conn.execute("SELECT COUNT(*) FROM travelers").fetchone()[0] == 0


def test_legacy_rows_without_apps_get_default(tmp_path):
    db = str(tmp_path / "t.db")
    store = tsvc.TravelerStore(db)
    created = store.create("u1", tsvc.TravelerInput(**_VALID))
    record, doc_plain, phone_plain = store._rows["u1"][created["id"]]
    legacy = {k: v for k, v in record.items() if k != "apps"}  # R62 之前的行没有 apps
    payload = store._fernet.encrypt(
        json.dumps(
            {"record": legacy, "doc": doc_plain, "phone": phone_plain},
            ensure_ascii=False,
        ).encode("utf-8")
    ).decode("ascii")
    with store._lock:
        store._conn.execute(
            "UPDATE travelers SET payload = ? WHERE id = ?", (payload, created["id"])
        )
        store._conn.commit()
    store2 = tsvc.TravelerStore(db)
    rows = store2.list_for_owner("u1")
    assert rows[0]["apps"] == {} and rows[0]["doc_number_masked"] == "E1234**78"
    # 存量行照样能推进状态
    assert (
        store2.set_app_status("u1", created["id"], "trip", "registered")["apps"][
            "trip"
        ]["status"]
        == "registered"
    )


def test_start_12306_accepts_cn_phone_without_plus(env):
    """与前端 arMissing 同口径：不带「+」的 +86 号码同样满足 12306 的手机号前提。"""
    created = _create(phone="8613800138001")
    r = _start(created["id"], "railway12306")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "opened"
    # 港澳台号码也算（注册页区号下拉 +852/+853/+886）
    hk = _create(phone="+852 6500 0000")
    assert _start(hk["id"], "railway12306").status_code == 200
    # 日本号码不算
    jp = _create(phone="+81 90 0000 0000")
    assert _start(jp["id"], "railway12306").status_code == 422


def test_catalog_en_has_no_cjk():
    """英文目录零中文（项目铁律「选英文则全英文」）：名称/说明/步骤/标签全查。"""
    import re

    set_lang("en")
    try:
        payload = catalog_payload()
    finally:
        set_lang("zh")
    blob = " ".join(
        " ".join(
            [
                a["name"],
                a["auth"],
                a["english"],
                a["note"],
                *a["uses"],
                *a["verify"],
                *a["steps"],
                *a["need_labels"],
            ]
        )
        for a in payload["apps"]
    )
    assert not re.search(r"[\u4e00-\u9fff]", blob), blob


def test_catalog_strings_are_well_formed():
    """文案完整性：括号配对、说明句以句号收尾、无双空格。

    起因：折行脚本曾把 Booking 的英文说明截成「…app (listed in global app
    needs an overseas Apple ID.」这样的残句，而形状测试与零中文测试都放过了它。
    """
    set_lang("en")
    try:
        en = catalog_payload()
    finally:
        set_lang("zh")
    zh = catalog_payload()
    for lang, payload in (("en", en), ("zh", zh)):
        for app in payload["apps"]:
            for text in [app["note"], *app["steps"]]:
                where = (lang, app["id"], text)
                assert text.count("(") == text.count(")"), where
                assert text.count("（") == text.count("）"), where
                assert "  " not in text.strip(), where
                assert text == text.strip(), where
            note = app["note"]
            assert note.endswith("." if lang == "en" else "。"), (lang, app["id"], note)


def test_agoda_uses_verification_email_label():
    """Agoda 官方帮助页的说法是「验证邮件」，不是「验证码」。"""
    agoda = APPS_BY_ID["agoda"]
    assert agoda["verify"] == ("email_verify", "password")
    set_lang("en")
    try:
        payload = catalog_payload()
    finally:
        set_lang("zh")
    row = next(a for a in payload["apps"] if a["id"] == "agoda")
    assert row["verify"][0] == "Verification email"


def test_amap_note_states_no_cn_number_needed():
    """新华网 2026-07-10：AMAP 支持 65 个国家和地区手机号一键登录，游客无需换卡。"""
    amap = APPS_BY_ID["amap"]
    assert "65 个国家和地区" in amap["note"][0]
    assert "65 countries/regions" in amap["note"][1]
    assert "no +86 needed" in amap["note"][1]


def test_catalog_connectivity_payload():
    """来华上网 / 手机号提示：三种归属（四地号码 / 其他号码 / 未填），中英文齐。"""
    payload = catalog_payload()
    conn = payload["connectivity"]
    assert set(conn) == {"ok", "other", "none"}
    assert conn["ok"]["lines"] == [] and "12306" in conn["ok"]["title"]
    assert len(conn["other"]["lines"]) == 3
    joined = " ".join(conn["other"]["lines"])
    assert "eSIM" in joined and "Trip.com" in joined and "+86" in joined
    assert conn["none"]["title"] and len(conn["none"]["lines"]) == 3
    assert "evidence" not in json.dumps(conn)


def test_catalog_connectivity_en_has_no_cjk():
    """英文提示零中文，且括号配对、句末有标点（文案完整性同目录）。"""
    import re

    set_lang("en")
    try:
        conn = catalog_payload()["connectivity"]
    finally:
        set_lang("zh")
    for key, item in conn.items():
        texts = [item["title"], *item["lines"]]
        assert all(t.endswith(".") for t in texts), (key, texts)
        for text in texts:
            assert text.count("(") == text.count(")"), (key, text)
        assert not re.search(r"[\u4e00-\u9fff]", " ".join(texts)), (key, texts)


def test_connectivity_key_same_rule_as_frontend():
    """归属判定与前端 arConnectivityKey 同口径：带不带「+」都认，四地之外算 other。"""
    assert connectivity_key(None) == "none"
    assert connectivity_key("") == "none"
    assert connectivity_key("+861*****00") == "ok"
    assert connectivity_key("86138****00") == "ok"
    assert connectivity_key("+852*****00") == "ok"
    assert connectivity_key("+853*****00") == "ok"
    assert connectivity_key("+886*****00") == "ok"
    assert connectivity_key("+1202*****23") == "other"
    assert connectivity_key("+81*****00") == "other"
    assert connectivity_key("****") == "other"
