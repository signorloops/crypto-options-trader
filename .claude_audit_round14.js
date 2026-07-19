export const meta = {
  name: 'crypto-options-audit-round14',
  description: 'BTC inverse short-vol 第十四轮：补审第十三轮 429 未跑的 5 维度 + 对抗复核 8 个刚落地的修复',
  phases: [
    { title: '维度深审', detail: '5 个未跑维度 + 1 个 round13-fixes 回归维度各派 finder' },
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
  '== 已知缺陷清单（A1-A13 + B1/B2 + C1-C5/F1/L1/L2）——全部已修复，不要重复报告 ==',
  '- A1-A9 已修（结算幽灵 lot / 强平释放 allocation / tail 回滚 / 快照 restamp / Phase B fail-closed / margin 门控接线 / rest None / cursor 前置）',
  '- A6/A10-A13 已知低优先未修（分数张期权 / perp market 误报 partial / 空 order_id 撞键 / 时钟阈值 / pickle RCE）——不要重复报',
  '- B1(margin volatile 哨兵)/B2(先期权后 perp) 已修',
  '- C1(margin 多头不计 MM)/F1(OTM 交割费=0)/L1(call_cover capacity rally 扣 matched)/L2(reconcile 释放 cover)/C2(wing 不复活)/C3(reuse 仅 confirmed)/C4(premium 从全量 fills 重建)/C5(expected_cashflow 总余额交叉校验) 已修',
  '- handoff §0.10 遗留（不报为 bug）：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot（actual→lot 反向重建）',
  '',
  '== 本轮重点 ==',
  '1. 补完第十三轮因账户 429 未跑的 5 个维度（premium-tail / execution-barriers / backtest-accounting / strategy-rules / live-state-targets）——这些路径至今未经对抗核验。',
  '2. 回归对抗：逐条质疑第十三轮 8 个修复代码本身是否引入新 bug：',
  '   - models/margin.py 删除 _long_option_mm 累加后，estimate_span_lite_mm 对「只有 tail、无 short」的组合是否返回 0；shock 分量是否仍正确反映多头保护；size_short_leg 的 unit_mm/unit_shock 是否受影响（tail mark 两边抵消？）',
  '   - models/fees.py option_delivery_fee_btc 改 min(raw,cap) 后，cap_pct=0 配置或 option_price_btc 为负/None 的边界',
  '   - strategy/lots.py call_cover_capacity_btc with-lots 改 min(unmatched, perp_btc-matched) 后，多 lot、matched 跨 lot、perp_btc<matched 的边界；与 allocate_call_cover(FIFO)/release_call_cover(LIFO) 配对一致性',
  '   - step3_substrat._wings_excluding_settled：若同日既有到期 wing 又有未到期 wing 被同时拒，回滚后 wings 是否正确；_expiry_dte 对到期日当天 vs 次日的边界',
  '   - run_trade reuse 要求 confirmed 后，partial→retry 改走 _resolve_from_committed_strategy：是否真的能把当日新开腿 re-propose 进 committed（而不是又丢）；expected_cashflow=prev_gross+增量 是否真的等于 all_fills 重建值',
  '   - execution/strategy_state.reconcile 从 all_fills 重建 premium：ledger 反复重建是否丢历史 reason/date；expected_cashflow 校验改为总余额后，cold-start(previous=None) 路径 expected_cf 是否正确',
  '   - reconcile 新增 release_call_cover：与 close_lots_when_perp_flat 的顺序（先释放再强平？双释放？）；非 Call 腿（Put）被丢弃时是否误释放',
  '3. 每条 finding 必须：(a) 给出 file:line；(b) 解释代码当前实际行为（trace 真实路径，不要猜）；(c) 给出具体触发场景（输入/状态序列）；(d) 说明经济/安全后果。',
  '',
  '== 红线（不要报）==',
  '- 已在上述清单的；handoff §0.10 明确遗留不做的；已确认正确的公式；测试已覆盖且行为正确的设计选择；纯风格问题。',
  '- 「synthetic 回测只是 smoke test」这种已知限制。不要建议大重构；聚焦「逻辑错误」。',
  '',
  '基准：135 测试全过、ruff 干净。所以你发现的任何 bug 都是测试未覆盖的静默不变量缺口——请在 failure_scenario 里说明为什么现有测试抓不到。',
].join('\n')

const FINDINGS_SCHEMA = {
  type: 'object', additionalProperties: false, required: ['findings'],
  properties: {
    findings: {
      type: 'array',
      items: {
        type: 'object', additionalProperties: false,
        required: ['title', 'file', 'line', 'severity', 'summary', 'failure_scenario', 'why_novel', 'why_tests_miss'],
        properties: {
          title: { type: 'string', description: '≤80 字一句话标题' },
          file: { type: 'string', description: '仓库相对路径' },
          line: { type: 'integer' },
          severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          summary: { type: 'string', description: '当前代码实际行为 + 为什么错' },
          failure_scenario: { type: 'string', description: '具体触发：输入/状态序列 → 错误结果（含数值）' },
          why_novel: { type: 'string', description: '为何不属于已修清单（一句）' },
          why_tests_miss: { type: 'string', description: '为何 135 测试没抓到' },
        },
      },
    },
  },
}

const VERDICT_SCHEMA = {
  type: 'object', additionalProperties: false,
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
    key: 'premium-tail-budget',
    label: '溢价池 / tail 预算 / 回滚会计',
    prompt: [
      '维度：PremiumPool 记账、tail 预算约束、回滚的资金对称性。',
      '重点文件：accounting/premium.py、strategy/premium.py（PremiumPool 实现）、step3_substrat.py（_buy_required_tail 的 budget/forced 逻辑、_sell_tail、_manage_tail、_rollback_rejected_opens 的 credit/force_debit 对称性、_execute_strategy_target 的 premium_cursor 顺序）、accounting/ledger.py。',
      '深挖方向：',
      '- _buy_required_tail：forced=True 越过 budget 用 force_debit 买 tail；balance 不够会让 premium balance 变负——后续 should_buy_tail 用 premium_balance<min 判断会怎样？负余额+下一日 credit 是否正确恢复？',
      '- _rollback_rejected_opens：BUY_TAIL 回滚用 st.premium.credit(cost)，但实际买 tail 若走 force_debit（balance 不够），credit 回滚只加回 cost 不还原 forced 标记；SELL_TAIL 回滚 force_debit(credit)——若该 sell_tail 实际未产生 credit（_sell_tail 的 old_value<=0 分支不 credit），回滚会凭空 force_debit 把余额减成负。trace _sell_tail old_value<=0 分支与回滚对称性。',
      '- _sell_tail 对 wing 滚动：先 credit old_value 再 del transition.wings[side]；若 _roll_expiring_wing 卖旧腿后被风控拒绝，_tail_action_rejected 把 wings 恢复，但 _sell_tail 已 credit 进 premium——premium 回滚与 wings 恢复是否对称？会不会旧腿既被 credit 又保留（双计）？注意 C2 新增的 _wings_excluding_settled 是否影响此对称性。',
      '- premium_cursor：_record_new_premium_events 只追加 pool.ledger[start:]，但回滚的 force_debit/credit 也追加 pool entry——cursor 偏移是否漏记/重记？',
      '- PremiumSummary.from_ledger 回放所有 PREMIUM_CASHFLOW，sync_pool_from_summary 强制覆盖 pool 余额——若回滚事件顺序与原事件交错，回放余额是否等于真实净额？',
      '- premium_events_from_pool_entries 跳过 amount<=0 的 entry：force_debit 产生的负 entry 符号是否一致？',
      '给含数值的会计反例。',
    ].join('\n'),
  },
  {
    key: 'execution-barriers',
    label: '执行依赖图 / Phase 屏障 / fail-open',
    prompt: [
      '维度：实盘执行依赖、Phase A/B/C/D 屏障、瞬时错误恢复、部分成交、对账。',
      '重点文件：deribit/executor.py（全部）、execution/orders.py（wait_for_order_fill/reconcile_after_transient）、execution/live_state.py（positions_match/position_residuals）、deribit/rest.py、deribit/perp.py。',
      '深挖方向：',
      '- _apply_hedge_dependency_gate：用 _required_phase_b_instruments 判断新开 long（mandatory hedge），若某 hedge 因 min_order_value/min_amount 被跳过→unexecutable→阻止 Phase D。反向：若 Phase D 短腿先于 hedge 被规划且 hedge 是给已存在裸仓补保（不是新开），gate 不触发——存量裸仓无保护继续。gate 只看新开 long，reduce_only buy 与 Phase B 新开 buy 区分靠 is_close——若 _order_slices 拆两片，第二片 is_close=False 进 Phase B 是否正确？',
      '- hedge_barrier_ok：Phase B 部分成交（filled_amount<amount）→barrier=False 阻止 C/D。但已成交的部分 hedge 真实落地，dependent short 被阻止——下一轮 rebalance current_positions 已含部分 hedge，是否把部分对误当已全对继续开 short？',
      '- break on RuntimeError：Phase A/B/C/D 任一 RuntimeError 直接 break，跳过后续订单——已提交未确认订单状态未对账（不像 TransientError 会 reconcile）。fail-open 还是 fail-closed？',
      '- execute_rebalance 最终 plan.executed=failures==0 and successes==len(orders) and matched；hedge barrier 阻止 D（failures 增加）→executed=False——A/B/C 已实际成交，run_trade 是否据 executed 决定下一步？若 executed=False 就重试整轮，会重复下单（非幂等）？',
      '- wait_for_order_fill timeout→OrderNotConfirmed 已取消；limit 单部分成交后取消，已成交部分是否计入 confirmed_positions？plan.confirmed_orders 的 filled_amount 是取消时部分量——accounting 用哪个？',
      '- positions_match 用 option_tolerance 容差；inverse perp 张数+期权张数混合，perp tolerance 是否合理？',
      '- _round_price：buy ceil、sell floor 对齐 tick；tick_size_steps 按 above_price 选 tick，边界选错档导致限价不在有效 grid→Deribit 拒单。',
      '- limit_offset_pct：买用 ask*(1+offset) 但 ask 可能是宽价差 OTM 极差价；_mid_from_book bid/ask 缺时退 mark——mark stale。',
      '给执行序列反例（含部分成交/瞬时错误）。',
    ].join('\n'),
  },
  {
    key: 'backtest-accounting',
    label: '回测引擎会计（MTM/funding/fee/NAV/双计）',
    prompt: [
      '维度：backtest/engine.py 资金流正确性：MTM、funding、fee、settlement、NAV、gross_exposure、幂等、前视。',
      '重点文件：backtest/engine.py（全部）、models/fees.py、backtest/metrics.py、step4_backtest.py、backtest/walk_forward.py、run_walk_forward.py。',
      '深挖方向：',
      '- NAV=cash_btc+option_value_btc。perp PnL 通过 _record_perp_mtm 记 cashflow_btc 进 ledger.cash；funding 也进 cash。每日 daily_pnl 是否同时含 option MTM + perp MTM 双计？option_settlement cashflow 进 cash，结算日 option_value 也归零——MTM 与 settlement 同日是否重叠计盈亏？',
      '- _record_option_mtm：结算日 _settle_expired_options 先归零，随后 MTM 用 prev_marks 但 book.get 已=0→跳过。结算日最后一跳（prev_mark→delivery payoff）只由 settlement event 记——mark-to-payoff jump 是否漏掉/多算？',
      '- _record_perp_funding：elapsed_days 用 (current-prev).total_seconds/86400；数据 gap（周末/缺日）elapsed>1 按 ratio 计——funding_rates_8h 是每 8h 一个 rate，elapsed_days*rate_8h 是否把 8h rate 当日率乘天数？核对 fees.perp_funding_btc 语义。',
      '- _resolve_delivery_price：优先 delivery_prices，回退 raw_spot 到期日值；缺失抛 DeliveryPriceMissingError——walk-forward 路径会否因缺交割价中断？',
      '- _rebalance_options：trade_price 用 mark±slippage；fee 用 option_trade_fee_btc——核对 fee 对买卖都为正成本。',
      '- _gross_exposure 收 prev_marks/prev_spot——确认没用陈旧 prev 值低估敞口。',
      '- F1 修复后 option_delivery_fee_btc 对 OTM 返回 0——核对 _settle_expired_options 传的 option_price_btc 是 payoff（OTM=0）还是 mark；long OTM 结算 cashflow=-delivery_fee 现在应是 0，NAV 是否一致。',
      '- walk_forward：fold 间 premium 池是否重置；train/test 泄漏；C4 的 sim premium 重建是否影响 OOS 指标。',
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
      '- sync_phase：perp>0 时若无 weekly Call→LONG_PERP，有→SHORT_CALL；daily Call 不算。volatile 下持 daily Call 时 phase 可能仍 LONG_PERP→_sell_candidates 卖 weekly Call，同时已有 daily Call，是否重复卖超 cover？',
      '- _trim_wind_legs：trend==up 平逆风 Call，保留 weekly Call 当 cover；daily Call 在 up 趋势被平——走 _remove_leg 释放 cover？daily Call 也 allocate？释放对称性。',
      '- _check_daily_take_profit 与 _trim_wind_legs 顺序：同日先止盈 daily Put（盈利）再因 trend==down 平另一 daily Put——_sell_drawdown_candidates 又开新 Put（handoff P1-4 close/reopen）。检查是否已修（cooldown）；若未修算新 finding？',
      '- _drawdown_dtes：drawdown_put_targets 跌越深期限越短（martingale），_has_leg 去重按 tenor——同 tenor 不同 DTE 会被 _has_leg 误判已存在跳过？',
      '- calendar.pick_sell_leg：daily 选 dte<=daily_max_dte 优先最短——dte=0 会被选（min_hours_to_expiry 才挡）。默认 min_hours_to_expiry 是否>0？',
      '- _sell_candidates 的 trend 过滤：up 移除所有 C、down 移除所有 P——与 _trim_wind_legs 方向是否一致（文档/代码/趋势三者）。',
      '- iv_contract_multiplier / carcass：NaN atm_iv 传播；detect_carcass 阈值边界。',
      '- _open_new_short_legs：not (iv_rank>=iv_rank_min) 防 NaN——其他用 iv_rank 的地方（日志）是否 NaN-safe？',
      '- prefer_tenor / vol_tenor_bias：price_history 含 NaN 返回什么？',
      '给规则触发反例（含 NaN/边界）。',
    ].join('\n'),
  },
  {
    key: 'live-state-targets',
    label: '实盘状态对账与目标生成',
    prompt: [
      '维度：run_trade.py 目标生成、LiveExecutionState 对账、restart 重建、成交消费、幂等、双计。',
      '重点文件：run_trade.py（_resolve_strategy_target / _resolve_from_committed_strategy / _execute_live_target / _persist_live_state 及主循环）、execution/live_state.py、execution/orders.py、execution/paper.py、deribit/portfolio_margin.py、deribit/perp.py。',
      '深挖方向：',
      '- C3 修复后 reuse 要求 confirmed：partial→retry 改走 _resolve_from_committed_strategy（从 committed strategy 重新 propose）。验证：committed strategy 是 S_{N-1}（partial 未 commit 当日新开腿 X），重新 propose 是否真把 X re-propose 进 proposed.shorts？还是因 seed_exec_book 不含 X 而 propose 不知道 X 已开、又开一遍或漏开？actual 含 X 但 target(重算) 是否含 X？',
      '- C4 修复：expected_cashflow=prev_gross+_option_cashflow(new_fills)，reconcile 从 all_fills 重建。验证 expected_cf 是否真的==apply(all_fills)：prev_gross 是否始终==_option_cashflow(existing_fills)（partial persist 推进 gross 但 commit 不一定；gross 与 fills 累加器是否完全同步）？若不同步，C5 校验会误报。',
      '- C5 总余额校验：cold-start(previous=None) 时 expected_cf=0+_option_cashflow(new_fills)，all_fills=new_fills，二者相等——OK。但 previous 存在且 gross 与 fills 历史不一致时（例如旧版本残留状态），会持续误报 warning——是否 fail-closed？',
      '- _persist_live_state：partial 时 commit_strategy=False，committed_strategy=previous.strategy；fills 累计（含 partial 成交）；gross 累计。restart 后这些是否一致恢复？',
  '- deribit/perp.py 实盘 perp 调仓：inverse perp size 取整、limit tick、market 超时（A10 已知）；perp 与 option 执行顺序依赖（B2 已改先期权后 perp）——但 perp_plan 用 step3 的 perp_contracts（模型 spot 算张数），实盘 spot 不同→张数不一致；_execute_live_target 用同一 perp_plan？',
      '- portfolio_margin.py：实盘 PM 估算与本地 estimate_portfolio_mm 的 divergence tolerance——超阈值取保守上界 max(api,local) 还是固定 local*1.x？api 返回异常值（0/负）如何处理？',
      '- run_trade 主循环幂等：每轮重算 target+execute；上一轮部分成交未对账，下一轮 current_positions 已变，target-current delta 变化——重复下单？',
      '- dry_run 路径与实盘路径分叉：persist=False 时 run_step3 不落盘；LiveExecutionState 持久化在哪？restart 恢复？',
      '- 时钟同步（A12 已知）：签名 nonce 单调（restart 时钟回退 nonce 回退被拒）？',
      '给 restart/部分成交场景的状态分裂反例（含数值）。',
    ].join('\n'),
  },
  {
    key: 'round13-fixes-regression',
    label: '回归对抗：第十三轮 8 个修复是否引入新缺陷（重点）',
    prompt: [
      '维度：专门质疑第十三轮刚落地的 8 个修复（C1/C2/C3/C4/C5/F1/L1/L2）代码本身。这是本轮最高优先级——修复代码是最新、最少经对抗检验的。',
      '重点文件与修复：',
      '- C1 models/margin.py:estimate_span_lite_mm 删除了 tail/extra_longs 的 _long_option_mm 累加（约 230-236 行）。质疑：删除后 size_short_leg 的 unit_shock（trial_with - base）里 tail mark 是否两边抵消（抵消=unit_mm 不变，OK）；但 headroom=current_mm 是否被正确降低（少了 tail mark → current_mm 更小 → headroom 更大 → 定仓更大）。这是 C1 意图。但反过来：是否现在对「持有大额多头 tail」的组合过度放宽定仓（headroom 虚高），在 shock 分量未覆盖的场景下实际风险被低估？检查 estimate_portfolio_mm=max(span,shock)，shock 侧 scenario_shock_loss_btc 对 tail 用 payoff 抵扣——若 tail 远期（60D）未到期，shock 用到期 payoff 高估其保护，叠加 C1 删除 span 侧 mark 后，是否双重放大「tail 像免费保护」的错觉→定仓过大→真实尾部风险。给数值反例。',
      '- F1 models/fees.py:option_delivery_fee_btc 改 min(raw,cap)（约 113-118 行）。质疑边界：option_price_btc 为负或 None 时 max(float(option_price_btc),0.0)=0→cap=0→fee=0；amount=0→qty=0→fee=0。是否所有 caller 都传非负 payoff？engine 传 payoff（OTM=0）OK。是否有路径传 mark（正）导致 ITM 被少收费？',
      '- L1 strategy/lots.py:call_cover_capacity_btc with-lots 改 max(0,min(unmatched, perp_btc-matched))（约 107-114 行）。质疑：matched=sum(lot.matched_short_call_btc over open_lots)；但 unmatched=sum(lot.unmatched_btc)=sum(remaining-matched_per_lot)。若某 lot matched>remaining（异常态），unmatched 负→sum 偏小。多 lot 场景 perp_btc-matched 与 per-lot unmatched 取 min 是否仍正确（容量不应超过任一约束）？给多 lot 反例。',
      '- C2 step3_substrat._wings_excluding_settled + propose_live_day 回滚（约 380-395, 932-939 行）。质疑：_expiry_dte(quote.expiry_str, date)!=0 排除到期 wing。但若到期 wing 当日 OTM（settlement=0，_settle_expired_wings 仍 del 但不 credit），回滚排除它→wing 永久消失。正确（OTM 作废）。但若 wing 到期日当天但因 decision_hour_utc<8 误判（边界）？_expiry_dte 用纯日期，不区分时刻——是否把「到期日当天 09:00 决策」（应结算）与「到期日次日」（已结算）混淆？',
      '- C3 run_trade reuse_daily_target 加 status=="confirmed"（约 394-399 行）。质疑：partial→retry 走 _resolve_from_committed_strategy 重新 propose。但 committed strategy（S_{N-1}）不知当日已开 X；re-propose 可能再次决定开 X（target 含 X）或不开（target 不含 X）。若 target 含 X 且 actual 已含 X(-0.4)，execute_rebalance 见 target=-1.0 vs actual=-0.4→补卖 0.6（新 fill）；reconcile(proposed含X, actual含X-1.0, new_fills=[X补0.6])——X 在 proposed.shorts→保留。OK。但若 re-propose 决定不开 X（regime 变），target 不含 X，actual 含 X→execute_rebalance 买回 X（平仓）。这改变了 partial 的语义（从「补完成」变「可能反向平仓」）。是否可接受？是否有更优修复（persist partial 的 proposed strategy）？',
      '- C4 execution/strategy_state.reconcile 从 all_fills 重建 premium（约 285-292 行）+ run_trade 传 all_fills=existing+new, expected_cf=prev_gross+增量。质疑：all_fills 最多 1000（_persist_live_state 截断），但 previous.fills 已是 [-1000:]；reconcile 重建 premium 时 ledger 全用 decision_date（丢历史 date/reason）。是否有下游依赖 ledger 的 date/reason（journal、报告）？expected_cf=prev_gross+_option_cashflow(new_fills)：prev_gross 来自 previous.gross_option_cashflow_btc，若 previous 是旧版本（升级前）状态、gross 与 fills 不同步，C5 会持续误报——是否应 fail-closed 而非 warn？',
      '- C5 expected_cashflow 总余额校验（约 330-340 行）。质疑：abs(balance-expected)>tol warn（不 raise）。若 all_fills 重建与 expected_cf 真的发散（真 bug），只 warn 仍 commit 错误账本——C5 只是把「恒等式」改成「可能 warn」，仍未 fail-closed。是否够？',
      '- L2 reconcile 新增 release_call_cover（约 300-312 行）。质疑顺序：Call 腿丢弃/缩减时 release_call_cover(st.lots, delta)，随后若 perp≈0 调 close_lots_when_perp_flat（把 matched 归零）。若先 release 再 close_lots，release 已减 matched，close_lots 再归零——无冲突（close_lots 无条件归零）。但若 Call 腿被丢弃（actual>=-1e-9）且该 leg.option_type 误判（数据脏，Put 被标 C）→误释放 cover。是否对 option_type 有校验？Put 腿丢弃时不释放（只 C 释放）——Put 不占 lot cover，正确。',
      '要求：trace 真实修复代码，给含数值的反例证明修复引入了新问题（或确认修复健全）。',
    ].join('\n'),
  },
]

phase('维度深审')

const reviewed = await pipeline(
  DIMENSIONS,
  (d) => agent(
    CONTEXT + '\n\n===== 本次审查维度：' + d.label + ' =====\n' + d.prompt + '\n\n请用 Read/Grep 实际打开相关文件 trace 代码路径（不要凭记忆）。只报新的、真实的逻辑漏洞（排除已修清单与已确认正确的公式）。宁缺毋滥：每条都要能给出含数值的具体触发反例。返回 0-8 条最高质量 finding。',
    { label: 'review:' + d.key, phase: '维度深审', schema: FINDINGS_SCHEMA, effort: 'xhigh' },
  ).then((r) => ({ dim: d.key, label: d.label, findings: (r && r.findings) || [] })),

  (review) => {
    if (!review.findings.length) return { dim: review.dim, label: review.label, verified: [] }
    const lenses = [
      '正确性 trace：逐行读代码，确认 bug 真实存在且触发路径成立；重点查是否被同文件其它分支/守卫挡住。',
      '重复/已处理检查：确认该问题不在已修清单（A1-A13/B1/B2/C1-C5/F1/L1/L2）、未被近期修复覆盖、未被现有 135 测试断言覆盖；若已被处理则判 invalid。',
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
  type: 'object', additionalProperties: false, required: ['clusters', 'missed_areas'],
  properties: {
    clusters: {
      type: 'array', description: '去重后的独立缺陷，按严重度降序',
      items: {
        type: 'object', additionalProperties: false,
        required: ['rank', 'severity', 'title', 'files', 'root_cause', 'failure_scenario', 'fix_direction', 'related_known'],
        properties: {
          rank: { type: 'integer' },
          severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          title: { type: 'string' },
          files: { type: 'array', items: { type: 'string' } },
          root_cause: { type: 'string', description: '为什么错（代码层面根因）' },
          failure_scenario: { type: 'string', description: '最坏触发场景+后果' },
          fix_direction: { type: 'string', description: '修复方向（不要给完整代码）' },
          related_known: { type: 'string', description: '与已修清单的关系；若是回归则指明哪条修复引入' },
        },
      },
    },
    missed_areas: { type: 'string', description: '本次审计未覆盖或仍存疑、建议下一轮深挖的地方' },
  },
}

const synthesis = await agent(
  CONTEXT + '\n\n下面是 6 个维度 finder 提出、并经 3 视角对抗核验存活的 finding（已附核验理由与校准严重度）。请作为首席审计做最终综合：\n1. 去重：同一根因合并成一个 cluster。\n2. 排序：按真实资金/安全严重度降序。\n3. 对每条：写清根因、最坏触发场景与后果、修复方向、与已修清单的关系（若是回归指明哪条修复引入）。\n4. 严格复核：凡核验理由暴露 finder 误读代码或后果被夸大，果断剔除。\n5. missed_areas：指出本轮没覆盖、值得下一轮深挖的盲区。\n\nfinding 列表（JSON）：\n' + JSON.stringify(all, null, 2),
  { label: 'synthesis', phase: '综合', schema: SYNTH_SCHEMA, effort: 'xhigh' },
)

return { confirmed: all, synthesis }
