"""与 RRC 控制板的一条串口会话：下发轮速，读舵机（带超时），接收 IMU 和电池电压上报。

单线程、轮询式：串口读写都在调用者的线程里完成，没有后台线程。ROS 节点里用一个
定时器驱动即可。这样行为是确定的，C++ 版可以照同样的逻辑写，两版好对比。

port 是已打开的串口，只用到 write(bytes)、read(n) 和 in_waiting 三样，pyserial 的
serial.Serial 符合。打开时把读超时设成几毫秒，例如

    serial.Serial("/dev/rrc", 1_000_000, timeout=0.005)

启动前先确认厂商驱动没在运行，两者不能同时占用串口。
"""
from __future__ import annotations

import struct
import time
from typing import Callable, List, Optional, Sequence, Tuple

from rrc_protocol import codec
from rrc_protocol.codec import Func, ServoRead

MOTOR_IDS = (1, 2, 3, 4)  # 电机号：左前、左后、右前、右后


class ServoReadError(Exception):
    """舵机读取失败：超时没有应答，或舵机报告读取失败。"""


class Board:
    """一条控制板会话。"""

    def __init__(self, port, clock: Callable[[], float] = time.monotonic) -> None:
        self._port = port                  # 已打开的串口
        self._clock = clock                # 单调时钟，秒
        self._parser = codec.FrameParser()
        self.imu: Optional[Tuple[float, ...]] = None  # 最近一次 IMU 上报 (ax, ay, az, gx, gy, gz)，g 和度每秒
        self.battery_mv: Optional[int] = None          # 最近一次电池电压，毫伏
        self.servo_timeouts = 0  # 舵机读取超时的次数
        self.servo_errors = 0    # 舵机报告读取失败的次数
        self.bad_frames = 0      # 校验通过、但内容解析不了的帧数

    @property
    def crc_errors(self) -> int:
        """校验失败的帧数，用来观察串口质量。"""
        return self._parser.crc_errors

    # ---------- 下发 ----------

    def set_motor_rps(self, rps: Sequence[float]) -> None:
        """下发电机 1~4 的转速，转每秒，顺序同 MOTOR_IDS。

        转速有 NaN 或无穷大时抛 ValueError，什么也不发。
        """
        if len(rps) != len(MOTOR_IDS):
            raise ValueError(f"要给 {len(MOTOR_IDS)} 个电机的转速，收到 {len(rps)} 个")
        self._port.write(codec.motor_speeds(zip(MOTOR_IDS, rps)))

    def stop_motors(self) -> None:
        """四个电机发零速。"""
        self.set_motor_rps((0.0,) * len(MOTOR_IDS))

    # ---------- 接收 ----------

    def poll(self) -> None:
        """处理串口里已经收到的字节，不等待。定时器每一拍调用一次。"""
        waiting = self._port.in_waiting
        if waiting:
            self._consume(self._port.read(waiting))

    def read_servo(
        self, servo_id: int, item: ServoRead = ServoRead.POSITION, timeout_s: float = 0.05
    ) -> int:
        """读一个舵机的位置、电压或温度，返回原始值。

        超过 timeout_s 秒没有应答，或舵机报告失败，抛 ServoReadError，
        并分别计入 servo_timeouts、servo_errors。最多阻塞 timeout_s 加一个串口读超时。
        timeout_s 的 0.05 秒是初值，按 H6 测出的读写周期调整。

        已知局限：上一次超时后迟到的应答，若恰好在这次请求之后才到，而且是同一个舵机、
        同一项，会被当成这次的结果。数值只是旧一些。
        """
        self.poll()  # 先处理掉已经到的旧数据，旧应答在这里丢弃
        self._port.write(codec.bus_servo_read(servo_id, item))
        deadline = self._clock() + timeout_s
        while True:
            # 没有数据时 read(1) 最多等一个串口读超时
            data = self._port.read(max(1, self._port.in_waiting))
            for reply_id, reply_item, value in self._consume(data):
                if reply_id == servo_id and reply_item == item:
                    if value is None:
                        self.servo_errors += 1
                        raise ServoReadError(f"舵机 {servo_id} 报告读取失败")
                    return value
            if self._clock() >= deadline:
                self.servo_timeouts += 1
                raise ServoReadError(f"舵机 {servo_id} 在 {timeout_s} 秒内没有应答")

    def _consume(self, data: bytes) -> List[Tuple[int, int, Optional[int]]]:
        """解析收到的字节：IMU 和电压存为最新值，舵机应答交给调用者匹配。"""
        replies: List[Tuple[int, int, Optional[int]]] = []
        for func, payload in self._parser.feed(data):
            try:
                if func == Func.IMU:
                    self.imu = codec.parse_imu(payload)
                elif func == Func.SYS:
                    mv = codec.parse_battery_mv(payload)
                    if mv is not None:
                        self.battery_mv = mv
                elif func == Func.BUS_SERVO:
                    replies.append(codec.parse_bus_servo_reply(payload))
            except struct.error:
                self.bad_frames += 1
        return replies
