"""运动指令超时监测器（纯 Python 3.10，供车端安全网关与底盘驱动共用）。

任何持续运动通道都必须绑定超时器：超过 timeout_s 秒未收到新的合法指令，
expired(now) 即返回真，调用方必须持续下发停机指令，直到新指令到来。
时刻 now 统一采用单调时钟 time.monotonic()（单位：秒），不受系统校时跳变影响。
"""
from __future__ import annotations

import math
from typing import Optional


class CmdTimeout:
    """指令超时器：超过 timeout_s 秒没有新指令即判定超时。"""

    def __init__(self, timeout_s: float = 0.5) -> None:
        # 无穷大等于关掉超时，NaN 会让比较永远为假，都不接受
        if isinstance(timeout_s, bool) or not (math.isfinite(timeout_s) and timeout_s > 0):
            raise ValueError(f"超时 {timeout_s} 秒必须是正的有限值")
        self.timeout_s: float = float(timeout_s)  # 超时时间，秒
        self._last: Optional[float] = None        # 最近一条合法指令的单调时钟时刻，秒

    def feed(self, now: float) -> None:
        """喂入一条合法指令的到达时刻（单调时钟，单位：秒）。"""
        if isinstance(now, bool) or not math.isfinite(now):
            raise ValueError(f"时刻 {now} 必须是有限数值")
        self._last = float(now)

    def reset(self) -> None:
        """立即清零喂狗记录（用于急停、断连或模式切换后强制回到未激活态）。"""
        self._last = None

    def expired(self, now: float) -> bool:
        """返回真表示当前时刻（单位：秒）已超时或尚未收到过指令，应下发零速。"""
        return self._last is None or (now - self._last) > self.timeout_s
