"""底盘：麦轮逆解和速度指令超时。

纯 Python，不打开串口，不依赖 ROS，在任何机器上都能做单元测试。

坐标系按 ROS REP 103：x 向前，y 向左，绕 z 轴逆时针为正。

逆解的依据是刚体平面运动加辊子约束。车体几何中心的速度为 vx、vy（米每秒）和
wz（弧度每秒），位于 (xi, yi) 的轮子，轮心速度为

    vix = vx - wz*yi,    viy = vy + wz*xi

辊子轴线与轮子滚动方向成 45 度。辊子绕自身轴线自由转动，只能提供垂直于辊子轴线
的速度，所以沿辊子轴线的速度分量只能由轮子转动提供：

    r*Ωi = vix + si*viy

r 是轮子半径，Ωi 是轮子转速（弧度每秒），si 是辊子方向的符号。四个轮子的位置是
(±lx, ±ly)，lx、ly 是半轴距和半轮距，代入得

    左前  r*Ω = vx - vy - (lx+ly)*wz    （si = -1）
    左后  r*Ω = vx + vy - (lx+ly)*wz    （si = +1）
    右前  r*Ω = vx + vy + (lx+ly)*wz    （si = +1）
    右后  r*Ω = vx - vy + (lx+ly)*wz    （si = -1）

符号与厂家驱动一致。退化检查：只给 vx 时四轮同速前滚；只给 wz 时左侧两轮后滚、
右侧两轮前滚，速度相等。

待实机核对（车轮架空）：
- 只给 vy 向左时，左前、右后轮向后滚，左后、右前轮向前滚。
- 几何参数取自厂家驱动，N4 量完实车后按实测尺寸更新。

节点里的接法（H6 写 ROS 节点时照此）：
- 收到 cmd_vel：用 twist_to_motor_rps 换算并下发，再调用 CmdTimeout.feed。
  换算报错（输入有 NaN 或无穷大）就发零速，不调用 feed。
- 定时器每一拍（例如 0.05 秒）调用 CmdTimeout.expired，为真就发零速。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Tuple


@dataclass(frozen=True)
class Geometry:
    """麦轮底盘的几何参数。"""

    wheelbase_m: float       # 轴距：前后轮轴之间的距离，等于 2*lx，米
    track_m: float           # 轮距：左右轮中心之间的距离，等于 2*ly，米
    wheel_diameter_m: float  # 轮子直径，等于 2*r，米


# 厂家驱动里的数值，尚未实测
ROSORIN_PRO = Geometry(wheelbase_m=0.17706, track_m=0.17165, wheel_diameter_m=0.08)


def twist_to_motor_rps(
    vx: float, vy: float, wz: float, geo: Geometry = ROSORIN_PRO
) -> Tuple[float, float, float, float]:
    """车体速度换算成电机 1~4 的转速指令，单位转每秒。

    vx、vy: 车体线速度，米每秒，向前、向左为正。
    wz: 车体角速度，弧度每秒，逆时针为正。
    返回值按电机号 1 左前、2 左后、3 右前、4 右后排列，可以直接交给 Board.set_motor_rps。
    输入里有 NaN 或无穷大时抛 ValueError。
    """
    if not all(math.isfinite(v) for v in (vx, vy, wz)):
        raise ValueError(f"速度指令含非有限值：vx={vx}, vy={vy}, wz={wz}")
    k = (geo.wheelbase_m + geo.track_m) / 2  # lx + ly，米
    fl = vx - vy - k * wz  # 左前轮的滚动线速度 r*Ω，米每秒
    rl = vx + vy - k * wz  # 左后
    fr = vx + vy + k * wz  # 右前
    rr = vx - vy + k * wz  # 右后
    rps_per_mps = 1.0 / (math.pi * geo.wheel_diameter_m)  # 滚动线速度 1 米每秒对应的转速，转每秒
    # 右侧两个电机与左侧镜像安装，车前进时转向相反，所以指令取反。
    # 每项加 0.0 是把 -0.0 规整成 0.0，零速报文才与 Board.stop_motors 逐字节相同。
    return (
        fl * rps_per_mps + 0.0,
        rl * rps_per_mps + 0.0,
        -fr * rps_per_mps + 0.0,
        -rr * rps_per_mps + 0.0,
    )


class CmdTimeout:
    """底盘速度指令超时：超过 timeout_s 秒没有新指令，就该给四个电机发零速。

    超时之后，每一拍 expired 都为真，零速会一直重发，单帧丢失也不要紧；
    直到下一条指令到来才恢复。启动后还没收到过指令时也为真。

    时刻 now 用单调时钟 time.monotonic()，单位秒；不用 ROS 时间，以免仿真时间跳变。
    从最后一条指令到零速发出，最长延迟是 timeout_s 加一个定时器周期。
    """

    def __init__(self, timeout_s: float = 0.5) -> None:
        # 无穷大等于关掉超时，NaN 会让比较永远为假，都不接受
        if not (math.isfinite(timeout_s) and timeout_s > 0):
            raise ValueError(f"超时 {timeout_s} 秒必须是正的有限值")
        self.timeout_s = timeout_s          # 超时时间，秒；0.5 是初值，按实测调整
        self._last: Optional[float] = None  # 最后一条指令的时刻，秒

    def feed(self, now: float) -> None:
        """收到一条有效的速度指令。"""
        self._last = now

    def expired(self, now: float) -> bool:
        """为真表示这一拍要发零速。"""
        return self._last is None or now - self._last > self.timeout_s
