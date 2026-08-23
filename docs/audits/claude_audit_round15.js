export const meta = {
  name: 'crypto-options-audit-round15',
  description: 'BTC inverse short-vol 第十五轮：补跑第十四轮 429 未跑的 premium-tail + strategy-rules 两维度',
  phases: [
    { title: '维度深审', detail: '2 个未跑维度各派 finder' },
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
  '== 已知缺陷清单（全部已修复，不要重复报告）==',
  '- A1-A9 已修；A6/A10-A13 已知低优先未修（分数张期权 / perp market 误报 partial / 空 order_id 撞键 / 时钟阈值 / pickle RCE）',
  '- B1(margin volatile 哨兵)/B2(先期权后 perp) 已修',
  '- C1(margin 多头不计 MM)/F1(OTM 交割费=0)/L1(call_cover capacity rally 扣 matched)/L2(reconcile 释放 cover)/C2(wing 不复活)/C3(reuse 仅 confirmed)/C4(premium 从全量 fills 重建)/C5(expected_cashflow 总余额交叉校验) 已修（第十三轮）',
  '- D1(fills 不截断)/D2(tick 按最终限价重选档)/D3(entry_mark 用全量 fills)/D4(OrderNotConfirmed 携带 partial_fill)/D5(非空组合 MM<=0 fail-closed) 已修（第十四轮）',
  '- 已确认但暂未修的残留（不要重复报，但可质疑修复方向）：R1 walk_forward 折间 equity 重置致 OOS 失真（仅 smoke）、R2 engine _settle_expired_options 无已结算去重守卫（默认主链不触发）',
  '- handoff §0.10 遗留（不报为 bug）：funding/delivery 事件进 live ledger；完整 OrderIntent/Fill/Settlement 归约；orphan 交易所仓位自动重建 lot',
  '',
  '== 你的任务 ==',
  '1. 这两个维度（premium-tail / strategy-rules）至今未经对抗核验，是本轮唯一重点。',
  '2. 也可猎取全新逻辑漏洞（状态机、数量守恒、结算幂等、保证金、双边 wing、回测会计、执行依赖、回滚原子性、时区/边界、整数性、符号、除零、NaN 传播等）。',
  '3. 每条 finding 必须：(a) 给出 file:line；(b) 解释代码当前实际行为（trace 真实路径，不要猜）；(c) 给出具体触发场景（输入/状态序列）；(d) 说明经济/安全后果；并在 failure_scenario 说明为何 140 测试抓不到。',
  '',
  '== 红线（不要报）==',
  '- 已在上述清单的；handoff §0.10 明确遗留不做的；已确认正确的公式；测试已覆盖且行为正确的设计选择；纯风格问题。',
  '- 「synthetic 回测只是 smoke test」这种已知限制。不要建议大重构；聚焦「逻辑错误」。',
  '',
  '基准：140 测试全过、ruff 干净。',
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
          file: { type: 'string' }, line: { type: 'integer' },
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
    key: 'premium-tail-budget',
    label: '溢价池 / tail 预算 / 回滚会计',
    prompt: [
      '维度：PremiumPool 记账、tail 预算约束、回滚的资金对称性。',
      '重点文件：accounting/premium.py、strategy/premium.py（PremiumPool 实现）、step3_substrat.py（_buy_required_tail 的 budget/forced 逻辑、_sell_tail、_manage_tail、_rollback_rejected_opens 的 credit/force_debit 对称性、_execute_strategy_target 的 premium_cursor 顺序、_wings_excluding_settled）、accounting/ledger.py。',
      '深挖方向：',
      '- _buy_required_tail：forced=True 越过 budget 用 force_debit 买 tail；balance 不够会让 premium balance 变负——后续 should_buy_tail/premium.allocate 用负 balance 会怎样？负余额+下一日 credit 是否正确恢复？',
      '- _rollback_rejected_opens：BUY_TAIL 回滚 credit(cost)，但实际买 tail 若走 force_debit（balance 不够），credit 回滚只加回 cost 不还原 forced 标记/overdraft；SELL_TAIL 回滚 force_debit(credit)——若该 sell_tail 实际未产生 credit（_sell_tail old_value<=0 分支不 credit），回滚会凭空 force_debit 把余额减成负。trace _sell_tail old_value<=0 分支与回滚对称性。',
      '- _sell_tail 对 wing 滚动：先 credit old_value 再 del；C2 新增 _wings_excluding_settled 后，tail 拒单回滚的 wings 恢复与 premium 回滚是否仍对称？会不会旧腿既被 credit 又保留？',
      '- premium_cursor：_record_new_premium_events 只追加 pool.ledger[start:]，但回滚的 force_debit/credit 也追加 entry——cursor 偏移是否漏记/重记？',
      '- PremiumSummary.from_ledger 回放所有 PREMIUM_CASHFLOW，sync_pool_from_summary 强制覆盖 pool 余额——回滚事件与原事件交错时回放余额是否等于真实净额？',
      '- premium_events_from_pool_entries 跳过 amount<=0 的 entry：force_debit 产生的负 entry 符号是否一致？',
      '给含数值的会计反例。',
    ].join('\n'),
  },
  {
    key: 'strategy-rules',
    label: '策略规则一致性（regime/trend/止盈/drawdown/选腿）',
    prompt: [
      '维度：策略状态机与规则函数的内部一致性、边界、NaN、符号、回归。',
      '重点文件：strategy/wheel.py（_sell_candidates、_trim_wind_legs、_check_daily_take_profit、_drawdown_dtes、sync_phase、_open_new_short_legs、_remove_leg、_settle_expired_legs）、strategy/trend.py、strategy/drawdown_puts.py、strategy/calendar.py、strategy/vol_attribute.py、strategy/regime.py、strategy/carcass.py、strategy/iv_sizing.py。',
      '深挖方向：',
      '- sync_phase：perp>0 时若无 weekly Call→LONG_PERP，有→SHORT_CALL；daily Call 不算。volatile 下持 daily Call 时 phase 可能仍 LONG_PERP→_sell_candidates 卖 weekly Call，同时已有 daily Call，是否重复卖超 cover？',
      '- _trim_wind_legs：trend==up 平逆风 Call，保留 weekly Call 当 cover；daily Call 在 up 趋势被平——走 _remove_leg 释放 cover？daily Call 也 allocate？释放对称性。',
      '- _check_daily_take_profit 与 _trim_wind_legs 顺序：同日先止盈 daily Put 再因 trend==down 平另一 daily Put——_sell_drawdown_candidates 又开新 Put（handoff P1-4 close/reopen）。检查是否已修（cooldown）；若未修是否算新 finding？',
      '- _drawdown_dtes：跌越深期限越短（martingale），_has_leg 去重按 tenor——同 tenor 不同 DTE 会被误判已存在跳过？',
      '- calendar.pick_sell_leg：daily 选 dte<=daily_max_dte 优先最短——dte=0 会被选（min_hours_to_expiry 才挡）。默认 min_hours_to_expiry 是否>0？',
      '- _sell_candidates 的 trend 过滤：up 移除所有 C、down 移除所有 P——与 _trim_wind_legs 方向是否一致（文档/代码/趋势三者）。',
      '- iv_contract_multiplier / carcass：NaN atm_iv 传播；detect_carcass 阈值边界。',
      '- _open_new_short_legs：not (iv_rank>=iv_rank_min) 防 NaN——其他用 iv_rank 的地方（日志）是否 NaN-safe？',
      '- prefer_tenor / vol_tenor_bias：price_history 含 NaN 返回什么？',
      '给规则触发反例（含 NaN/边界）。',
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
      '重复/已处理检查：确认该问题不在已修清单（A1-A13/B1/B2/C1-C5/F1/L1/L2/D1-D5）、未被近期修复覆盖、未被现有 140 测试断言覆盖；若已被处理则判 invalid。',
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
  return { confirmed: [], note: '两维度所有 finding 均被对抗核验驳回或判 invalid' }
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
  CONTEXT + '\n\n下面是 premium-tail / strategy-rules 两维度 finder 提出、并经 3 视角对抗核验存活的 finding。请作为首席审计做最终综合：去重、按严重度降序、对每条写清根因/最坏场景/修复方向/与已修清单的关系；严格复核剔除误读或夸大的；missed_areas 指出仍存疑处。\n\nfinding 列表（JSON）：\n' + JSON.stringify(all, null, 2),
  { label: 'synthesis', phase: '综合', schema: SYNTH_SCHEMA, effort: 'xhigh' },
)

return { confirmed: all, synthesis }
