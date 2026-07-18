export const meta = {
  name: 'crypto-options-logic-audit',
  description: 'BTC inverse short-vol 交易系统的对抗式逻辑审计：维度化深审 → 多视角对抗验证 → 综合',
  phases: [
    { title: '维度深审', detail: '8 个子系统各派一个 finder 猎取新逻辑漏洞' },
    { title: '对抗验证', detail: '每条 finding 用 3 个不同视角的怀疑者核验' },
    { title: '综合', detail: '去重、按严重度排序、产出报告' },
  ],
}

const REPO = '/home/linus/Documents/crypto_options_trader'

const CONTEXT = [
  '你在审计一个 BTC inverse synthetic short-vol 量化交易系统（Deribit 反向期权 + 币本位永续）。',
  '仓库：' + REPO + '（可直接 Read/Grep/Glob）。Python 3.13，依赖在 .venv。',
  '',
  '== 经济模型（已确认正确，不要当 bug 报告）==',
  '- Deribit BTC inverse option，现金结算，1 张≈1 BTC 名义，payoff 以 BTC 计：',
  '  Call payoff(BTC)=max(S-K,0)/S；Put payoff(BTC)=max(K-S,0)/S',
  '- inverse perp（BTC-PERPETUAL，contract_size=10 USD）：',
  '  多头 PnL(BTC)=N*10*(1/P0-1/P1)；BTC 敞口=N*10/spot；张数=btc*spot/10',
  '- Deribit 交割时刻=到期日 08:00 UTC；交割价=07:30–08:00 UTC 指数 TWAP',
  '- daily/weekly 决策时刻默认 09:00 UTC（交割之后）',
  '- 下单用 contracts 参数合法（不是 bug）；perp inverse size 以 USD/base 计（不是读小 10×）',
  '',
  '== 已知缺陷清单（A1-A13 + B1/B2）——不要重复报告；A1-A9/B1/B2 已修复，A6/A10-A13 已知低优先未修 ==',
  '- A1(已修) lots.py + wheel.py _settle_expired_legs：rally 后备兑 Call ITM 结算留幽灵 lot → 裸卖 Call',
  '- A2(已修) step3 _force_reduce_margin：强平备兑 Call 不释放 lot allocation',
  '- A3(已修) step3 _manage_tail：被拒 SELL_TAIL/BUY_TAIL 不回滚 → 幽灵权利金/状态分裂',
  '- A4(已修) step3 缺当日快照回退旧快照不重打 timestamp（已加 _restamp_snapshot）',
  '- A5(已修) executor Phase B 成交回报缺 filled_amount 被当全部成交（已 fail-closed）',
  '- A6(未修,低) executor 发送分数张期权数量',
  '- A7(已修) margin reduce_mm_pct_for/emergency_reduce_limit 从不调用（已接线 _force_reduce_margin）',
  '- A8(已修) rest.py 无 result 的 200 返回 None → TypeError',
  '- A9(已修) step3 cursor/summary 在 rollback 前冻结（已前置审批+回滚）',
  '- A10(未修,低) perp market 单 + 读超时误报 partial',
  '- A11(未修,低) run_trade 空 order_id 复合键去重撞键',
  '- A12(未修,低) rest 时钟阈值 60s == Deribit 拒绝窗口',
  '- A13(未修,低) step1_data pickle.load RCE',
  '- B1(已修) margin __post_init__ volatile 哨兵分支与 margin_config_from_dict 默认 min(ceiling,0.05) 冲突 → 静默抬门控',
  '- B2(已修) run_trade _execute_live_target 在 perp_risk_increasing 时先开 Perp 后跑期权 rebalance（已改为一律先期权后 Perp）',
  '',
  '== 本轮新增重点：P0-5 MVP committed strategy state（最新代码，最需要质疑）==',
  '- execution/strategy_state.py：reconcile_strategy_to_actual / apply_fills_to_premium / _fill_vwap_by_instrument / strategy_to_dict·from_dict / lot·short_leg·wings·premium 序列化往返',
  '- run_trade._resolve_strategy_target：有 strategy→单日 propose（禁 mark 重放）；无→冷启动 mark-replay；仅 status=confirmed 且对账成功才 commit；--plan 不 commit',
  '- execution/live_state.py：strategy + strategy_committed_at，version=2',
  '- 已知遗留（handoff §0.10 明确不做，不报为 bug）：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot',
  '',
  '== 你的任务（重点）==',
  '1. 优先审查「修复代码」与「P0-5 新代码」本身是否引入新 bug。逐条质疑：',
  '   - execution/strategy_state.py::reconcile_strategy_to_actual：premium 是否被双计（new_fills 是 delta 还是全量？prev premium 叠加 fills 的语义）；丢弃平仓 short 时是否漏 release_call_cover / 漏改 lot matched；close_lots_when_perp_flat 后仍留在 st.shorts 的备兑 Call 是否变裸空；entry_mark 回退链（vwap→prev→mark）',
  '   - execution/strategy_state.py::apply_fills_to_premium：buy/sell sign、fee 符号、perp fill 被排除是否正确、cashflow>0 credit / <0 force_debit 的对称性',
  '   - execution/strategy_state.py 序列化往返：OptionQuote None 字段、PremiumPool.ledger 深拷贝、SyntheticExposureLot frozenset/tuple、WheelPhase 枚举容错',
  '   - step3_substrat.py: _rollback_rejected_opens / _atomic_tail_decisions / _tail_action_rejected / _restamp_snapshot / _execute_strategy_target 的回滚顺序',
  '   - strategy/lots.py: close_lots_when_perp_flat / reduce_lots_on_itm_call / allocate(FIFO) vs release(LIFO) 配对一致性',
  '   - strategy/wheel.py: _settle_expired_legs 的 Phase1/Phase2 批量结算、call_close 优先 put_takeover、_remove_leg 释放 cover',
  '   - deribit/executor.py: _apply_hedge_dependency_gate / Phase B barrier / hedge_barrier_ok 部分成交判定',
  '2. 猎取全新的逻辑漏洞（状态机、数量守恒、结算幂等、保证金、双边 wing、回测会计、执行依赖、回滚原子性、时区/边界、整数性、符号、除零、NaN 传播等）。',
  '3. 每条 finding 必须：(a) 给出 file:line；(b) 解释代码当前实际行为（trace 真实路径，不要猜）；(c) 给出具体触发场景（输入/状态序列）；(d) 说明经济/安全后果。',
  '',
  '== 红线（不要报）==',
  '- 已在 A1-A13/B1/B2 列表的；handoff §0.10 明确遗留不做的；已确认正确的公式；测试已覆盖且行为正确的设计选择；纯风格问题。',
  '- 「synthetic 回测只是 smoke test」这种已知限制。',
  '- 不要建议大重构；聚焦「逻辑错误」。',
  '',
  '基准：125 测试全过、ruff 干净。所以你发现的任何 bug 都是测试未覆盖的静默不变量缺口——请在 failure_scenario 里说明为什么现有测试抓不到。',
].join('\n')

const FINDINGS_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['findings'],
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['title', 'file', 'line', 'severity', 'summary', 'failure_scenario', 'why_novel', 'why_tests_miss'],
        properties: {
          title: { type: 'string', description: '≤80 字一句话标题' },
          file: { type: 'string', description: '仓库相对路径' },
          line: { type: 'integer' },
          severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          summary: { type: 'string', description: '当前代码实际行为 + 为什么错' },
          failure_scenario: { type: 'string', description: '具体触发：输入/状态序列 → 错误结果（含数值）' },
          why_novel: { type: 'string', description: '为何不属于 A1-A13（一句）' },
          why_tests_miss: { type: 'string', description: '为何 117 测试没抓到' },
        },
      },
    },
  },
}

const VERDICT_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['is_real', 'confidence', 'lens', 'reasoning', 'corrected_severity'],
  properties: {
    is_real: { type: 'boolean', description: 'trace 真实代码后，该 bug 是否真实可触发' },
    confidence: { type: 'number', description: '0-1' },
    lens: { type: 'string', description: '你采用的核验视角' },
    reasoning: { type: 'string', description: 'trace 了哪些行/路径，结论依据' },
    corrected_severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low', 'invalid'] },
  },
}

const DIMENSIONS = [
  {
    key: 'lot-conservation',
    label: 'lot 守恒与备兑 Call 分配',
    prompt: [
      '维度：数量守恒 / SyntheticExposureLot 账本 / 备兑 Call 分配配对。',
      '重点文件：strategy/lots.py（全部）、strategy/wheel.py（_settle_expired_legs 的 Phase1/Phase2、_remove_leg、_open_short、_sell_regular_candidates 的 capacity 约束）、step3_substrat.py（_rollback_rejected_opens 中 release_call_cover 的调用）。',
      '深挖方向：',
      '- allocate_call_cover 用 FIFO，release_call_cover 用 LIFO——多 lot 场景下开/平/部分平后 matched/remaining 是否仍满足 0<=matched<=remaining？给具体数值反例。',
      '- close_lots_when_perp_flat 把所有 lot 强制 closed，若随后 inverse perp 因 spot 回落需要重新表达敞口，lot 已永久 closed 会不会导致后续 Call 无法 allocate cover（误判裸空）或反之虚增 cover？',
      '- reduce_lots_on_itm_call 注释说 matched 已在 _remove_leg release，但 _settle_expired_legs 的 ITM Call 路径是否真的先 _remove_leg 再 reduce？顺序错会 double-count？',
      '- wheel.py put_takeovers 多笔 lot 时 basis_strike 取最后一笔（basis=leg.strike）覆盖前面，多不同行权价 Put 同日到期时 basis 错误。',
      '- _rollback_rejected_opens 对 SELL_TO_OPEN_OPTION 回滚时 release_call_cover 用 abs(quantity_delta)，若同 symbol 多次部分开仓回滚，release 量是否匹配 allocate？',
      '- inverse perp BTC 敞口随 spot 漂移：open_synthetic_btc/call_cover_capacity_btc 用 min(lot_btc, perp_btc)，rally 后 perp_btc 缩小使 capacity 收紧——但 matched_short_call_btc 仍按原 lot 记账，是否存在已 allocate 的 Call 超过当前 perp_btc（即名义 covered 实际裸空）？',
      '要求 trace 真实分支，给出含数值的反例。',
    ].join('\n'),
  },
  {
    key: 'premium-tail-budget',
    label: '溢价池 / tail 预算 / 回滚会计',
    prompt: [
      '维度：PremiumPool 记账、tail 预算约束、回滚的资金对称性。',
      '重点文件：accounting/premium.py、strategy/premium.py（PremiumPool 实现）、step3_substrat.py（_buy_required_tail 的 budget/forced 逻辑、_sell_tail、_manage_tail、_rollback_rejected_opens 的 credit/force_debit 对称性、_execute_strategy_target 的 premium_cursor 顺序）、accounting/ledger.py。',
      '深挖方向：',
      '- _buy_required_tail：forced=True 时越过 budget 上限用 force_debit 买 tail；若 balance 不够走 force_debit 会让 premium balance 变负——后续 should_buy_tail 用 premium_balance<min 判断会怎样？负余额+下一日 credit 是否正确恢复？',
      '- _rollback_rejected_opens：BUY_TAIL 回滚用 st.premium.credit(cost)，但实际买 tail 时若走了 force_debit（balance 不够），credit 回滚只加回 cost 不还原 forced 标记；且 SELL_TAIL 回滚 force_debit(credit)——若该 sell_tail 实际未产生 credit（_sell_tail 里 old_value<=0 分支不 credit），回滚会凭空 force_debit 把余额减成负。trace _sell_tail 的 old_value<=0 分支与回滚的对称性。',
      '- _sell_tail 对 wing 滚动：先 credit old_value 再 del transition.wings[side]，但 _manage_tail 里 wings 来自上一日 refreshed；若 _roll_expiring_wing 卖旧腿后被风控拒绝，_tail_action_rejected 把 wings 恢复成 wings_snapshot——但 _sell_tail 已经 credit 进 premium（mutation 已发生），_rollback_rejected_opens 对 SELL_TAIL 回滚 force_debit——snapshot 恢复 wings 与 premium 回滚是否真的对称？会不会旧腿既被 credit 又保留在 wings 里（双计）？',
      '- premium_cursor：_record_new_premium_events 只追加 pool.ledger[start:]，但回滚的 force_debit/credit 也会追加 pool entry——cursor 偏移是否漏记/重记？',
      '- PremiumSummary.from_ledger 回放所有 PREMIUM_CASHFLOW，sync_pool_from_summary 强制覆盖 pool 余额——若回滚事件顺序与原事件交错，回放余额是否等于真实净额？',
      '- premium_events_from_pool_entries 跳过 amount<=0 的 entry：force_debit 产生的负 entry 若 amount 被存为正+type=debit，符号是否一致？',
      '给含数值的会计反例。',
    ].join('\n'),
  },
  {
    key: 'margin-model',
    label: '保证金模型与定仓',
    prompt: [
      '维度：Portfolio Margin 近似、scenario shock、size_short_leg 定仓、tail 折扣。',
      '重点文件：models/margin.py（全部）、strategy/wheel.py（portfolio_margin_btc、_candidate_size）。',
      '深挖方向：',
      '- scenario_shock_loss_btc：long wing/tail 用 option_payoff_btc 抵扣，但用同一 shocked spot 对 short 和 long 同时定价——inverse payoff 非线性，且 tail 与 short 不同行权价/期限；更关键：它对 long 用 payoff（到期价值）而非 mark，对 short 也用 payoff——这相当于假设所有腿当场到期，对远期 long wing（60D）严重高估其保护力（实际未到期时保护远小于到期 payoff），从而低估 MM。确认是否使 volatile regime 的真实尾部风险被掩盖。',
      '- estimate_span_lite_mm 的 available_tail_contracts 递减逻辑：按 shorts 顺序消耗 tail，但 _tail_contracts_used 在 size_short_leg 里也算了一遍——定仓时 available_tail_contracts 是否与最终组合一致？新增 leg 后 tail 是否被重复使用导致 unit_mm 偏低→过大定仓？',
      '- size_short_leg：unit_mm=max(unit_span,unit_shock)，target=contracts_per_leg*iv_multiplier；iv_multiplier 来自 carcass 可达 3x，但 max_by_margin=headroom/unit_mm。若 unit_shock 因 scenario 高估 long 保护而偏低，max_by_margin 偏大→实际开仓超过真实风险预算。',
      '- _stress_core：price_mult=1+price_shock/max(1-delta,0.05)，对 Put delta 为负用 1-delta；但 quote.delta 可能是正数（数据错误）或 None→0.25；max(1-delta,0.05) 当 delta>0.95 会取 0.05→price_mult 暴涨 1+0.175/0.05=4.5x。检查 delta 符号假设。',
      '- tail_mm_offset 折扣：_tail_hedged_short_put_mm 用 spread_cap=(width_btc+contingency)*covered，但 width_btc=(K_short-K_tail)/spot，inverse 下真实最大损失随 spot 变化——spread_cap 是否真能 cap 住 BTC 计价损失（参考 handoff P0-1：(K-L)/S 随 S→0 发散）？',
      '- mm_utilization vs mm_headroom_btc：注释说 wheel 门控用 headroom（正确），但 portfolio_margin_btc 返回的第三个值在 _apply_margin_controls 里 limit_kind 切换——new_risk vs reduce 是否真的分开用了？追调用链。',
      '给数值反例（如 spot 100k/90k short put + 60D tail 的真实 shock loss vs 代码估计）。',
    ].join('\n'),
  },
  {
    key: 'settlement-expiry',
    label: '到期/交割时序与结算幂等',
    prompt: [
      '维度：到期判定、交割价、结算幂等、迟到/重复行情、DTE/小时边界。',
      '重点文件：models/option_math.py（settlement_due/hours_to_expiry/expiry_timestamp_utc/coerce_utc）、backtest/engine.py（_settle_expired_options、_resolve_delivery_price、_is_expiry）、strategy/wheel.py（_settle_expired_legs）、strategy/calendar.py、step1_data.py（合成链生成）。',
      '深挖方向：',
      '- wheel._settle_expired_legs 用 settlement_due(leg.quote.expiration_utc, date)，date 来自 run_wheel_day 的 date 参数=step3 传入的 date+9h；但 leg.quote.expiration_utc 从哪来？合成链是否真的填了 08:00 UTC？若 expiration_utc 仍是 date-only（午夜），settlement_due 在前一日 09:00 就为 True→提前结算。追 OptionQuote.expiration_utc 的赋值。',
      '- backtest engine decision_ts：row_ts.normalize() 比较——若 date index 带时间（非午夜）则 decision_ts=row_ts，可能早于 08:00 交割→当日到期腿被当成未到期，结算推迟一日（payoff 用错日 spot）。',
      '- _resolve_delivery_price：优先 delivery_prices，回退 raw_spot 到期日值；若到期日非交易日/数据缺，回退 fallback_spot(proxy) 仅当 allow_proxy；否则抛错。step3 合成回测是否传了 delivery_prices？没传则全靠 spot 或抛错——确认 walk-forward 路径会否因缺交割价抛 DeliveryPriceMissingError 中断。',
      '- 结算幂等：_settle_expired_options 结算后 book.apply_delta(-qty) 归零，下次循环 qty==0 跳过——OK；但 wheel._settle_expired_legs 在 step3 侧也会结算并把腿从 st.shorts 移除；两套结算（step3 wheel 内+backtest engine）是否对同一笔到期产生双重 cashflow（step3 记 premium force_debit + engine 记 OPTION_SETTLEMENT cashflow）？追资金流。',
      '- expiry_date vs coerce_date 时区：dte_at 用日期差；settlement_due 用 UTC 时刻——同一链里 dte（整数天）与 settlement_due（时刻）混用，DTE=0 但未到 08:00 的腿会被 calendar 选中开仓却在同日被结算？',
      '- _is_expiry：比较 parsed.expiry_str==date.replace("-","")——若结算实际发生在到期日次日（迟到行情），_is_expiry=False 会收交易费——到期交割不该收 trade fee。',
      '- hours_to_expiry/min_hours_to_expiry：calendar 选腿用 minimum_hours_to_expiry，若 expiration_utc 缺失退化为日期，hours 计算错。',
      '给时序反例。',
    ].join('\n'),
  },
  {
    key: 'execution-barriers',
    label: '执行依赖图 / Phase 屏障 / fail-open',
    prompt: [
      '维度：实盘执行依赖、Phase A/B/C/D 屏障、瞬时错误恢复、部分成交、对账。',
      '重点文件：deribit/executor.py（全部）、execution/orders.py（wait_for_order_fill/reconcile_after_transient）、execution/live_state.py（positions_match/position_residuals）、deribit/rest.py、deribit/perp.py。',
      '深挖方向：',
      '- _apply_hedge_dependency_gate：用 _required_phase_b_instruments 判断哪些是新开 long（mandatory hedge），若某 hedge 因 min_order_value/min_amount 被跳过→unexecutable→阻止 Phase D。但反向：若 Phase D 短腿先于 hedge 被规划且 hedge 是为了给已存在裸仓补保（不是新开），gate 不触发——存量裸仓无保护继续。更关键：gate 只看新开 long，但 reduce_only 的 buy（Phase A 平空）与 Phase B 新开 buy 区分靠 is_close——若 _order_slices 把先平旧仓再开新仓拆成两片，第二片 is_close=False 进 Phase B，逻辑是否正确？',
      '- hedge_barrier_ok：Phase B 部分成交（filled_amount<amount）→barrier=False 阻止 C/D。但已成交的部分 hedge 真实落地了，而 dependent short 被阻止——下一轮 rebalance 时 current_positions 已含部分 hedge，target 重算，是否会把已部分对误当已全对继续开 short？',
      '- break on RuntimeError（executor 约 552 行）：Phase A/B/C/D 任一 RuntimeError 直接 break 退出循环，跳过后续所有订单——但已提交未确认的订单状态未对账（不像 TransientError 会 reconcile）。fail-open 还是 fail-closed？',
      '- execute_rebalance 最终 plan.executed=failures==0 and successes==len(orders) and matched；若 hedge barrier 阻止了 D（failures 增加）→executed=False——但 A/B/C 已实际成交，run_trade 是否据 executed 决定下一步？若只看 executed=False 就重试整轮，会重复下单（非幂等）？',
      '- wait_for_order_fill timeout→OrderNotConfirmed 已取消；但 limit 单部分成交后取消，已成交部分是否计入 confirmed_positions？get_positions 重查能拿到，但 plan.confirmed_orders 的 filled_amount 是取消时的部分量——accounting 用哪个？',
      '- positions_match 用 option_tolerance 容差，残差在容差内视为 match——但 inverse perp 张数+期权张数混合，perp 的 tolerance 是否合理（perp 1 张=10USD，期权 1 张=1BTC）？',
      '- _round_price：buy 用 ceil、sell 用 floor 对齐 tick——但 tick_size_steps 按 above_price 选 tick，若 price 落在边界，选错 tick 档导致限价不在有效 grid→Deribit 拒单。',
      '- limit_offset_pct：买用 ask*(1+offset) 但 ask 可能是宽价差 OTM 的极差价；_mid_from_book 在 bid/ask 缺时退 mark——mark 可能 stale。',
      '给执行序列反例（含部分成交/瞬时错误）。',
    ].join('\n'),
  },
  {
    key: 'backtest-accounting',
    label: '回测引擎会计（MTM/funding/fee/NAV/双计）',
    prompt: [
      '维度：backtest/engine.py 资金流正确性：MTM、funding、fee、settlement、NAV、gross_exposure、幂等、前视。',
      '重点文件：backtest/engine.py（全部）、models/fees.py、backtest/metrics.py、step4_backtest.py。',
      '深挖方向：',
      '- NAV=cash_btc+option_value_btc（不含 perp MTM？）。perp PnL 通过 _record_perp_mtm 记 cashflow_btc 进 ledger.cash——所以 perp 浮盈亏已实现进 cash。funding 也进 cash。检查：每日 daily_pnl=nav-prev_nav 是否同时包含 option MTM（通过 option_value 变化）+ perp MTM（通过 cash 变化）——会否双计 perp（既算 cash 又算？不，perp 不在 option_value）。反过来 option_settlement 的 cashflow 已进 cash，但结算日 option_value 也归零——MTM 与 settlement 在同一日是否重叠计盈亏？',
      '- _record_option_mtm：用 prev_marks→curr_marks 算 quantity*(curr-prev)；结算日 _settle_expired_options 先把仓位归零，随后 _record_option_mtm 用 prev_marks（昨日还持有）但 book.get(symbol) 已=0→跳过。意味着结算日的最后一跳（prev_mark→delivery payoff）只由 settlement event 记，MTM 跳过——OK？但若 settlement 用 delivery price，而 prev_marks 是 mark，二者口径差（mark vs payoff）是否在 NAV 里漏掉/多算 mark-to-payoff 的 jump？',
      '- _record_perp_funding：signed_notional_btc=btc_exposure_from_contracts(contracts,curr_spot,spec)，elapsed_days 用 (current-prev).total_seconds/86400——decision 频率日频，elapsed≈1；若数据有 gap（周末/缺日）elapsed>1，funding 按比例计提——但 funding_rates_8h 是每 8h 一个 rate，这里 elapsed_days*rate_8h 是否把 8h rate 当成日率乘天数？核对 fees.perp_funding_btc 的 elapsed_days 语义。',
      '- _rebalance_options：cashflow=-delta*trade_price-fee；option BTC 计价下买 N 张付 N*price BTC——对；trade_price 用 mark±slippage，delta>0(买)加价、delta<0(卖)减价——方向对。fee 用 option_trade_fee_btc(trade_price,delta)——核对 fee 是否对买卖都为正成本。',
      '- _gross_exposure 收 prev_marks/prev_spot（注释说移到 rebalance 后，但函数仍收 prev_marks 参数）——engine.run 里调用 gross=_gross_exposure(book,curr_marks,curr_spot)？追实际传参，确认没用陈旧 prev 值低估敞口。',
      '- _resolve_delivery_price 的 raw_spot 匹配 expiry_day——但 spot 是决策时刻 09:00 的 spot，交割价是 07:30-08:00 TWAP，二者不同源；用作 delivery proxy 时偏差。检查 default 是否 allow。',
      '- settlement event 的 pnl_btc=cashflow（含 fee 减），short qty<0 payoff>0 时 cashflow=qty*payoff-fee<0（出钱）——对。检查 long OTM payoff=0 时 cashflow=-delivery_fee 的 sign 一致性。',
      '- 前视：marks.reindex.ffill()——ffill 沿时间向前填，不是未来填——OK；但 marks 来自 step1 合成，是否在 t 日用了 t+1 信息？追 mark 生成。',
      '给会计双计/漏计的数值反例。',
    ].join('\n'),
  },
  {
    key: 'strategy-rules',
    label: '策略规则一致性（regime/trend/止盈/drawdown/选腿）',
    prompt: [
      '维度：策略状态机与规则函数的内部一致性、边界、NaN、符号、回归。',
      '重点文件：strategy/wheel.py（_sell_candidates、_trim_wind_legs、_check_daily_take_profit、_drawdown_dtes、sync_phase、_open_new_short_legs）、strategy/trend.py、strategy/drawdown_puts.py、strategy/calendar.py、strategy/vol_attribute.py、strategy/regime.py、strategy/carcass.py、strategy/iv_sizing.py。',
      '深挖方向：',
      '- sync_phase：perp>0 时若无 weekly Call→LONG_PERP，有→SHORT_CALL；但 daily Call 不算（_weekly_leg 只找 weekly）。volatile 下 daily Call 持有时 phase 可能仍是 LONG_PERP→_sell_candidates 在 LONG_PERP 卖 weekly Call——但同时已有 daily Call，是否重复卖出超过 cover？',
      '- _trim_wind_legs：trend==up 平逆风 Call，条件 not (leg is wc and st.perp_contracts>0)——保留 weekly Call 当 cover；但 daily Call（leg is not wc）在 up 趋势被平——平 daily Call 走 _remove_leg 释放 cover？daily Call 不占 lot cover（只 weekly Call allocate？追 _open_short：option_type==C 且 st.lots 才 allocate；daily Call 也 allocate）——释放对称性。',
      '- _check_daily_take_profit 与 _trim_wind_legs 顺序：先止盈后趋势平；但同日可能先止盈 daily Put（盈利），再因 trend==down 平另一 daily Put——_sell_drawdown_candidates 又开新 Put（handoff P1-4 已记 close/reopen）。检查是否已修（cooldown）。若未修，是否算 A 列表外的新 finding？',
      '- _drawdown_dtes：drawdown_put_targets 跌越深期限越短（martingale），_has_leg 去重按 tenor——但同 tenor 不同 DTE 会被 _has_leg 误判已存在跳过？',
      '- calendar.pick_sell_leg：daily 选 dte<=daily_max_dte 优先最短——dte=0 会被选（min_hours_to_expiry 才挡）。若 min_hours_to_expiry=0（默认），当日到期腿可被开仓然后立即结算。检查默认配置与边界。',
      '- _sell_candidates 的 trend 过滤：up 移除所有 C、down 移除所有 P——volatile+up 时 cands 仍含 P daily/weekly；与 _trim_wind_legs 的 up 平 Call 一致——确认文档/代码/趋势方向三者一致。',
      '- iv_contract_multiplier / carcass：NaN atm_iv 传播；detect_carcass 阈值边界。',
      '- _open_new_short_legs：not (iv_rank>=iv_rank_min) 防 NaN——但其他用 iv_rank 的地方（日志）是否也 NaN-safe？',
      '- prefer_tenor / vol_tenor_bias：bias 判定若 price_history 含 NaN 返回什么？',
      '给规则触发反例（含 NaN/边界）。',
    ].join('\n'),
  },
  {
    key: 'live-state-targets',
    label: '实盘状态对账与目标生成',
    prompt: [
      '维度：run_trade.py 目标生成、LiveExecutionState 对账、restart 重建、成交消费、幂等、双计。',
      '重点文件：run_trade.py（_resolve_strategy_target 及主循环）、execution/live_state.py、execution/orders.py、execution/paper.py、deribit/portfolio_margin.py、deribit/perp.py（实盘 perp 调仓）。',
      '深挖方向：',
      '- handoff P0-5：策略状态不消费真实成交——ShortLeg.entry_mark/PremiumPool 用模型 mark 而非实际成交价。检查当前 run_trade 是否已修复：_resolve_strategy_target 从 cached history 重跑 step2/3，还是从 LiveExecutionState.fills 重建？若仍重跑，restart 后 lot 关系丢失。',
      '- LiveExecutionState：fills/gross_option_cashflow_btc 记录了，但 wheel state 是否真的消费？partial fill 后策略是否仍认为全量已开？',
      '- run_trade 成交去重（A11 空 order_id 复合键撞键）——已知未修，但检查是否还有别的去重键问题（restart 后已成交订单被当新订单重复计入 cashflow）。',
      '- deribit/perp.py 实盘 perp 调仓：inverse perp size 取整、limit price tick、market 单超时（A10）——已知；但检查 perp 与 option 的执行顺序依赖：wheel 的 Put 到期开 perp 是 settlement 事件触发，run_trade 如何把 settlement→perp 下单？是否依赖 step3 重算 target 里的 perp_contracts？若 step3 用模型 spot 算 perp 张数，实盘 spot 不同→张数不一致。',
      '- portfolio_margin.py：实盘 PM 估算与本地 estimate_portfolio_mm 的 divergence tolerance——超阈值取保守上界，但上界是 max(api,local) 还是固定 local*1.x？若 api 返回异常值（0/负）如何处理？',
      '- run_trade 主循环幂等：每轮重算 target+execute_rebalance；若上一轮部分成交未对账，下一轮 current_positions 已变，target-current delta 变化——是否重复下单？',
      '- dry_run 路径与实盘路径分叉：persist=False 时 run_step3 不落盘，run_trade 读内存 journal——但 LiveExecutionState 持久化在哪？restart 后能否恢复？',
      '- 时钟同步（A12 已知）：rest 时钟漂移；检查签名 nonce 是否单调（restart 后时钟回退导致 nonce 回退被拒）。',
      '给 restart/部分成交场景的状态分裂反例。',
    ].join('\n'),
  },
  {
    key: 'committed-strategy-state',
    label: 'P0-5 committed strategy state 对账与序列化（最新代码，重点）',
    prompt: [
      '维度：execution/strategy_state.py 的 reconcile_strategy_to_actual / apply_fills_to_premium / 序列化往返，以及 run_trade._resolve_strategy_target 的 commit 闸门。这是 §0.10 本轮新落地代码，最需要质疑。',
      '重点文件：execution/strategy_state.py（全部）、run_trade.py（_resolve_strategy_target、_execute_live_target 的 commit 条件）、execution/live_state.py（strategy / strategy_committed_at / version=2）、tests/test_live_state_reconciliation.py（现有覆盖）。',
      '深挖方向：',
      '- reconcile_strategy_to_actual 的 premium 双计风险：函数把 st.premium 重置为 previous_strategy 的 premium（line ~285），再 apply_fills_to_premium 叠加 new_fills。这要求 new_fills 必须是「自上次 commit 以来的增量」。trace run_trade 调用点：new_fills 到底是 LiveExecutionState.fills（全量历史）还是本轮增量？若是全量，叠加 previous premium（已含全部历史 fills）= 严重双计，premium balance 会随每次 commit 线性膨胀。给数值反例（commit N 次后 balance_btc 偏差）。',
      '- reconcile 丢弃平仓 short（actual_qty>=-1e-9 → continue）时，只把 leg 从 st.shorts 去掉，不调 release_call_cover、不改 lot.matched_short_call_btc：若被丢的是备兑 Call（short C），lot.matched 仍记着它 → call_cover_capacity_btc 虚高 → 后续多卖 Call = 裸空。trace ShortLeg 与 lot.matched 的关系。',
      '- close_lots_when_perp_flat（perp≈0 时）把所有 lot 强制 closed，但 st.shorts 里依赖这些 lot 作 cover 的备兑 Call 仍保留 → 这一 commit 落地的状态里备兑 Call 瞬间变裸空（capacity=0 但 Call 还在）。下一轮 propose 才修正？commit 期间是否裸空？',
      '- apply_fills_to_premium 的 sign：buy→signed=-1（花钱），sell→+1（收钱）；gross=signed*qty*px；cashflow=gross-fee。若 average_price 是反向期权 inverse 报价口径（BTC 计价 per contract）是否与 filled_amount（张数）量纲一致？fee 符号：Deribit fee 始终为正成本，abs 正确；但若 fill dict 的 fee 字段已带符号（buy 负 sell 正）会怎样？',
      '- _fill_vwap_by_instrument 与 apply_fills_to_premium 的 instrument 过滤：都排除 endswith("-PERPETUAL") 和 ==PERP_COL；但 BTC inverse perp symbol 是 "BTC-PERPETUAL"，而某些路径可能用 PERP_COL 常量；两处过滤是否一致？漏过滤会把 perp 当期权 fill 进 premium。',
      '- 序列化往返 fidelity：quote_to_dict/from_dict 对 None 字段（mark_iv/delta 等可 None）的往返；PremiumPool.ledger 是 list[dict]——深拷贝/序列化是否丢类型；SyntheticExposureLot 是 frozen dataclass，strategy_from_dict 重建时 opened_at/None datetime 容错；WheelPhase 枚举非法值→CASH 容错是否吞掉真实错误。重启后往返是否完全等价（尤其 entry_mark / matched_short_call_btc / status）。',
      '- commit 闸门：run_trade 仅 status=confirmed 且 reconcile 成功才 commit。但 partial 状态：保留旧 strategy blob——此时交易所已有部分成交（current_positions 变了），下一轮 _resolve_strategy_target 用旧 strategy propose，是否把已成交腿当未开重复下单？partial 路径幂等性。',
      '- cold start（无 strategy）：_resolve_strategy_target 走 mark-replay run_step3，entry_mark 用模型 mark；之后首次 reconcile 时 previous_strategy=None → premium 重置为 PremiumPool()（line ~290 全清零）——若 cold start 后已收过真实权利金（fills 已有 sell），是否被清零丢失？',
      '- expected_cashflow 对账：reconcile 收 expected_cashflow 参数，与 net 不一致仅 warn 不 raise——是否漏接强一致检查？warn 后仍 commit 错误 premium。',
      '给 commit N 次 / partial / cold-start / restart 场景的状态分裂或会计双计反例（含数值）。',
    ].join('\n'),
  },
]

phase('维度深审')

const reviewed = await pipeline(
  DIMENSIONS,
  (d) => agent(
    CONTEXT + '\n\n===== 本次审查维度：' + d.label + ' =====\n' + d.prompt + '\n\n请用 Read/Grep 实际打开相关文件 trace 代码路径（不要凭记忆）。只报新的、真实的逻辑漏洞（排除 A1-A13 与已确认正确的公式）。宁缺毋滥：每条都要能给出含数值的具体触发反例。返回 0-8 条最高质量 finding。',
    { label: 'review:' + d.key, phase: '维度深审', schema: FINDINGS_SCHEMA, effort: 'xhigh' },
  ).then((r) => ({ dim: d.key, label: d.label, findings: (r && r.findings) || [] })),

  (review) => {
    if (!review.findings.length) return { dim: review.dim, label: review.label, verified: [] }
    const lenses = [
      '正确性 trace：逐行读代码，确认 bug 真实存在且触发路径成立；重点查是否被同文件其它分支/守卫挡住。',
      '重复/已处理检查：确认该问题不在 A1-A13、未被近期修复覆盖、未被现有 117 测试断言覆盖；若已被处理则判 invalid。',
      '可复现性+严重度校准：构造最小触发输入验证后果，并按真实资金/安全影响重新定级（可能上调或下调）。',
    ]
    return parallel(review.findings.map((f) => () =>
      parallel(lenses.map((lens) => () =>
        agent(
          CONTEXT + '\n\n你是对抗式核验者，采用视角：' + lens + '\n\n待核验 finding（来自「' + review.label + '」维度）：\n' + JSON.stringify(f, null, 2) + '\n\n请实际 Read 相关 file:line 与周边代码 trace。判断该 bug 是否真实可触发（is_real）、置信度、是否已被处理或属已知、以及校准后的严重度。若 finding 的 failure_scenario 数值不对，请指出正确数值。严格怀疑：默认倾向除非代码确凿证明，否则标 invalid 或降级。',
          { label: 'verify:' + review.dim, phase: '对抗验证', schema: VERDICT_SCHEMA, effort: 'high' },
        )
      )).then((vs) => ({ finding: f, verdicts: vs.filter(Boolean) }))
    )).then((pairs) => ({ dim: review.dim, label: review.label, verified: pairs.filter(Boolean) }))
  },
)

const all = []
const labelByDim = {}
for (const r of reviewed.filter(Boolean)) {
  labelByDim[r.dim] = r.label
  for (const pair of r.verified) {
    const finding = pair.finding
    const verdicts = pair.verdicts
    const real = verdicts.filter((v) => v && v.is_real).length
    const total = verdicts.length
    const invalid = verdicts.filter((v) => v && v.corrected_severity === 'invalid').length
    if (real >= 2 && invalid <= 1) {
      const sevRank = { critical: 4, high: 3, medium: 2, low: 1, invalid: 0 }
      const sevs = verdicts.map((v) => v.corrected_severity).filter((s) => s && s !== 'invalid')
      const corrected = sevs.length
        ? sevs.sort((a, b) => sevRank[b] - sevRank[a])[Math.floor(sevs.length / 2)]
        : finding.severity
      all.push({
        ...finding,
        dim: r.dim,
        dim_label: r.label,
        real_votes: real + '/' + total,
        corrected_severity: corrected,
        verifier_reasoning: verdicts.map((v) => '[' + v.lens + '] ' + (v.is_real ? 'REAL' : 'not') + ' (' + v.confidence + '): ' + v.reasoning).join('\n'),
      })
    }
  }
}
log('核验通过 finding 数：' + all.length)

phase('综合')

if (!all.length) {
  return { confirmed: [], note: '所有 finding 均被对抗核验驳回或判 invalid' }
}

const SYNTH_SCHEMA = {
  type: 'object',
  additionalProperties: false,
  required: ['clusters', 'missed_areas'],
  properties: {
    clusters: {
      type: 'array',
      description: '去重后的独立缺陷，按严重度降序',
      items: {
        type: 'object',
        additionalProperties: false,
        required: ['rank', 'severity', 'title', 'files', 'root_cause', 'failure_scenario', 'fix_direction', 'related_known'],
        properties: {
          rank: { type: 'integer' },
          severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          title: { type: 'string' },
          files: { type: 'array', items: { type: 'string' } },
          root_cause: { type: 'string', description: '为什么错（代码层面根因）' },
          failure_scenario: { type: 'string', description: '最坏触发场景+后果' },
          fix_direction: { type: 'string', description: '修复方向（不要给完整代码）' },
          related_known: { type: 'string', description: '与 A1-A13 的关系' },
        },
      },
    },
    missed_areas: { type: 'string', description: '本次审计未覆盖或仍存疑、建议下一轮深挖的地方' },
  },
}

const synthesis = await agent(
  CONTEXT + '\n\n下面是 8 个维度 finder 提出、并经 3 视角对抗核验存活的 finding（已附核验理由与校准严重度）。请作为首席审计做最终综合：\n1. 去重：同一根因的 finding 合并成一个 cluster（标注合并了哪些）。\n2. 排序：按真实资金/安全严重度降序（critical>high>medium>low）。\n3. 对每条：写清根因（代码层面）、最坏触发场景与后果、修复方向（方向即可，不要写完整代码）、与 A1-A13 的关系。\n4. 严格复核：凡核验理由暴露出 finder 误读代码、或后果被夸大的，果断剔除（宁缺毋滥，避免误报）。\n5. missed_areas：指出本轮 8 维度没覆盖、值得下一轮深挖的盲区。\n\nfinding 列表（JSON）：\n' + JSON.stringify(all, null, 2),
  { label: 'synthesis', phase: '综合', schema: SYNTH_SCHEMA, effort: 'xhigh' },
)

return { confirmed: all, synthesis }
