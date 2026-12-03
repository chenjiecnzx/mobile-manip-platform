"""车端 App 安全网关核心纯逻辑（兼容 Python 3.10+，零第三方与零 ROS 依赖）。

对应规范：app/协议v1设计.md（关口 G1、G2、G3）。车型特有参数由适配层经 GatewayProfile 注入。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from mmp_core.timeout import CmdTimeout

MAX_WS_FRAME_BYTES = 65536  # WebSocket 单帧最大字节数（64 KiB）
AUTH_TIMEOUT_S = 3.0        # 连接后完成鉴权超时，秒
STOP_HOLD_S = 1.0           # 全车停机后持续每拍补发底盘零速的保持时长，秒
DRIFT_WINDOW_S = 60.0       # 单调时钟最小时延基准滑动窗口，秒
RATE_WINDOW_S = 60.0        # 鉴权失败统计滑动窗口，秒
RATE_MAX_FAILURES = 5       # 窗口内最大允许鉴权失败次数
RATE_FREEZE_S = 30.0        # 触发限流后冻结时长，秒

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

C2S_TYPES = frozenset({"stop", "auth", "ping", "clear_estop", "set_mode",
                       "mission_param", "drive", "arm_pose", "arm_jog", "gripper"})
MOTION_OR_MODE_TYPES = frozenset({"drive", "arm_pose", "arm_jog", "gripper", "set_mode", "mission_param"})


@dataclass(frozen=True)
class GatewayProfile:
    """由硬件适配层注入的车型参数配置，保持 core 层与具体硬件解耦。"""

    joint_limits_deg: Mapping[int, Tuple[float, float]]    # 关节号到转角上下限，度
    joint_servo_ids: Mapping[int, int]                     # 关节号到总线舵机硬件 ID
    gripper_servo_id: int                                  # 夹爪总线舵机硬件 ID
    gripper_open_deg: float                                # 夹爪预设张开角，度
    gripper_close_deg: float                               # 夹爪预设闭合角，度
    arm_poses_deg: Mapping[str, Tuple[float, ...]]         # 命名位姿到五轴目标角，度
    missions: Tuple[str, ...]                              # 支持的自主任务枚举名
    streams: Mapping[str, str]                             # 视频源标识到相对路径白名单
    gripper_range_deg: Tuple[float, float] = (0.0, 120.0)  # 夹爪允许转角范围，度
    arm_pose_duration_s: float = 1.50                      # 命名位姿基准时长，秒
    max_arm_jog_duration_s: float = 2.00                   # 单次关节微调请求上限时长，秒
    max_gripper_duration_s: float = 1.50                   # 单次夹爪动作最长时长，秒
    min_servo_duration_s: float = 0.20                     # 舵机动作最小时长，秒
    max_joint_speed_degps: float = 60.0                    # 关节最大允许角速度，度每秒
    max_vx_mps: float = 0.20                               # 前后线速度车端上限，米每秒
    max_vy_mps: float = 0.20                               # 横移线速度车端上限，米每秒
    max_wz_radps: float = 0.50                             # 绕垂直轴角速度车端上限，弧度每秒
    drive_timeout_s: float = 0.50                          # 手动行驶指令超时，秒
    session_timeout_s: float = 0.60                        # 在途舵机与自主模式会话超时，秒
    stale_threshold_ms: int = 500                          # 单调时钟陈旧动作包阈值，毫秒
    low_battery_warn_mv: int = 10200                       # 电池低压告警阈值，毫伏
    low_battery_cutoff_mv: int = 9600                      # 电池低压停机截止阈值，毫伏

    @property
    def all_servo_ids(self) -> Tuple[int, ...]:
        """全车受控总线舵机 ID 元组（全部机械臂关节加夹爪），用于全车驻臂。"""
        return tuple([self.joint_servo_ids[j] for j in sorted(self.joint_servo_ids)] + [self.gripper_servo_id])


@dataclass
class _ConnSession:
    conn_id: int
    client_ip: str
    connected_at_s: float
    nonce: Optional[str]
    authed: bool = False
    client_id: str = ""
    session_id: str = ""
    video_ticket: str = ""
    last_seq: int = 0
    # 60 秒滑动窗口内的 (到达时刻秒, 单调时钟差毫秒) 样本，取窗口最小值实现双向晶振漂移跟踪
    offset_samples: List[Tuple[float, int]] = field(default_factory=list)


@dataclass(frozen=True)
class GatewayStepResult:
    """网关单步处理的纯数据输出，由外层传输与 ROS 节点按序执行。"""

    replies: Tuple[Tuple[int, Dict[str, Any]], ...] = ()
    close_conns: Tuple[int, ...] = ()
    revoked_video_tickets: Tuple[str, ...] = ()
    hw_commands: Tuple[Dict[str, Any], ...] = ()


def _is_int(v: Any) -> bool:
    return not isinstance(v, bool) and isinstance(v, int)


def _in_float(v: Any, low: float, high: float) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and low <= float(v) <= high


def _in_int(v: Any, low: int, high: int) -> bool:
    return _is_int(v) and low <= v <= high


def _clamp_sym(val: float, limit: float) -> float:
    return max(-limit, min(limit, float(val))) + 0.0


def compute_auth_proof(
    pairing_key_hex: str, nonce: str, client_id: str, takeover: bool, seq: int, ts_ms: int
) -> str:
    """按协议 v1 第 3.2 节计算 HMAC-SHA256 挑战应答摘要（64 位小写十六进制）。"""
    canonical = f"mmp-app-v1|{nonce}|{client_id}|{1 if takeover else 0}|{seq}|{ts_ms}"
    return hmac.new(pairing_key_hex.lower().encode("ascii"), canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def load_pairing_key_file(path: Path) -> Optional[str]:
    """自检配对密钥文件：要求存在、非符号链接、权限不含组/其他位（0600/0400）且为 64 位十六进制。"""
    try:
        if not path.is_file() or path.is_symlink() or (os.stat(path).st_mode & 0o077) != 0:
            return None
        key_text = path.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return None
    return key_text if _HEX64_RE.match(key_text) else None


def _valid_authed_body(msg_type: str, body: Mapping[str, Any], p: GatewayProfile) -> bool:
    """校验已鉴权 C2S 指令的 body 字段名、类型与数值范围。"""
    if msg_type in ("ping", "clear_estop"):
        return len(body) == 0
    if msg_type == "set_mode":
        m, ms = body.get("mode"), body.get("mission")
        return (set(body) == {"mode", "mission"} and m in ("manual", "auto", "stopped")
                and isinstance(ms, str) and ((m == "auto" and ms in p.missions) or (m != "auto" and ms == "none")))
    if msg_type == "mission_param":
        k = body.get("kind")
        return bool(
            (k == "lidar" and set(body) == {"kind", "threshold_m", "scan_angle_deg", "speed_mps"}
             and _in_float(body["threshold_m"], 0.15, 2.00) and _in_int(body["scan_angle_deg"], 30, 360)
             and _in_float(body["speed_mps"], 0.05, 0.20))
            or (k == "pick_xy" and set(body) == {"kind", "norm_x", "norm_y", "threshold"}
                and _in_float(body["norm_x"], 0.0, 1.0) and _in_float(body["norm_y"], 0.0, 1.0)
                and _in_float(body["threshold"], 0.05, 0.95))
            or (k == "color_preset" and set(body) == {"kind", "color", "threshold"}
                and body["color"] in ("red", "green", "blue", "clear") and _in_float(body["threshold"], 0.05, 0.95))
        )
    if msg_type == "drive":
        return (set(body) == {"vx_mps", "vy_mps", "wz_radps"} and _in_float(body["vx_mps"], -1.0, 1.0)
                and _in_float(body["vy_mps"], -1.0, 1.0) and _in_float(body["wz_radps"], -3.0, 3.0))
    if msg_type == "arm_pose":
        return set(body) == {"pose"} and isinstance(body.get("pose"), str) and body["pose"] in p.arm_poses_deg
    if msg_type == "arm_jog":
        j = body.get("joint")
        return (set(body) == {"joint", "target_deg", "duration_s"} and _is_int(j) and j in p.joint_limits_deg
                and _in_float(body["target_deg"], *p.joint_limits_deg[j])
                and _in_float(body["duration_s"], p.min_servo_duration_s, p.max_arm_jog_duration_s))
    act = body.get("action")
    raw_ang = body.get("angle_deg", 0.0 if act in ("open", "close") else None)
    return ({"action", "duration_s"} <= set(body) <= {"action", "angle_deg", "duration_s"}
            and act in ("open", "close", "angle") and _in_float(raw_ang, *p.gripper_range_deg)
            and _in_float(body.get("duration_s"), p.min_servo_duration_s, p.max_gripper_duration_s))


class GatewayEngine:
    """车端 App 安全网关状态机（纯逻辑，输入单调时钟时刻与报文，输出动作与应答）。"""

    def __init__(
        self,
        profile: GatewayProfile,
        pairing_key_hex: Optional[str],
        nonce_factory: Optional[Callable[[], str]] = None,
    ) -> None:
        self.profile = profile
        norm = pairing_key_hex.strip().lower() if isinstance(pairing_key_hex, str) else ""
        self._pairing_key_hex: Optional[str] = norm if _HEX64_RE.match(norm) else None
        self._nonce_factory: Callable[[], str] = nonce_factory or (lambda: secrets.token_hex(16))
        self.mode, self.estop, self.mission = "stopped", False, "none"
        self.chassis_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)  # vx, vy (m/s), wz (rad/s)
        self.watchdog_tripped, self.rearm_required, self.low_battery_cutoff = False, False, False
        self.drive_timeout = CmdTimeout(profile.drive_timeout_s)
        self.arm_moving_until_s: Optional[float] = None
        self.last_session_msg_s: float = 0.0
        self._stop_hold_until_s: float = -1.0  # 全车停机后每拍补发零速的截止时刻，秒
        self.battery_mv: Optional[int] = None
        self.arm_joints_deg: Optional[Tuple[float, ...]] = None
        self.gripper_deg: Optional[float] = None
        self.backend_ready, self.camera_ready, self.serial_error = True, True, False
        self.active_conn_id: Optional[int] = None
        self._conns: Dict[int, _ConnSession] = {}
        self._srv_seq: int = 0
        self._ip_failures: Dict[str, List[float]] = {}
        self._ip_blocked_until: Dict[str, float] = {}
        self._extra_faults: List[str] = []

    def _s2c(self, msg_type: str, ack_seq: int, now_s: float, body: Dict[str, Any]) -> Dict[str, Any]:
        self._srv_seq += 1
        return {"v": 1, "type": msg_type, "seq": self._srv_seq, "ack_seq": ack_seq,
                "ts_ms": max(0, int(round(now_s * 1000))), "body": body}

    def _exec_full_stop(self, now_s: float, latch_rearm: bool = True) -> Dict[str, Any]:
        self.chassis_vel = (0.0, 0.0, 0.0)
        self.drive_timeout.reset()
        self.arm_moving_until_s = None
        if self.mode == "auto":
            self.mode, self.mission = "manual", "none"
        if latch_rearm and self.active_conn_id is not None:
            self.rearm_required = True
        self._stop_hold_until_s = max(self._stop_hold_until_s, now_s + STOP_HOLD_S)
        return {"kind": "full_stop", "servo_ids": self.profile.all_servo_ids}

    def _close_conn_cleanup(self, cid: int, now_s: float) -> Tuple[Tuple[str, ...], Tuple[Dict[str, Any], ...]]:
        """移除连接；若该连接是当前活跃控制会话，同步执行全车停机、作废票据并清空活跃指针。"""
        conn = self._conns.pop(cid, None)
        if cid != self.active_conn_id:
            return (), ()
        self.active_conn_id, self.watchdog_tripped, self.rearm_required = None, False, False
        if not self.estop:
            self.mode, self.mission = "stopped", "none"
        revoked = (conn.video_ticket,) if (conn is not None and conn.video_ticket) else ()
        return revoked, (self._exec_full_stop(now_s, latch_rearm=False),)

    def _err(self, cid: int, ack_seq: int, now_s: float, code: str, reason: str,
             close: bool = False, hw: Tuple[Dict[str, Any], ...] = ()) -> GatewayStepResult:
        revoked: Tuple[str, ...] = ()
        extra_hw: Tuple[Dict[str, Any], ...] = ()
        if close:
            revoked, extra_hw = self._close_conn_cleanup(cid, now_s)
        frame = self._s2c("error", ack_seq, now_s, {"ok": False, "code": code, "reason": reason})
        return GatewayStepResult(replies=((cid, frame),), close_conns=(cid,) if close else (),
                                 revoked_video_tickets=revoked, hw_commands=extra_hw + hw)

    def _gate_error(self, cid: int, seq: int, now_s: float, req_mode: Optional[str]) -> Optional[GatewayStepResult]:
        if self.estop:
            return self._err(cid, seq, now_s, "ESTOP_ACTIVE", "急停锁存中，请先发送 clear_estop")
        if self.low_battery_cutoff:
            return self._err(cid, seq, now_s, "BACKEND_UNAVAILABLE", "电池低压保护已触发")
        if req_mode is not None and self.mode != req_mode:
            return self._err(cid, seq, now_s, "WRONG_MODE", f"仅在 {req_mode} 模式下允许该指令")
        return None

    def build_state_frame(self, now_s: float) -> Dict[str, Any]:
        faults = [f for f, cond in (
            ("LOW_BATTERY", self.battery_mv is not None and self.battery_mv <= self.profile.low_battery_warn_mv),
            ("CMD_TIMEOUT", self.watchdog_tripped),
            ("BACKEND_DISCONNECTED", not self.backend_ready),
            ("SERIAL_ERROR", self.serial_error),
        ) if cond]
        faults.extend(f for f in self._extra_faults if f not in faults)
        active = self._conns.get(self.active_conn_id) if self.active_conn_id is not None else None
        vx, vy, wz = self.chassis_vel
        return self._s2c("state", 0, now_s, {
            "mode": self.mode, "estop": self.estop, "mission": self.mission, "battery_mv": self.battery_mv,
            "chassis": {"vx_mps": vx, "vy_mps": vy, "wz_radps": wz,
                        "watchdog_tripped": bool(self.watchdog_tripped or self.rearm_required)},
            "arm": {"joints_deg": list(self.arm_joints_deg) if self.arm_joints_deg is not None else None,
                    "gripper_deg": self.gripper_deg,
                    "moving": self.arm_moving_until_s is not None and now_s < self.arm_moving_until_s},
            "link": {"backend_ready": self.backend_ready and self._pairing_key_hex is not None,
                     "camera_ready": self.camera_ready, "client_id": active.client_id if active else ""},
            "faults": faults,
        })

    def on_connect(self, conn_id: int, client_ip: str, now_s: float) -> GatewayStepResult:
        cand = self._nonce_factory()
        nonce = cand.lower() if (isinstance(cand, str) and _HEX32_RE.match(cand.lower())) else secrets.token_hex(16)
        self._conns[conn_id] = _ConnSession(conn_id, client_ip, now_s, nonce)
        return GatewayStepResult(replies=((conn_id, self._s2c(
            "welcome", 0, now_s, {"nonce": nonce, "server_version": "1.0", "auth_timeout_ms": 3000})),))

    def on_disconnect(self, conn_id: int, now_s: float) -> GatewayStepResult:
        if conn_id not in self._conns and conn_id != self.active_conn_id:
            return GatewayStepResult()
        revoked, hw = self._close_conn_cleanup(conn_id, now_s)
        return GatewayStepResult(revoked_video_tickets=revoked, hw_commands=hw)

    def on_tick(self, now_s: float) -> GatewayStepResult:
        closes = [cid for cid, c in list(self._conns.items())
                  if not c.authed and (now_s - c.connected_at_s) > AUTH_TIMEOUT_S]
        for cid in closes:
            self._conns.pop(cid, None)
        hw: List[Dict[str, Any]] = []
        zero_queued = False
        # 全车停机后的 1.0 秒保持期内，无论当前有无活跃连接，非 auto 模式每拍持续补发零速
        if self.mode != "auto" and now_s <= self._stop_hold_until_s:
            hw.append({"kind": "zero_chassis"})
            zero_queued = True
        if self.active_conn_id is None:
            return GatewayStepResult(close_conns=tuple(closes), hw_commands=tuple(hw))
        aid, replies = self.active_conn_id, []
        if self.arm_moving_until_s is not None and now_s >= self.arm_moving_until_s:
            self.arm_moving_until_s = None
        if self.mode == "manual" and (self.chassis_vel != (0.0, 0.0, 0.0) or self.watchdog_tripped) and self.drive_timeout.expired(now_s):
            if not zero_queued:
                hw.append({"kind": "zero_chassis"})
            if not self.watchdog_tripped:
                self.chassis_vel, self.watchdog_tripped, self.rearm_required = (0.0, 0.0, 0.0), True, True
                replies.append((aid, self._s2c("event", 0, now_s,
                                {"event": "WATCHDOG_STOP", "detail": "0.50s 内未收到行驶指令，已自动停轮"})))
        if self.arm_moving_until_s is not None and (now_s - self.last_session_msg_s) > self.profile.session_timeout_s:
            self.arm_moving_until_s, self.rearm_required = None, True
            if "ARM_TIMEOUT" not in self._extra_faults:
                self._extra_faults.append("ARM_TIMEOUT")
            hw.append({"kind": "stop_servos", "servo_ids": self.profile.all_servo_ids})
            replies.append((aid, self._s2c("event", 0, now_s,
                            {"event": "ARM_TIMEOUT_STOP", "detail": "0.60s 会话超时，已原地驻停机械臂与夹爪"})))
        if self.mode == "auto" and (now_s - self.last_session_msg_s) > self.profile.session_timeout_s:
            hw.append(self._exec_full_stop(now_s))
            replies.append((aid, self._s2c("event", 0, now_s,
                            {"event": "MISSION_TIMEOUT", "detail": "0.60s 会话超时，已退出自主任务并全车停机"})))
        return GatewayStepResult(tuple(replies), tuple(closes), (), tuple(hw))

    def update_telemetry(self, now_s: float, **kw: Any) -> GatewayStepResult:
        for k in ("battery_mv", "gripper_deg", "backend_ready", "camera_ready", "serial_error"):
            if kw.get(k) is not None:
                setattr(self, k, float(kw[k]) if k == "gripper_deg" else kw[k])
        if kw.get("arm_joints_deg") is not None:
            self.arm_joints_deg = tuple(kw["arm_joints_deg"])
        if self.battery_mv is not None and self.battery_mv < self.profile.low_battery_cutoff_mv:
            if not self.low_battery_cutoff:
                self.low_battery_cutoff = True
                ev = self._s2c("event", 0, now_s, {"event": "LOW_BATTERY_CUTOFF",
                                                   "detail": f"电压 {self.battery_mv} mV 低于截止阈值"})
                rep = ((self.active_conn_id, ev),) if self.active_conn_id is not None else ()
                return GatewayStepResult(replies=rep, hw_commands=(self._exec_full_stop(now_s),))
        elif self.battery_mv is not None and self.battery_mv >= self.profile.low_battery_warn_mv:
            self.low_battery_cutoff = False
        return GatewayStepResult()

    def authorize_video_request(
        self, auth_header: Optional[str], client_ip: str, source: Optional[str] = None
    ) -> Tuple[bool, int, str]:
        src = source if source else "rgb_main"
        if src not in self.profile.streams:
            return False, 400, "视频源不在白名单中"
        active = self._conns.get(self.active_conn_id) if self.active_conn_id is not None else None
        if active is None or not isinstance(auth_header, str) or not auth_header.startswith("Bearer "):
            return False, 401, "缺少有效会话或 Bearer 视频票据"
        ticket = auth_header[7:].strip().lower()
        if not _HEX64_RE.match(ticket) or not hmac.compare_digest(
            ticket.encode("ascii"), active.video_ticket.encode("ascii")
        ):
            return False, 401, "视频票据无效或已作废"
        return (True, 200, src) if client_ip == active.client_ip else (False, 403, "源地址与控制会话不一致")

    def on_message(self, conn_id: int, raw: Union[str, Mapping[str, Any]], now_s: float) -> GatewayStepResult:
        conn = self._conns.get(conn_id)
        if isinstance(raw, str):
            if len(raw.encode("utf-8")) > MAX_WS_FRAME_BYTES:
                return self._err(conn_id, 0, now_s, "BAD_JSON", "单帧超出 64 KiB 上限") if conn else GatewayStepResult()
            try:
                obj = json.loads(raw)
            except (ValueError, RecursionError):
                return self._err(conn_id, 0, now_s, "BAD_JSON", "非法或超限 JSON") if conn else GatewayStepResult()
        else:
            obj = raw
        if not isinstance(obj, Mapping):
            return self._err(conn_id, 0, now_s, "BAD_JSON", "顶层必须是 JSON 对象") if conn else GatewayStepResult()

        # 最高优先级：先识别 stop，即使连接已从会话表移除也必须执行全车物理停机；绝不清除已有锁，一律要求零速 drive 重武装
        if obj.get("type") == "stop":
            stop_cmd = self._exec_full_stop(now_s, latch_rearm=True)
            ack_seq = obj["seq"] if _in_int(obj.get("seq"), 1, 2147483647) else 0
            is_ctrl = (conn is not None and conn_id == self.active_conn_id and conn.authed)
            body = obj.get("body")
            if is_ctrl and isinstance(body, Mapping) and set(body) <= {"latch_estop"} and body.get("latch_estop") is True:
                self.estop, self.mode, self.mission = True, "stopped", "none"
            reps = [(conn_id, self._s2c("ack", ack_seq, now_s, {"ok": True, "clamped": False, "detail": "stopped"}))]
            if is_ctrl:
                self.last_session_msg_s = now_s
                reps.append((conn_id, self.build_state_frame(now_s)))
            elif self.active_conn_id is not None and self.active_conn_id in self._conns:
                # 旁路 stop 生效时同步向当前控制者推送最新 state，告知车辆已被停机并进入待归零状态
                reps.append((self.active_conn_id, self.build_state_frame(now_s)))
            return GatewayStepResult(replies=tuple(reps), hw_commands=(stop_cmd,))

        if conn is None:
            return GatewayStepResult()
        if set(obj) != {"v", "type", "seq", "ts_ms", "body"} or not _is_int(obj["v"]):
            return self._err(conn_id, 0, now_s, "BAD_ENVELOPE", "顶层信封非法")
        v, msg_type, seq, ts_ms, body = obj["v"], obj["type"], obj["seq"], obj["ts_ms"], obj["body"]
        if v != 1:
            return self._err(conn_id, 0, now_s, "UNSUPPORTED_VERSION", f"不支持协议版本 v={v}")
        if not (_in_int(seq, 1, 2147483647) and _in_int(ts_ms, 0, 9999999999999)
                and isinstance(msg_type, str) and msg_type in C2S_TYPES and isinstance(body, Mapping)):
            return self._err(conn_id, 0, now_s, "BAD_ENVELOPE", "信封字段类型或范围越界")
        if msg_type == "auth":
            return self._handle_auth(conn, seq, ts_ms, body, now_s)
        if conn_id != self.active_conn_id or not conn.authed:
            return self._err(conn_id, seq, now_s, "AUTH_REQUIRED", "尚未完成鉴权")
        if seq <= conn.last_seq:
            return self._err(conn_id, seq, now_s, "REPLAY_SEQ", "消息序号未递增")
        conn.last_seq = seq
        if not _valid_authed_body(msg_type, body, self.profile):
            return self._err(conn_id, seq, now_s, "INVALID_ARGS", f"{msg_type} 参数格式或范围非法")

        sample_offset = max(0, int(round(now_s * 1000))) - ts_ms
        recent = [(t, off) for t, off in conn.offset_samples if (now_s - t) <= DRIFT_WINDOW_S]
        if not recent and conn.offset_samples:
            recent = [conn.offset_samples[-1]]
        baseline = min(off for _, off in recent) if recent else sample_offset
        skew_ms = sample_offset - baseline
        if msg_type in MOTION_OR_MODE_TYPES and abs(skew_ms) > self.profile.stale_threshold_ms:
            return self._err(conn_id, seq, now_s, "STALE_COMMAND", "单调时钟滞后超 500 ms",
                             hw=(self._exec_full_stop(now_s),))
        if not recent or (now_s - recent[-1][0]) >= 0.5 or sample_offset < baseline:
            recent.append((now_s, sample_offset))
        conn.offset_samples = recent[-64:]
        self.last_session_msg_s = now_s
        return self._dispatch_authed(conn_id, msg_type, seq, body, now_s)

    def _record_ip_failure(self, ip: str, now_s: float) -> None:
        hist = [t for t in self._ip_failures.get(ip, []) if (now_s - t) <= RATE_WINDOW_S] + [now_s]
        self._ip_failures[ip] = hist
        if len(hist) >= RATE_MAX_FAILURES:
            self._ip_blocked_until[ip] = now_s + RATE_FREEZE_S

    def _handle_auth(self, conn: _ConnSession, seq: int, ts_ms: int,
                     body: Mapping[str, Any], now_s: float) -> GatewayStepResult:
        cid = conn.conn_id
        cid_str, proof, takeover = body.get("client_id"), body.get("proof"), body.get("takeover")
        if (set(body) != {"client_id", "proof", "takeover"} or not isinstance(cid_str, str)
                or not _CLIENT_ID_RE.match(cid_str) or not isinstance(proof, str)
                or len(proof) != 64 or not isinstance(takeover, bool)):
            return self._err(cid, seq, now_s, "INVALID_ARGS", "auth 字段格式非法", close=True)
        if now_s < self._ip_blocked_until.get(conn.client_ip, 0.0):
            return self._err(cid, seq, now_s, "RATE_LIMITED", "源地址暂时限流", close=True)
        nonce, conn.nonce = conn.nonce, None
        if nonce is None or conn.authed:
            return self._err(cid, seq, now_s, "AUTH_FAILED", "挑战码已失效或会话已鉴权", close=True)
        if self._pairing_key_hex is None or not self.backend_ready:
            return self._err(cid, seq, now_s, "BACKEND_UNAVAILABLE", "网关锁定或后端未就绪", close=True)
        proof_low = proof.lower()
        if not _HEX64_RE.match(proof_low):
            self._record_ip_failure(conn.client_ip, now_s)
            return self._err(cid, seq, now_s, "AUTH_FAILED", "挑战应答摘要非十六进制", close=True)
        expected = compute_auth_proof(self._pairing_key_hex, nonce, cid_str, takeover, seq, ts_ms)
        if not hmac.compare_digest(expected.encode("ascii"), proof_low.encode("ascii")):
            self._record_ip_failure(conn.client_ip, now_s)
            return self._err(cid, seq, now_s, "AUTH_FAILED", "挑战应答摘要不匹配", close=True)
        self._ip_failures.pop(conn.client_ip, None)

        replies, closes, revoked, hw = [], [], [], []
        if self.active_conn_id is not None and self.active_conn_id != cid:
            if not takeover:
                return self._err(cid, seq, now_s, "CONTROLLER_BUSY", "已有活跃控制者在线", close=True)
            old_id = self.active_conn_id
            old_conn = self._conns.get(old_id)
            if old_conn is not None:
                replies.append((old_id, self._s2c("event", 0, now_s,
                                {"event": "SESSION_SUPERSEDED", "detail": f"已被 {cid_str} 接管"})))
            rev, stop_hw = self._close_conn_cleanup(old_id, now_s)
            revoked.extend(rev)
            hw.extend(stop_hw)
            closes.append(old_id)
        conn.authed, conn.client_id, conn.last_seq = True, cid_str, seq
        conn.offset_samples = [(now_s, max(0, int(round(now_s * 1000))) - ts_ms)]
        conn.session_id, conn.video_ticket = secrets.token_hex(16), secrets.token_hex(32)
        self.active_conn_id, self.last_session_msg_s = cid, now_s
        self.watchdog_tripped, self.rearm_required = False, False
        self.drive_timeout.reset()
        self.arm_moving_until_s = None
        if not self.estop:
            self.mode, self.mission = "manual", "none"
        p = self.profile
        auth_ok = self._s2c("auth_ok", seq, now_s, {
            "session_id": conn.session_id, "video_ticket": conn.video_ticket,
            "limits": {"max_vx_mps": p.max_vx_mps, "max_vy_mps": p.max_vy_mps, "max_wz_radps": p.max_wz_radps,
                       "drive_timeout_ms": int(round(p.drive_timeout_s * 1000)),
                       "session_timeout_ms": int(round(p.session_timeout_s * 1000))},
            "streams": dict(p.streams),
        })
        replies.extend([(cid, auth_ok), (cid, self.build_state_frame(now_s))])
        return GatewayStepResult(tuple(replies), tuple(closes), tuple(revoked), tuple(hw))

    def _dispatch_authed(self, cid: int, msg_type: str, seq: int,
                         body: Mapping[str, Any], now_s: float) -> GatewayStepResult:
        p = self.profile
        if msg_type == "ping":
            return GatewayStepResult(replies=((cid, self._s2c("ack", seq, now_s,
                                     {"ok": True, "clamped": False, "detail": "pong"})),))
        if msg_type == "clear_estop":
            self.estop, self.mode, self.mission = False, "manual", "none"
            self._extra_faults.clear()
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": False, "detail": "estop_cleared"})
            return GatewayStepResult(replies=((cid, ack), (cid, self.build_state_frame(now_s))),
                                     hw_commands=({"kind": "zero_chassis"},))

        req_mode = None if msg_type == "set_mode" else ("auto" if msg_type == "mission_param" else "manual")
        gate = self._gate_error(cid, seq, now_s, req_mode)
        if gate:
            return gate

        if msg_type == "set_mode":
            stop_cmd = self._exec_full_stop(now_s, latch_rearm=False)
            self.mode, self.mission = body["mode"], body["mission"]
            if self.mode == "auto":
                self._stop_hold_until_s = -1.0  # 自主模式下不抢底盘话题
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": False, "detail": f"mode:{self.mode}"})
            return GatewayStepResult(replies=((cid, ack), (cid, self.build_state_frame(now_s))),
                                     hw_commands=(stop_cmd, {"kind": "set_mode", "mode": self.mode, "mission": self.mission}))
        if msg_type == "mission_param":
            params, clamped = dict(body), False
            if params["kind"] == "lidar" and params["speed_mps"] > p.max_vx_mps:
                params["speed_mps"], clamped = p.max_vx_mps, True
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": clamped, "detail": "mission_param_ok"})
            return GatewayStepResult(replies=((cid, ack),), hw_commands=({"kind": "mission_param", "params": params},))
        if msg_type == "drive":
            vx, vy, wz = float(body["vx_mps"]), float(body["vy_mps"]), float(body["wz_radps"])
            if self.watchdog_tripped or self.rearm_required:
                if vx == 0.0 and vy == 0.0 and wz == 0.0:
                    self.watchdog_tripped, self.rearm_required = False, False
                    self.chassis_vel = (0.0, 0.0, 0.0)
                    self.drive_timeout.reset()
                    ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": False, "detail": "rearmed"})
                    return GatewayStepResult(replies=((cid, ack),), hw_commands=({"kind": "zero_chassis"},))
                return self._err(cid, seq, now_s, "WATCHDOG_LATCHED", "停机或跳闸后须先松手发送全零速 drive 解锁")
            cx, cy, cw = _clamp_sym(vx, p.max_vx_mps), _clamp_sym(vy, p.max_vy_mps), _clamp_sym(wz, p.max_wz_radps)
            self.chassis_vel = (cx, cy, cw)
            if (cx, cy, cw) == (0.0, 0.0, 0.0):
                self.drive_timeout.reset()
            else:
                self._stop_hold_until_s = -1.0
                self.drive_timeout.feed(now_s)
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": (cx, cy, cw) != (vx, vy, wz), "detail": "ok"})
            return GatewayStepResult(replies=((cid, ack),),
                                     hw_commands=({"kind": "drive", "vx_mps": cx, "vy_mps": cy, "wz_radps": cw},))
        if msg_type == "arm_pose":
            if self.watchdog_tripped or self.rearm_required:
                return self._err(cid, seq, now_s, "WATCHDOG_LATCHED", "停机或跳闸后须先松手发送全零速 drive 解锁")
            if self.chassis_vel != (0.0, 0.0, 0.0):
                return self._err(cid, seq, now_s, "MOTION_INTERLOCK", "底盘移动中禁止整臂复位")
            pose = body["pose"]
            targets = p.arm_poses_deg[pose]
            max_delta = 0.0
            for idx, tgt in enumerate(targets):
                j_num = idx + 1
                if self.arm_joints_deg is not None and idx < len(self.arm_joints_deg):
                    delta = abs(tgt - self.arm_joints_deg[idx])
                else:
                    low, high = p.joint_limits_deg[j_num]
                    delta = max(abs(tgt - low), abs(tgt - high))
                max_delta = max(max_delta, delta)
            dur = max(p.arm_pose_duration_s, max_delta / p.max_joint_speed_degps)
            self.arm_moving_until_s = now_s + dur
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": False, "detail": f"pose:{pose}"})
            return GatewayStepResult(replies=((cid, ack),), hw_commands=({
                "kind": "arm_pose", "pose": pose, "joints_deg": targets, "duration_s": dur},))
        if msg_type == "arm_jog":
            if self.watchdog_tripped or self.rearm_required:
                return self._err(cid, seq, now_s, "WATCHDOG_LATCHED", "停机或跳闸后须先松手发送全零速 drive 解锁")
            j, target, dur, clamped = int(body["joint"]), float(body["target_deg"]), float(body["duration_s"]), False
            low, high = p.joint_limits_deg[j]
            if self.arm_joints_deg is not None and (j - 1) < len(self.arm_joints_deg):
                cur, max_step = self.arm_joints_deg[j - 1], p.max_joint_speed_degps * p.max_arm_jog_duration_s
                if abs(target - cur) > max_step:
                    target, clamped = cur + math.copysign(max_step, target - cur), True
                min_dur = max(p.min_servo_duration_s, abs(target - cur) / p.max_joint_speed_degps)
            else:
                # 关节遥测未知时按限位最远端计算最坏跨度所需时长，保证角速度绝不超过 60 deg/s
                worst_delta = max(abs(target - low), abs(target - high))
                min_dur = max(p.min_servo_duration_s, worst_delta / p.max_joint_speed_degps)
            if dur < min_dur:
                dur, clamped = min_dur, True
            self.arm_moving_until_s = now_s + dur
            ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": clamped, "detail": "arm_jog_ok"})
            return GatewayStepResult(replies=((cid, ack),), hw_commands=({
                "kind": "arm_jog", "joint": j, "servo_id": p.joint_servo_ids[j],
                "target_deg": target, "duration_s": dur},))
        act, dur = body["action"], float(body["duration_s"])
        raw_ang = float(body.get("angle_deg", 0.0))
        eff_deg = p.gripper_open_deg if act == "open" else (p.gripper_close_deg if act == "close" else raw_ang)
        self.arm_moving_until_s = now_s + dur
        ack = self._s2c("ack", seq, now_s, {"ok": True, "clamped": False, "detail": "gripper_ok"})
        return GatewayStepResult(replies=((cid, ack),), hw_commands=({
            "kind": "gripper", "servo_id": p.gripper_servo_id, "action": act,
            "angle_deg": eff_deg, "duration_s": dur},))
