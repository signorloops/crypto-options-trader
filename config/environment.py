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
DEFAULT_TESTNET_HOST = "https://test.deribit.com"
_TESTNET_HOSTNAMES = frozenset({"test.deribit.com"})
_ACCOUNT_SALT = "crypto-options-trader:deribit-client-id:"


def normalize_host(host: str | None) -> str:
    """``https://Test.Deribit.com/api/v2`` → ``https://test.deribit.com``（只保留 scheme + 主机[:端口]）。"""
    raw = str(host or "").strip() or DEFAULT_MAINNET_HOST
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    return f"{(parts.scheme or 'https').lower()}://{parts.netloc.lower()}"


def is_testnet_host(host: str | None) -> bool:
    """规范化后的主机名是否为 Deribit 测试网。"""
    return (urlsplit(normalize_host(host)).hostname or "") in _TESTNET_HOSTNAMES


def effective_deribit_host(host: str | None, *, testnet: bool = False) -> str:
    """实际连接的 Deribit 主机（``live_environment`` 与 ``DeribitRest`` 共用，审计 N-02）。

    ``testnet=True`` 时 DeribitRest 强制连接 ``DEFAULT_TESTNET_HOST``，此处同步归一，
    防止 ``account.yaml`` 仅写 ``testnet: true``（沿用 default.yaml 的 www.deribit.com）
    时把环境绑定与实盘 cache 打成 www.deribit.com，后续显式补写 test.deribit.com 时被锁死。
    """
    if testnet is True:
        return DEFAULT_TESTNET_HOST
    return normalize_host(host)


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
    is_testnet = dcfg.get("testnet", False) is True
    host = effective_deribit_host(dcfg.get("host"), testnet=is_testnet)
    if not is_testnet and is_testnet_host(host):
        raise ValueError(
            f"deribit.testnet=false 与测试网主机 {host!r} 冲突："
            "实际会连测试网但环境绑定与告警按主网处理，请将 deribit.testnet 设为 true 或改回正式主机"
        )
    return LiveEnvironment(
        network="testnet" if is_testnet else "mainnet",
        host=host,
        currency=str(dcfg.get("currency", "BTC")),
        account=account_fingerprint(dcfg),
    )


def market_environment(cfg: dict) -> dict[str, str]:
    """行情 cache 的环境标签：testnet 与 mainnet 的期权链 / 指数历史不得互相合并。"""
    env = live_environment(cfg)
    return {"network": env.network, "host": env.host}
