"""配置三层 parity（审计 #22）。

值维度此前有三份竞争事实源（default.yaml / dataclass 默认 / ~113 处
consumer .get 字面量），已实测漂移。DEFAULTS 层建立后，本测试强制：
SCHEMA keys == DEFAULTS keys == default.yaml keys，且 default.yaml 值
== DEFAULTS 值——改任何一处不改另两处即红。
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

from config.schema import DEFAULTS, SCHEMA
from strategy.tail import TailConfig

DEFAULT_YAML = Path(__file__).resolve().parent.parent / "config" / "default.yaml"

# schema 注册但**有意不在 default.yaml / DEFAULTS** 的 legacy 键：
# - execution.dry_run：CLI 钉死，配置不生效（P1-9）
# - backtest.decision_hour_utc：唯一事实源在 wheel 段（schema 跨段一致性校验）
# - backtest.option_fee_btc_per_contract / perp_funding_rate_daily：legacy 别名
# - margin.max_mm_pct* / wheel.contracts：legacy，仅缺省 feeder
# - margin.pm_divergence_tolerance：legacy（实盘闸门改为分别校验压力损失与交易所 MM）
# - margin.itm_put_mm_factor：legacy（价内 Put 折扣方向反了，理论审查 #7 删除）
# - factor.volatile_daily_move：legacy 绝对涨跌阈值（理论审查 #3 改为 volatile_move_sigmas）
INTENTIONALLY_ABSENT = {
    ("execution", "dry_run"),
    ("backtest", "decision_hour_utc"),
    ("backtest", "option_fee_btc_per_contract"),
    ("backtest", "perp_funding_rate_daily"),
    ("margin", "max_mm_pct"),
    ("margin", "max_mm_pct_calm"),
    ("margin", "max_mm_pct_volatile"),
    ("margin", "pm_divergence_tolerance"),
    ("margin", "itm_put_mm_factor"),
    ("factor", "volatile_daily_move"),
    ("wheel", "contracts"),
}


class ConfigDefaultsParityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.yaml_cfg = yaml.safe_load(DEFAULT_YAML.read_text(encoding="utf-8"))

    def test_schema_and_defaults_have_identical_keys(self) -> None:
        for section in SCHEMA:
            schema_keys = set(SCHEMA[section])
            defaults_keys = set(DEFAULTS.get(section, {}))
            expected = schema_keys - {k for s, k in INTENTIONALLY_ABSENT if s == section}
            self.assertEqual(
                defaults_keys, expected,
                f"{section}: DEFAULTS 与 SCHEMA 键集不一致（除有意缺席的 legacy 键）",
            )

    def test_defaults_match_default_yaml_values(self) -> None:
        """DEFAULTS 值必须与 default.yaml 逐值一致（改一处不改另一处即红）。"""
        for section, values in DEFAULTS.items():
            yaml_section = self.yaml_cfg.get(section)
            self.assertIsInstance(yaml_section, dict, f"default.yaml 缺 {section} 段")
            for key, value in values.items():
                self.assertIn(key, yaml_section, f"default.yaml {section} 缺 {key}")
                self.assertEqual(
                    yaml_section[key], value,
                    f"{section}.{key}: DEFAULTS={value!r} != yaml={yaml_section[key]!r}",
                )

    def test_yaml_has_no_key_outside_schema(self) -> None:
        for section, values in self.yaml_cfg.items():
            if section == "universe":
                continue
            self.assertIn(section, SCHEMA, f"default.yaml 有 schema 外 section: {section}")
            unknown = sorted(set(values) - set(SCHEMA[section]))
            self.assertEqual(unknown, [], f"default.yaml {section} 有 schema 外键: {unknown}")

    def test_every_yaml_key_has_a_default(self) -> None:
        """default.yaml 的每个键都必须有 DEFAULTS 兜底（consumer 收口的前提）。"""
        for section, values in self.yaml_cfg.items():
            if section == "universe":
                continue
            for key in values:
                self.assertIn(
                    key, DEFAULTS.get(section, {}),
                    f"{section}.{key} 在 default.yaml 有值但 DEFAULTS 无兜底",
                )


if __name__ == "__main__":
    unittest.main()


# ---- P1 TailConfig 键（审计 #17 重组拆入）----


class TailConfigKeysTest(unittest.TestCase):
    def test_roll_keys_present(self) -> None:
        # P1-16：TailConfig 必须带 roll 两键，_roll_expiring_wing 不再绕过
        cfg = TailConfig()
        self.assertTrue(hasattr(cfg, "roll_max_spread_pct"))
        self.assertTrue(hasattr(cfg, "rollover_expensive_mult"))
        self.assertEqual(cfg.roll_max_spread_pct, 0.12)
        self.assertEqual(cfg.rollover_expensive_mult, 2.5)
