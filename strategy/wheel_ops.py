"""Wheel 引擎的底层共享操作（从 strategy/wheel.py 拆出）。

wheel.py 模块级 import wheel_lifecycle（生命周期结算/日权止盈）曾形成循环
依赖，迫使 lifecycle 函数体内 lazy import 这些纯函数；tail_engine/helpers.py
也因此留有一份 _quote_from_snap 拷贝。收口到本模块后依赖为单向：

    wheel_ops ← wheel_lifecycle ← wheel
    wheel_ops ← tail_engine/helpers

本模块只依赖 models/strategy.lots 等叶子模块，禁止 import strategy.wheel
（运行时）；WheelState/ShortLeg 仅在 TYPE_CHECKING 下引用。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from models.symbols import OptionChainSnapshot, OptionQuote
from strategy.lots import OPTION_CONTRACT_SIZE_BTC, release_call_cover

if TYPE_CHECKING:
    from strategy.wheel import ShortLeg, WheelState

def _quote_from_snap(snap: OptionChainSnapshot, symbol: str) -> OptionQuote | None:
    for q in snap.quotes:
        if q.raw_symbol == symbol:
            return q
    return None

def _remove_leg(st: WheelState, leg: ShortLeg) -> None:
    # OTM/主动平仓的 short Call 只释放 lot allocation；ITM 关仓另见 settlement。
    if leg.option_type == "C" and leg.contracts > 0 and st.lots:
        release_call_cover(st.lots, leg.contracts * OPTION_CONTRACT_SIZE_BTC)
    st.shorts = [s for s in st.shorts if s is not leg]

def _short_profit_pct(leg: ShortLeg, current_mark: float) -> float:
    if leg.entry_mark <= 0:
        return 0.0
    return (leg.entry_mark - current_mark) / leg.entry_mark
