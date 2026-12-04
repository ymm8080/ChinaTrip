"""对话路由 mixin（切片 2）——message/_ingest_links/_apply_conversation 从
legacy 迁入，行为零变化；PlanningAgent 继承承载。

legacy ``app/services/agent/plan.py`` 的 ``PlanningAgent`` 顶部 import 本模块
并声明 ``ConversationMixin`` 基类：三方法经继承原位可用，旧引用路径
（``PlanningAgent.message`` / 子类覆盖 / ``super()`` 链）不变。

import 面：顶层只 import 非 agent 层模块（itinerary / lang_ctx / llm /
llm.base / trip_orchestrator.nlu / trip_orchestrator.session / web_reader，
与 session 前置片同向，不反向依赖 legacy）。仍被 legacy 其它代码共用的名字
（``HISTORY_WINDOW`` / ``LLM_ATTEMPTS`` / ``MAX_LINK_SITES`` / ``logger`` /
``_same_site`` / ``_requested_day_count`` / ``_expansion_move_diffs`` /
``try_fast_wish``）在方法体内 lazy import——调用时 agent.plan 已加载完成，
取到的是同一个对象，行为零变化。
"""

from __future__ import annotations

from app.services.itinerary import ChangeSummary, DiffOp, annotate_legs
from app.services.lang_ctx import L
from app.services.llm import LLMError, LLMQuotaError
from app.services.llm.base import ChatMessage, parse_json_content
from app.services.trip_orchestrator.nlu import _bare_preference_statement
from app.services.trip_orchestrator.session import PlanSession
from app.services.web_reader import LinkDigest, find_urls, format_digest_block


def _unplaced_wish_note(diag: dict) -> str:
    """快路径已解析出专名、但排不下/城市不符（LLM 道又失败）时的确定性
    附言（2026-12-03「ADD 慕田峪长城」案）——把原因与可操作建议照实说，
    不再只丢一句「请再发一次」。"""
    info = (diag or {}).get("unplaced") or {}
    name = str(info.get("name") or "").strip()
    if not name:
        return ""
    city = str(info.get("city") or "").strip()
    if info.get("off_trip"):
        return L(
            f"另外，「{name}」在{city}，不在本趟行程的城市里——"
            "要加它需要先调整行程城市。",
            f"Also, {name} is in {city}, which is not one of this trip's "
            "cities — the trip cities would need to change first.",
        )
    minutes = info.get("duration_min")
    hours_zh = ""
    hours_en = ""
    if isinstance(minutes, (int, float)) and minutes > 0:
        hours = minutes / 60.0
        text_h = f"{hours:g}"
        hours_zh = f"建议停留约 {text_h} 小时，"
        hours_en = f"it needs about {text_h}h and "

    # R88d：诊断里带了快路径算好的选项时，给具体答案而不是方向。
    # 没带（旧调用方/既有测试）时保持原措辞，附言仍是纯确定性文本。
    opts = info.get("options") or {}
    if opts:
        eff = opts.get("effective_hours")
        day = opts.get("least_day")
        weak = [str(n) for n in (opts.get("weak") or []) if str(n).strip()]
        if day:
            where_zh = f"{city}第 {day} 天" if city else f"第 {day} 天"
            where_en = f"day {day} in {city}" if city else f"day {day}"
        else:
            where_zh = f"{city}的天数" if city else "现有天数"
            where_en = f"the {city} days" if city else "the current days"

        zh = f"另外，「{name}」这趟暂时排不下："
        en = f"Also, {name} doesn't fit this trip yet: "
        if isinstance(eff, (int, float)) and eff > 0:
            zh += f"游览加往返接驳按约 {eff:g} 小时算，实际是一整天；"
            en += (
                f"visiting plus round-trip access takes about {eff:g}h "
                "— effectively a whole day; "
            )
        else:
            zh += hours_zh
            en += hours_en
        if day is not None:
            visits = opts.get("least_visits", 0)
            load = opts.get("least_hours", 0.0)
            zh += f"{where_zh}最空（现有 {visits} 个景点、约 {load:g} 小时）；"
            en += f"{where_en} is the emptiest ({visits} sights, about {load:g}h); "
        if opts.get("add_day_fits"):
            zh += "加一天装得下，"
            en += "adding one day would fit, "
        else:
            zh += "即使加一天也偏紧，"
            en += "even adding a day would be tight, "
        if weak:
            names_zh = '、'.join(weak[:2])
            names_en = ', '.join(weak[:2])
            if opts.get("swap_helps", True):
                zh += f"或说「换掉 {names_zh}」腾位；"
                en += f"or say \"swap out {names_en}\" to free the day; "
            else:
                # 撤掉最弱两张仍腾不出整天——别给空头支票
                zh += f"光撤 {names_zh} 还不够，加一天更稳；"
                en += (
                    f"swapping out {names_en} alone won't be enough — "
                    "adding a day is safer; "
                )
        zh += "也可以指定哪天去。"
        en += "or tell me which day to use."
        return L(zh, en)
    where_zh = f"{city}的天数" if city else "现有天数"
    where_en = f"the {city} days" if city else "the current days"
    return L(
        f"另外，「{name}」这趟暂时排不下：{hours_zh}{where_zh}已经排满——"
        "可以指定哪天去、加一天，或说换掉哪个景点。",
        f"Also, {name} doesn't fit this trip yet: {hours_en}{where_en} are "
        "full — tell me which day to put it on, add a day, or swap "
        "something out.",
    )


class ConversationMixin:
    async def message(
        self, session: PlanSession, text: str
    ) -> tuple[PlanSession, str, ChangeSummary | None]:
        # Deep-copy: the caller's stored session must never see partial
        # mutations (v0 flips state to "planning" before a plan exists —
        # an exception there used to poison the session for good).
        session = session.model_copy(deep=True)
        session.history.append(ChatMessage(role="user", content=text))
        handled = await self._ingest_links(session, text)
        if session.state == "site_confirm" and not handled:
            return await self._answer_site_confirm(session, text)
        if session.state == "resto_confirm" and not handled:
            return await self._answer_resto_confirm(session, text)
        if handled:
            # Link processing ended the turn: either the mandatory/optional
            # question was born from this very message, or a single-site
            # link already rode the pipeline as a must-visit.
            return session, session.history[-1].content, None
        if session.pending_wish_cities:
            answered = await self._answer_wish_city(session, text)
            if answered is not None:
                return answered
        if session.state == "clarify":
            return await self._answer_clarification(session, text)
        return await self._apply_conversation(session, text)

    async def _ingest_links(self, session: PlanSession, text: str) -> bool:
        """§6.5 stage 1: fetch pasted links and park the quarantined digest
        in history, so the model can quote it on this and later turns.
        Returns True when this turn asked the site mandatory/optional round."""
        # legacy 共享名：顶层反向 import agent.plan 会循环——运行时取同一对象
        from app.services.agent.plan import MAX_LINK_SITES, _same_site, logger

        if self._link_reader is None:
            return False
        urls = find_urls(text)
        if not urls:
            return False
        # 新链接进来先撤旧提示：成功读到时不能让上一轮的「请粘贴」残留。
        session.clarify_override = []
        digests: list[LinkDigest] = []
        for url in urls:
            try:
                digests.append(await self._link_reader.read(url))
            except Exception:
                logger.warning("plan: link read failed for %s", url, exc_info=True)
                digests.append(LinkDigest(url=url, error="读取异常"))
        block = format_digest_block(digests)
        if not block:
            return False
        session.history.append(ChatMessage(role="system", content=block))
        if session.state in ("site_confirm", "resto_confirm"):
            return False
        sites: list[tuple[str, str, str]] = []
        for digest in digests:
            if digest.ok:
                sites.extend(await self._extract_sites(digest, session.lang))
        deduped: list[tuple[str, str, str]] = []
        for name, kind, city in sites:
            if not any(_same_site(name, kept[0]) for kept in deduped):
                deduped.append((name, kind, city))
        sites = deduped[:MAX_LINK_SITES]
        if not sites and any(d.ok for d in digests):
            logger.info(
                "plan: link digests ok but 0 sites extracted for %s",
                [d.url for d in digests if d.ok],
            )
        url = next((d.url for d in digests if d.ok), "")
        if len(sites) == 1:
            # The whole link is about exactly one place: that IS the
            # must-have (product rule 2026-10-19) — no round needed.
            self._absorb_days_cities(session, text)
            name, kind, city = sites[0]
            await self._finish_link_sites(
                session, [name], [], url, kinds={name: kind}, cities={name: city}
            )
            return True
        if len(sites) < 2:
            if (
                not sites
                and session.plan is None
                and session.state not in ("site_confirm", "resto_confirm")
                and any(d.error for d in digests)
            ):
                # 2026-11-23 用户拍板：读不到链接就明确回复并请用户粘贴
                # 内容，绝不能装作读完再问城市/天数。Trip.com 的 AI 行程
                # 页只渲染产品壳（startChat 对非创建者会话回
                # NOT_YOUR_CHAT），营销壳页也在这里一并拦截。
                share_shell = next(
                    (d for d in digests if d.reason == "share_shell"), None
                )
                if share_shell is not None:
                    reply = L(
                        "这个 Trip.com 行程链接我这边读不到行程内容：打开只看到"
                        "产品介绍页，拿不到你那条 AI 行程。请把行程内容直接粘贴"
                        "过来（在 Trip.com 行程页全选复制即可），我按文字给你排。",
                        "I can't read the itinerary behind this Trip.com link: "
                        "the page only renders the product intro, not your AI "
                        "trip. Paste the itinerary text here (select-all and "
                        "copy from the Trip.com plan page) and I'll build the "
                        "plan from it.",
                    )
                else:
                    reasons = "；".join(
                        dict.fromkeys(str(d.error) for d in digests if d.error)
                    )
                    reply = L(
                        f"这个链接我没读到内容（{reasons}）。"
                        "请把链接里的行程/攻略文字直接粘贴过来，我按文字给你排。",
                        "I couldn't read this link (it may be private, broken, "
                        "or a page that doesn't expose its text). Paste the "
                        "itinerary/guide text from it here and I'll plan from "
                        "that.",
                    )
                session.state = "clarify"
                session.clarify_override = [reply]
                session.history.append(ChatMessage(role="assistant", content=reply))
                logger.info(
                    "plan: unreadable link answered with paste request: %s",
                    [d.url for d in digests],
                )
                return True
            return False
        session.pending_sites = [name for name, _, _ in sites]
        session.site_kinds.update({name: kind for name, kind, _ in sites})
        session.site_cities.update({name: city for name, _, city in sites if city})
        session.pending_link_url = url
        session.pending_sites_source = "link"
        session.state = "site_confirm"
        question = self._site_confirm_question(session)
        session.history.append(ChatMessage(role="assistant", content=question))
        return True

    async def _apply_conversation(
        self, session: PlanSession, text: str
    ) -> tuple[PlanSession, str, ChangeSummary | None]:
        # legacy 共享名：顶层反向 import agent.plan 会循环——运行时取同一对象
        from app.services.agent.plan import (
            HISTORY_WINDOW,
            LLM_ATTEMPTS,
            _expansion_move_diffs,
            _requested_day_count,
            logger,
        )
        from app.services.agent.wish_fast import mark_fast_turn, try_fast_wish

        # 一句话加心愿（2026-11-13 用户拍板）：单点专名心愿走确定性落位
        # （查库→归簇择日→插位→按优先级/距离让位），不再 LLM + CP 全量重解。
        wish_diag: dict = {}
        fast = await try_fast_wish(self, session, text, diag=wish_diag)
        if fast is not None:
            return fast
        assert session.plan is not None
        if self._type_ask_hit(session, text):
            # 同档同类让位问答（2026-11-03 拍板「三个5A博物馆可以问用户」
            # +「喜欢某个类型则可以有很多」）：偏好答复并入 preferences 并
            # 自动重排——偏好优先于默认封顶，两通道（选点/回填）同步豁免
            prev = (session.preferences or "").strip()
            session.preferences = f"{prev} {text.strip()}".strip()
            session.pending_type_ask = []
            session = await self._generate_v0(
                session,
                extra_assumptions=[
                    L(
                        "已按偏好解除同类默认封顶重排：" + text.strip(),
                        "Re-planned with your preference (same-type default "
                        "cap lifted): " + text.strip(),
                    )
                ],
            )
            reply = (
                session.history[-1].content
                if session.history
                else L("已按偏好重排。", "Re-planned with your preference.")
            )
            return session, reply, None
        if session.plan is not None and _bare_preference_statement(text):
            # R8b（2026-11-18 用户拍板「裸偏好也触发全量引擎重排」）：纯
            # 品类偏好语句并入 preferences（留存——此前 diff 道会蒸发）
            # 并全量重排——_generate_v0 的 R8 钩子自动换模型引擎，用户
            # 钉卡按 C-04 全保位（日+时刻钉死，NEVER_RELAX）；点名/心愿/
            # 结构变更语句照旧原道。
            prev = (session.preferences or "").strip()
            session.preferences = f"{prev} {text.strip()}".strip()
            session = await self._generate_v0(
                session,
                extra_assumptions=[
                    L(
                        "已按你的偏好重排：" + text.strip() + "（同类可多个景点）",
                        "Re-planned with your preference: "
                        + text.strip()
                        + " (several same-type sights possible)",
                    )
                ],
            )
            reply = (
                session.history[-1].content
                if session.history
                else L("已按偏好重排。", "Re-planned with your preference.")
            )
            return session, reply, None
        messages = [
            ChatMessage(role="system", content=self._edit_system_prompt(session)),
            *session.history[-HISTORY_WINDOW:],
        ]
        result = None
        data = None
        reply = ""
        diffs: list[DiffOp] = []
        last_llm_error: LLMError | None = None
        for _ in range(LLM_ATTEMPTS):
            try:
                result = await self._llm.chat(messages, temperature=0.2)
            except LLMError as exc:
                last_llm_error = exc
                logger.warning(
                    "plan: edit llm call failed (%s: %s), retrying",
                    type(exc).__name__,
                    exc,
                )
                if isinstance(exc, LLMQuotaError):
                    # 配额死（2026-12-03）：窗口内再试一次同样 429，直接出
                    # 诚实回复，省一整轮无效调用。
                    break
                continue
            try:
                data = parse_json_content(result.content)
                # 2026-11-17 用户二拍：信息不全时 LLM 直接在 reply 里问用户
                # （先查底库、猜测需确认——约束在系统提示词里，不在这里硬剥）。
                reply = str(data.get("reply") or "")
                diffs = self._coerce_diffs(data.get("diffs"), plan=session.plan)
                wishes = self._coerce_wishes(data.get("wishes"))
                if diffs or reply or wishes:
                    reply = reply or L("已处理你的消息。", "Your message is handled.")
                    break
                # Degenerate draw (empty reply AND no diffs): glm flash
                # sometimes answers a clear add request this way — accept
                # it and the turn becomes a silent no-op. Resample like
                # any other bad output.
                logger.warning("plan: edit degenerate draw, resampling")
                continue
            except (ValueError, TypeError) as exc:
                # Same loop shape as v0: an unparseable draw is resampled,
                # not punted back to the user on the first bad output.
                logger.warning(
                    "plan: edit structured output failed (%s: %s), retrying",
                    type(exc).__name__,
                    exc,
                )
                continue
        if data is None:
            if result is None:
                if isinstance(last_llm_error, LLMQuotaError):
                    # 配额死 ≠ 暂时无响应：窗口内重试无效，照实说恢复时间
                    # （2026-11-11 事故：泛化「请再发一次」把用户卡到死循环）。
                    recover = last_llm_error.recover_at
                    if recover:
                        reply = L(
                            f"模型额度已用尽（服务商预计 {recover} 恢复），"
                            "这轮没有改动行程，恢复后再发一次即可。",
                            "The model quota is exhausted (the provider says it"
                            f" recovers at {recover}); the itinerary is unchanged"
                            " — send your request again after that time.",
                        )
                    else:
                        reply = L(
                            "模型额度已用尽，这轮没有改动行程，请稍后再试。",
                            "The model quota is exhausted; the itinerary is"
                            " unchanged — please try again later.",
                        )
                else:
                    # All attempts stalled (glm flash ReadTimeout in prod logs):
                    # keep the conversation alive in-band instead of a 502 dead end.
                    reply = L(
                        "模型暂时无响应，这轮没有改动行程，请再发一次。",
                        "The model isn't responding right now; the itinerary is "
                        "unchanged — please send again.",
                    )
            else:
                reply = L(
                    "刚才模型回复没能解析，已自动重试仍未成功，请再发一次。",
                    "The model's last reply couldn't be parsed and the retry "
                    "failed too — please send again.",
                )
            note = _unplaced_wish_note(wish_diag)
            if note:
                reply = f"{reply} {note}"
            session.history.append(ChatMessage(role="assistant", content=reply))
            # 盘面零变化：端点跳过 refresh_legs/备选池扫描，失败回复立回
            # （2026-12-03 案：配额死回合被实测腿+备选装配拖到 93s）。
            mark_fast_turn(session)
            return session, reply, None
        if not diffs:
            # 改总天数（2026-11-17「I WANT TWO DAYS TRIP」案）：纯天数诉求
            # 也走 apply 通道——LLM 没给 diff 时由 fallback split 兜底重分，
            # 不再走「只回话不动行程」的早退分支。
            current_days = len(session.plan.days)
            day_target = _requested_day_count(text, current_days)
            if day_target == current_days:
                day_target = None  # 明确说了与当前相同的天数：无变化
            if day_target is not None and day_target > current_days:
                diffs = _expansion_move_diffs(session.plan, day_target)
        else:
            # LLM 给了 diff：检查它是否真的把卡挪到了新天——只扩天数不挪卡
            # 会交付一个空天。没有指向新天的 move/add 时补 fallback split。
            current_days = len(session.plan.days)
            day_target = _requested_day_count(text, current_days)
            if day_target == current_days:
                day_target = None
            if (
                day_target is not None
                and day_target > current_days
                and not any(
                    (op.op == "move" and (op.new_day or 0) > current_days)
                    or (
                        op.op == "add"
                        and op.item is not None
                        and op.item.day > current_days
                    )
                    for op in diffs
                )
            ):
                diffs = [*diffs, *_expansion_move_diffs(session.plan, day_target)]
        if not diffs and day_target is None:
            reply = reply or L("已处理你的消息。", "Your message is handled.")
            sync_notes, unresolved = await self.sync_wishes_to_trip_items(
                session,
                wishes,
                user_texts=self._user_corpus(session),
            )
            extras = list(sync_notes)
            note = await self._ensure_wishlist_coverage(session)
            if note:
                extras.append(note)
            pending_note = self._finalize_wish_cities(session, unresolved)
            if pending_note:
                extras.append(pending_note)
            if extras:
                reply = L(
                    f"{reply}（{'；'.join(extras)}）",
                    f"{reply} ({'; '.join(extras)})",
                )
            if session.plan is not None:
                # re-annotate/re-measure so stale leg values never linger
                annotate_legs(session.plan)
                await self._enrich_parallel(session.plan)
            session.history.append(ChatMessage(role="assistant", content=reply))
            return session, reply, None

        new_plan, summary, notes = await self._apply_with_repair(
            session, diffs, text, target_days=day_target
        )
        session.plan = new_plan
        session.state = "ready"
        if day_target is not None:
            # 行程天数落定后回写会话（后续补排/重解都按新天数窗口走）
            session.days = len(new_plan.days)
        sync_notes, unresolved = await self.sync_wishes_to_trip_items(
            session, wishes, user_texts=self._user_corpus(session)
        )
        notes.extend(sync_notes)
        coverage_note = await self._ensure_wishlist_coverage(session)
        if coverage_note:
            notes.append(coverage_note)
        pending_note = self._finalize_wish_cities(session, unresolved)
        if pending_note:
            notes.append(pending_note)
        if notes:
            reply = L(
                f"{reply}（{'；'.join(notes)}）",
                f"{reply} ({'; '.join(notes)})",
            )
        session.history.append(ChatMessage(role="assistant", content=reply))
        return session, reply, summary
