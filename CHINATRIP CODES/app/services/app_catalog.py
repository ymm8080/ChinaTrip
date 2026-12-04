# -*- coding: utf-8 -*-
"""出行 App 就绪目录（R62，2026-11-29）。

个人主页「出行人资料」保存后，按本目录逐个 App 引导用户在**官方页面**完成
注册/登录，并把注册结果记在该出行人的名片上（个人主页可见）。

本目录是唯一事实源：H5 不硬编码任何 App，只渲染 ``GET /api/v1/app-catalog``。

为什么是「引导注册」而不是「代客自动注册」——各平台注册页 2026-11-29 实测：

* 美团（passport.meituan.com/account/unitivesignup）：手机号 + 图形验证码 +
  短信动态码 + 密码，并带隐藏的设备指纹字段（name=fingerprint）；
* 12306（kyfw.12306.cn/otn/regist/init）：用户名/密码 + 真实姓名与证件 + 手机号
  （区号下拉只有 +86/+852/+853/+886）收短信验证码；邮箱为选填；
* Trip.com：邮箱 / Google / Apple / Facebook / WeChat 登录注册（首屏无验证码）；
* Booking.com：大陆网络先过《个人信息保护法》同意页（须本人勾选）；
* Agoda：大陆网络跳 agoda.cn，登录组件在自动化浏览器下不渲染。

资料可以代填，验证码/短信码/人脸/证件核验只能本人完成；绕过验证码既违反平台
条款，也踩《网络安全法》第 29 条（2025 修正，2026-01-01 施行）。所以本模块只做
三件事：就绪校验、直达官方
注册页、状态回写。``automation.supported`` 恒为 False，供前端与测试钉死边界。

上架事实来自 iTunes Lookup API（2026-11-29，research/r62_itunes_lookup.json）：
大陆 App Store 没有 Trip.com 国际版（id681752345）与 Booking 国际版（id367003839），
有 Booking 大陆版（id6476483543，上海实体）、Agoda、AMap Global（即高德地图，
id461703208）、铁路12306、美团、飞猪、支付宝、滴滴。
"""

from __future__ import annotations

from typing import Any

from app.services.lang_ctx import L

STATUSES: tuple[str, ...] = ("pending", "opened", "registered", "verified")
_LEVEL = {name: idx for idx, name in enumerate(STATUSES)}

USE_LABELS: dict[str, tuple[str, str]] = {
    "flight": ("机票", "Flights"),
    "hotel": ("酒店", "Hotels"),
    "ticket": ("景点门票", "Attraction tickets"),
    "train": ("火车票", "Train tickets"),
    "transport": ("本地交通/导航", "Local transport & navigation"),
    "food": ("餐饮/本地生活", "Food & local life"),
    "pay": ("支付", "Payments"),
}

AUTH_LABELS: dict[str, tuple[str, str]] = {
    "email_sso": ("邮箱或 Google/Apple 登录", "Email or Google/Apple sign-in"),
    "email": ("邮箱注册", "Sign up with email"),
    "phone": ("手机号注册", "Sign up with phone number"),
    "account_cn_phone": (
        "用户名+密码+实名证件；手机号仅 +86/+852/+853/+886",
        "Username + password + real-name ID; phone must be +86/+852/+853/+886",
    ),
    "taobao": ("淘宝/支付宝账号或手机号", "Taobao/Alipay account or phone number"),
    "optional": ("基础功能可不登录", "Basics work without signing in"),
}

VERIFY_LABELS: dict[str, tuple[str, str]] = {
    "email_code": ("邮箱验证码", "Email code"),
    "email_verify": ("邮箱验证邮件", "Verification email"),
    "sms_code": ("短信验证码", "SMS code"),
    "image_captcha": ("图形验证码", "Image CAPTCHA"),
    "password": ("设置密码", "Set a password"),
    "passport_verify": ("护照实名核验", "Passport identity check"),
    "consent": ("需本人同意隐私条款", "Privacy consent required"),
}

ENGLISH_LABELS: dict[str, tuple[str, str]] = {
    "full": ("全英文界面", "Full English UI"),
    "partial": ("有英文界面（覆盖面以 App 为准）", "English UI (coverage varies)"),
    "none": ("以中文为主", "Mostly Chinese"),
}

NEED_LABELS: dict[str, tuple[str, str]] = {
    "cn_phone": (
        "需要中国大陆/港澳台手机号（+86/+852/+853/+886）",
        "Needs a mainland/HK/Macao/Taiwan phone number (+86/+852/+853/+886)",
    ),
    "passport": (
        "证件类型需为护照或外国人永居证",
        "ID type must be a passport or foreign permanent residence ID",
    ),
}


def _app(**kw: Any) -> dict[str, Any]:
    kw.setdefault("core", False)
    kw.setdefault("needs", ())
    kw.setdefault("android", None)
    kw.setdefault("evidence", {})
    return kw


APPS: tuple[dict[str, Any], ...] = (
    _app(
        id="trip",
        name=("Trip.com", "Trip.com"),
        core=True,
        uses=("flight", "hotel", "ticket", "train"),
        auth="email_sso",
        verify=("email_code",),
        english="full",
        ios="https://apps.apple.com/us/app/trip-com-book-flights-hotels/id681752345",
        ios_cn_store=False,
        web="https://www.trip.com/",
        signup_url="https://www.trip.com/",
        steps=(
            (
                "打开 Trip.com，点 Sign in / Register",
                "选 Continue with email，粘贴邮箱后继续",
                "按页面提示查收邮件验证码或设置密码",
                "回到本页点「已注册」；登录成功后点「已登录可用」",
            ),
            (
                "Open Trip.com and tap Sign in / Register",
                "Choose Continue with email and paste the email address",
                "Follow the page: enter the emailed code or set a password",
                "Back here tap Registered; once signed in tap Signed in",
            ),
        ),
        note=(
            "机票/酒店/门票/火车票一个账号全覆盖；App 需用海外 Apple ID 或 Google "
            "Play 安装。",
            "One account covers flights, hotels, tickets and trains; install the "
            "app from an overseas Apple ID or Google Play.",
        ),
        evidence={
            "auth": "observed 2026-11-29: Sign in/register modal = email / Google "
            "/ Apple / Facebook / WeChat",
            "email_code": "reported (help centre), not submitted first-hand",
            "partner": "official: trip.com/partners = affiliate program (commission "
            "links); no public book-on-behalf API found 2026-11-30",
            "ios_cn_store": "observed: iTunes lookup id681752345 country=cn "
            "resultCount=0",
        },
    ),
    _app(
        id="railway12306",
        name=("12306", "12306 (China Railway)"),
        core=True,
        uses=("train",),
        auth="account_cn_phone",
        verify=("sms_code", "password", "passport_verify"),
        needs=("cn_phone", "passport"),
        english="full",
        ios="https://apps.apple.com/cn/app/id564818797",
        ios_cn_store=True,
        web="https://www.12306.cn/",
        signup_url="https://kyfw.12306.cn/otn/regist/init",
        steps=(
            (
                "打开 12306 注册页（右上角可切 English）",
                "填用户名、密码、真实姓名；证件类型选「外国护照」，填护照号",
                "手机号只能选 +86/+852/+853/+886，接收短信验证码",
                "注册后在 12306 App 内完成护照核验，或到车站窗口核验",
                "回到本页标记状态",
            ),
            (
                "Open the 12306 registration page (English link top-right)",
                "Choose username, password, real name; ID type = foreign passport, "
                "enter the passport number",
                "Phone must be +86/+852/+853/+886; receive the SMS code",
                "After sign-up verify the passport in the 12306 app or at a "
                "station counter",
                "Back here update the status",
            ),
        ),
        note=(
            "没有 +86/+852/+853/+886 号码无法注册；可直接用 Trip.com 买火车票替代。",
            "Cannot register without a +86/+852/+853/+886 number; Trip.com sells "
            "the same trains as a substitute.",
        ),
        evidence={
            "auth": "observed 2026-11-29: kyfw.12306.cn/otn/regist/init form fields",
            "cn_phone": "observed 2026-11-29: country-code select = "
            "+86/+852/+853/+886 only",
            "passport_verify": "official: china-railway.com.cn 2023-11-30 (online "
            "check since 2023-11-28: auto, passport-photo review, or station counter)",
        },
    ),
    _app(
        id="amap",
        name=("AMap（高德地图）", "AMap (Gaode Maps)"),
        core=True,
        uses=("transport",),
        auth="optional",
        verify=("sms_code",),
        english="full",
        ios="https://apps.apple.com/cn/app/amap-global/id461703208",
        ios_cn_store=True,
        web="https://www.amap.com/",
        signup_url="https://www.amap.com/",
        steps=(
            (
                "安装 AMap（海外商店名 AMap Global，与大陆高德地图是同一个 App）",
                "地图、路线、公交查询可不登录直接用；打车用手机号登录（本国号码即可）",
                "设置 → 语言 → English",
                "回到本页标记状态",
            ),
            (
                "Install AMap (listed as AMap Global abroad; same app as the "
                "mainland version)",
                "Maps, routes and transit work without signing in; taxi needs a "
                "phone sign-in (your home number works)",
                "Settings → Language → English",
                "Back here update the status",
            ),
        ),
        note=(
            "英文版 2025-01 上线；支持 65 个国家和地区的手机号一键登录，"
            "无需 +86 号码；打车 2026-07 已上线。",
            "English UI launched Jan 2025; sign in with phone numbers from 65 "
            "countries/regions (no +86 needed); taxi-hailing live since Jul 2026.",
        ),
        evidence={
            "ios": "observed: iTunes lookup id461703208 in cn/us/hk, languages EN+ZH",
            "english": "official: news.cn 2025-01-22 (English version) and 2026-07-10 "
            "(AMap Global taxi-hailing; phone sign-in for 65 countries/regions; "
            "App Store and Google Play)",
        },
    ),
    _app(
        id="alipay",
        name=("Alipay（支付宝）", "Alipay"),
        core=True,
        uses=("pay",),
        auth="phone",
        verify=("sms_code", "passport_verify"),
        english="full",
        ios="https://apps.apple.com/cn/app/alipay-simplify-your-life/id333206289",
        ios_cn_store=True,
        web="https://www.alipay.com/",
        signup_url="https://www.alipay.com/",
        steps=(
            (
                "安装 Alipay，用手机号注册并接收短信验证码",
                "绑定境外银行卡（Visa/Mastercard 等），按提示完成实名",
                "回到本页标记状态",
            ),
            (
                "Install Alipay, sign up with a phone number and the SMS code",
                "Add a foreign card (Visa/Mastercard) and finish identity verification",
                "Back here update the status",
            ),
        ),
        note=(
            "扫码支付与小程序（点餐、打车、买票）的入口；以 App 内实际支持为准。",
            "The gateway to QR payments and mini-programs (food, taxis, tickets); "
            "in-app support varies.",
        ),
        evidence={
            "ios": "observed: iTunes lookup id333206289 in cn/us, languages EN+ZH",
            "phone": "official: alipayplus.com pay-in-the-chinese-mainland (overseas "
            "users pick the International Version after sign-up; international "
            "cards supported)",
        },
    ),
    _app(
        id="booking",
        name=("Booking.com", "Booking.com"),
        uses=("hotel",),
        auth="email",
        verify=("email_code", "password", "consent"),
        english="full",
        ios="https://apps.apple.com/us/app/booking-com-hotels-travel/id367003839",
        ios_cn_store=False,
        web="https://www.booking.com/",
        signup_url="https://www.booking.com/",
        steps=(
            (
                "打开 Booking.com → 注册",
                "中国大陆网络会先弹出个人信息保护同意页，需本人阅读并勾选",
                "填写邮箱与密码，查收邮件验证码",
                "回到本页标记状态",
            ),
            (
                "Open Booking.com → Create account",
                "On a mainland connection a privacy-consent page comes first; read "
                "and tick it yourself",
                "Enter email and password, then the emailed code",
                "Back here update the status",
            ),
        ),
        note=(
            "大陆 App Store 上的是另一支「Booking.com "
            "缤客」（上海实体）；国际版需海外 Apple ID。",
            "The mainland App Store carries a separate Booking.com app (listed in "
            "Chinese); the international version needs an overseas Apple ID.",
        ),
        evidence={
            "consent": "observed 2026-11-29: pipl_consent page before "
            "account.booking.com",
            "ios_cn_store": "observed: iTunes lookup id367003839 country=cn "
            "resultCount=0; id6476483543 present",
            "email_code": "reported: Booking.com for Business help + user reports "
            "(email, then an emailed verification code); not submitted first-hand",
        },
    ),
    _app(
        id="agoda",
        name=("Agoda", "Agoda"),
        uses=("hotel", "flight"),
        auth="email",
        verify=("email_verify", "password"),
        english="full",
        ios="https://apps.apple.com/cn/app/id440676901",
        ios_cn_store=True,
        web="https://www.agoda.com/",
        signup_url="https://www.agoda.cn/signin?targeturl=/zh-cn/",
        steps=(
            (
                "打开 Agoda 登录/注册（大陆网络会跳转到 agoda.cn）",
                "用邮箱创建账号并设置密码",
                "查收邮件验证码或验证链接",
                "回到本页标记状态",
            ),
            (
                "Open Agoda sign in / create account (mainland connections "
                "redirect to agoda.cn)",
                "Create the account with an email address and a password",
                "Enter the emailed code or open the verification link",
                "Back here update the status",
            ),
        ),
        note=(
            "大陆网页端为 agoda.cn 中文站；App 在大陆与海外商店均可安装。",
            "The mainland site is agoda.cn (Chinese); the app is in both mainland "
            "and overseas stores.",
        ),
        evidence={
            "web": "observed 2026-11-29: agoda.com → agoda.cn (ICP 合字B2-20200051)",
            "ios": "observed: iTunes lookup id440676901 in cn/us",
            "email_verify": "official help page (search snippet 2026-11-30): sign up "
            "with email, click Continue, then open the verification email",
        },
    ),
    _app(
        id="didi",
        name=("DiDi（滴滴出行）", "DiDi"),
        uses=("transport",),
        auth="phone",
        verify=("sms_code",),
        english="full",
        ios="https://apps.apple.com/cn/app/didi-rider/id1362398401",
        ios_cn_store=True,
        web="https://www.didiglobal.com/",
        signup_url="https://www.didiglobal.com/",
        steps=(
            (
                "安装 DiDi（国际版 DiDi Rider 或大陆版 DiDi China）",
                "用手机号注册并接收短信验证码",
                "回到本页标记状态",
            ),
            (
                "Install DiDi (DiDi Rider international, or DiDi China)",
                "Sign up with a phone number and the SMS code",
                "Back here update the status",
            ),
        ),
        note=(
            "打车备选；高德打车同样可用。",
            "Taxi alternative; AMap taxi-hailing works too.",
        ),
        evidence={
            "ios": "observed: iTunes lookup id1362398401 / id554499054 in cn/us",
            "phone": "reported (2026 guides x4): international numbers accepted",
        },
    ),
    _app(
        id="meituan",
        name=("美团", "Meituan"),
        uses=("food", "ticket", "transport"),
        auth="phone",
        verify=("image_captcha", "sms_code", "password"),
        english="partial",
        ios="https://apps.apple.com/cn/app/id423084029",
        ios_cn_store=True,
        web="https://www.meituan.com/",
        signup_url="https://passport.meituan.com/account/unitivesignup",
        steps=(
            (
                "打开美团注册页：手机号 + 图形验证码 + 短信动态码 + 密码",
                "验证码只能本人填写；建议使用 +86 手机号",
                "回到本页标记状态",
            ),
            (
                "Open the Meituan sign-up page: phone + image CAPTCHA + SMS code + "
                "password",
                "CAPTCHA and SMS code must be entered by you; a +86 number is "
                "recommended",
                "Back here update the status",
            ),
        ),
        note=(
            "注册页为中文；门票与本地生活也可在支付宝/微信小程序里使用。",
            "The sign-up page is Chinese; tickets and local services are also "
            "reachable inside Alipay/WeChat mini-programs.",
        ),
        evidence={
            "auth": "observed 2026-11-29: unitivesignup form = mobile, captcha "
            "image, verifycode, password, hidden fingerprint",
            "english": "reported: App Store listing declares EN localization; "
            "coverage not verified (2026 guide: almost entirely Chinese)",
            "phone": "reported (2026 guide): international numbers work; no Chinese "
            "ID needed for food delivery",
        },
    ),
    _app(
        id="fliggy",
        name=("飞猪", "Fliggy"),
        uses=("flight", "hotel", "ticket"),
        auth="taobao",
        verify=("sms_code",),
        english="partial",
        ios="https://apps.apple.com/cn/app/id453691481",
        ios_cn_store=True,
        web="https://www.fliggy.com/",
        signup_url="https://www.fliggy.com/",
        steps=(
            (
                "打开飞猪，用淘宝/支付宝账号或手机号登录",
                "按页面提示完成短信验证",
                "回到本页标记状态",
            ),
            (
                "Open Fliggy and sign in with a Taobao/Alipay account or a phone "
                "number",
                "Complete the SMS verification as prompted",
                "Back here update the status",
            ),
        ),
        note=(
            "面向国内用户；国际版 Trip.com 功能等价且全英文。",
            "Aimed at domestic users; Trip.com is the English-language equivalent.",
        ),
        evidence={
            "ios": "observed: iTunes lookup id453691481 in cn/us, languages EN+ZH "
            "declared",
            "auth": "reported, not verified first-hand",
        },
    ),
)

APPS_BY_ID: dict[str, dict[str, Any]] = {app["id"]: app for app in APPS}

AUTOMATION_REASON = (
    "各平台注册都带验证码/短信码/本人同意，只能由用户在官方页面完成；"
    "本功能负责校验资料、直达注册页并记录结果，不代为提交注册。",
    "Every platform requires CAPTCHA, SMS/email codes or personal consent that only "
    "the traveller can complete on the official site; this feature validates the "
    "profile, opens the official sign-up page and records the result.",
)

# 来华上网 / 手机号提示：按出行人手机号归属选一种，文案随目录下发（H5 不落中文）。
# 依据：12306 注册页区号下拉只有 +86/+852/+853/+886（2026-11-29 实测）；旅行 eSIM
# 只有流量，且须出发前装好（苹果官方：在中国大陆境内装不了非大陆运营商的 eSIM）。
_ROAMING_LINES: tuple[tuple[str, str], ...] = (
    (
        "短途：出发前装好中国数据 eSIM（只有流量），保留本国 SIM 收短信验证码。",
        "Short trip: install a China data eSIM before you fly (data only) and keep "
        "your home SIM for SMS codes.",
    ),
    (
        "火车票直接在 Trip.com 买，不需要 12306 账号。",
        "Buy train tickets on Trip.com - no 12306 account needed.",
    ),
    (
        "要用 12306 或美团：凭护照在机场办一张 +86 实体卡，或用香港号码（+852）。",
        "For 12306 or Meituan: buy a +86 SIM at the airport with your passport, or "
        "use a Hong Kong (+852) number.",
    ),
)

CONNECTIVITY: dict[str, dict[str, Any]] = {
    "ok": {
        "title": (
            "你的号码属于中国大陆或港澳台，可以直接注册 12306，不用另办手机卡。",
            "Your number is from mainland China, HK, Macao or Taiwan, so 12306 "
            "sign-up is open to you - no extra SIM needed.",
        ),
        "lines": (),
    },
    "other": {
        "title": (
            "你的号码注册不了 12306（只收 +86 / +852 / +853 / +886）。",
            "Your number cannot sign up for 12306 (it only takes "
            "+86 / +852 / +853 / +886).",
        ),
        "lines": _ROAMING_LINES,
    },
    "none": {
        "title": (
            "还没有填手机号：除非是 +86 等四地号码，否则注册不了 12306。",
            "No phone number yet: unless it is a +86 / +852 / +853 / +886 number, "
            "12306 sign-up will not work.",
        ),
        "lines": _ROAMING_LINES,
    },
}


def connectivity_key(phone_masked: str | None) -> str:
    """与前端 arConnectivityKey 同口径：未填=none；四地号码=ok；其余=other。"""
    digits = (phone_masked or "").replace(" ", "")
    if not digits:
        return "none"
    return (
        "ok" if digits.lstrip("+").startswith(("86", "852", "853", "886")) else "other"
    )


def connectivity_payload() -> dict[str, Any]:
    return {
        key: {"title": L(*item["title"]), "lines": [L(*line) for line in item["lines"]]}
        for key, item in CONNECTIVITY.items()
    }


def localize_app(app: dict[str, Any]) -> dict[str, Any]:
    """目录条目出参：只发用户需要的事实，``evidence``（取证备注）不出站。"""
    zh_steps, en_steps = app["steps"]
    zh_note, en_note = app["note"]
    return {
        "id": app["id"],
        "name": L(*app["name"]),
        "core": app["core"],
        "uses": [L(*USE_LABELS[u]) for u in app["uses"]],
        "auth": L(*AUTH_LABELS[app["auth"]]),
        "verify": [L(*VERIFY_LABELS[v]) for v in app["verify"]],
        "english": L(*ENGLISH_LABELS[app["english"]]),
        "needs": list(app["needs"]),
        "need_labels": [L(*NEED_LABELS[n]) for n in app["needs"]],
        "ios": app["ios"],
        "ios_cn_store": app["ios_cn_store"],
        "web": app["web"],
        "signup_url": app["signup_url"],
        "steps": list(L(zh_steps, en_steps)),
        "note": L(zh_note, en_note),
    }


def catalog_payload() -> dict[str, Any]:
    return {
        "apps": [localize_app(app) for app in APPS],
        "statuses": list(STATUSES),
        "automation": {"supported": False, "reason": L(*AUTOMATION_REASON)},
        "connectivity": connectivity_payload(),
    }


def missing_requirements(
    record: dict, phone_plain: str | None, app: dict[str, Any]
) -> list[str]:
    """按目录 ``needs`` 核对出行人资料；返回缺口码（空=就绪）。"""
    missing: list[str] = []
    for need in app["needs"]:
        if need == "cn_phone":
            # 与前端 arMissing 同口径：带不带「+」都认（12306 注册页区号下拉实测四选一）
            digits = (phone_plain or "").replace(" ", "").lstrip("+")
            if not digits.startswith(("86", "852", "853", "886")):
                missing.append(need)
        elif need == "passport":
            if record.get("doc_type") not in ("passport", "foreign_perm_id"):
                missing.append(need)
    return missing


def registration_kit(
    record: dict, app: dict[str, Any], entry: dict[str, Any]
) -> dict[str, Any]:
    """注册包：官方注册页 + 可粘贴的资料 + 步骤；绝不含证件/手机明文。"""
    out = localize_app(app)
    out.update(
        {
            "status": entry["status"],
            "status_at": entry.get("at", ""),
            "copy": {
                "email": record.get("email") or "",
                "name": record.get("full_name_en") or "",
            },
        }
    )
    return out
