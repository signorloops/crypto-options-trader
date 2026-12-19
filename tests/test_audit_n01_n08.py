"""Carbon 复审新发现 N-01..N-08 回归测试。

全部离线运行（虚构凭据、临时目录、桩对象），不联网、不下单、不触碰主仓状态。
"""

from __future__ import annotations

import copy
import json
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import config.paths as paths
from config.environment import live_environment, market_environment
from config.loader import load_strategy_config, validate_config
from config.schema import ConfigError
from deribit.rest import DeribitRest
from execution.environment import (
    ENV_MARKER_NAME,
    LiveEnvironmentError,
    bind_live_environment,
    check_live_environment,
)
from execution.live_state import default_state_path

KEY_A = "fictional-client-id-nfix-A"
MAINNET_HOST = "https://www.deribit.com"
TESTNET_HOST = "https://test.deribit.com"


def _base_cfg(*, testnet: bool = True, host: str = MAINNET_HOST, api_key: str = KEY_A) -> dict:
    cfg = copy.deepcopy(load_strategy_config())
    cfg["deribit"].update(
        {
            "testnet": testnet,
            "host": host,
            "api_key": api_key,
            "api_secret": "fictional-secret-nfix" if api_key else "",
        }
    )
    return cfg


def _run_cli(cfg: dict, *argv: str) -> tuple[int, dict]:
    from run_trade.cli import main

    with ExitStack() as stack:
        stack.enter_context(patch("sys.argv", ["cot", *argv]))
        stack.enter_context(patch("run_trade.cli.ensure_output_dirs"))
        stack.enter_context(patch("run_trade.cli.log_setup"))
        stack.enter_context(patch("run_trade.cli.load_config", return_value=cfg))
        stack.enter_context(patch("run_trade.cli.legacy_config_drift", return_value=[]))
        stack.enter_context(patch("run_trade.cli.confirm_mainnet", return_value=True))
        mocks = {
            name: stack.enter_context(patch(f"run_trade.cli.{name}", return_value=0))
            for name in ("run_strategy", "adopt_live_state", "show_status", "show_account")
        }
        return main(), mocks


class TestN02TestnetHostAndEmptyAccount(unittest.TestCase):
    def test_testnet_with_default_mainnet_host_aligns_with_rest_and_allows_explicit_host(self) -> None:
        cfg_implicit = _base_cfg(testnet=True, host=MAINNET_HOST)
        cfg_explicit = _base_cfg(testnet=True, host=TESTNET_HOST)

        env = live_environment(cfg_implicit)
        rest = DeribitRest(host=cfg_implicit["deribit"]["host"], testnet=True)
        self.assertEqual(env.network, "testnet")
        self.assertEqual(env.host, TESTNET_HOST)
        self.assertEqual(rest.base_url, f"{TESTNET_HOST}/api/v2")
        self.assertEqual(market_environment(cfg_implicit), {"network": "testnet", "host": TESTNET_HOST})

        # 先按仅配 testnet: true 绑定目录，再显式补写 host: https://test.deribit.com，不应冲突锁死
        bind_live_environment(cfg_implicit)
        marker = json.loads((default_state_path().parent / ENV_MARKER_NAME).read_text(encoding="utf-8"))
        self.assertEqual(marker["host"], TESTNET_HOST)
        self.assertEqual(check_live_environment(cfg_explicit), env)

    def test_mainnet_flag_with_testnet_host_is_rejected(self) -> None:
        for bad_host in (TESTNET_HOST, "https://TEST.DERIBIT.COM/api/v2", "test.deribit.com"):
            with self.subTest(host=bad_host):
                cfg = _base_cfg(testnet=False, host=bad_host)
                with self.assertRaises(ConfigError):
                    validate_config(cfg)
                with self.assertRaises(ValueError):
                    live_environment(cfg)

    def test_bind_true_rejects_empty_account_and_leaves_no_marker(self) -> None:
        cfg_no_key = _base_cfg(testnet=True, host=TESTNET_HOST, api_key="")
        with self.assertRaises(LiveEnvironmentError):
            check_live_environment(cfg_no_key, bind=True)
        marker_path = default_state_path().parent / ENV_MARKER_NAME
        self.assertFalse(marker_path.exists())

        for flag, target in (("--execute", "run_strategy"), ("--adopt-state", "adopt_live_state")):
            with self.subTest(flag=flag):
                rc, mocks = _run_cli(cfg_no_key, flag)
                self.assertEqual(rc, 1)
                mocks[target].assert_not_called()
                self.assertFalse(marker_path.exists())

        # 补齐 API key 后可正常绑定并执行
        rc, mocks = _run_cli(_base_cfg(testnet=True, host=TESTNET_HOST, api_key=KEY_A), "--execute")
        self.assertEqual(rc, 0)
        mocks["run_strategy"].assert_called_once()
        self.assertTrue(marker_path.exists())


class TestN03BindMonitorAndSameDayAdopt(unittest.TestCase):
    def test_pre_bind_environment_on_fresh_dir_does_not_trigger_missed_run_alert(self) -> None:
        import pandas as pd

        from execution.environment import live_command_locks
        from run_trade.monitor import live_history_exists, run_monitor

        cfg = _base_cfg(testnet=True, host=TESTNET_HOST, api_key=KEY_A)
        rc, _mocks = _run_cli(cfg, "--bind-environment")
        self.assertEqual(rc, 0)
        self.assertTrue(paths.LIVE_LOCK_PATH.exists(), "预绑定持锁仍会创建目录锁文件")
        self.assertFalse(live_history_exists(), "仅预绑定过的新目录不应被当成已跑过实盘")

        class _Rest:
            def public_get(self, method, _params):
                return {"index_price": 90_000.0} if method == "public/get_index_price" else {}

            def private_get(self, method, _params):
                if method == "private/get_position":
                    return {"size": 0.0}
                return []

        class _Reb:
            rest = _Rest()
            currency = "BTC"

            def get_account_summary(self):
                return {"equity": 1.0, "maintenance_margin": 0.0}

            def get_positions(self):
                return pd.Series(dtype=float)

            def get_open_orders(self):
                return []

            def strategy_position_problems(self):
                return []

        now = pd.Timestamp("2026-12-19 12:00", tz="UTC")
        with (
            patch("deribit.executor.OptionsRebalancer", return_value=_Reb()),
            patch("execution.lock.live_execution_lock_age", return_value=None),
            patch("run_trade.alerts.send_monitor_alert") as send,
        ):
            self.assertEqual(run_monitor(cfg, now=now), 0)
            send.assert_not_called()

            # 真正跑过一次实盘（普通锁）后，状态缺失仍须检出漏跑
            with live_command_locks(cfg):
                pass
            self.assertTrue(live_history_exists())
            self.assertEqual(run_monitor(cfg, now=now), 2)
            send.assert_called_once()

            # 已有实盘历史后再跑 --bind-environment（如 key 轮换）不得抹掉实盘历史
            rc2, _ = _run_cli(_base_cfg(testnet=True, host=TESTNET_HOST, api_key="fictional-client-id-nfix-B"), "--bind-environment")
            self.assertEqual(rc2, 0)
            self.assertTrue(live_history_exists())

    def test_same_day_adopt_does_not_skip_strategy_decision(self) -> None:
        import pandas as pd

        from execution.live_state import LiveExecutionState
        from models.symbols import OptionChainSnapshot
        from run_trade.executor import _resolve_strategy_target
        from run_trade.monitor import evaluate_monitor

        today = "2026-12-19"
        cfg = _base_cfg(testnet=True, host=TESTNET_HOST, api_key=KEY_A)
        LiveExecutionState(
            decision_date=today,
            status="confirmed",
            desired_positions={},
            actual_positions={},
            phase="adopted",
            regime="normal",
            strategy=None,
        ).save()

        snap = OptionChainSnapshot(
            exchange="Deribit",
            underlying="BTC",
            timestamp=pd.Timestamp(f"{today} 09:00", tz="UTC").to_pydatetime(),
            quotes=[],
        )
        cache = {
            "close": pd.DataFrame({"BTC": [90_000.0]}, index=pd.DatetimeIndex([today])),
            "snapshots": [snap],
        }
        propose_calls: list[str] = []

        def fake_propose(cfg_in, *, st, wings, decision_date, execute, cache):
            propose_calls.append(decision_date)
            empty_strategy = {
                "wheel": {
                    "phase": "cash",
                    "shorts": [],
                    "perp_contracts": 0.0,
                    "basis_strike": 0.0,
                    "lots": [],
                    "premium": {
                        "balance_btc": 0.0,
                        "total_earned_btc": 0.0,
                        "total_spent_btc": 0.0,
                        "overdraft_btc": 0.0,
                        "ledger": [],
                    },
                },
                "wings": {},
            }
            return {}, "cash", "normal", empty_strategy

        with patch("run_trade.executor._propose_single_day", side_effect=fake_propose):
            target, phase, _regime, proposed = _resolve_strategy_target(
                cfg, execute=True, actual={}, decision_date=today, cache=cache,
            )

        self.assertEqual(propose_calls, [today], "同日采纳后首次 --execute 应正常执行今日策略决策")
        self.assertEqual(target, {})
        self.assertNotEqual(phase, "adopted")
        self.assertIsNotNone(proposed)

        # 落盘真实策略决策后，同日再次 --execute 应复用决策，且巡检转绿
        LiveExecutionState(
            decision_date=today,
            status="confirmed",
            desired_positions=target,
            actual_positions=target,
            phase=phase,
            regime="normal",
            strategy=proposed,
        ).save()
        with patch("run_trade.executor._propose_single_day", side_effect=AssertionError("同日真实决策后应复用")):
            target2, phase2, _regime2, _st2 = _resolve_strategy_target(
                cfg, execute=True, actual={}, decision_date=today, cache=cache,
            )
        self.assertEqual((target2, phase2), (target, phase))
        report = evaluate_monitor(
            cfg,
            summary={"equity": 1.0, "maintenance_margin": 0.0},
            actual={},
            live_state=LiveExecutionState.load(),
            spot=90_000.0,
            open_orders=0,
            now=pd.Timestamp(f"{today} 10:05", tz="UTC"),
        )
        self.assertEqual(report.alerts, [])


class TestN01AndN05BundleRebuildAndIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "archive"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_archive_two_days(self) -> None:
        from datetime import UTC, datetime

        from models.symbols import OptionChainSnapshot, OptionQuote
        from scripts.archive_deribit_snapshot import archive_public_snapshot

        def _snap(day: int, spot: float) -> OptionChainSnapshot:
            ts = datetime(2026, 12, day, 9, 1, tzinfo=UTC)
            q = OptionQuote(
                raw_symbol="BTC-25DEC26-90000-P",
                underlying="BTC",
                expiry_str="25DEC26",
                strike=90_000.0,
                option_type="P",
                bid_price=0.02,
                ask_price=0.022,
                mark_price=0.021,
                mark_iv=0.6,
                delta=-0.25,
                index_price=spot,
                timestamp=ts,
            )
            return OptionChainSnapshot(exchange="Deribit", underlying="BTC", timestamp=ts, quotes=[q])

        class _Rest:
            def __init__(self, spot: float) -> None:
                self.spot = spot

            def public_get(self, method: str, _params: dict):
                if method == "public/get_index_price":
                    return {"index_price": self.spot}
                if method == "public/get_delivery_prices":
                    return {"data": [{"date": "2026-12-11", "delivery_price": 89_500.0}]}
                if method == "public/get_funding_rate_history":
                    ts_ms = int(datetime(2026, 12, 11, 8, 0, tzinfo=UTC).timestamp() * 1000)
                    return [{"timestamp": ts_ms, "interest_8h": 0.0001}]
                raise AssertionError(method)

        for day, spot in ((11, 90_000.0), (12, 91_000.0)):
            with patch(
                "scripts.archive_deribit_snapshot.fetch_deribit_option_chain",
                return_value=_snap(day, spot),
            ):
                archive_public_snapshot(self.root, rest=_Rest(spot))

    def test_n01_rebuild_recovers_from_corrupt_commit_marker_and_broken_staging(self) -> None:
        from data.historical import COMMIT_MARKER, STAGING_DIR, load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        self._make_archive_two_days()

        # 场景 1：.bundle-commit.json 损坏无法解析
        (self.root / COMMIT_MARKER).write_text("{corrupt-json", encoding="utf-8")
        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
        self.assertFalse((self.root / COMMIT_MARKER).exists())
        self.assertEqual(len(load_bundle(self.root).snapshots), 2)

        # 场景 2：.bundle-commit.json 合法但 .bundle-staging/ 缺失
        (self.root / COMMIT_MARKER).write_text(
            json.dumps({"generation": "g1", "files": {"snapshots.pkl": "deadbeef"}, "remove": []}),
            encoding="utf-8",
        )
        (self.root / STAGING_DIR).mkdir(exist_ok=True)
        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)
        self.assertFalse((self.root / COMMIT_MARKER).exists())
        self.assertFalse((self.root / STAGING_DIR).exists())
        self.assertEqual(len(load_bundle(self.root).snapshots), 2)

    def test_n01_rebuild_rejects_tampered_aux_csv_instead_of_resigning(self) -> None:
        import pandas as pd

        from data.historical import BundleIntegrityError, load_bundle
        from scripts.archive_deribit_snapshot import main as archive_main

        self._make_archive_two_days()
        # 篡改 funding_8h.csv：原包 sha256 校验必败
        pd.Series([0.9999], index=[pd.Timestamp("2026-12-11")], name="rate_8h").to_csv(
            self.root / "funding_8h.csv"
        )
        with self.assertRaises(BundleIntegrityError):
            load_bundle(self.root)

        with patch("scripts.archive_deribit_snapshot.log_setup"):
            self.assertEqual(archive_main(["--archive-dir", str(self.root), "--rebuild-from-daily"]), 0)

        rebuilt = load_bundle(self.root)
        self.assertTrue(rebuilt.funding_8h.empty, "被篡改的 funding_8h.csv 不得重签洗白")
        self.assertEqual(len(rebuilt.delivery_prices), 1, "未篡改且通过旧 manifest 校验的 delivery_prices.csv 应保留")

    def test_n05_manifest_type_format2_files_aux_csv_and_recover_whitelist(self) -> None:
        import yaml

        from data.historical import COMMIT_MARKER, BundleIntegrityError, load_bundle, recover_bundle
        from scripts.archive_deribit_snapshot import EXIT_INTEGRITY
        from scripts.archive_deribit_snapshot import main as archive_main

        self._make_archive_two_days()

        # 1) 非 dict manifest.yaml 必须抛 BundleIntegrityError 且 CLI 返回退出码 3
        manifest_path = self.root / "manifest.yaml"
        orig_manifest = manifest_path.read_text(encoding="utf-8")
        snap = load_bundle(self.root).snapshots[-1]
        for bad_yaml in ("- a\n- b\n", "just-a-scalar\n"):
            with self.subTest(bad_yaml=bad_yaml):
                manifest_path.write_text(bad_yaml, encoding="utf-8")
                with self.assertRaises(BundleIntegrityError):
                    load_bundle(self.root)
                with (
                    patch("scripts.archive_deribit_snapshot.log_setup"),
                    patch("scripts.archive_deribit_snapshot.DeribitRest") as rest,
                    patch("scripts.archive_deribit_snapshot.fetch_deribit_option_chain", return_value=snap),
                ):
                    rest.return_value.public_get.return_value = {"index_price": 91_000.0}
                    self.assertEqual(archive_main(["--archive-dir", str(self.root)]), EXIT_INTEGRITY)

        # 2) bundle_format: 2 缺 files / files: null / 漏列核心文件不得跳过校验和
        parsed = yaml.safe_load(orig_manifest)
        for bad_files in (None, {}, {"underlying_close.csv": parsed["files"]["underlying_close.csv"]}):
            with self.subTest(bad_files=bad_files):
                tampered = dict(parsed, files=bad_files)
                manifest_path.write_text(yaml.safe_dump(tampered), encoding="utf-8")
                with self.assertRaises(BundleIntegrityError):
                    load_bundle(self.root)
        manifest_path.write_text(orig_manifest, encoding="utf-8")

        # 3) 损坏的手工辅助 CSV 必须包装为 BundleIntegrityError
        bad_aux_root = Path(self._tmp.name) / "bad_aux"
        import shutil

        shutil.copytree(self.root, bad_aux_root)
        parsed2 = yaml.safe_load((bad_aux_root / "manifest.yaml").read_text(encoding="utf-8"))
        parsed2["files"].pop("funding_8h.csv", None)
        (bad_aux_root / "manifest.yaml").write_text(yaml.safe_dump(parsed2), encoding="utf-8")
        (bad_aux_root / "funding_8h.csv").write_text(",rate_8h\nnot-a-date,abc\n", encoding="utf-8")
        with self.assertRaises(BundleIntegrityError):
            load_bundle(bad_aux_root)

        # 4) recover_bundle 拒绝路径穿越（files / remove 白名单）
        victim = self.root.parent / "outside_victim.txt"
        victim.write_text("do-not-delete", encoding="utf-8")
        (self.root / COMMIT_MARKER).write_text(
            json.dumps({"generation": "evil", "files": {"snapshots.pkl": "deadbeef"}, "remove": ["../outside_victim.txt"]}),
            encoding="utf-8",
        )
        with self.assertRaises(BundleIntegrityError):
            recover_bundle(self.root)
        self.assertTrue(victim.exists(), "不得越界删除包目录外文件")
        (self.root / COMMIT_MARKER).write_text(
            json.dumps({"generation": "evil2", "files": {"../outside_victim.txt": "deadbeef"}, "remove": []}),
            encoding="utf-8",
        )
        with self.assertRaises(BundleIntegrityError):
            recover_bundle(self.root)
        self.assertTrue(victim.exists())


class TestN04NonUtcSnapshotDayAlignment(unittest.TestCase):
    def _bundle_crossing_utc_midnight(self):
        from datetime import UTC, datetime, timedelta, timezone

        import pandas as pd

        from data.historical import HistoricalMarketBundle
        from models.symbols import OptionChainSnapshot, OptionQuote

        tz_plus8 = timezone(timedelta(hours=8))
        ts_day1 = datetime(2026, 12, 16, 0, 30, tzinfo=tz_plus8)  # 2026-12-15 16:30 UTC
        ts_day2 = datetime(2026, 12, 16, 16, 10, tzinfo=UTC)  # 2026-12-16 16:10 UTC

        def _snap(ts: datetime, spot: float, mark: float) -> OptionChainSnapshot:
            q = OptionQuote(
                raw_symbol="BTC-25DEC26-90000-P",
                underlying="BTC",
                expiry_str="25DEC26",
                strike=90_000.0,
                option_type="P",
                bid_price=mark - 0.001,
                ask_price=mark + 0.001,
                mark_price=mark,
                mark_iv=0.60,
                delta=-0.25,
                index_price=spot,
                timestamp=ts,
            )
            return OptionChainSnapshot(exchange="Deribit", underlying="BTC", timestamp=ts, quotes=[q])

        close = pd.DataFrame(
            {"BTC": [90_000.0, 95_000.0]},
            index=pd.DatetimeIndex(["2026-12-15", "2026-12-16"]),
        )
        snaps = [_snap(ts_day1, 90_000.0, 0.03), _snap(ts_day2, 95_000.0, 0.02)]
        return HistoricalMarketBundle(underlying_close=close, snapshots=snaps, source="historical")

    def test_downstream_consumers_align_non_utc_snapshots_to_utc_day(self) -> None:
        import pandas as pd

        from backtest.research.backtest import build_mark_matrix
        from data.factors import compute_iv_series
        from data.historical import prepare_research_bundle_from_cfg, validate_spot_alignment

        bundle = self._bundle_crossing_utc_midnight()
        cfg = _base_cfg()
        cfg["wheel"]["decision_hour_utc"] = 16
        cfg["data"]["snapshot_max_delay_minutes"] = 60

        # 1) spot 对齐校验应按 UTC 归日并比对满 2 天（不会把 12-15 错对到 12-16 的 95k）
        stats = validate_spot_alignment(bundle)
        self.assertEqual(stats["days"], 2)
        self.assertAlmostEqual(stats["max"], 0.0)

        prepared, prep_stats = prepare_research_bundle_from_cfg(bundle, cfg)
        self.assertEqual(prep_stats["timing_days"], 2)
        self.assertEqual(prep_stats["spot_days"], 2)

        # 2) bundle.slice("2026-12-15", "2026-12-15") 应保留 +08:00 跨零点快照
        sliced = prepared.slice(pd.Timestamp("2026-12-15"), pd.Timestamp("2026-12-15"))
        self.assertEqual(len(sliced.snapshots), 1)

        # 3) build_mark_matrix 产出两条不同 UTC 日期索引，而非重复 2026-12-16
        marks = build_mark_matrix(prepared.snapshots, ["BTC-25DEC26-90000-P"], prepared.underlying_close["BTC"])
        self.assertEqual(list(marks.index), [pd.Timestamp("2026-12-15"), pd.Timestamp("2026-12-16")])

        # 4) compute_iv_series 产出两条不同 UTC 日期索引
        iv = compute_iv_series(prepared.snapshots, prepared.underlying_close)
        self.assertEqual(list(iv.index), [pd.Timestamp("2026-12-15"), pd.Timestamp("2026-12-16")])

    def test_step1_append_history_uses_utc_snapshot_day(self) -> None:
        import pandas as pd

        from data.cache import save_cache
        from step1_data import _append_history_if_compatible

        bundle = self._bundle_crossing_utc_midnight()
        cfg = _base_cfg()
        cfg["data"]["source"] = "synthetic"
        cfg["data"]["append_history"] = True
        cache_file = default_state_path().parent / "n04_cache.pkl"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        save_cache(bundle.underlying_close.iloc[:1], bundle.snapshots[:1], cache_file)

        with patch("step1_data.cache_path_for", return_value=cache_file):
            combined_close, combined_snaps = _append_history_if_compatible(
                bundle.underlying_close.iloc[1:], bundle.snapshots[1:], cfg
            )
        self.assertEqual(list(combined_close.index), [pd.Timestamp("2026-12-15"), pd.Timestamp("2026-12-16")])
        self.assertEqual(len(combined_snaps), 2)


class TestN06N07N08TailSettleAdoptTemplateAndSanitizedTrace(unittest.TestCase):
    def test_n06_redo_converge_preserves_same_day_tail_settle_credit(self) -> None:
        from datetime import UTC, datetime

        import pandas as pd

        from execution.strategy_state import converge_partial_strategy, strategy_to_dict
        from models.instruments import PERP_COL
        from models.symbols import OptionQuote
        from strategy.wheel import PremiumPool, ShortLeg, WheelState

        # partial 当日（2026-12-18）08:00 UTC 同时到期：
        # 1) 实值短 Put（需转 perp 但 perp 未成交 → 次日 p_perp == s0.perp_contracts 走 redo=True）
        # 2) 实值保护翼 Put（08:00 UTC 已现金交割，tail_settle 贷记 +0.0222 BTC 记在 s1.premium）
        ts_prev = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
        exp_put = OptionQuote(
            raw_symbol="BTC-18DEC26-95000-P",
            underlying="BTC",
            expiry_str="18DEC26",
            strike=95_000.0,
            option_type="P",
            mark_price=0.05,
            mark_iv=0.6,
            delta=-0.6,
            index_price=90_000.0,
            timestamp=ts_prev,
        )
        exp_wing = OptionQuote(
            raw_symbol="BTC-18DEC26-92000-P",
            underlying="BTC",
            expiry_str="18DEC26",
            strike=92_000.0,
            option_type="P",
            mark_price=0.025,
            mark_iv=0.6,
            delta=-0.4,
            index_price=90_000.0,
            timestamp=ts_prev,
        )
        s0 = WheelState(
            shorts=[ShortLeg(exp_put, 0.02, "weekly", "P", 1.0)],
            perp_contracts=-9000.0,
            basis_strike=90_000.0,
            premium=PremiumPool(),
        )
        s0.premium.credit(0.02, "live fill sell BTC-18DEC26-95000-P", "2026-12-17")
        w0 = {"P": (exp_wing, 1.0)}

        s1 = WheelState(
            shorts=[],
            perp_contracts=0.0,  # 目标平掉 perp，但实际未成交
            basis_strike=0.0,
            premium=PremiumPool(),
        )
        s1.premium.credit(0.02, "live fill sell BTC-18DEC26-95000-P", "2026-12-17")
        s1.premium.force_debit(0.0556, "到期结算 BTC-18DEC26-95000-P", "2026-12-18", event_id="settle:2026-12-18:BTC-18DEC26-95000-P:1.0")
        s1.premium.credit(0.0222, "尾部到期结算 BTC-18DEC26-92000-P", "2026-12-18", event_id="tail_settle:2026-12-18:BTC-18DEC26-92000-P:1.0")
        w1: dict = {}

        fills = [
            {
                "instrument": "BTC-18DEC26-95000-P",
                "action": "sell",
                "order_id": "ord-open-1",
                "filled_amount": 1.0,
                "average_price": 0.02,
                "fee": 0.0,
            }
        ]
        st, _wings, audit = converge_partial_strategy(
            strategy_to_dict(s0, w0),
            strategy_to_dict(s1, w1),
            actual={PERP_COL: -9000.0},
            recorded={PERP_COL: -9000.0},
            fills=fills,
            decision_date="2026-12-19",
            decision_ts=pd.Timestamp("2026-12-19 09:00", tz="UTC"),
            partial_decision_ts=pd.Timestamp("2026-12-18 09:00", tz="UTC"),
            quote_for=lambda _sym: None,
            spot=90_000.0,
        )
        self.assertEqual(audit["base"], "committed")
        self.assertEqual(audit["redo_settlement"], ["BTC-18DEC26-95000-P"])
        tail_entries = [e for e in st.premium.ledger if str(e.get("event_id") or "").startswith("tail_settle:")]
        self.assertEqual(len(tail_entries), 1, "redo=True 时不得丢掉同日已到期保护翼的 tail_settle 贷记")
        self.assertAlmostEqual(float(tail_entries[0]["amount"]), 0.0222)
        self.assertAlmostEqual(st.premium.balance_btc, 0.02 + 0.0222, places=6)
        short_settle_entries = [e for e in st.premium.ledger if str(e.get("event_id") or "").startswith("settle:")]
        self.assertEqual(short_settle_entries, [], "短腿 settle: 留给本次 propose 重做，不应提前带入")

    def test_n07_adopt_first_run_gap_error_includes_valid_partial_v2_skeleton(self) -> None:
        import pandas as pd

        from execution.intent_journal import append_execution_intent
        from execution.live_state import LiveExecutionState, StateReadError
        from run_trade.session import adopt_live_state

        cfg = _base_cfg(testnet=True, host=TESTNET_HOST, api_key=KEY_A)
        state_path = default_state_path()
        state_path.parent.mkdir(parents=True, exist_ok=True)
        append_execution_intent(
            decision_date="2026-12-19",
            orders=[{"instrument": "BTC-25DEC26-90000-P", "action": "sell", "amount": 0.1, "label": "cot-20261219-01"}],
            state_path=state_path,
        )

        class _Rest:
            def private_get(self, method, _params):
                if method == "private/get_order_history_by_instrument":
                    return [
                        {
                            "order_id": "exch-1",
                            "instrument_name": "BTC-25DEC26-90000-P",
                            "direction": "sell",
                            "label": "cot-20261219-01",
                            "filled_amount": 0.1,
                            "average_price": 0.02,
                            "commission": 0.00003,
                            "creation_timestamp": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000) + 1000,
                            "last_update_timestamp": int(pd.Timestamp.now(tz="UTC").timestamp() * 1000) + 1000,
                        }
                    ]
                return []

            def public_get(self, _m, _p):
                return {"index_price": 90_000.0}

        class _Reb:
            rest = _Rest()
            currency = "BTC"

            def get_open_orders(self):
                return []

        class _Perp:
            symbol = "BTC-PERPETUAL"

        with (
            patch("run_trade.session._prepare_live_context", return_value=(_Reb(), _Perp(), None, {"BTC-25DEC26-90000-P": -0.1})),
            self.assertRaises(StateReadError) as ctx,
        ):
            adopt_live_state(cfg)

        msg = str(ctx.exception)
        self.assertIn('"version": 2', msg)
        self.assertIn('"status": "partial"', msg)
        self.assertIn("gross_option_cashflow_btc", msg)

        # 按提示骨架落盘首次主状态文件后，应通过 LiveExecutionState.load() 且 --adopt-state 成功闭合意图
        skeleton = {
            "version": 2,
            "decision_date": "2026-12-19",
            "status": "partial",
            "desired_positions": {},
            "actual_positions": {},
            "fills": [
                {
                    "instrument": "BTC-25DEC26-90000-P",
                    "action": "sell",
                    "order_id": "exch-1",
                    "filled_amount": 0.1,
                    "average_price": 0.02,
                    "fee": 0.00003,
                }
            ],
            "gross_option_cashflow_btc": 0.1 * 0.02 - 0.00003,
            "phase": "adopted",
            "regime": "normal",
            "strategy": None,
            "manual_review_required": False,
        }
        state_path.write_text(json.dumps(skeleton), encoding="utf-8")
        loaded = LiveExecutionState.load(state_path)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.status, "partial")

        with patch("run_trade.session._prepare_live_context", return_value=(_Reb(), _Perp(), None, {"BTC-25DEC26-90000-P": -0.1})):
            self.assertEqual(adopt_live_state(cfg), 0)

    def test_n08_monitor_failure_local_log_sanitizes_traceback_secrets(self) -> None:
        import pandas as pd

        from run_trade.monitor import MONITOR_FAILURE_EXIT_CODE, run_monitor

        secret_key = "SUPER_SECRET_API_KEY_9988"
        secret_tok = "SUPER_SECRET_API_SECRET_7766"
        secret_hook = "https://hooks.example.invalid/secret-token-5544"
        cfg = _base_cfg(testnet=True, host=TESTNET_HOST, api_key=secret_key)
        cfg["deribit"]["api_secret"] = secret_tok
        cfg["monitor"]["webhook_url"] = secret_hook

        def _boom(_cfg, *, now):
            raise RuntimeError(f"auth failed for key={secret_key} secret={secret_tok} hook={secret_hook}")

        with (
            patch("run_trade.monitor._collect_monitor_report", side_effect=_boom),
            patch("run_trade.alerts.send_monitor_alert") as send,
            self.assertLogs("run_trade.monitor", level="ERROR") as logs,
        ):
            rc = run_monitor(cfg, now=pd.Timestamp("2026-12-19 10:00", tz="UTC"))

        self.assertEqual(rc, MONITOR_FAILURE_EXIT_CODE)
        send.assert_called_once()
        # 检查完整日志记录（含格式化后的 exc_info，如果有）绝不含明文凭据
        rendered = "\n".join(
            f"{rec.getMessage()}\n{rec.exc_text or ''}"
            + ("" if not rec.exc_info else str(rec.exc_info[1]))
            for rec in logs.records
        )
        for secret in (secret_key, secret_tok, secret_hook):
            self.assertNotIn(secret, rendered, f"本地日志不应泄露敏感信息 {secret}")
        self.assertIn("Traceback", rendered, "本地日志应仍保留脱敏后的堆栈信息")


if __name__ == "__main__":
    unittest.main()
