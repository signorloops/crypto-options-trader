export const meta = {
  name: 'crypto-options-audit-round16',
  description: 'BTC inverse short-vol 第十六轮：深入更多维度——perp 执行器 / wheel 结算深审 / margin 场景 / backtest 引擎 / data-config-IO / 近期修复回归',
  phases: [
    { title: '维度深审', detail: '6 个新维度各派 finder' },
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
  '== 已修清单（不要重复报告）==',
  '- A1-A9 已修；A6/A10-A13 已知低优先未修（分数张期权 / perp market 误报 partial / 空 order_id 撞键 / 时钟阈值 / pickle RCE）',
  '- B1(margin volatile 哨兵)/B2(先期权后 perp) 已修',
  '- C1/C2/C3/C4/C5/F1/L1/L2 已修（第十三轮）',
  '- D1(fills 不截断)/D2(option tick 按最终限价重选档)/D3(entry_mark 全量 fills)/D4(OrderNotConfirmed 携带 partial_fill)/D5(非空组合 MM<=0 fail-closed) 已修（第十四轮）',
  '- R1(walk_forward 折间复利)/R2(engine settled-set 守卫) 由另一路处理，不要重复报',
  '- handoff §0.10 遗留（不报为 bug）：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot',
  '',
  '== 你的任务 ==',
  '1. 本轮 6 个维度覆盖此前从未对抗核验的区域，是唯一重点。',
  '2. 每条 finding 必须：(a) 给出 file:line；(b) 解释代码当前实际行为（trace 真实路径，不要猜）；(c) 给出具体触发场景（输入/状态序列，含数值）；(d) 说明经济/安全后果；并在 failure_scenario 说明为何现有测试抓不到。',
  '',
  '== 红线（不要报）==',
  '- 已在上述清单的；handoff §0.10 明确遗留的；已确认正确的公式；测试已覆盖且行为正确的设计选择；纯风格问题；「synthetic 回测只是 smoke」这种已知限制。不要建议大重构；聚焦「逻辑错误」。',
  '',
  '基准：140+ 测试全过、ruff 干净。',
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
          title: { type: 'string' }, file: { type: 'string' }, line: { type: 'integer' },
          severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          summary: { type: 'string' }, failure_scenario: { type: 'string' },
          why_novel: { type: 'string' }, why_tests_miss: { type: 'string' },
        },
      },
    },
  },
}

const VERDICT_SCHEMA = {
  type: 'object', additionalProperties: false,
  required: ['is_real', 'confidence', 'lens', 'reasoning', 'corrected_severity'],
  properties: {
    is_real: { type: 'boolean' }, confidence: { type: 'number' },
    lens: { type: 'string' }, reasoning: { type: 'string' },
    corrected_severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low', 'invalid'] },
  },
}

const DIMENSIONS = [
  {
    key: 'perp-executor',
    label: '永续执行器（grid/limit/market 超时/取整/张数）',
    prompt: [
      '维度：deribit/perp.py 的实盘 perp 下单——限价 grid、market 单超时、张数换算、reduce_only 拆单。',
      '重点文件：deribit/perp.py（全部：_round_price_to_tick、_limit_price、execute_plan、plan_contracts、get_position、fetch_spec_from_api、reconcile_after_transient 调用）。',
      '深挖方向：',
      '- _round_price_to_tick 是否存在与 option D2 同类的「选档基准不一致」？perp tick 也有 tick_size_steps 分档吗？buy/sell 取整方向（ceil/floor）对 inverse perp 价格（很大数值，如 100000）是否正确？',
      '- _limit_price 用 ask/bid-or-mark：宽价差或 stale mark 时限价是否可成交？mark stale（断网/延迟）会让限价挂在错误位置吗？',
      '- market 单 + 读超时（A10）：execute_plan 用 market 单时，wait/reconcile 走 get_open_orders 扫描找不到秒成 market 单 → 误报 partial；A10 已知未修，但检查 execute_plan 的 market 路径是否还有别的（如重试幂等、重复下单）。',
      '- plan_contracts 反转拆单（current 与 target 异号 → 平旧+开新两片）：两片的 reduce_only/方向是否正确？inverse perp 张数换算 btc*spot/10 在 spot 剧烈变动时是否产生零或负？',
      '- get_position：private/get_position 的 size 解析（USD/base → 张数 /contract_size_usd）；size 缺失/None/异常值（如 NaN、字符串）是否崩溃或误判？',
      '- fetch_spec_from_api：contract_size_usd/settle_ccy 解析；缺失字段回退本地配置是否一致？',
      '- execute_plan 幂等：失败重试是否重复下单（非 idempotent）？order_id 去重？',
      '给执行序列反例（含数值）。',
    ].join('\n'),
  },
  {
    key: 'wheel-settlement-deep',
    label: 'Wheel 结算/lot 深审（Phase1/2、put_takeover、basis_strike、release 对称）',
    prompt: [
      '维度：strategy/wheel.py 的到期结算与 lot 账本深审——多 lot、多到期、basis_strike、_remove_leg 释放对称、reduce_lots_on_itm_call 顺序。',
      '重点文件：strategy/wheel.py（_settle_expired_legs 的 Phase1/Phase2、_remove_leg、_open_short、put_takeover、basis_strike 赋值）、strategy/lots.py（allocate_call_cover FIFO / release_call_cover LIFO / reduce_lots_on_itm_call / close_lots_when_perp_flat 配对）。',
      '深挖方向：',
      '- _settle_expired_legs Phase1/Phase2 顺序：先处理 call_close 还是 put_takeover？同日多笔到期（call ITM + put ITM）时 perp_contracts 增减与 lot 状态机是否一致？',
      '- put_takeover 多笔 lot：basis_strike 取最后一笔（basis=leg.strike）覆盖前面——多不同行权价 Put 同日到期时 basis 错误，影响后续 call_cover_capacity / perp reference？',
      '- _remove_leg 对 C 腿 release_call_cover vs 对 P 腿不 release：P 腿平仓时是否应触发 lot 关闭/缩减？release_call_cover(LIFO) 与 allocate(FIFO) 在多 lot 部分平仓后 matched/remaining 是否满足 0<=matched<=remaining？给多 lot 数值反例。',
      '- reduce_lots_on_itm_call 注释说 matched 已在 _remove_leg release，但 _settle_expired_legs 的 ITM Call 路径是否真的先 _remove_leg 再 reduce？顺序错会 double-count 或漏减？',
      '- close_lots_when_perp_flat 把所有 lot 强制 closed，但若随后 inverse perp 因 spot 回落需要重新表达敞口，lot 已永久 closed 会不会导致后续 Call 无法 allocate cover（误判裸空）？',
      '- allocate_call_cover FIFO 跨多 lot：第一 lot remaining 耗尽前不碰第二 lot；release LIFO 从最后开仓的 lot 释放——多次开/平/部分平后，某 lot 是否可能出现 matched>remaining（不变量违反）？',
      '给多 lot 守恒反例（含数值）。',
    ].join('\n'),
  },
  {
    key: 'margin-scenario-deep',
    label: '保证金场景深审（shock 网格/skew/time/delta 符号/inverse 发散）',
    prompt: [
      '维度：models/margin.py 的场景风险模型——scenario_shock_loss 网格完备性、_stress_core delta 符号、tail_mm_offset/spread_cap 在 inverse 下的有效性、itm_put_mm_factor。',
      '重点文件：models/margin.py（scenario_shock_loss_btc、_stress_core、_tail_hedged_short_put_mm、size_short_leg、estimate_portfolio_mm、mm_headroom_btc）。',
      '深挖方向：',
      '- scenario_shock_loss_btc 只扫 spot 维（DEFAULT_SPOT_SHOCKS），vol/time/skew 不变——但 mark 是当前 vol 的函数，spot 冲击下不重估 vol→tail/short 的 mark 与 payoff 口径不一致；高 vol 下 short put 的真实崩盘损失被低估？这是 handoff P1-2 已知限制，检查是否有具体可达的数值缺口。',
      '- _stress_core：price_mult=1+price_shock/max(1-delta,0.05)，Put delta 为负用 1-delta；但 quote.delta 可能 None→0.25、可能正数（数据错误）；max(1-delta,0.05) 当 delta>0.95 取 0.05→price_mult 暴涨（1+0.175/0.05=4.5x）。检查 delta 符号/边界假设是否被守卫。',
      '- _tail_hedged_short_put_mm 的 spread_cap=(width_btc+contingency)*covered，width_btc=(K_short-K_tail)/spot；inverse 下真实最大 BTC 损失随 spot 变化（handoff P0-1：(K-L)/S 随 S→0 发散）——spread_cap 在 spot 暴跌时是否真能 cap 住 BTC 计价损失？给 S→较低值时的数值反例。',
      '- size_short_leg：unit_mm=max(unit_span,unit_shock)；C1 删除多头 MM 后，unit_shock=portfolio(trial_with)-base 里 tail mark 两边抵消（OK），但 headroom=current_mm 被降低（少了 tail mark）→ max_by_margin 增大。是否在 shock 分量未覆盖的场景下过度放宽定仓？',
      '- itm_put_mm_factor=0.45：ITM short put 折价近似，但深度 ITM（delta→-1）时 +F 远期属性更强，0.45 是否仍合理？过低保会让深度 ITM 卖 put 定仓过大？',
      '给数值反例（如 spot 100k/90k short put + 60D tail 的真实 shock loss vs 代码估计）。',
    ].join('\n'),
  },
  {
    key: 'backtest-engine-deep',
    label: '回测引擎深审（funding/perp-MTM/delivery/前视/NAV/gross_exposure）',
    prompt: [
      '维度：backtest/engine.py 的资金流与会计深审——funding 计提、perp MTM、delivery cashflow、mark 矩阵前视、gross_exposure、NAV 双计。',
      '重点文件：backtest/engine.py（_record_perp_funding、_record_perp_mtm、_record_option_mtm、_rebalance_options、_resolve_delivery_price、_is_expiry、_gross_exposure、run 主循环顺序）、backtest/metrics.py。',
      '深挖方向：',
      '- _record_perp_funding：elapsed_days=(current-prev).total_seconds/86400；数据 gap（周末/缺日）elapsed>1 → funding 按 ratio 计。但 funding_rates_8h 是每 8h 一个 rate，代码是否把 elapsed_days 当成「8h rate × 天数」而非「积分每个 8h 区间的实际 rate」？若某 8h 区间 rate 跳变（如 0→0.001），连续计提 vs 离散积分偏差？',
      '- _record_perp_mtm：perp 浮盈亏每日进 cash；_record_option_mtm 用 prev→curr marks；结算日 settlement 先归零再 MTM 跳过。检查结算日最后一跳（prev_mark→delivery payoff）是否漏掉/多算 mark-to-payoff jump？',
      '- _resolve_delivery_price：回退 raw_spot 到期日值，但 spot 是决策时刻 09:00，交割价是 07:30-08:00 TWAP——proxy 偏差；allow_delivery_price_proxy 默认是否合理？缺失抛 DeliveryPriceMissingError 是否在 walk-forward 路径中断？',
      '- _is_expiry：比较 expiry_str==date；结算发生在到期日次日（迟到行情）时 _is_expiry=False → 收 trade fee（到期交割不该收 trade fee）。',
      '- mark 矩阵 ffill：marks.reindex(...).ffill() 沿时间向前填（非未来），OK；但 marks 来自 step1 合成，是否在 t 日用了 t+1 信息（look-ahead）？追 mark 生成（build_mark_matrix）。',
      '- _gross_exposure：收 prev_marks 还是 curr_marks？注释说移到 rebalance 后，但函数签名仍收 prev_marks——确认没用陈旧值低估敞口。',
      '- NAV=cash+option_value：perp 价值全经每日 MTM/funding 进 cash，option_value 只含期权 mark；检查 funding/MTM 与 settlement 在同日的 cash 重叠计盈亏？',
      '给会计双计/漏计的数值反例。',
    ].join('\n'),
  },
  {
    key: 'data-config-io',
    label: '数据/配置/IO（step1 合成/cache/pickle、historical bundle、config schema）',
    prompt: [
      '维度：数据生成、缓存、配置校验、序列化 IO——前视、日历、pickle 安全、配置一致性。',
      '重点文件：step1_data.py（合成链生成、bdate_range vs 7×24、pickle cache A13、symbol 解析）、data/historical.py（HistoricalMarketBundle save/load、cache 互转）、data/deribit_history.py、config/schema.py + config/default.yaml（默认值、校验、字段冲突）。',
      '深挖方向：',
      '- step1 合成链：是否用 pandas.bdate_range（工作日）而非 7×24 自然日？BTC/Deribit 7×24，bdate_range 会丢周末到期/行情 → 回测日历错。handoff P0-4 已记，检查是否已修。',
      '- 合成链 strike 网格、IV 注入：同 K/expiry 对 Put 人工加固定 IV 是否破坏 call-put parity？60D 12-delta tail 实际只能找到 ~28-delta（网格太浅）？',
      '- pickle.load cache（A13 已知 RCE）：本地信任边界；研究原型可接受，但确认 cache 路径是否可被外部写入。',
      '- HistoricalMarketBundle save/load：版本字段、向后兼容；load 旧 bundle 缺字段是否崩溃或静默用错值？cache 互转（synthetic↔historical）是否丢数据？',
      '- config/schema.py：默认值是否与 default.yaml 一致？margin_config_from_dict 的默认（如 new_risk_limit_volatile=min(ceiling,0.05)）是否在 schema 体现？遗漏字段是否静默用错默认？',
      '- config/default.yaml：decision_hour_utc、rebalance_threshold、min_order_value 等默认是否安全？decision_hour_utc<8 会触发 _is_expiry 死代码（结算前决策）——有配置级守卫吗？',
      '- symbol 解析（parse_option_symbol）：异常 symbol（日权/月权/非标准）是否被正确解析或静默误判？',
      '给数据/配置反例。',
    ].join('\n'),
  },
  {
    key: 'recent-fixes-regression',
    label: '回归对抗：D1–D5 + R1/R2 修复是否引入新缺陷',
    prompt: [
      '维度：专门质疑第十四轮 D1–D5（及 R1/R2 若已落地）修复代码本身。修复代码是最新、最少经对抗检验的。',
      '重点文件与修复：',
      '- D1 run_trade.py:211 移除 fills [-1000:] 截断。质疑：fills 列表现在无界增长，LiveExecutionState blob 体积；save/load 大 blob 是否有性能/内存问题？all_fills 重建 premium 时 ledger 全用 decision_date（丢历史 date/reason）——下游 journal/报告是否依赖 ledger date？',
      '- D2 deribit/executor.py 拆 _instrument_rules + _select_tick + 自洽循环。质疑：自洽循环 for _ in range(2) 是否真能收敛所有分档（非单调档位）？_select_tick 对 above_price 缺失/NaN step 的边界？buy ceil 后 limit_price 落新档但循环只重选一次是否够？sell 方向 raw_price 下行落入更细档，循环是否误改？',
      '- D3 execution/strategy_state.py entry_mark 用 effective_fills。质疑：effective_fills 跨多腿同 instrument 的 VWAP 会混批（leg1 已平 + leg2 开仓同 symbol）→ entry_mark 错算？与 premium 同源后是否引入新的双计路径？',
      '- D4 execution/orders.py OrderNotConfirmed.partial_fill + executor handler。质疑：_capture_partial_fill 取消后 get_order_state 失败返回 None → 部分成交仍丢失（降级但未完全堵）；handler 记录 partial_cancelled 但 plan.executed 仍 False → run_trade 落 partial，下一轮 retry 时该部分成交是否被重复计入（new_fills 去重 vs confirmed_orders 重复）？',
      '- D5 run_trade.py _projected_margin_allowed 非空 MM<=0 fail-closed。质疑：target 全是 perp（无期权）时 simulate_portfolio_mm 返回 0 是否被误判为异常拦截？plan 模式 warn+True 是否仍放行错误计划？下界只查 <=0，api 返回极小正数（如真实 MM 0.8 返回 0.001）仍放行——下界是否够？',
      '- R1 walk_forward 折间复利（若已落地）：链接 equity 的 growth_factor 累乘在亏损折是否正确（负 equity？）；equity_usd/cumulative_return 重算是否一致；fold 间 index 重叠去重？',
      '- R2 engine settled-set 守卫（若已落地）：settled key 用 (symbol, expiry) 还是仅 symbol？同 symbol 不同 expiry（重新上市）是否被误拦？守卫持久化跨 fold 是否泄漏？',
      '要求：trace 真实修复代码，给含数值的反例证明修复引入新问题（或确认健全）。',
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
      '重复/已处理检查：确认该问题不在已修清单（A1-A13/B1/B2/C1-C5/F1/L1/L2/D1-D5/R1/R2）、未被近期修复覆盖、未被现有测试断言覆盖；若已被处理则判 invalid。',
      '可复现性+严重度校准：构造最小触发输入验证后果，并按真实资金/安全影响重新定级。',
    ]
    return parallel(review.findings.map((f) => () =>
      parallel(lenses.map((lens) => () =>
        agent(
          CONTEXT + '\n\n你是对抗式核验者，采用视角：' + lens + '\n\n待核验 finding（来自「' + review.label + '」维度）：\n' + JSON.stringify(f, null, 2) + '\n\n请实际 Read 相关 file:line 与周边代码 trace。判断该 bug 是否真实可触发（is_real）、置信度、是否已被处理或属已知、以及校准后的严重度。严格怀疑：默认倾向除非代码确凿证明，否则标 invalid 或降级。',
          { label: 'verify:' + review.dim, phase: '对抗验证', schema: VERDICT_SCHEMA, effort: 'high' },
        )
      )).then((vs) => ({ finding: f, verdicts: vs.filter(Boolean) }))
    )).then((pairs) => ({ dim: review.dim, label: review.label, verified: pairs.filter(Boolean) }))
  },
)

const all = []
for (const r of reviewed.filter(Boolean)) {
  for (const pair of r.verified) {
    const verdicts = pair.verdicts
    const real = verdicts.filter((v) => v && v.is_real).length
    const total = verdicts.length
    const invalid = verdicts.filter((v) => v && v.corrected_severity === 'invalid').length
    if (real >= 2 && invalid <= 1) {
      const sevRank = { critical: 4, high: 3, medium: 2, low: 1, invalid: 0 }
      const sevs = verdicts.map((v) => v.corrected_severity).filter((s) => s && s !== 'invalid')
      const corrected = sevs.length
        ? sevs.sort((a, b) => sevRank[b] - sevRank[a])[Math.floor(sevs.length / 2)]
        : pair.finding.severity
      all.push({
        ...pair.finding,
        dim: r.dim, dim_label: r.label,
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
  return { confirmed: [], note: '6 维度所有 finding 均被对抗核验驳回或判 invalid' }
}

const SYNTH_SCHEMA = {
  type: 'object', additionalProperties: false, required: ['clusters', 'missed_areas'],
  properties: {
    clusters: {
      type: 'array',
      items: {
        type: 'object', additionalProperties: false,
        required: ['rank', 'severity', 'title', 'files', 'root_cause', 'failure_scenario', 'fix_direction', 'related_known'],
        properties: {
          rank: { type: 'integer' }, severity: { type: 'string', enum: ['critical', 'high', 'medium', 'low'] },
          title: { type: 'string' }, files: { type: 'array', items: { type: 'string' } },
          root_cause: { type: 'string' }, failure_scenario: { type: 'string' },
          fix_direction: { type: 'string' }, related_known: { type: 'string' },
        },
      },
    },
    missed_areas: { type: 'string' },
  },
}

const synthesis = await agent(
  CONTEXT + '\n\n下面是 6 维度 finder 提出、并经 3 视角对抗核验存活的 finding。请作为首席审计做最终综合：去重、按严重度降序、对每条写清根因/最坏场景/修复方向/与已修清单的关系（若是回归指明哪条修复引入）；严格复核剔除误读或夸大的；missed_areas 指出仍存疑处。\n\nfinding 列表（JSON）：\n' + JSON.stringify(all, null, 2),
  { label: 'synthesis', phase: '综合', schema: SYNTH_SCHEMA, effort: 'xhigh' },
)

return { confirmed: all, synthesis }
