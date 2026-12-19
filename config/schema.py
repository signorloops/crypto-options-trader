"""Declarative config schema + strict validation.

Single source of truth for the valid config keys, their types, and constraints.
``common.load_config`` validates every loaded config against this schema, so a
YAML typo (e.g. ``min_sell_premium_btc`` -> ``min_sell_premium``) is a hard
load-time error instead of being silently swallowed by a ``.get()`` fallback
that runs the strategy on a hard-coded default nobody sees.

Constraint kinds (the string after ``:`` is the value):
  bool / str / str_nonempty     type only (str_nonempty rejects blank)
  number                        any int/float (bool rejected)
  positive                      > 0
  positive_int                  > 0 integer
  nonnegative                   >= 0
  bounded                       [0, 1]
  pct_lt1                       [0, 1)
  choice:a,b,c                  one of a/b/c
"""

from __future__ import annotations

from typing import Any

SCHEMA: dict[str, dict[str, str]] = {
    "deribit": {
        "host": "str",
        "testnet": "bool",
        "api_key": "str",
        "api_secret": "str",
        "currency": "str",
        "perp_symbol": "str",
    },
    "perp": {
        "contract_size_usd": "positive",
        "settle_ccy": "str",
    },
    "factor": {
        "iv_rank_window": "positive_int",
        "iv_rank_min": "bounded",
        "volatile_iv_rank": "bounded",
        "volatile_iv_jump": "nonnegative",
        # 单日涨跌超过 N × 此前 20 日日波动 → 急剧波动（理论审查 #3）
        "volatile_move_sigmas": "positive",
        # legacy：旧绝对涨跌阈值（BTC 上 ~1σ 即触发）；显式配置时与 sigma 规则并用
        "volatile_daily_move": "nonnegative",
        # 人工审计产物开关：true 时 step2 落盘 output/factor/factor_detail.csv
        #（无程序化读者，默认关闭避免每次全量重跑都写盘）。
        "write_detail_csv": "bool",
        # ATM IV 的常数期限（天，总方差插值）；0 = 旧「最近到期」口径
        "iv_tenor_days": "nonnegative",
        # IV rank 序列来源：auto（DVOL 覆盖最新日则用之）/ snapshot / dvol
        "iv_rank_source": "choice:auto,snapshot,dvol",
    },
    "account": {
        "equity_btc": "positive",
    },
    "margin": {
        # max_mm_pct_* 为 legacy：运行时门控走 new_risk_limit_*，此二者仅在
        # new_risk_limit_* 缺省时充当默认值来源（margin_config_from_dict）。
        "max_mm_pct_calm": "bounded",
        "max_mm_pct": "bounded",                 # legacy alias
        "max_mm_pct_volatile": "bounded",
        "contracts_per_leg": "positive",
        "min_contracts": "positive",
        "contingency_btc": "nonnegative",
        "price_shock": "nonnegative",
        "vol_shock_up": "nonnegative",
        "tail_mm_offset": "bounded",
        "perp_mm_rate": "nonnegative",
        # legacy：价内卖 Put 的 span 折扣（方向反了，理论审查 #7 删除，键被忽略）
        "itm_put_mm_factor": "bounded",
        # 压力损失预算（持有期崩盘情景损失 / 权益，ADR D-6），非交易所保证金率
        "new_risk_limit_calm": "bounded",
        "new_risk_limit_volatile": "bounded",
        "emergency_reduce_limit": "bounded",
        # legacy：旧闸门「本地 vs 交易所分歧超容差取保守上界」（两者量纲不同，
        # 分歧恒超容差）；现闸门分别校验，见 exchange_mm_limit。仅外部旧 yaml 兼容。
        "pm_divergence_tolerance": "bounded",
        # 交易所 simulate_portfolio 维持保证金 / 权益上限（保证金可行性）
        "exchange_mm_limit": "bounded",
        # 每腿目标名义 = 权益 × 此值（BTC）；0 = 用绝对张数 contracts_per_leg
        "leg_notional_pct": "nonnegative",
        # 持有期崩盘情景：深度 = clamp(1 − exp(−k·σ·√T), min, max)
        "stress_sigmas": "positive",
        "stress_vol_floor": "positive",
        "crash_min_shock": "pct_lt1",
        "crash_max_shock": "pct_lt1",
        "stress_horizon_days": "positive",
    },
    "risk": {
        "strict": "bool",
    },
    "wheel": {
        "contracts": "positive",                 # legacy alias read by margin factory
        "sell_mode": "choice:premium,delta",
        "min_sell_premium_btc": "nonnegative",
        "put_delta": "bounded",
        "call_delta": "bounded",
        "max_sell_delta": "bounded",
        "weekly_dte": "positive_int",
        "daily_max_dte": "positive_int",
        "volatile_daily_take_profit_pct": "bounded",
        "carcass_iv_min_pct": "nonnegative",
        "carcass_spread_min_pct": "nonnegative",
        "carcass_max_iv_mult": "positive",
        "carcass_take_profit_floor_pct": "bounded",
        "drawdown_size_multiplier": "bounded",
        "trend_lookback": "positive_int",
        "decision_hour_utc": "nonnegative",
        "min_hours_to_expiry": "nonnegative",
        "max_entry_spread_pct": "nonnegative",
        # BTC 本位：是否允许卖超出 USD 覆盖的裸 Put（亏损无界，默认 false）
        "allow_naked_puts": "bool",
    },
    "tail": {
        "enabled": "bool",
        "put_delta": "bounded",
        "call_delta": "bounded",
        "far_dte": "positive_int",
        "rollover_dte": "positive_int",
        "roll_max_spread_pct": "nonnegative",
        "rollover_expensive_mult": "positive",
        "min_premium_btc": "nonnegative",
        "premium_pct_to_tail": "bounded",
        "force_hedge_on_short_put": "bool",
        "max_entry_spread_pct": "nonnegative",
        # 强制套保的最大透支额（BTC）；0.0=严格预算不透支（lifecycle force_debit_capped）
        "max_negative_premium_btc": "nonnegative",
    },
    "execution": {
        # legacy：值由 CLI 无条件钉死（--plan→True / --execute→False，审计 P1-9 防
        # 误降级），default.yaml 不再配此键；仅兜底/外部旧 yaml 兼容保留注册。
        "dry_run": "bool",
        "order_type": "choice:limit,market",
        "limit_offset_pct": "pct_lt1",
        "perp_order_type": "choice:limit,market",
        "perp_limit_offset_pct": "pct_lt1",
        "min_order_value": "nonnegative",
        "rebalance_threshold": "nonnegative",
        "fill_timeout_seconds": "nonnegative",
        "fill_poll_interval_seconds": "nonnegative",
        "order_label_prefix": "str_nonempty",
        "one_decision_per_day": "bool",
    },
    "backtest": {
        "option_fee_btc_per_contract": "nonnegative",
        "option_trade_fee_btc": "nonnegative",
        "option_trade_fee_cap_pct": "pct_lt1",
        "option_slippage_pct": "pct_lt1",
        # 期权成交价至少比 mark 差这么多个 Deribit tick（便宜期权的价差由 tick 主导）
        "option_slippage_ticks": "nonnegative",
        "option_delivery_rate": "nonnegative",
        "option_delivery_cap_pct": "pct_lt1",
        "perp_trade_fee_bps": "nonnegative",
        "perp_funding_rate_8h": "number",
        "perp_funding_rate_daily": "number",
        "allow_delivery_price_proxy": "bool",
        # legacy：决策时刻的唯一事实源是 wheel.decision_hour_utc；
        # BacktestEngine 回退读 wheel 段，此处仅为旧配置兼容（须与 wheel 段一致）。
        "decision_hour_utc": "nonnegative",
    },
    "data": {
        "source": "choice:synthetic,deribit,historical",
        "trading_days": "positive_int",
        "append_history": "bool",
        "max_history_days": "positive_int",
        "historical_path": "str",
        "fetch_funding_history": "bool",
        # deribit 源：回填多少天交割价（价格历史 + 结算价）与 DVOL（IV rank 历史）；0 = 不回填
        "history_backfill_days": "nonnegative",
        # historical 包：underlying_close 与快照 index_price 的相对偏差容差（防前视，理论审查 #6）
        "spot_alignment_median_tol": "nonnegative",
        "spot_alignment_max_tol": "nonnegative",
        # 研究口径：决策日快照最晚可在决策时刻后多少分钟采集（防晚抓前视，审计 B-19）
        "snapshot_max_delay_minutes": "nonnegative",
    },
    "walk_forward": {
        "train_days": "positive_int",
        "test_days": "positive_int",
        "step_days": "positive_int",
        # 训练段参数选择（理论审查 #8）：{"wheel.call_delta": [0.15, 0.25], ...}；空 = 不选
        "param_grid": "grid",
        "objective": "choice:sharpe_btc,cagr_btc,total_return_btc,calmar_btc",
    },
    "monitor": {
        "webhook_url": "str",
        "webhook_format": "choice:auto,generic,feishu,telegram",
        "webhook_timeout_seconds": "positive",
        "telegram_chat_id": "str",
        "feishu_secret": "str",
    },
}

REQUIRED_SECTIONS = set(SCHEMA)
ALLOWED_SECTIONS = set(SCHEMA) | {"universe"}

# 配置默认值层（审计 #22）：section → key → 出厂默认。此前值维度有三份
# 竞争事实源——default.yaml、dataclass 默认、散布在 ~113 处 consumer 的
# .get(key, 字面量)——已实测漂移（engine option_slippage_pct 回退 0.0 而
# yaml 是 0.02）。本表与 SCHEMA 同文件共同演化；tests/test_config_defaults_parity.py
# 强制三处一致（SCHEMA keys == DEFAULTS keys == default.yaml keys，且
# default.yaml 值 == DEFAULTS 值）。consumer 的 .get 字面量应改为读本表。
DEFAULTS: dict[str, dict[str, Any]] = {
    "deribit": {
        "host": "https://www.deribit.com",
        "testnet": False,
        "api_key": "",
        "api_secret": "",
        "currency": "BTC",
        "perp_symbol": "BTC-PERPETUAL",
    },
    "perp": {
        "contract_size_usd": 10,
        "settle_ccy": "BTC",
    },
    "factor": {
        "iv_rank_window": 60,
        "iv_rank_min": 0.30,
        "volatile_iv_rank": 0.95,
        "volatile_iv_jump": 0.12,
        "volatile_move_sigmas": 2.5,
        "write_detail_csv": False,
        "iv_tenor_days": 30,
        "iv_rank_source": "auto",
    },
    "account": {
        "equity_btc": 1.0,
    },
    "margin": {
        "new_risk_limit_calm": 0.35,
        "new_risk_limit_volatile": 0.20,
        "emergency_reduce_limit": 0.75,
        "exchange_mm_limit": 0.50,
        "leg_notional_pct": 1.0,
        "contracts_per_leg": 1.0,
        "min_contracts": 0.1,
        "contingency_btc": 0.01,
        "price_shock": 0.175,
        "vol_shock_up": 0.45,
        "perp_mm_rate": 0.01,
        "tail_mm_offset": 0.35,
        "stress_sigmas": 5.0,
        "stress_vol_floor": 0.80,
        "crash_min_shock": 0.30,
        "crash_max_shock": 0.90,
        "stress_horizon_days": 7.0,
    },
    "risk": {
        "strict": True,
    },
    "wheel": {
        "sell_mode": "premium",
        "min_sell_premium_btc": 0.01,
        "put_delta": 0.25,
        "call_delta": 0.25,
        "max_sell_delta": 0.35,
        "weekly_dte": 7,
        "daily_max_dte": 3,
        "volatile_daily_take_profit_pct": 0.80,
        "carcass_iv_min_pct": 100.0,
        "carcass_spread_min_pct": 0.08,
        "carcass_max_iv_mult": 3.0,
        "carcass_take_profit_floor_pct": 0.65,
        "drawdown_size_multiplier": 0.8,
        "trend_lookback": 10,
        "decision_hour_utc": 9,
        "min_hours_to_expiry": 0.0,
        "max_entry_spread_pct": 0.15,
        "allow_naked_puts": False,
    },
    "tail": {
        "enabled": True,
        "put_delta": 0.12,
        "call_delta": 0.12,
        "far_dte": 60,
        "rollover_dte": 14,
        "roll_max_spread_pct": 0.12,
        "rollover_expensive_mult": 2.5,
        "min_premium_btc": 0.005,
        "premium_pct_to_tail": 0.50,
        "force_hedge_on_short_put": True,
        "max_negative_premium_btc": 0.0,
        "max_entry_spread_pct": 0.20,
    },
    "execution": {
        # dry_run 不设默认：CLI 无条件钉死（--plan→True / --execute→False），
        # 配置值不生效（审计 P1-9）。
        "order_type": "limit",
        "limit_offset_pct": 0.02,
        "perp_order_type": "market",
        "perp_limit_offset_pct": 0.002,
        "min_order_value": 0.001,
        "rebalance_threshold": 0.10,
        "fill_timeout_seconds": 15,
        "fill_poll_interval_seconds": 0.5,
        "order_label_prefix": "cot",
        "one_decision_per_day": True,
    },
    "backtest": {
        "option_trade_fee_btc": 0.0003,
        "option_trade_fee_cap_pct": 0.125,
        "option_slippage_pct": 0.02,
        "option_slippage_ticks": 1.0,
        "option_delivery_rate": 0.00015,
        "option_delivery_cap_pct": 0.125,
        "perp_trade_fee_bps": 5.0,
        "perp_funding_rate_8h": 0.0,
        "allow_delivery_price_proxy": False,
    },
    "data": {
        "source": "synthetic",
        "trading_days": 90,
        "append_history": True,
        "max_history_days": 252,
        "historical_path": "",
        "fetch_funding_history": False,
        "history_backfill_days": 120,
        "spot_alignment_median_tol": 0.01,
        "spot_alignment_max_tol": 0.08,
        "snapshot_max_delay_minutes": 60,
    },
    "walk_forward": {
        "train_days": 60,
        "test_days": 20,
        "step_days": 20,
        "param_grid": {},
        "objective": "sharpe_btc",
    },
    "monitor": {
        "webhook_url": "",
        "webhook_format": "auto",
        "webhook_timeout_seconds": 10.0,
        "telegram_chat_id": "",
        "feishu_secret": "",
    },
}


def section_default(section: str, key: str, override: dict | None = None) -> Any:
    """读一个配置默认值；override（某段 mapping）里有键则优先。

    给 consumer 收口 .get(key, 字面量) 用：``section_default("wheel", "put_delta", w)``
    等价于 ``w.get("put_delta", <与 yaml 同源的默认>)``，但默认值来自
    唯一事实源（tests 强制与 default.yaml 逐值一致）。
    """
    if override is not None and key in override:
        return override[key]
    try:
        return DEFAULTS[section][key]
    except KeyError as exc:
        raise ConfigError(f"无默认值可读：{section}.{key}") from exc


class ConfigError(ValueError):
    """配置校验错误（ValueError 子类，保持既有 except ValueError 兼容）。"""


def _as_number(path: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{path} 必须是数值，实为 {type(value).__name__}")
    return float(value)


def _check_grid(path: str, value: Any) -> None:
    """参数网格：{"section.key": [候选值, ...]}，键必须是 SCHEMA 里的数值键。"""
    if not isinstance(value, dict):
        raise ConfigError(f"{path} 必须是 mapping（\"section.key\": [值, ...]）")
    for dotted, candidates in value.items():
        section, _, key = str(dotted).partition(".")
        kind = SCHEMA.get(section, {}).get(key)
        if kind is None or kind in {"grid", "bool", "str", "str_nonempty"} or kind.startswith("choice:"):
            raise ConfigError(f"{path}.{dotted} 不是可搜索的数值配置键")
        if not isinstance(candidates, list) or not candidates:
            raise ConfigError(f"{path}.{dotted} 必须是非空列表")
        for i, candidate in enumerate(candidates):
            _check_constraint(f"{path}.{dotted}[{i}]", candidate, kind)


def _check_constraint(path: str, value: Any, kind: str) -> None:
    if kind == "bool":
        if not isinstance(value, bool):
            raise ConfigError(f"{path} 必须是布尔")
        return
    if kind == "str":
        if not isinstance(value, str):
            raise ConfigError(f"{path} 必须是字符串")
        return
    if kind == "str_nonempty":
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{path} 必须是非空字符串")
        return
    if kind == "grid":
        _check_grid(path, value)
        return
    if kind.startswith("choice:"):
        allowed = kind.split(":", 1)[1].split(",")
        if value not in allowed:
            raise ConfigError(f"{path} 必须是 {allowed} 之一，实为 {value!r}")
        return

    number = _as_number(path, value)
    if kind == "number":
        return
    if kind == "positive":
        if not number > 0:
            raise ConfigError(f"{path} 必须大于 0")
    elif kind == "positive_int":
        if not number > 0:
            raise ConfigError(f"{path} 必须大于 0")
        if not number.is_integer():
            raise ConfigError(f"{path} 必须是整数")
    elif kind == "nonnegative":
        if not number >= 0:
            raise ConfigError(f"{path} 不能为负数")
    elif kind == "bounded":
        if not 0.0 <= number <= 1.0:
            raise ConfigError(f"{path} 必须在 [0, 1] 范围")
    elif kind == "pct_lt1" and not 0.0 <= number < 1.0:
        raise ConfigError(f"{path} 必须在 [0, 1) 范围")


def validate(cfg: dict[str, Any]) -> None:
    """Strictly validate a loaded config dict against SCHEMA."""
    missing = sorted(REQUIRED_SECTIONS - set(cfg))
    if missing:
        raise ConfigError(f"配置缺少 section: {', '.join(missing)}")
    for section in REQUIRED_SECTIONS:
        if not isinstance(cfg[section], dict):
            raise ConfigError(f"配置 {section} 必须是 mapping")

    universe = cfg.get("universe")
    if (
        not isinstance(universe, list)
        or not universe
        or not all(isinstance(x, str) and x.strip() for x in universe)
    ):
        raise ConfigError("配置 universe 必须是非空字符串列表")
    # 消费端（step1_data / run_walk_forward）只读 universe[0]；多元素会被静默
    # 丢弃，这里直接拒绝，避免「以为配了多品种」的假象。
    if len(universe) != 1:
        raise ConfigError("配置 universe 当前仅支持单品种（多余的符号会被忽略），请只保留一个")

    unknown_sections = sorted(set(cfg) - ALLOWED_SECTIONS)
    if unknown_sections:
        raise ConfigError(f"未知配置 section: {unknown_sections}")

    # Unknown-key (typo) detection + per-key type/range checks.
    for section, keys in SCHEMA.items():
        section_cfg = cfg[section]
        if not isinstance(section_cfg, dict):
            continue
        unknown = sorted(set(section_cfg) - set(keys))
        if unknown:
            raise ConfigError(
                f"{section} 下有未知键（可能拼写错误）: {unknown}"
            )
        for key, kind in keys.items():
            if key in section_cfg:
                _check_constraint(f"{section}.{key}", section_cfg[key], kind)

    # Cross-field relationship.
    crash_min = cfg["margin"].get("crash_min_shock")
    crash_max = cfg["margin"].get("crash_max_shock")
    if crash_min is not None and crash_max is not None and crash_min > crash_max:
        raise ConfigError("margin.crash_min_shock 不能大于 margin.crash_max_shock")
    rollover = _as_number("tail.rollover_dte", cfg["tail"]["rollover_dte"])
    far = _as_number("tail.far_dte", cfg["tail"]["far_dte"])
    if rollover >= far:
        raise ConfigError("tail.rollover_dte 必须小于 tail.far_dte")
    # 决策时刻唯一：实盘读 wheel 段，回测回退 wheel 段（见 BacktestEngine）。
    # 若外部配置仍带 backtest.decision_hour_utc，必须与 wheel 段一致。
    bt_hour = cfg["backtest"].get("decision_hour_utc")
    wheel_hour = cfg["wheel"].get("decision_hour_utc")
    if bt_hour is not None and wheel_hour is not None and bt_hour != wheel_hour:
        raise ConfigError(
            f"backtest.decision_hour_utc ({bt_hour}) 与 wheel.decision_hour_utc ({wheel_hour}) "
            "不一致：回测与实盘决策时刻会静默漂移，请统一（推荐只配 wheel 段）"
        )
    # 审计 N-02：testnet=false 搭配测试网主机实际连测试网却按主网绑定与告警，直接拒绝。
    from config.environment import is_testnet_host

    dcfg = cfg["deribit"]
    if dcfg.get("testnet") is not True and is_testnet_host(dcfg.get("host")):
        raise ConfigError(
            f"deribit.testnet=false 与测试网主机 {dcfg.get('host')!r} 冲突："
            "请将 deribit.testnet 设为 true 或改为正式主机"
        )
