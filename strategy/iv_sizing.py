"""旺老师 IV 档位 → 卖权张数乘数。"""

from __future__ import annotations


def _iv_percent(iv: float | None) -> float:
    if iv is None or iv <= 0:
        return 50.0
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
    iv = _iv_percent(mark_iv)
    if carcass or iv >= 250:
        return carcass_max_mult
    if iv >= 80:
        return 1.5
    if iv >= 50:
        return 1.0
    if iv >= 30:
        return 0.5
    return 0.25
