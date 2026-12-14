"""Tardis options_chain 流式导入器单测与端到端 walk-forward smoke 测试。"""

from __future__ import annotations

import csv
import gzip
import io
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from backtest.metrics import is_smoke_source
from backtest.walk_forward import run_walk_forward
from config.loader import load_config
from data.historical import load_bundle, validate_spot_alignment_from_cfg
from scripts.import_tardis_bundle import (
    SYNTHETIC_EXCHANGE_TAG,
    DataProvenanceError,
    TardisDownloadError,
    discover_tardis_files,
    extract_snapshot_from_file,
    extract_snapshot_from_stream,
    import_tardis_bundle,
    infer_date_from_filename,
    main,
    resolve_source_label,
    stream_extract_tardis_day,
    write_tardis_csv_gz_from_snapshot,
)
from step1_data import generate_synthetic_option_chain

_CSV_HEADER = (
    "exchange,symbol,timestamp,local_timestamp,type,strike_price,expiration,"
    "open_interest,last_price,bid_price,bid_amount,bid_iv,ask_price,ask_amount,ask_iv,"
    "mark_price,mark_iv,underlying_index,underlying_price,delta,gamma,vega,theta,rho\n"
)


def _us(iso_utc: str) -> int:
    return int(datetime.fromisoformat(iso_utc).replace(tzinfo=UTC).timestamp() * 1_000_000)


def _retag_exchange(path: Path, exchange: str) -> Path:
    """改写 .csv.gz 每行的 exchange 列：把合成样本改成 ``deribit`` 即模拟真实 Tardis 导出。"""
    with gzip.open(path, "rt", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    col = rows[0].index("exchange")
    for row in rows[1:]:
        row[col] = exchange
    with gzip.open(path, "wt", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows(rows)
    return path


def _write_days(raw_dir: Path, snaps: list, *, exchange: str | None = None) -> list[Path]:
    """按 Tardis 命名写多日样本；exchange 非空时改写来源列（``deribit`` = 模拟真实导出）。"""
    raw_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    for snap in snaps:
        out = raw_dir / f"deribit_options_chain_{snap.timestamp.strftime('%Y-%m-%d')}_OPTIONS.csv.gz"
        write_tardis_csv_gz_from_snapshot(snap, out, include_noise_rows=True)
        if exchange is not None:
            _retag_exchange(out, exchange)
        paths.append(out)
    return paths


class TardisStreamExtractionTest(unittest.TestCase):
    def test_streaming_cutoff_filtering_iv_div100_delta_backfill_and_nearest_spot(self) -> None:
        """验证 09:00 截帧、流式提前终止、币本位过滤、IV/100、缺 delta 补算、最近到期 spot 去基差。"""
        exp_past = _us("2025-03-01T08:00:00")
        exp_near = _us("2025-03-08T08:00:00")
        exp_far = _us("2025-06-27T08:00:00")

        lines = [
            _CSV_HEADER,
            # 当日 08:00 已交割合约 -> 过滤
            f"deribit,BTC-1MAR25-90000-C,{_us('2025-03-01T07:50:00')},{_us('2025-03-01T07:50:00')},"
            f"call,90000,{exp_past},10,0.01,0.009,5,60,0.011,5,62,0.010,61,BTC-1MAR25,90000,0.5,,,,\n",
            # 非 BTC 与线性 BTC_USDC 合约 -> 过滤
            f"deribit,ETH-8MAR25-3000-C,{_us('2025-03-01T08:30:00')},{_us('2025-03-01T08:30:00')},"
            f"call,3000,{exp_near},50,0.02,0.019,5,70,0.021,5,72,0.020,71,ETH-8MAR25,3000,0.5,,,,\n",
            f"deribit,BTC_USDC-8MAR25-90000-C,{_us('2025-03-01T08:30:00')},{_us('2025-03-01T08:30:00')},"
            f"call,90000,{exp_near},50,1500,1450,1,60,1550,1,62,1500,61,BTC_USDC-8MAR25,90000,0.5,,,,\n",
            # 近月合约早期报价（会被 08:59 报价覆盖）
            f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T08:10:00')},{_us('2025-03-01T08:10:00')},"
            f"call,90000,{exp_near},100,0.02,0.018,2,58,0.022,2,62,0.020,60,SYN.BTC-8MAR25,89500,0.48,,,,\n",
            # 近月合约 08:59 最新报价（spot=90000，IV=65.0 -> 0.65）
            f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T08:59:30')},{_us('2025-03-01T08:59:31')},"
            f"call,90000,{exp_near},120,0.025,0.024,3,64.0,0.026,4,66.0,0.025,65.0,SYN.BTC-8MAR25,90000,0.51,0.0001,50,-20,\n",
            # 远月合约（期货基差 +5% = 94500，缺失 delta -> 应由 BS 补算；且不应拉偏 spot）
            f"deribit,BTC-27JUN25-80000-P,{_us('2025-03-01T08:55:00')},{_us('2025-03-01T08:55:01')},"
            f"put,80000,{exp_far},200,0.04,0.039,5,71.0,0.041,5,73.0,0.040,72.0,BTC-27JUN25,94500,,,,,\n",
            # 09:00:10 在 grace 窗口内但超过 09:00:00 截帧 -> 忽略
            f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T09:00:10')},{_us('2025-03-01T09:00:10')},"
            f"call,90000,{exp_near},120,0.09,0.089,3,99.0,0.091,4,99.0,0.090,99.0,SYN.BTC-8MAR25,99000,0.99,,,,\n",
            # 09:02:00 超过 grace -> 触发提前终止，后面毒丸行不应被扫描
            f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T09:02:00')},{_us('2025-03-01T09:02:00')},"
            f"call,90000,{exp_near},120,0.5,0.49,3,150.0,0.51,4,150.0,0.50,150.0,SYN.BTC-8MAR25,120000,0.99,,,,\n",
            "POISON_ROW_MUST_NOT_BE_READ\n",
        ]

        snap, spot, stats = extract_snapshot_from_stream(io.StringIO("".join(lines)), currency="BTC")
        self.assertEqual(stats["stopped_early"], 1)
        self.assertEqual(stats["rows_scanned"], 8)  # 停在 09:02:00，未读第 9 行毒丸
        self.assertEqual(len(snap.quotes), 2)
        self.assertEqual(snap.timestamp, datetime(2025, 3, 1, 9, 0, tzinfo=UTC))
        # spot 取最近到期（8MAR25）90000，不被远月 +5% 基差拉偏
        self.assertAlmostEqual(spot, 90000.0)

        by_sym = {q.raw_symbol: q for q in snap.quotes}
        near_c = by_sym["BTC-8MAR25-90000-C"]
        self.assertAlmostEqual(near_c.mark_iv, 0.65)
        self.assertAlmostEqual(near_c.bid_iv, 0.64)
        self.assertAlmostEqual(near_c.ask_iv, 0.66)
        self.assertAlmostEqual(near_c.mark_price, 0.025)
        self.assertAlmostEqual(near_c.bid_price, 0.024)
        self.assertAlmostEqual(near_c.ask_price, 0.026)
        self.assertAlmostEqual(near_c.delta, 0.51)
        self.assertAlmostEqual(near_c.index_price, 90000.0)

        far_p = by_sym["BTC-27JUN25-80000-P"]
        self.assertAlmostEqual(far_p.mark_iv, 0.72)
        self.assertIsNotNone(far_p.delta)
        self.assertLess(far_p.delta, 0.0)
        self.assertAlmostEqual(far_p.index_price, 90000.0)

    def test_infer_date_from_filename(self) -> None:
        self.assertEqual(
            infer_date_from_filename("deribit_options_chain_2025-04-01_OPTIONS.csv.gz"),
            pd.Timestamp("2025-04-01"),
        )
        self.assertIsNone(infer_date_from_filename("OPTIONS.csv.gz"))

    def test_stream_download_handles_200_and_429(self) -> None:
        exp_near = _us("2025-03-08T08:00:00")
        csv_bytes = (
            _CSV_HEADER
            + f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T08:59:00')},{_us('2025-03-01T08:59:00')},"
            + f"call,90000,{exp_near},100,0.02,0.019,3,60.0,0.021,4,62.0,0.020,61.0,SYN.BTC-8MAR25,90000,0.50,,,,\n"
        ).encode("utf-8")
        gz_payload = gzip.compress(csv_bytes)

        class _Resp:
            def __init__(self, status_code: int, raw_bytes: bytes = b"", text: str = ""):
                self.status_code = status_code
                self.raw = io.BytesIO(raw_bytes)
                self.text = text
                self.closed = False

            def close(self):
                self.closed = True

        with patch("scripts.import_tardis_bundle.requests.get", return_value=_Resp(200, gz_payload)):
            snap, spot, _stats = stream_extract_tardis_day("2025-03-01")
            self.assertEqual(len(snap.quotes), 1)
            self.assertAlmostEqual(spot, 90000.0)

        err_body = '{"code":277,"message":"This account has reached its data transfer limit."}'
        with patch("scripts.import_tardis_bundle.requests.get", return_value=_Resp(429, text=err_body)), (
            self.assertRaises(TardisDownloadError)
        ):
            stream_extract_tardis_day("2025-03-01")


class TardisBundleAndWalkForwardSmokeTest(unittest.TestCase):
    def test_import_tardis_samples_and_run_walk_forward_strict_delivery(self) -> None:
        """用构造的 Tardis 24 列 .csv.gz 样本跑通：导入 -> bundle 校验 -> walk-forward（关闭交割价代理）。"""
        close, snaps = generate_synthetic_option_chain("BTC", trading_days=75, seed=7)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            raw_dir = tmp_root / "tardis_raw"
            bundle_dir = tmp_root / "bundle"
            raw_dir.mkdir()

            for snap in snaps:
                day_str = snap.timestamp.strftime("%Y-%m-%d")
                out_gz = raw_dir / f"deribit_options_chain_{day_str}_OPTIONS.csv.gz"
                write_tardis_csv_gz_from_snapshot(snap, out_gz, include_noise_rows=True)

            # 配套写入与 Deribit 免费导出脚本同格式的 delivery_prices.csv / funding_8h.csv
            delivery_csv = tmp_root / "delivery_prices.csv"
            funding_csv = tmp_root / "funding_8h.csv"
            close.iloc[:, 0].rename("price").to_csv(delivery_csv)
            pd.Series(0.0001, index=close.index, name="rate_8h").to_csv(funding_csv)

            files = discover_tardis_files(raw_dir)
            self.assertEqual(len(files), 75)

            # 验证单文件解析
            s0, p0, st0 = extract_snapshot_from_file(files[0])
            self.assertEqual(st0["stopped_early"], 1)
            self.assertGreater(len(s0.quotes), 0)
            self.assertAlmostEqual(p0, float(close.iloc[0, 0]), places=4)

            # 通过 CLI main() 导入全量样本
            rc = main([
                "--input-dir",
                str(raw_dir),
                "--output-dir",
                str(bundle_dir),
                "--delivery-csv",
                str(delivery_csv),
                "--funding-csv",
                str(funding_csv),
            ])
            self.assertEqual(rc, 0)

            bundle = load_bundle(bundle_dir)
            # 样本由合成链转写：必须如实标 synthetic，不得冒充真实 Tardis 数据
            self.assertEqual(bundle.source, "synthetic")
            self.assertEqual(bundle.metadata["data_provenance"], "synthetic")
            self.assertEqual(len(bundle.snapshots), 75)
            self.assertEqual(len(bundle.delivery_prices), 75)
            self.assertEqual(len(bundle.funding_8h), 75)

            cfg = load_config()
            align = validate_spot_alignment_from_cfg(bundle, cfg)
            self.assertEqual(align["days"], 75)
            self.assertLess(align["max"], 1e-6)

            # 关键：在真实历史口径（allow_delivery_price_proxy=False）下跑通 walk-forward
            wf_cfg = {
                **cfg,
                "backtest": {**cfg["backtest"], "allow_delivery_price_proxy": False},
                "walk_forward": {"train_days": 40, "test_days": 15, "step_days": 15},
                "risk": {"strict": False},
            }
            result = run_walk_forward(bundle, wf_cfg)
            self.assertGreaterEqual(result.metadata["n_folds"], 2)
            self.assertEqual(len(result.fold_reports), result.metadata["n_folds"])
            self.assertFalse(result.oos_pnl.empty)
            # 合成来源的 OOS 结果只能是 smoke_test，不能报成 research
            self.assertEqual(result.aggregate.mode, "smoke_test")

    def test_empty_input_files_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ValueError):
            import_tardis_bundle([], tmp)

    def test_import_preserves_gap_day_delivery_prices(self) -> None:
        """Tardis 原始 CSV 缺某一天时，导入的 bundle 须保留该缺口日在 delivery_csv 中的交割价。"""
        close, snaps = generate_synthetic_option_chain("BTC", trading_days=4, seed=11)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            raw_dir = tmp_root / "raw"
            bundle_dir = tmp_root / "bundle"
            raw_dir.mkdir()
            # 跳过第 2 天（snaps[1]），模拟单日断流
            gap_day = close.index[1]
            for idx in (0, 2, 3):
                snap = snaps[idx]
                out_gz = raw_dir / f"deribit_options_chain_{snap.timestamp.strftime('%Y-%m-%d')}_OPTIONS.csv.gz"
                write_tardis_csv_gz_from_snapshot(snap, out_gz, include_noise_rows=False)
            delivery_csv = tmp_root / "delivery_prices.csv"
            close.iloc[:, 0].rename("price").to_csv(delivery_csv)

            import_tardis_bundle(
                discover_tardis_files(raw_dir),
                bundle_dir,
                delivery_csv=delivery_csv,
            )
            loaded = load_bundle(bundle_dir)
            self.assertEqual(len(loaded.snapshots), 3)
            self.assertIn(gap_day, loaded.delivery_prices.index)
            self.assertAlmostEqual(float(loaded.delivery_prices.loc[gap_day]), float(close.iloc[1, 0]))



class TardisProvenanceTest(unittest.TestCase):
    """bundle 的 source / data_provenance 必须如实反映数据来源，真实与合成不得混淆。"""

    def setUp(self) -> None:
        _close, self.snaps = generate_synthetic_option_chain("BTC", trading_days=4, seed=5)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_writer_tags_every_row_as_synthetic(self) -> None:
        out = write_tardis_csv_gz_from_snapshot(self.snaps[0], self.root / "x_2025-01-01.csv.gz", include_noise_rows=True)
        with gzip.open(out, "rt", encoding="utf-8", newline="") as fh:
            exchanges = {row["exchange"] for row in csv.DictReader(fh)}
        self.assertEqual(exchanges, {SYNTHETIC_EXCHANGE_TAG})

    def test_synthetic_samples_default_to_synthetic_source(self) -> None:
        files = _write_days(self.root / "raw", self.snaps)
        summary = import_tardis_bundle(files, self.root / "bundle")
        self.assertEqual((summary["source"], summary["data_provenance"]), ("synthetic", "synthetic"))
        bundle = load_bundle(self.root / "bundle")
        self.assertEqual(bundle.source, "synthetic")
        self.assertTrue(is_smoke_source(bundle.source))
        self.assertEqual(bundle.metadata["data_provenance"], "synthetic")
        self.assertEqual(bundle.metadata["input_format"], "tardis_options_chain_csv")
        self.assertEqual(bundle.metadata["n_input_files"], 4)

    def test_real_tardis_rows_default_to_tardis_source(self) -> None:
        files = _write_days(self.root / "raw", self.snaps, exchange="deribit")
        summary = import_tardis_bundle(files, self.root / "bundle")
        self.assertEqual((summary["source"], summary["data_provenance"]), ("tardis_options_chain", "tardis"))
        bundle = load_bundle(self.root / "bundle")
        self.assertEqual(bundle.source, "tardis_options_chain")
        self.assertFalse(is_smoke_source(bundle.source))
        self.assertEqual(bundle.metadata["data_provenance"], "tardis")

    def test_mixing_real_and_synthetic_files_is_rejected_before_writing(self) -> None:
        raw = self.root / "raw"
        _write_days(raw, self.snaps[:3], exchange="deribit")
        _write_days(raw, self.snaps[3:])  # 一个合成样本混进真实数据目录
        with self.assertRaises(DataProvenanceError) as ctx:
            import_tardis_bundle(discover_tardis_files(raw), self.root / "bundle")
        self.assertIn("混有", str(ctx.exception))
        self.assertFalse((self.root / "bundle").exists())

    def test_synthetic_samples_cannot_be_labelled_as_real_data(self) -> None:
        raw = self.root / "raw"
        files = _write_days(raw, self.snaps)
        with self.assertRaises(DataProvenanceError):
            import_tardis_bundle(files, self.root / "bundle", source_label="tardis_options_chain")
        with self.assertRaises(DataProvenanceError):
            main(["--input-dir", str(raw), "--output-dir", str(self.root / "cli"), "--source-label", "tardis_options_chain"])
        self.assertFalse((self.root / "bundle").exists())
        self.assertFalse((self.root / "cli").exists())
        # smoke 标签仍可显式指定
        summary = import_tardis_bundle(files, self.root / "ok", source_label="smoke_test")
        self.assertEqual((summary["source"], summary["data_provenance"]), ("smoke_test", "synthetic"))

    def test_single_file_mixing_real_and_synthetic_rows_is_rejected(self) -> None:
        exp_near = _us("2025-03-08T08:00:00")
        lines = [
            _CSV_HEADER,
            f"deribit,BTC-8MAR25-90000-C,{_us('2025-03-01T08:50:00')},{_us('2025-03-01T08:50:00')},"
            f"call,90000,{exp_near},100,0.02,0.019,3,60.0,0.021,4,62.0,0.020,61.0,SYN.BTC-8MAR25,90000,0.50,,,,\n",
            f"{SYNTHETIC_EXCHANGE_TAG},BTC-8MAR25-95000-C,{_us('2025-03-01T08:55:00')},{_us('2025-03-01T08:55:00')},"
            f"call,95000,{exp_near},100,0.01,0.009,3,60.0,0.011,4,62.0,0.010,61.0,SYN.BTC-8MAR25,90000,0.30,,,,\n",
        ]
        with self.assertRaises(DataProvenanceError):
            extract_snapshot_from_stream(io.StringIO("".join(lines)), currency="BTC")

    def test_dates_download_path_labels_real_data(self) -> None:
        raw = _write_days(self.root / "raw", self.snaps[:1], exchange="deribit")[0]
        payload = raw.read_bytes()

        class _Resp:
            status_code = 200

            def __init__(self) -> None:
                self.raw = io.BytesIO(payload)

            def close(self) -> None:
                pass

        day = self.snaps[0].timestamp.strftime("%Y-%m-%d")
        with patch("scripts.import_tardis_bundle.requests.get", return_value=_Resp()):
            rc = main(["--dates", day, "--output-dir", str(self.root / "online")])
        self.assertEqual(rc, 0)
        bundle = load_bundle(self.root / "online")
        self.assertEqual(bundle.source, "tardis_options_chain")
        self.assertEqual(bundle.metadata["data_provenance"], "tardis")
        self.assertEqual(bundle.metadata["n_input_files"], 1)

    def test_resolve_source_label_rules(self) -> None:
        real, syn = [("a", False), ("b", False)], [("c", True)]
        self.assertEqual(resolve_source_label(real), ("tardis_options_chain", "tardis"))
        self.assertEqual(resolve_source_label(syn), ("synthetic", "synthetic"))
        self.assertEqual(resolve_source_label(syn, " Smoke "), ("Smoke", "synthetic"))
        # 真实数据允许自定义标签；data_provenance 仍如实记 tardis
        self.assertEqual(resolve_source_label(real, "tardis_2025q1"), ("tardis_2025q1", "tardis"))
        with self.assertRaises(DataProvenanceError):
            resolve_source_label(syn, "historical")
        with self.assertRaises(DataProvenanceError):
            resolve_source_label(real + syn)


if __name__ == "__main__":
    unittest.main()
