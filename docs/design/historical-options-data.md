# 真实历史期权链数据方案调研与接入评估

> 调研日期：2026-12-13（仅做公开资料与 API 元数据调研，未注册、未购买、未连接主网下单）<br>
> 目标：为本项目的 `data.source: historical`（`data.historical_path` → `HistoricalMarketBundle` → `run_walk_forward.py --bundle`）选定真实 Deribit BTC 历史期权链数据源，替代仅作 smoke test 的 GARCH 合成数据，支撑 BTC 本位 Wheel + 远期翼套保策略的样本外收益评估与参数敏感性分析（如 `stress_sigmas` / `stress_vol_floor` / `call_delta` / `put_delta`）。

---

## 1. 本项目对历史数据的硬约束（先看需求再选源）

从代码（`data/historical.py`、`step1_data.py`、`data/factors.py`、`strategy/wheel.py`、`strategy/tail.py`、`backtest/engine.py`）反推，一个可信的 `HistoricalMarketBundle` 目录必须满足以下约束：

### 1.1 目录结构与文件格式

```text
<bundle>/
  manifest.yaml           # source, n_days, n_snapshots, has_funding_8h, has_delivery_prices, ...
  underlying_close.csv    # 日期索引, BTC 指数价（决策时刻 08:00–09:00 UTC，禁止日 K 收盘价）
  funding_8h.csv          # 日期索引, rate_8h（BTC-PERPETUAL 日均 8h funding rate）
  delivery_prices.csv     # 日期索引, price（每日 08:00 UTC 交割 30 分钟指数 TWAP）
  snapshots.pkl           # pickle 序列化的 list[OptionChainSnapshot]（每日 1 帧，约 09:00 UTC）
```

> **写入完整性（审计 B-20）**：`save_bundle` 先把整代文件写进 `<bundle>/.bundle-staging/` 并校验，再原子写 `.bundle-commit.json` 提交标记，最后逐个原子替换（`manifest.yaml` 最后）。`manifest.yaml` 的 `files` 记录各数据文件 sha256，`load_bundle` 校验，校验和不符（半写或混用）即拒绝。保存后手工放入、未列入 `files` 的 `funding_8h.csv` / `delivery_prices.csv` 照常加载并告警；重新导出时辅助数据为空会删除旧 CSV。公开归档目录损坏时，`archive_deribit_snapshot.py` 以退出码 3 退出（`run_public_archive_daily.sh` 不再重试），可用 `--rebuild-from-daily` 离线从 `daily/` 重建。

> **实现注意**：`data/historical.py` 文件头注释仍写着 `snapshots.parquet`，但 `save_bundle` / `load_bundle` 实际读写的是 `snapshots.pkl`。构建脚本应直接调用 `data.historical.save_bundle()`，不要手工拼目录。

### 1.2 `OptionQuote` 关键字段与口径

| 字段 | 必需程度 | 项目内消费方 | 口径与常见坑 |
|------|----------|--------------|--------------|
| `raw_symbol` / `underlying` / `expiry_str` / `strike` / `option_type` | **必需** | 全链路 | `expiry_str` 为 `YYYYMMDD`；`option_type` 为 `"C"` / `"P"` |
| `mark_price` | **必需** | 盯市估值、回测成交基准价、止盈、压力测试 | **BTC 计价**（非 USD） |
| `mark_iv` | **必需** | 30 天常数期限 ATM IV、`iv_rank`、压力波动率 | **小数**（如 `0.65`）；Deribit / Tardis 原始为百分数（`65.0`），须 `/ 100.0` |
| `bid_price` / `ask_price` | **强必需** | `wheel.max_entry_spread_pct`（0.15）、`tail.max_entry_spread_pct`（0.20）、捡尸体价差阈值 | **缺 bid/ask 直接跳过开仓与买翼**；只靠成交记录无法还原无成交远虚值合约的盘口 |
| `delta` | **必需** | 短腿 0.25δ / 翼 0.12δ 选合约、压力乘数 | 有符号（Call > 0, Put < 0）；若源缺失可用 `models/option_math.py::black_scholes_delta` 按 `mark_iv` 补算 |
| `index_price` | **必需** | `validate_spot_alignment` 防前视校验 | 须与 `underlying_close.csv` 同日偏差中位数 ≤ 1%、最大 ≤ 8%，否则拒绝加载 |
| `timestamp` | **必需** | 快照按日归并、精确定价剩余小时数 | tz-aware UTC，须取 **09:00 UTC 左右**（08:00 交割之后），与 `wheel.decision_hour_utc: 9` 对齐 |
| `expiration_timestamp` | 建议提供 | `is_settled` 交割时刻判定 | tz-aware UTC（Deribit 为到期日 08:00 UTC；缺失时自动回退） |
| `creation_date` | 可选 | `backtest/engine.py` 区分「周五到期的日权」与周权（交割费 0 vs 0.00015 BTC） | Tardis/CoinAPI CSV 不含上市日；缺失时自动回退「非周五=daily、周五=非 daily」启发式，对回测影响极小 |
| `bid_size` / `ask_size` / `open_interest` / `volume` / `gamma` / `vega` / `theta` | 可选 | 诊断与扩展研究 | 有则填，无则 `None` |

### 1.3 最小样本长度要求

- `factor.iv_rank_window` 默认 **60 天**（`historical` 源目前未把外部 `iv_history` / DVOL 存入 bundle，IV rank 由快照自身计算，前 60 天为 warm-up）。
- `walk_forward` 默认 `train_days=60, test_days=20, step_days=20`。
- 若要覆盖不同市场机制（牛市趋势、急跌崩盘、低波盘整、高波均值回归），正式样本外验证至少需要 **1–2 年（365–730 天）**，理想为 **3–4 年（如 2022–2026，覆盖 LUNA/FTX 极端崩盘 + 2023 低波 + 2024–2026 趋势与震荡）**。

---

## 2. 候选数据源逐项对比

### 2.1 总览对比表

| 方案 | 历史覆盖（Deribit BTC 期权） | 是否含盘口 bid/ask + IV/Greeks | 数据格式与交付 | 公开参考成本（USD） | 接入 `HistoricalMarketBundle` 工作量 | 适合场景 |
|------|------------------------------|-------------------------------|----------------|---------------------|--------------------------------------|----------|
| **1. Tardis.dev (`options_chain`)** | **2019-03-30 至今**（T-1 日更，实测 API 元数据截至 2026-12-13） | **全含**（全活跃合约 bid/ask/size、mark_price、mark_iv、underlying_price、delta/gamma/vega/theta/rho、OI） | 每日单文件 `OPTIONS.csv.gz`（tick 级），Python `tardis-dev` SDK；每月 1 日**免费无需 Key** | Solo All Exchanges **$1,200/月**（月付含近 4 月；季付 $3,600 含 12 月；年付含 4 年）；Academic **$650/月**；无一次性买断 | **低（约 1–2 人日）**：流式截取每日 09:00 UTC 前最后一条快照 + 字段映射 + Deribit 补交割价/funding | **正式回测首选**（数据完整度最高、与本项目 1:1 对齐） |
| **2. Deribit 官方历史 API（`history.deribit.com` + 公共 REST）** | 成交 `trades` 回溯至 2018+；交割价 / funding / DVOL（2021-03 起）均可用 | **无历史盘口快照、无未成交合约报价**；单笔成交含 `price/mark_price/iv/index_price` | JSON-RPC 2.0 REST（免费，需分页与限速控制） | **$0**（完全免费、无需实盘主网账号） | 辅助数据（交割价/funding/DVOL）：**极低（0.5 天，项目已有 `data/deribit_history.py`）**；从成交重构期权链：**高（3–5 天）且有结构性失真** | **权威免费辅助源**（必用：补交割价/funding/DVOL）；**不适合**单独替代真实盘口期权链 |
| **3. CoinAPI Flat Files（S3 `T-QUOTES` + `Metrics V2`）** | 覆盖多年 Deribit BTC 期权历史（具体起止按 SKU 略有差异，购前需列 S3 前缀确认） | **分 SKU 覆盖**：`T-QUOTES` 含 bid/ask，`Metrics V2` 含 mark_price / index_price / OI / funding / Greeks / IV | S3 兼容按小时分区的 `.csv.gz` Flat Files | **按 GiB 阶梯计费**（Quotes $8→$2/GiB、Metrics $16→$2/GiB）或 **Committed 64/256**（$64/$256 月付、可单月回填后取消） | **中（约 2–4 人日）**：只拉每日 `08`–`09` UTC 小时分区，合并 Quotes 与 Metrics V2，补算缺失 delta/IV | **中等预算替代**（不想花 $1,200+/月时的务实商用方案） |
| **4. Kaiko / Amberdata（含原 GVOL）** | 机构级全量历史（含曲面、Greeks、交割） | 全含（含聚合波动率曲面与 Greeks） | REST / CSV / Snowflake / Databricks | **非公开企业报价**（通常年付数千至数万美元级） | 中（视具体交付表结构，约 2–3 人日） | 机构团队；**个人/小团队性价比过低，不推荐** |
| **5. Laevitas** | 侧重期权分析指标、流向、OI 与波动率历史 | 偏汇总分析指标，逐合约全链盘口并非核心交付 | Web / REST API（定制报价） | 中高（定制 API 套餐） | 中高（未必能直接产出全行权价 `bid/ask` 快照） | 市场情绪/资金流研究；**不适合本项目逐合约回测** |
| **6. 开源 / 社区数据集（Kaggle / GitHub 爬虫 / HuggingFace）** | 零散时间段，多为单月或历史成交爬虫（如 `RiveChen/deribit-historical-data`、`coinmetrics/terifi`） | 普遍缺完整历史盘口 `bid/ask`、缺连续多年覆盖或维护停滞 | CSV / Parquet / SQLite | **$0** | 中高（数据清洗、缺口审计、口径核验成本高） | 仅适合验证转换脚本或局部案例，**不可用于正式收益结论** |
| **7. 自建日频快照采集（本项目 `step1_data.py` 定时落盘）** | **仅能从部署日起向前积累**（无过去历史） | **100% 完整且与实盘代码零偏差**（直接调用 `fetch_deribit_option_chain`，含 `creation_date`、`expiration_timestamp`、真实 bid/ask） | 直接落盘为 `OptionChainSnapshot` / `HistoricalMarketBundle` | **$0**（本地 cron 或 GitHub Actions 免费额度，仅调公开只读行情接口） | **极低（约 0.5 人日）**：每天 09:00 UTC 跑一次公开行情抓取并归档 | **必做长期基建**（零成本积累未来 6–12 个月 100% 真实同源回测数据） |

---

### 2.2 重点方案细节拆解

#### A. Tardis.dev（`deribit` / `options_chain`）

1. **覆盖范围**（已通过公开只读接口 `https://api.tardis.dev/v1/exchanges/deribit` 核验）：
   - `OPTIONS` 支持 `options_chain`、`quotes`、`trades`、`book_snapshot_5/25` 等；起止时间 `2019-03-30` 至当前日期（T-1）。
   - `BTC-PERPETUAL` 同区间提供 `derivative_ticker`（含 `funding_rate`、`index_price`、`mark_price`）。
2. **数据格式与字段**：
   - 文件命名：`deribit_options_chain_YYYY-MM-DD_OPTIONS.csv.gz`（每日 1 个压缩 CSV，汇总全市场活跃期权 tick 更新）。
   - 关键列：`exchange`, `symbol`, `timestamp`（微秒 UTC）, `local_timestamp`, `type`（`call`/`put`）, `strike_price`, `expiration`（微秒 UTC）, `open_interest`, `last_price`, `bid_price`, `bid_amount`, `bid_iv`, `ask_price`, `ask_amount`, `ask_iv`, `mark_price`, `mark_iv`, `underlying_index`, `underlying_price`, `delta`, `gamma`, `vega`, `theta`, `rho`。
   - **重要口径细节**：
     - 文件包含 BTC、ETH、USDC 等全部 Deribit 期权，需按 `symbol.startswith("BTC-")` 且排除 `BTC_USDC-`（除非明确研究线性合约）过滤出币本位 BTC 反向期权。
     - `mark_iv` / `bid_iv` / `ask_iv` 为百分数，须 `/ 100.0` 转小数；`underlying_price` 是对应到期合约的远期期货标的价格，而 `validate_spot_alignment` 期望现货指数价——建议优先同时核对 `BTC-PERPETUAL` / Deribit 交割价，或用最近到期/交割价作 `underlying_close.csv`（远期基差超过 1% 时若直接把远期价填入 `index_price` 可能触发对齐偏差）。
     - 原始 `options_chain` 是全天 tick 流（单日压缩体量可达数十至数百 MB），但本项目只需每日 **09:00:00 UTC** 一帧横截面快照：转换脚本应**流式逐行读取 `.csv.gz`**（遇到 `timestamp > 09:00:00 UTC` 即停止扫描当日文件，维护每个 `symbol` 在 `[08:30, 09:00]` 窗口内最新一条记录），单日内存占用 < 20 MB，1 年压缩后的 `snapshots.pkl` 仅约几十 MB。
3. **成本结构与限制**：
   - **Solo 个人版**（仅限个人、提供 CSV 下载、不含 Replay API）：All Exchanges **$1,200/月**（Perpetuals-only $700/月不含期权）。
   - **历史回溯深度与付费周期绑定**：月付仅开放最近 **4 个月**（刚够 60 天 warm-up + 2 个月测试，**不够**做多机制 walk-forward）；季付（$3,600）开放 **12 个月**；年付开放 **4 年**。
   - **Academic 学术版**（需有效大学邮箱 `.edu`/`.ac.*`）：All Exchanges **$650/月**（按季/年付）。
   - **不支持一次性单段购买或单交易所单独定价**。
   - **免费样本**：每月 1 日全量 CSV 永久免费、无需注册与 API Key，可直接用来开发和测试转换管道。
4. **接入工作量（约 1–2 人日）**：
   - 新增 `scripts/import_tardis_bundle.py`（流式截帧 + 合约过滤 + 单位归一化 + 调用 `save_bundle`）；
   - 配套拉取 Deribit 免费 `delivery_prices.csv` 与 `funding_8h.csv` 并入同一 bundle；
   - 在免费 1 日样本上补单元测试，验证 `load_bundle` + `validate_spot_alignment_from_cfg` + `step2`–`step4` 端到端通过。

#### B. Deribit 官方历史数据（`history.deribit.com` + 公共 REST）

1. **官方公开接口能提供什么（均免费、公开只读）**：
   - `public/get_delivery_prices`：每日 08:00 UTC 交割价（30 分钟 TWAP），**本项目 `data/deribit_history.py::fetch_delivery_prices` 已实现**。
   - `public/get_funding_rate_history`：`BTC-PERPETUAL` 历史资金费率，**`fetch_funding_rate_history` 已实现**（注：单次 `count` 有上限，长跨度需按时间窗分页）。
   - `public/get_volatility_index_data`：DVOL（30 天常数期限 IV 指数，2021-03 起），**`fetch_dvol_history` 已实现**。
   - `history.deribit.com/api/v2/public/get_last_trades_by_currency_and_time`：全历史逐笔成交（含 `instrument_name`, `price`, `mark_price`, `iv`, `index_price`, `amount`, `direction`, `timestamp`，`include_old=true`）。
   - `public/get_instruments`（`expired=true`）：仅保留近期过期合约，无法查几年前已过期合约的 `creation_timestamp`。
2. **为什么不能单独作为本项目主回测数据源**：
   - **没有历史盘口（bid/ask）**：Deribit 官方 REST 不提供历史 orderbook / ticker 快照。本项目在 `config/default.yaml` 中硬性启用了 `wheel.max_entry_spread_pct: 0.15` 与 `tail.max_entry_spread_pct: 0.20`（缺 bid/ask 直接跳过交易）。
   - **远虚值保护翼与非活跃行权价严重缺数**：策略需要买 60 DTE、0.12 delta 的远期 Put/Call 翼，这些合约在某日 09:00 UTC 前后可能数小时甚至一整天零成交。用当日成交拼横截面，要么缺合约（导致策略漏买保护翼、触发强制套保拒单），要么混入 10 小时前的陈旧成交价（引发前视或价差失真）。
   - 若强行从成交拟合 SVI/BS 隐含波动率曲面并人为补设价差，实质上又退回半合成假设，失去了「真实盘口冲击 + 真实远虚值翼定价」的核心验证价值。
3. **正确定位**：
   - **必用作所有付费期权链源的免费辅助数据源**：直接复用 `data/deribit_history.py` 生成权威 `delivery_prices.csv`（满足 `allow_delivery_price_proxy: false`）与 `funding_8h.csv`（补分页即可拉数年），把付费预算 100% 省下来只买期权链报价。

#### C. CoinAPI Flat Files（中等预算替代）

1. **核心机制与成本优势**：
   - CoinAPI Flat Files 提供 S3 兼容桶，**按小时目录分区**（如 `T-QUOTES/D-YYYYMMDDHH/E-DERIBIT/...`、`Metrics V2` 小时分区）。
   - 与 Tardis 必须整天下载全天 tick 不同，本项目只需每日 `09:00 UTC` 一帧——理论上只需拉每日 `08:00–09:00 UTC`（1 个小时分区）的 Quotes 与 Metrics，**数据量缩小约 24 倍**。
   - 计费方式灵活：Pay-As-You-Go 按 GiB 阶梯计费（Quotes 首 GiB $8/GiB、超 10 GiB $2/GiB；Metrics $16→$2/GiB），或订阅 1 个月 Committed 64（$64） / Committed 256（$256）完成 1–2 年历史回填后取消，无年费锁定。
2. **接入风险与工作量（约 2–4 人日）**：
   - 数据分散在 `T-QUOTES`（bid/ask）与 `Metrics V2`（mark_price / index_price / IV / Greeks）两个 SKU，需要按 `(symbol, timestamp)` 对齐合并；
   - 付费前必须先核实两点：① Deribit 期权 `Metrics V2` 的实际历史起始日期与 0.12δ 远虚值合约覆盖率；② `T-QUOTES` 中 Deribit 期权按小时单日实际体量（GiB），避免误估费用；
   - 若某些早年分区缺 Greeks/IV，需用 `models/option_math.py` 按 `mid`/`mark_price` 反推 BS IV 与 delta，并做与实盘快照的交叉验证。

#### D. 自建日频快照采集（长期零成本基建）

- 本项目 `deribit/option_chain.py::fetch_deribit_option_chain` 已经能通过 **纯公开、免认证 REST 接口**（`public/get_instruments` + `public/get_book_summary_by_currency`）在几秒内抓取完整 BTC 期权链快照（含 `bid_price`、`ask_price`、`mark_price`、`mark_iv`、`index_price`、`expiration_timestamp`、`creation_date`），且与实盘数据结构 100% 相同。
- 每天 09:00 UTC 跑一次只读抓取（不配任何私钥、不碰下单接口），同步归档 `delivery_prices` 与 `funding_8h`，60 天后即可跑真实数据 warm-up，半年～一年后即可拥有零偏差的自有真实回测库。
- 唯一局限：无法回溯过去历史，不能替代购买历史数据来做近期的多周期回测。

---

## 3. 推荐方案

按「先零成本打通管道 → 再按预算一次性回填多周期历史 → 同时长期自采」三轨推进，**当前不急于立刻付费**：

1. **立即启动（$0，必做）—— 双轨零成本基建**：
   - **轨 1（向前积累）**：部署每日 09:00 UTC 只读快照归档任务（只调 Deribit 公开行情接口，不含任何 API Key），持续沉淀 100% 同源的 `HistoricalMarketBundle`。
   - **轨 2（验证管道 + 补齐免费辅助数据）**：
     - 扩展 `data/deribit_history.py::fetch_funding_rate_history` 支持时间窗分页，并编写脚本批量导出 2021–2026 的免费 `delivery_prices.csv` 与 `funding_8h.csv`（以及参考用 `dvol.csv`）。
     - 用 **Tardis.dev 每月 1 日免费 `options_chain` 样本**（无需注册/付费）开发并验证 `scripts/import_tardis_bundle.py`，先把 schema 映射、单位换算、`validate_spot_alignment` 全部跑通。
2. **正式回测采买决策（按预算二选一）**：
   - **预算充裕 / 追求最高可信度（推荐首选）**：选 **Tardis.dev Solo（All Exchanges）季付 1 期（$3,600，获 12 个月完整历史）**，或若有合规学术邮箱用 **Academic（$650/月）**；下载期间一次性将全量每日 09:00 UTC 截帧转成紧凑 `HistoricalMarketBundle` 归档本地后停止续费。
     - 若需要覆盖 2022 极端崩盘周期（超过 12 个月），可先用 12 个月真实数据验证常态/震荡期表现，再决定是否扩展。
   - **预算敏感（目标 $100–$300 完成 1–2 年回填）**：先核验 **CoinAPI Flat Files** 的 S3 目录结构、Deribit 期权 `Metrics V2` 起止日期与单日 08–09 UTC 小时分区体量；若覆盖完整，选 **Committed 64 或 256 单月回填**每日 08–09 UTC 分区，并结合 Deribit 免费交割价/funding 组装 bundle。
3. **明确不推荐**：
   - 不推荐用 `history.deribit.com` 成交记录冒充完整期权链做主回测（缺 bid/ask、远虚值翼失真）。
   - 不推荐 Kaiko / Amberdata / Laevitas（个人研发成本过高或格式不匹配）。

---

## 4. 下一步执行清单

按优先级排序（P0–P1 全部零成本、无主网风险）：

- [ ] **P0（零成本，约 0.5 天）**：给 `data/deribit_history.py::fetch_funding_rate_history` 补上长跨度分页，并新增只读归档脚本（每日 09:00 UTC 抓取 Deribit 公开期权链 + 交割价 + funding，增量导出为 `HistoricalMarketBundle`），尽早开始积累未来真实数据。
- [ ] **P0（零成本，约 1 天）**：下载 2–3 个 Tardis.dev 每月 1 日免费 `options_chain` 样本，编写 `scripts/import_tardis_bundle.py`（流式截 09:00 UTC 横截面、过滤币本位 BTC 合约、IV `/ 100`、对齐 08:00 交割价/09:00 指数价、写入 `save_bundle`）并补离线单测（含 `validate_spot_alignment` 与 `allow_delivery_price_proxy=false` 校验）。
- [ ] **P1（零成本，约 0.5 天）**：顺手修正 `data/historical.py` 顶部 docstring 的 `snapshots.parquet` → `snapshots.pkl`（或在需要跨 Python 版本长期归档时将 bundle 快照正式迁移为 Parquet，避免 `pickle` 随类字段演进失效）；并评估在 `HistoricalMarketBundle` 增加可选 `dvol.csv`（`iv_history`），让真实回测首日即可热启动 `iv_rank` 而无需丢弃前 60 天。
- [ ] **P1（付费前核验，无支出）**：若倾向低成本方案，查验 CoinAPI Flat Files 文档/样本确认 Deribit 期权 `T-QUOTES` + `Metrics V2` 的历史起止日与单小时文件体量，核算 1–2 年精确费用，再与 Tardis Solo 季付（$3,600 / 12 个月）做最终拍板。
- [ ] **P2（数据到位后）**：在真实 `HistoricalMarketBundle` 上运行 `run_walk_forward.py --bundle <path>`，关闭 `allow_delivery_price_proxy`，重点产出：① BTC 本位与 USD 计价样本外收益/回撤/ES 5%/ES 1%；② `stress_sigmas` / `stress_vol_floor` / `call_delta` / `put_delta` 敏感性分析；③ 远期翼真实滑点与成交价差对收益的影响。
