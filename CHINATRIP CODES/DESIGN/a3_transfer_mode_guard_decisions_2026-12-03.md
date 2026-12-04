# A-3 transfers/mode 守卫口径决策表（2026-12-03）

依据：`63ed61b4`（2026-11-30 手动改乘守卫）+ `app/api/plan.py:_heal_intercity_evening_stubs`
（GET 读闸 R56d/R57）+ `app/services/agent/plan.py:_apply_transfer_schedule`（回填尾）。
逐条读实现核对，非推测。对抗测试：`tests/test_a3_mode_guard_adversarial.py`（8 测全绿）。

## 逐条决策表（✅ 已核对 / ⚠️ 描述需更正 / ❓ 待拍板）

| # | 场景 | 你的描述 | 核对后的现行行为 | 结论 |
|---|---|---|---|---|
| 1 | 手动改乘，政策窗 12:00–21:00 无班 | 回退全天最早班，不阻塞 | `pick_best_flight/train` 窗内无班返回 None → 调用方二次调用不带 preferred_window → 全天最早班（flight MU1001 09:00 / train 按城市对最早）。两次调用都 None 才 `no_flight_found` | ✅ 一致。「显式操作永不拦」成立：只有 09:00 一班也照改 |
| 2 | 新班次到达早于当日钉住景点 | 自动改选最早上午班 | **方向写反了**：判据是 `pin.start_time < 新到达 end_time`（钉住开始**早于**到达=被压住）才冲突；改选上午班窗 `08:00–12:00`。到达**早于**钉住（pin 21:00 / 到达 20:00）是不冲突，保留午后窗 | ⚠️ 更正：是「到达**压住**钉住开始」，不是「到达早于钉住」 |
| 2b | 回退上午班仍有班在 08:00 之前 | （未列） | 回退窗底 08:00：如成都→重庆真实早班 G8501 07:30 被窗底排除 → `alt=None` → 照午后窗选并披露「未能避开」。高铁早班常早于 08:00 | ❓ **待拍板**：是否把回退窗底放宽到 06:00 以捞回 07:30 早班？现状偏保守（宁披露不硬掰） |
| 3 | 上午班仍与钉住冲突 | 照用户选的排 + 披露 | `alt` 为 None 或仍压住钉住 → 保留午后窗选择，`guard_note` =「与当日钉住景点冲突，未能避开——请手动调整时间」；钉住卡原样不动 | ✅ 一致。披露文案明确指向「请手动调整时间」，够清楚 |
| 4 | 改乘后又触发自动重排，钉住守卫防漂移 | 用户权威保持多久？换局重开还算数吗？ | **两层**：①手动改乘走 `_apply_transfer_schedule(..., user_edit=True)`，`_reconcile_transfer_days` 不驱逐用户卡（铁律 19）；②GET 读闸 `_heal_intercity_evening_stubs` 只认 `flight_no=MU1001 and 09:00` 旧桩 + 去程非出发城，显式改出的 MU1002 不命中 → 不回头。反复改乘+读闸各 2 轮幂等（测试覆盖） | ✅ 保持到**换局重开**：权威存在 session.plan 快照里，新会话重新生成盘不受约束。这是合理边界（每局独立），无需改 |
| 5 | train↔flight 切换，价格/时长重算走距离闸 | 600km 阈值口径沿用最旧拍板，要不要复核？ | 600km 闸在 `app/api/plan.py:373` 注释（>600km 航班、≤600km 火车）用于**方式推荐**，不是切换时的硬约束；`switch_transfer_mode` 按用户显式 mode 直接查班，不拦跨闸切换（如 上海→杭州 200km 也允许改 flight） | ✅ 显式切换不走距离闸（用户权威 > 推荐口径），600km 仅影响缺省推荐。无需复核改动 |

## 拍板结论（我按零阻塞原则定的，可推翻）

1. **① 显式永不拦**：保持。用户手动选择优先于时间政策，窗空回退最早班。
2. **② 方向更正**：把「到达早于钉住」改为「到达压住钉住开始」，测试与文档已按此锁定。
3. **③ 披露文案**：保持现状（明确提示手动调整）。
4. **④ 权威范围**：保持「本局 session 内」，换局重开不继承——每局独立的语义合理。
5. **⑤ 600km 闸**：保持，仅作缺省推荐，显式切换不拦截。
6. **②b 唯一待拍板**：回退窗底 08:00 → 是否放宽到 06:00。当前锁定保守口径（披露不硬掰），
   若要改，需评估 G8501 07:30 这类早班捞回后是否反而挤掉当日景点序列——建议下一轮单独做。

## 对抗测试覆盖（tests/test_a3_mode_guard_adversarial.py）

- `test_policy_window_empty_falls_back_to_earliest_without_raising` — ①窗空回退
- `test_drift_chain_no_pin_conflict_idempotent` — ④无冲突漂移链（改乘→读闸→改乘→读闸）
- `test_drift_chain_pin_conflict_stays_morning` — ④冲突漂移链始终早班
- `test_explicit_evening_choice_not_overturned_by_read_gate` — ④显式 17:00 不被读闸翻回
- `test_morning_still_conflicting_discloses_and_keeps_evening` — ③披露
- `test_pin_at_exact_arrival_is_conflict` — ②边界：钉住开始==到达不算冲突
- `test_flight_to_train_and_back_both_keep_guard` — ⑤两向切换+守卫
- `test_train_mode_conflict_discloses_when_real_morning_before_window_floor` — ②b 窗底缺口锁定
