"""模拟交易所命令行。在仓库根目录运行：

  uv run python -m scripts.sim_exchange run --execute            # 在模拟账户上跑 run_trade CLI
  uv run python -m scripts.sim_exchange run --ignore-time --execute   # 跳过 09:00 UTC 运行时刻守卫
  uv run python -m scripts.sim_exchange fault lost_response 1    # 给下一笔下单挂一次性故障
  uv run python -m scripts.sim_exchange scenarios                # 故障注入 + 顺序 / 屏障（行情取自 testnet）
  uv run python -m scripts.sim_exchange scenarios --offline      # 同上，离线固定行情（CI 用）
  uv run python -m scripts.sim_exchange testnet-ordering         # 真实 testnet 上的顺序 / 屏障（需凭据）
  uv run python -m scripts.sim_exchange reset                    # 清空模拟账户与输出

所有输出（模拟账户、execution_state.json、行情 cache、日志）写在 --dir（默认
output/sim_exchange/），不碰 output/live/。真实演练要求 account.yaml 显式声明 deribit.testnet: true；
模拟模式忽略任何凭据，private 接口从不发往交易所。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _parse() -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m scripts.sim_exchange", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path,
                        default=Path(os.environ.get("SIM_EXCHANGE_DIR", ROOT / "output" / "sim_exchange")),
                        help="模拟账户与输出目录（默认 output/sim_exchange，可用 SIM_EXCHANGE_DIR 覆盖）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="在模拟账户上跑 run_trade CLI，其余参数原样传给 run_trade")
    run.add_argument("--ignore-time", action="store_true", help="跳过运行时刻守卫（仅模拟用）")
    fault = sub.add_parser("fault", help="给接下来的第 N 笔下单挂一次性故障")
    fault.add_argument("kind")
    fault.add_argument("offsets", type=int, nargs="+")
    scen = sub.add_parser("scenarios", help="故障注入 + 顺序 / 屏障，全部通过时退出码 0")
    scen.add_argument("--offline", action="store_true", help="离线固定行情，不连网")
    sub.add_parser("testnet-ordering", help="真实 testnet 上跑顺序 / 屏障场景（DERIBIT_API_KEY / SECRET）")
    pdrill = sub.add_parser("testnet-partial-drill", help="真实 testnet 上跑保留基线仓位的超时撤单与部分成交演练")
    pdrill.add_argument("--timeout", type=float, default=3.0, help="超时撤单等待秒数（默认 3.0）")
    pdrill.add_argument("--attempts", type=int, default=2, help="部分成交最多尝试次数（默认 2）")
    sub.add_parser("reset", help="清空模拟账户与输出")
    args, rest = parser.parse_known_args()
    if rest and args.cmd != "run":
        parser.error(f"未知参数 {rest}")
    args.run_args = rest
    return args


def _state_digest(out_dir: Path) -> str:
    """主文件和备份均需来自本工具上次运行，避免目录标记掩盖后来写入的实盘状态。"""
    digest = hashlib.sha256()
    found = False
    for name in ("execution_state.json", "execution_state.json.bak"):
        path = out_dir / "live" / name
        if path.is_file():
            found = True
            digest.update(name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest() if found else ""


def _check_directory(directory: Path) -> Path:
    out = directory.expanduser().resolve()
    output = ROOT / "output"
    marker = out / ".sim_marker"
    allowed = out.parent == output and out.name.startswith("sim_exchange")
    if out in (ROOT, output, output / "live", output / "testnet", output / "testnet" / "live"):
        raise SystemExit(f"拒绝使用保留目录 {out}")
    if not allowed and not marker.is_file():
        raise SystemExit(f"拒绝使用 {out}，仅允许 output/sim_exchange* 或带 .sim_marker 的专用目录")
    if out.exists() and any(path.is_symlink() for path in out.rglob("*")):
        raise SystemExit(f"拒绝使用含符号链接的模拟目录 {out}")
    digest = _state_digest(out)
    if digest and (not marker.is_file() or marker.read_text().strip() != digest):
        raise SystemExit(f"拒绝覆盖 {out} 内来源未确认的 execution_state.json 或备份")
    return out


def main() -> int:
    args = _parse()
    out_dir = _check_directory(args.dir)
    result = _run(args, out_dir)
    if args.cmd not in {"reset", "fault"}:
        digest = _state_digest(out_dir)
        if digest:
            (out_dir / ".sim_marker").write_text(digest + "\n", encoding="utf-8")
    return result


def _run(args: argparse.Namespace, out_dir: Path) -> int:
    # 必须在导入项目模块之前设置：config.paths 在导入时读取输出目录
    os.environ["CRYPTO_OPTIONS_OUTPUT_DIR"] = str(out_dir)
    # 审计 B-14：账户级锁默认在 ~/.crypto-options-trader/locks；模拟账户的锁留在模拟目录内
    os.environ["CRYPTO_OPTIONS_LOCK_DIR"] = str(out_dir / "account-locks")
    sys.path.insert(0, str(ROOT))

    from config.loader import load_config, load_strategy_config, validate_config
    from config.paths import OUTPUT_DIR

    if OUTPUT_DIR.resolve() != out_dir:
        raise SystemExit("拒绝运行，已加载的输出目录与模拟目录不一致")

    from .exchange import SimExchange, rest_class
    from .market import StaticMarket, TestnetMarket

    out_dir.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / "exchange_state.json"

    if args.cmd == "reset":
        shutil.rmtree(out_dir, ignore_errors=True)
        print(f"已清空 {out_dir}")
        return 0

    def sim_config(*, real_credentials: bool = False) -> dict:
        if real_credentials:
            try:
                cfg = load_config(require_testnet_account=True)
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        else:
            cfg = load_strategy_config()
            validate_config(cfg)
            cfg["deribit"].update(testnet=True, api_key="sim", api_secret="sim")
            cfg["monitor"]["webhook_url"] = ""
        cfg["execution"]["dry_run"] = False
        return cfg

    if args.cmd == "fault":
        SimExchange(state_path, market=None).inject(args.kind, *args.offsets)
        print(f"已注入 {args.kind} → 接下来第 {args.offsets} 笔下单")
        return 0

    if args.cmd == "run":
        import deribit.executor
        import run_trade.cli
        import run_trade.executor

        exchange = SimExchange(state_path, TestnetMarket())
        sim_rest = rest_class(exchange)
        deribit.executor.DeribitRest = sim_rest  # OptionsRebalancer 内部构造的客户端
        run_trade.cli.DeribitRest = sim_rest     # --chain / --account
        run_trade.cli.load_config = sim_config
        if args.ignore_time:
            run_trade.executor.decision_time_check = lambda *a, **k: None
        sys.argv = ["run_trade.py", *args.run_args]
        return run_trade.cli.main()

    from . import scenarios

    if args.cmd in {"testnet-ordering", "testnet-partial-drill"}:
        from deribit.rest import DeribitRest

        cfg = sim_config(real_credentials=True)
        d = cfg["deribit"]
        if not d.get("testnet"):
            sys.exit("拒绝运行：配置中 deribit.testnet 非 true")
        if not d.get("api_key") or not d.get("api_secret"):
            sys.exit("缺少 testnet 凭据：设置 CRYPTO_OPTIONS_CONFIG_DIR 或 DERIBIT_API_KEY / DERIBIT_API_SECRET")
        cfg["execution"]["order_label_prefix"] = "simdrill"
        rest = DeribitRest(testnet=True, api_key=d["api_key"], api_secret=d["api_secret"], timeout=15.0)
        if rest.base_url != "https://test.deribit.com/api/v2":
            sys.exit(f"拒绝运行：base_url={rest.base_url}")
        rest.assert_clock_synced()
        if args.cmd == "testnet-ordering":
            ctx = scenarios.make_context(cfg, rest)
            ctx.log(f"合约：{ctx.names}")
            results = scenarios.ordering_and_barrier(ctx)
            if not any(r["problems"] for r in results):
                results += scenarios.partial_fill(ctx)
        else:
            from deribit.executor import OptionsRebalancer
            from deribit.perp import PerpExecutor

            rebalancer = OptionsRebalancer(cfg, rest=rest)
            perp = PerpExecutor(rest, cfg["deribit"].get("perp_symbol", "BTC-PERPETUAL"), cfg)
            ctx = scenarios.Context(cfg=cfg, rebalancer=rebalancer, perp=perp, exchange=None)
            ctx.log(f"演练前基线仓位：{ctx.actual()}")
            results = scenarios.partial_fill_drill(ctx, timeout_seconds=args.timeout, max_attempts=args.attempts)
            ctx.log(f"演练后最终仓位：{ctx.actual()}")
        for r in results:
            ctx.log(f"==> {'OK ' if not r['problems'] else 'BAD'} {r['name']} {r['problems'] or ''} {r.get('note', '')}")
    else:  # scenarios
        market = StaticMarket() if args.offline else TestnetMarket()
        exchange = SimExchange(state_path, market)
        cfg = sim_config()
        cfg["execution"]["order_label_prefix"] = "sim"
        if args.offline:  # 离线行情不会变：超时取短，整套几秒跑完
            cfg["execution"]["fill_timeout_seconds"] = 0.3
            cfg["execution"]["fill_poll_interval_seconds"] = 0.02
        ctx = scenarios.make_context(cfg, rest_class(exchange)(), exchange=exchange)
        ctx.log(f"合约：{ctx.names}")
        results = scenarios.run_all(ctx)

    bad = [r for r in results if r["problems"]]
    (out_dir / f"{args.cmd}.result.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n{len(results) - len(bad)}/{len(results)} 通过 → {out_dir / f'{args.cmd}.result.json'}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
