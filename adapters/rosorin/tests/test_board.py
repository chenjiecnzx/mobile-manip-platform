"""rosorin_driver.board 的单元测试：用假串口和假时钟，不需要实车。"""
import struct
import unittest

from rrc_protocol import codec
from rrc_protocol.codec import Func, ServoRead
from rosorin_driver.board import Board, ServoReadError
from rosorin_driver.chassis import twist_to_motor_rps


class FakeClock:
    """假时钟，单位秒。只在串口空等时往前走，超时测试不依赖真实时间。"""

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class FakePort:
    """假串口，接口与 pyserial 的 Serial 相同的那三样。

    responder: 每收到一帧就调用一次，返回要放进接收缓冲的字节；为 None 时不应答。
    chunk: 每次 read 最多给几个字节，用来模拟数据分几次到达。
    """

    READ_TIMEOUT_S = 0.005  # 串口读超时，秒

    def __init__(self, clock, responder=None, chunk=1 << 16):
        self.clock = clock
        self.responder = responder
        self.chunk = chunk
        self.written = []       # 主控发出的每一帧
        self.rx = bytearray()   # 控制板发来、还没被读走的字节

    @property
    def in_waiting(self):
        return len(self.rx)

    def write(self, data):
        self.written.append(bytes(data))
        if self.responder is not None:
            self.rx += self.responder(bytes(data))

    def read(self, size):
        if not self.rx:
            self.clock.t += self.READ_TIMEOUT_S  # 没有数据：空等一个读超时
            return b""
        n = min(size, self.chunk)
        out = bytes(self.rx[:n])
        del self.rx[:n]
        return out


def servo_reply(servo_id, item, value, status=0):
    """控制板对舵机读取请求的应答帧。"""
    fmt = {ServoRead.POSITION: "<h", ServoRead.VIN: "<H", ServoRead.TEMP: "<B"}[item]
    payload = struct.pack("<BBb", servo_id, int(item), status) + struct.pack(fmt, value)
    return codec.encode_frame(Func.BUS_SERVO, payload)


IMU_FRAME = codec.encode_frame(Func.IMU, struct.pack("<6f", 0, 0, 1, 0.5, -0.25, 2))
BATTERY_FRAME = codec.encode_frame(Func.SYS, bytes([0x04]) + struct.pack("<H", 11800))


def make(responder=None, chunk=1 << 16):
    clock = FakeClock()
    port = FakePort(clock, responder, chunk)
    return Board(port, clock), port, clock


class MotorTest(unittest.TestCase):
    def test_one_frame_per_command(self):
        board, port, _ = make()
        board.set_motor_rps((0.5, 0.5, -0.5, -0.5))
        self.assertEqual(
            port.written,
            [codec.motor_speeds([(1, 0.5), (2, 0.5), (3, -0.5), (4, -0.5)])],
        )

    def test_stop_is_four_zeros(self):
        board, port, _ = make()
        board.stop_motors()
        self.assertEqual(port.written, [codec.motor_speeds([(i, 0.0) for i in range(1, 5)])])

    def test_zero_twist_frame_equals_stop_frame(self):
        board, port, _ = make()
        board.set_motor_rps(twist_to_motor_rps(0.0, 0.0, 0.0))
        board.stop_motors()
        self.assertEqual(port.written[0], port.written[1])

    def test_needs_four_speeds(self):
        board, port, _ = make()
        with self.assertRaises(ValueError):
            board.set_motor_rps((0.1, 0.1, 0.1))
        self.assertEqual(port.written, [])

    def test_nan_sends_nothing(self):
        board, port, _ = make()
        with self.assertRaises(ValueError):
            board.set_motor_rps((0.1, float("nan"), 0.1, 0.1))
        self.assertEqual(port.written, [])


class ServoReadTest(unittest.TestCase):
    def test_position(self):
        board, port, _ = make(lambda req: servo_reply(2, ServoRead.POSITION, 512))
        self.assertEqual(board.read_servo(2), 512)
        self.assertEqual(port.written, [codec.bus_servo_read(2, ServoRead.POSITION)])

    def test_voltage_and_temperature(self):
        board, _, _ = make(lambda req: servo_reply(3, ServoRead.VIN, 11900))
        self.assertEqual(board.read_servo(3, ServoRead.VIN), 11900)
        board, _, _ = make(lambda req: servo_reply(4, ServoRead.TEMP, 36))
        self.assertEqual(board.read_servo(4, ServoRead.TEMP), 36)

    def test_reply_arrives_byte_by_byte(self):
        board, _, _ = make(lambda req: servo_reply(2, ServoRead.POSITION, 300), chunk=1)
        self.assertEqual(board.read_servo(2), 300)

    def test_other_servo_reply_ignored(self):
        replies = servo_reply(3, ServoRead.POSITION, 100) + servo_reply(2, ServoRead.POSITION, 512)
        board, _, _ = make(lambda req: replies)
        self.assertEqual(board.read_servo(2), 512)

    def test_stale_reply_dropped_before_request(self):
        # 上一次超时后迟到的应答，在这次请求之前已到：发请求前就丢掉
        board, port, _ = make(lambda req: servo_reply(2, ServoRead.POSITION, 512))
        port.rx += servo_reply(2, ServoRead.POSITION, 100)
        self.assertEqual(board.read_servo(2), 512)

    def test_timeout_is_bounded(self):
        board, _, clock = make()  # 不应答
        with self.assertRaises(ServoReadError):
            board.read_servo(2, timeout_s=0.05)
        self.assertGreaterEqual(clock.t, 0.05)
        self.assertLessEqual(clock.t, 0.05 + FakePort.READ_TIMEOUT_S + 1e-9)
        self.assertEqual(board.servo_timeouts, 1)
        self.assertEqual(board.servo_errors, 0)

    def test_servo_reports_failure(self):
        board, _, _ = make(lambda req: servo_reply(2, ServoRead.POSITION, 0, status=-1))
        with self.assertRaises(ServoReadError):
            board.read_servo(2)
        self.assertEqual(board.servo_errors, 1)
        self.assertEqual(board.servo_timeouts, 0)

    def test_malformed_reply_counted_then_timeout(self):
        short = codec.encode_frame(Func.BUS_SERVO, bytes([2, 0x05]))  # 少了状态和数值
        board, _, _ = make(lambda req: short)
        with self.assertRaises(ServoReadError):
            board.read_servo(2)
        self.assertEqual(board.bad_frames, 1)
        self.assertEqual(board.servo_timeouts, 1)

    def test_reports_during_read_are_kept(self):
        board, _, _ = make(
            lambda req: IMU_FRAME + BATTERY_FRAME + servo_reply(2, ServoRead.POSITION, 512)
        )
        self.assertEqual(board.read_servo(2), 512)
        self.assertEqual(board.imu, (0.0, 0.0, 1.0, 0.5, -0.25, 2.0))
        self.assertEqual(board.battery_mv, 11800)


class PollTest(unittest.TestCase):
    def test_poll_takes_reports_without_waiting(self):
        board, port, clock = make()
        port.rx += IMU_FRAME + BATTERY_FRAME
        board.poll()
        self.assertEqual(board.imu, (0.0, 0.0, 1.0, 0.5, -0.25, 2.0))
        self.assertEqual(board.battery_mv, 11800)
        self.assertEqual(clock.t, 0.0)

    def test_poll_with_nothing_does_not_wait(self):
        board, _, clock = make()
        board.poll()
        self.assertEqual(clock.t, 0.0)
        self.assertIsNone(board.imu)

    def test_crc_errors_visible(self):
        board, port, _ = make()
        bad = bytearray(IMU_FRAME)
        bad[-1] ^= 0xFF
        port.rx += bad
        board.poll()
        self.assertEqual(board.crc_errors, 1)
        self.assertIsNone(board.imu)


if __name__ == "__main__":
    unittest.main()
