"""实盘环境身份：网络、主机、币种与非敏感账户指纹（审计 B-14）。

纯函数，只读配置：
- ``live_environment``：输出目录绑定与账户级锁使用的完整身份；
- ``market_environment``：行情 cache 只按网络与主机区分（与账户无关）。

账户指纹取 API client id 的 SHA-256 前 16 位：离线可得、确定、不泄露凭据。
同一账户换了 API key 会得到新指纹，需显式 ``--bind-environment`` 改绑（视同迁移）。
"""

from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

DEFAULT_MAINNET_HOST = "https://www.deribit.com"
_ACCOUNT_SALT = "crypto-options-trader:deribit-client-id:"


def normalize_host(host: str | None) -> str:
    """``https://Test.Deribit.com/api/v2`` → ``https://test.deribit.com``（只保留 scheme + 主机[:端口]）。"""
    raw = str(host or "").strip() or DEFAULT_MAINNET_HOST
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    return f"{(parts.scheme or 'https').lower()}://{parts.netloc.lower()}"


def account_fingerprint(deribit_cfg: dict) -> str:
    """非敏感账户指纹；未配置 API key 时为空串。"""
    key = str(deribit_cfg.get("api_key") or "").strip()
    if not key:
        return ""
    return hashlib.sha256(f"{_ACCOUNT_SALT}{key}".encode()).hexdigest()[:16]


@dataclass(frozen=True)
class LiveEnvironment:
    network: str  # "testnet" | "mainnet"
    host: str
    currency: str
    account: str  # account_fingerprint；"" = 无凭据

    def as_dict(self) -> dict[str, str]:
        return asdict(self)

    def describe(self) -> str:
        return f"{self.network} {self.host} {self.currency} account={self.account or '(无凭据)'}"


def live_environment(cfg: dict) -> LiveEnvironment:
    dcfg = cfg.get("deribit", {}) or {}
    return LiveEnvironment(
        network="testnet" if dcfg.get("testnet", False) is True else "mainnet",
        host=normalize_host(dcfg.get("host")),
        currency=str(dcfg.get("currency", "BTC")),
        account=account_fingerprint(dcfg),
    )


def market_environment(cfg: dict) -> dict[str, str]:
    """行情 cache 的环境标签：testnet 与 mainnet 的期权链 / 指数历史不得互相合并。"""
    env = live_environment(cfg)
    return {"network": env.network, "host": env.host}
