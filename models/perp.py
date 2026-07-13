"""
Deribit 币本位（Inverse）永续合约

仅支持 inverse，如 BTC-PERPETUAL / ETH-PERPETUAL：
  - 保证金与盈亏均以标的币（BTC/ETH）结算
  - 每张名义 = contract_size USD（BTC 为 $10）
  - 多头盈亏（BTC）: contracts × contract_size × (1/P₀ − 1/P₁)
  - BTC 敞口: contracts × contract_size / spot
"""

from __future__ import annotations

from dataclasses import dataclass

# 默认永续合约标识；多币本位 perp 支持只需改 cfg["deribit"]["perp_symbol"]。
PERP_INSTRUMENT = "BTC-PERPETUAL"


@dataclass(frozen=True)
class InversePerpSpec:
    symbol: str
    contract_size_usd: float
    settle_ccy: str


DEFAULT_SPECS: dict[str, InversePerpSpec] = {
    "BTC-PERPETUAL": InversePerpSpec("BTC-PERPETUAL", 10.0, "BTC"),
    "ETH-PERPETUAL": InversePerpSpec("ETH-PERPETUAL", 1.0, "ETH"),
}


def get_perp_spec(symbol: str, cfg: dict | None = None) -> InversePerpSpec:
    if cfg:
        pcfg = cfg.get("perp", {})
        return InversePerpSpec(
            symbol=symbol,
            contract_size_usd=float(pcfg.get("contract_size_usd", 10.0)),
            settle_ccy=pcfg.get("settle_ccy", "BTC"),
        )
    return DEFAULT_SPECS.get(symbol, InversePerpSpec(symbol, 10.0, "BTC"))


def get_perp_symbol(cfg: dict) -> str:
    """从配置读取永续合约标识，缺省回退到 PERP_INSTRUMENT。"""
    return cfg.get("deribit", {}).get("perp_symbol", PERP_INSTRUMENT)


def contracts_for_btc_exposure(spot: float, btc_amount: float, spec: InversePerpSpec) -> float:
    """目标 BTC 敞口 → 张数。"""
    if spot <= 0 or btc_amount == 0:
        return 0.0
    return btc_amount * spot / spec.contract_size_usd


def btc_exposure_from_contracts(contracts: float, spot: float, spec: InversePerpSpec) -> float:
    """张数 → BTC 等价敞口。"""
    if spot <= 0 or contracts == 0:
        return 0.0
    return contracts * spec.contract_size_usd / spot


def usd_size_from_contracts(contracts: float, spec: InversePerpSpec) -> float:
    """张数 → Deribit USD size（API 边界）。"""
    return contracts * spec.contract_size_usd


def contracts_from_usd_size(size_usd: float, spec: InversePerpSpec) -> float:
    """Deribit USD size（API 边界）→ 张数。"""
    if spec.contract_size_usd <= 0:
        return 0.0
    return size_usd / spec.contract_size_usd


def perp_pnl_btc(
    contracts: float,
    price_prev: float,
    price_curr: float,
    spec: InversePerpSpec,
) -> float:
    """多头单日盈亏（BTC）。"""
    if contracts == 0 or price_prev <= 0 or price_curr <= 0:
        return 0.0
    return contracts * spec.contract_size_usd * (1.0 / price_prev - 1.0 / price_curr)
