"""实盘输出目录与账户的环境绑定（审计 B-14）。

此前状态、fills、权利金池、旧目标、实盘 cache 与锁只按输出目录区分：同一目录里把
account.yaml 从 testnet 换成 mainnet（或换了账户），两边仓位相同或都为空时会直接继承
对方的账本；同一账户用两个目录时锁互不排斥。

- 绑定标记 ``<live 目录>/environment.json`` 记录网络、主机、币种与非敏感账户指纹
  （``config.environment``）。实盘命令开始前核对：不一致一律拒绝；
- 目录里已有实盘文件却无标记（升级前的旧目录）：会下单 / 改写状态的命令拒绝，须由
  ``--bind-environment`` 显式迁移（同时给实盘 cache 打上网络标签）；只读命令只告警；
- 全新目录：第一次 --execute / --adopt-state 在持锁状态下自动绑定；
- 账户级锁：``ACCOUNT_LOCK_DIR/deribit-<network>-<指纹>.lock``，与目录锁一起持有，
  同一账户的两个输出目录互斥。
"""

from __future__ import annotations

import json
import logging
import pickle
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path

import config.paths as _paths
from config.environment import LiveEnvironment, live_environment, market_environment
from execution.intent_journal import intent_journal_path
from execution.live_state import default_state_path, emergency_journal_path
from io_durability import atomic_replace

logger = logging.getLogger(__name__)

ENV_MARKER_NAME = "environment.json"
ENV_MARKER_VERSION = 1
_IDENTITY_FIELDS = ("network", "host", "currency", "account")


class LiveEnvironmentError(RuntimeError):
    """输出目录的环境绑定与当前配置冲突或无法确认。"""


class LiveEnvironmentMismatch(LiveEnvironmentError):
    pass


class LiveEnvironmentUnbound(LiveEnvironmentError):
    """目录里已有实盘文件，但没有环境绑定标记（升级前的旧目录）。"""


def _state_path(state_path: Path | None) -> Path:
    return Path(state_path) if state_path is not None else default_state_path()


def environment_marker_path(state_path: Path | None = None) -> Path:
    return _state_path(state_path).parent / ENV_MARKER_NAME


def live_cache_path(state_path: Path | None = None) -> Path:
    """与状态文件同目录的实盘行情 cache（默认布局即 config.paths.LIVE_CACHE_PATH）。"""
    return _state_path(state_path).parent / _paths.LIVE_CACHE_PATH.name


def emergency_cancel_journal_path(state_path: Path | None = None) -> Path:
    return _state_path(state_path).with_name("emergency_cancel.jsonl")


def live_artifacts(state_path: Path | None = None) -> list[Path]:
    """目录里会被跨环境继承的实盘文件（锁文件只含 pid，不算）。"""
    base = _state_path(state_path)
    cache = live_cache_path(state_path)
    candidates = (
        base,
        base.with_suffix(base.suffix + ".bak"),
        intent_journal_path(base),
        emergency_journal_path(base),
        emergency_cancel_journal_path(base),
        cache,
        cache.with_suffix(cache.suffix + ".bak"),
    )
    return [path for path in candidates if path.exists()]


def read_environment_marker(state_path: Path | None = None) -> dict | None:
    path = environment_marker_path(state_path)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LiveEnvironmentError(f"环境绑定标记 {path} 无法读取（{exc}）：拒绝运行，请人工核对后重新绑定") from exc
    if not isinstance(payload, dict) or not all(isinstance(payload.get(k), str) for k in _IDENTITY_FIELDS):
        raise LiveEnvironmentError(f"环境绑定标记 {path} 内容非法：拒绝运行，请人工核对后重新绑定")
    return payload


def _differences(env: LiveEnvironment, bound: dict) -> list[str]:
    current = env.as_dict()
    return [f"{key}: 目录绑定 {bound.get(key) or '(空)'} ≠ 当前 {current[key] or '(空)'}" for key in _IDENTITY_FIELDS if bound.get(key) != current[key]]


def _write_marker(env: LiveEnvironment, state_path: Path | None, *, previous: dict | None = None) -> Path:
    path = environment_marker_path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": ENV_MARKER_VERSION, **env.as_dict(), "bound_at": datetime.now(UTC).isoformat()}
    if previous is not None:
        payload["previous"] = {k: previous.get(k) for k in (*_IDENTITY_FIELDS, "bound_at")}
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
    atomic_replace(path, lambda fh: fh.write(data))
    return path


def check_live_environment(cfg: dict, *, bind: bool = False, state_path: Path | None = None) -> LiveEnvironment:
    """核对输出目录的环境绑定；bind=True（持目录锁的写命令）时为全新目录写入绑定。

    - 有标记且一致 → 通过；有标记但不一致 → LiveEnvironmentMismatch；
    - 无标记但已有实盘文件 → LiveEnvironmentUnbound（须 --bind-environment 显式迁移）；
    - 无标记、无实盘文件 → bind 时写入标记。
    """
    env = live_environment(cfg)
    bound = read_environment_marker(state_path)
    if bound is not None:
        diffs = _differences(env, bound)
        if diffs:
            hint = (
                "若只是同一账户轮换了 API key，确认后运行 --bind-environment 改绑；"
                if [d for d in diffs if not d.startswith("account:")] == []
                else ""
            )
            raise LiveEnvironmentMismatch(
                f"输出目录 {environment_marker_path(state_path).parent} 绑定的环境与当前配置不同（{'; '.join(diffs)}）："
                f"拒绝读取 / 改写其中的状态、fills、权利金池与 cache。{hint}"
                "不同网络或账户请使用独立的 CRYPTO_OPTIONS_OUTPUT_DIR"
            )
        return env
    artifacts = live_artifacts(state_path)
    if artifacts:
        raise LiveEnvironmentUnbound(
            f"输出目录 {environment_marker_path(state_path).parent} 已有实盘文件 {[p.name for p in artifacts]} 但未绑定环境"
            f"（升级前的旧目录）。确认这些文件属于当前 {env.describe()} 后运行 --bind-environment 显式迁移；"
            "否则请改用独立的 CRYPTO_OPTIONS_OUTPUT_DIR"
        )
    if bind:
        if not env.account:
            raise LiveEnvironmentError("当前配置没有 API key，无法确定账户指纹，拒绝绑定")
        path = _write_marker(env, state_path)
        logger.info("输出目录已绑定环境 %s（%s）", env.describe(), path)
    return env


def stamp_live_cache(cfg: dict, state_path: Path | None = None) -> bool:
    """给实盘 cache 打网络标签（显式迁移时）；已有不同网络标签则拒绝。返回是否改写。"""
    from data.cache import load_cache

    path = live_cache_path(state_path)
    if not path.exists():
        return False
    cache = load_cache(path)
    if cache is None:
        raise LiveEnvironmentError(f"实盘 cache {path} 无法读取，迁移中止；可删除该 cache 后重试（下次执行会重新拉取）")
    want = market_environment(cfg)
    have = cache.get("environment")
    if have == want:
        return False
    if have is not None:
        raise LiveEnvironmentMismatch(f"实盘 cache {path} 属于 {have}，与当前 {want} 不同：拒绝迁移，请删除该 cache 或换用独立输出目录")
    cache["environment"] = want
    atomic_replace(path, lambda fh: pickle.dump(cache, fh))
    return True


def bind_live_environment(cfg: dict, *, state_path: Path | None = None) -> tuple[LiveEnvironment, dict | None]:
    """--bind-environment：把（旧）输出目录显式绑定到当前环境。

    只允许同一网络 / 主机 / 币种下改绑账户指纹（API key 轮换）；跨网络、主机或币种的目录
    永远不能改绑——那意味着继承另一环境的账本，必须换用独立目录。
    """
    env = live_environment(cfg)
    if not env.account:
        raise LiveEnvironmentError("当前配置没有 API key，无法确定账户指纹，拒绝绑定")
    bound = read_environment_marker(state_path)
    if bound is not None:
        hard = [d for d in _differences(env, bound) if not d.startswith("account:")]
        if hard:
            raise LiveEnvironmentMismatch(
                f"输出目录已绑定到其他网络 / 主机 / 币种（{'; '.join(hard)}），不能改绑；请使用独立的 CRYPTO_OPTIONS_OUTPUT_DIR"
            )
    stamp_live_cache(cfg, state_path)
    _write_marker(env, state_path, previous=bound)
    return env, bound


def account_lock_path(env: LiveEnvironment) -> Path | None:
    if not env.account:
        return None
    return Path(_paths.ACCOUNT_LOCK_DIR) / f"deribit-{env.network}-{env.account}.lock"


@contextmanager
def live_command_locks(cfg: dict, *, record_history: bool = True) -> Iterator[LiveEnvironment]:
    """目录锁 + 账户级锁（同一账户的不同输出目录互斥）。"""
    from execution.lock import live_execution_lock

    env = live_environment(cfg)
    account_path = account_lock_path(env)
    account_lock = (
        live_execution_lock(account_path, scope=f"账户 {env.network}/{env.account}", record_history=record_history)
        if account_path
        else nullcontext()
    )
    with live_execution_lock(_paths.LIVE_LOCK_PATH, record_history=record_history), account_lock:
        yield env
