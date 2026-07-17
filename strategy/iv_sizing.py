"""旺老师 IV 档位 → 卖权张数乘数。"""

from __future__ import annotations


def iv_percent(iv: float | None, *, default: float = 50.0) -> float:
    """归一化 IV 为百分数：0.65 -> 65；1.2（<5 小数形式）-> 120；None/<=0 返回 default。

    集中于此供 iv_sizing / carcass 共用，避免两处默认值不一致
    （sizing 用 50 中性档、carcass 用 0 不触发捡尸体）。
    """
    if iv is None or iv <= 0:
        return default
    return iv * 100.0 if iv < 5.0 else iv


def iv_contract_multiplier(
    mark_iv: float | None,
    *,
    carcass: bool = False,
    carcass_max_mult: float = 3.0,
) -> float:
    """
    IV 档位（旺老师刻度）→ 卖权张数乘数：
      [0, 30)    → 0.25×
      [30, 50)   → 0.5×
      [50, 80)   → 1.0×
      [80, 250)  → 1.5×
      ≥250 或捡尸体 → carcass_max_mult（默认 3.0×）
    """
    iv = iv_percent(mark_iv)
    if carcass or iv >= 250:
        return carcass_max_mult
    if iv >= 80:
        return 1.5
    if iv >= 50:
        return 1.0
    if iv >= 30:
        return 0.5
    return 0.25
