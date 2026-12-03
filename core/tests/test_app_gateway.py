"""车端安全网关核心纯逻辑单元测试（core/mmp_core/app_gateway.py 与 timeout.py）。"""
from __future__ import annotations

import json
import math
import os
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, Mapping, Tuple, Union

from mmp_core.app_gateway import (
    GatewayEngine,
    GatewayProfile,
    compute_auth_proof,
    load_pairing_key_file,
)

S2C_TYPES = frozenset({"welcome", "auth_ok", "ack", "error", "event", "state"})
ERROR_CODES = frozenset({
    "BAD_JSON", "BAD_ENVELOPE", "UNSUPPORTED_VERSION", "AUTH_REQUIRED", "AUTH_FAILED",
    "RATE_LIMITED", "CONTROLLER_BUSY", "REPLAY_SEQ", "STALE_COMMAND", "WATCHDOG_LATCHED",
    "INVALID_ARGS", "ESTOP_ACTIVE", "WRONG_MODE", "MOTION_INTERLOCK", "BACKEND_UNAVAILABLE",
})
EVENT_NAMES = frozenset({"WATCHDOG_STOP", "ARM_TIMEOUT_STOP", "MISSION_TIMEOUT",
                         "SESSION_SUPERSEDED", "LOW_BATTERY_CUTOFF"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")


def validate_s2c_frame(raw: Union[str, Mapping[str, Any]], joint_count: int = 5) -> Tuple[bool, str]:
    """测试侧校验服务端 S2C 报文的信封与负载契约。"""
    if isinstance(raw, str):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return False, "BAD_JSON"
    else:
        obj = raw
    if not isinstance(obj, Mapping) or set(obj) != {"v", "type", "seq", "ack_seq", "ts_ms", "body"}:
        return False, "BAD_ENVELOPE"
    if (obj["v"] != 1 or isinstance(obj["seq"], bool) or not isinstance(obj["seq"], int) or obj["seq"] < 1
            or isinstance(obj["ack_seq"], bool) or not isinstance(obj["ack_seq"], int) or obj["ack_seq"] < 0
            or isinstance(obj["ts_ms"], bool) or not isinstance(obj["ts_ms"], int) or obj["ts_ms"] < 0
            or obj["type"] not in S2C_TYPES or not isinstance(obj["body"], Mapping)):
        return False, "BAD_ENVELOPE"
    t, b = obj["type"], obj["body"]
    if t == "welcome":
        ok = (set(b) == {"nonce", "server_version", "auth_timeout_ms"} and isinstance(b["nonce"], str)
              and bool(_HEX32_RE.match(b["nonce"])) and isinstance(b["server_version"], str)
              and not isinstance(b["auth_timeout_ms"], bool) and isinstance(b["auth_timeout_ms"], int)
              and b["auth_timeout_ms"] > 0)
    elif t == "auth_ok":
        ok = (set(b) == {"session_id", "video_ticket", "limits", "streams"}
              and isinstance(b["session_id"], str) and bool(_HEX32_RE.match(b["session_id"]))
              and isinstance(b["video_ticket"], str) and bool(_HEX64_RE.match(b["video_ticket"]))
              and isinstance(b["limits"], Mapping) and bool(b["limits"])
              and isinstance(b["streams"], Mapping) and bool(b["streams"]))
    elif t == "ack":
        ok = ({"ok", "clamped", "detail"} <= set(b) <= {"ok", "clamped", "detail", "data"}
              and b["ok"] is True and isinstance(b["clamped"], bool) and isinstance(b["detail"], str))
    elif t == "error":
        ok = (set(b) == {"ok", "code", "reason"} and b["ok"] is False
              and b["code"] in ERROR_CODES and isinstance(b["reason"], str) and bool(b["reason"].strip()))
    elif t == "event":
        ok = (set(b) == {"event", "detail"} and b["event"] in EVENT_NAMES
              and isinstance(b["detail"], str) and bool(b["detail"].strip()))
    else:
        arm, ch = b.get("arm"), b.get("chassis")
        joints = arm.get("joints_deg") if isinstance(arm, Mapping) else None
        ok = (set(b) == {"mode", "estop", "mission", "battery_mv", "chassis", "arm", "link", "faults"}
              and b["mode"] in ("manual", "auto", "stopped") and isinstance(b["estop"], bool)
              and isinstance(ch, Mapping) and set(ch) == {"vx_mps", "vy_mps", "wz_radps", "watchdog_tripped"}
              and isinstance(arm, Mapping) and set(arm) == {"joints_deg", "gripper_deg", "moving"}
              and (joints is None or (isinstance(joints, list) and len(joints) == joint_count
                                      and all(not isinstance(x, bool) and isinstance(x, (int, float))
                                              and math.isfinite(x) for x in joints)))
              and isinstance(b["faults"], list))
    return (True, "OK") if ok else (False, "INVALID_ARGS")

CASES_FILE = Path(__file__).resolve().parents[1] / "evals" / "app_protocol_v1.jsonl"
TEST_KEY = "0" * 64

TEST_PROFILE = GatewayProfile(
    joint_limits_deg={1: (-120.0, 120.0), 2: (-90.0, 90.0), 3: (-120.0, 120.0),
                      4: (-100.0, 110.0), 5: (-90.0, 90.0)},
    joint_servo_ids={1: 1, 2: 2, 3: 3, 4: 4, 5: 5},
    gripper_servo_id=10,
    gripper_open_deg=30.0,
    gripper_close_deg=90.0,
    arm_poses_deg={
        "home": (0.0, -40.0, 110.0, 70.0, 0.0),
        "ready": (0.0, -20.0, 90.0, 45.0, 0.0),
        "stow": (0.0, -75.0, 120.0, 90.0, 0.0),
        "vision_down": (0.0, -10.0, 85.0, 85.0, 0.0),
    },
    missions=("lidar_avoid", "lidar_follow", "lidar_guard",
              "line_following", "object_tracking", "self_driving"),
    streams={
        "rgb_main": "/video/stream?source=rgb_main",
        "line_following": "/video/stream?source=line_following",
        "object_tracking": "/video/stream?source=object_tracking",
        "self_driving": "/video/stream?source=self_driving",
        "snapshot": "/video/snapshot",
    },
)


def _authed_engine(now_s: float = 10.0, client_ip: str = "192.168.149.20") -> tuple[GatewayEngine, str]:
    eng = GatewayEngine(TEST_PROFILE, TEST_KEY)
    res_w = eng.on_connect(1, client_ip, now_s)
    nonce = res_w.replies[0][1]["body"]["nonce"]
    ts_ms = int(round(now_s * 1000))
    proof = compute_auth_proof(TEST_KEY, nonce, "pad-01", False, 1, ts_ms)
    res_a = eng.on_message(1, {
        "v": 1, "type": "auth", "seq": 1, "ts_ms": ts_ms,
        "body": {"client_id": "pad-01", "proof": proof, "takeover": False},
    }, now_s)
    ticket = res_a.replies[0][1]["body"]["video_ticket"]
    return eng, ticket


class AppGatewayProtocolCasesRegressionTest(unittest.TestCase):
    """直接加载 core/evals/app_protocol_v1.jsonl 全部 57 条正反例执行状态机回归断言。"""

    def test_all_jsonl_cases_match_engine_and_s2c_validator(self) -> None:
        lines = [ln for ln in CASES_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertGreaterEqual(len(lines), 57)
        for lineno, line in enumerate(lines, 1):
            item: Dict[str, Any] = json.loads(line)
            with self.subTest(line=lineno, id=item["id"]):
                if item["direction"] == "s2c":
                    ok, code = validate_s2c_frame(item["raw"])
                    self.assertEqual(ok, item["expect_ok"])
                    if ok:
                        self.assertEqual(code, item["expect_code"])
                    continue

                ctx = item["context"]
                key_hex = ctx.get("pairing_key_hex", TEST_KEY)
                nonces = []
                if ctx.get("has_active_controller"):
                    nonces.append("1" * 32)
                if ctx.get("nonce"):
                    nonces.append(ctx["nonce"])
                eng = GatewayEngine(
                    TEST_PROFILE,
                    key_hex,
                    nonce_factory=(lambda: nonces.pop(0) if nonces else "2" * 32),
                )
                raw = item["raw"]
                cli_ts_ms = raw["ts_ms"] if isinstance(raw, dict) and isinstance(raw.get("ts_ms"), int) else 10000
                skew_ms = int(ctx.get("clock_skew_ms", 0))
                now_s = (cli_ts_ms + skew_ms) / 1000.0

                if ctx.get("has_active_controller"):
                    eng.on_connect(99, "192.168.149.99", now_s)
                    p99 = compute_auth_proof(key_hex, "1" * 32, "holder-99", False, 1, cli_ts_ms)
                    eng.on_message(99, {"v": 1, "type": "auth", "seq": 1, "ts_ms": cli_ts_ms,
                                        "body": {"client_id": "holder-99", "proof": p99, "takeover": False}}, now_s)

                eng.on_connect(1, "192.168.149.10", now_s)
                if ctx.get("rate_limited"):
                    eng._ip_blocked_until["192.168.149.10"] = now_s + 30.0

                if ctx.get("authed"):
                    conn = eng._conns[1]
                    conn.authed = True
                    conn.client_id = "test-cli"
                    conn.nonce = None
                    conn.last_seq = int(ctx.get("last_seq", 0))
                    conn.offset_samples = [(now_s, 0)]
                    eng.active_conn_id = 1
                    eng.last_session_msg_s = now_s

                eng.mode = ctx.get("mode", eng.mode)
                eng.estop = bool(ctx.get("estop", False))
                eng.watchdog_tripped = bool(ctx.get("watchdog_tripped", False))
                if ctx.get("arm_joints_deg") is not None:
                    eng.arm_joints_deg = tuple(ctx["arm_joints_deg"])
                if ctx.get("chassis_moving"):
                    eng.chassis_vel = (0.10, 0.0, 0.0)
                if ctx.get("arm_moving"):
                    eng.arm_moving_until_s = now_s + 1.5

                res = eng.on_message(1, raw, now_s)
                for _, frame in res.replies:
                    s2c_ok, s2c_code = validate_s2c_frame(frame)
                    self.assertTrue(s2c_ok, f"网关生成的 S2C 帧未通过契约校验: {s2c_code} {frame}")

                cli_frames = [f for cid, f in res.replies if cid == 1]
                self.assertTrue(cli_frames, "必须向请求连接返回应答帧")
                first = cli_frames[0]
                if item["expect_ok"]:
                    if item["msg_type"] == "auth":
                        self.assertEqual(first["type"], "auth_ok")
                    else:
                        self.assertEqual(first["type"], "ack")
                        self.assertEqual(first["body"]["clamped"], item["expect_code"] == "CLAMPED")
                else:
                    self.assertEqual(first["type"], "error")
                    self.assertEqual(first["body"]["code"], item["expect_code"])
                    for hw in res.hw_commands:
                        self.assertEqual(hw["kind"], "full_stop")

                if item["id"] in (
                    "ok-stop-unauth-01", "ok-stop-minimal-01", "ok-stop-arm-moving-01",
                    "ok-stop-other-conn-01", "ok-stop-rate-limited-01", "ok-auth-takeover-01",
                ):
                    self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, res.hw_commands)


class AppGatewaySecurityAndSafetyUnitTest(unittest.TestCase):
    def test_pairing_key_file_permissions_and_locked_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "gateway_key"
            self.assertIsNone(load_pairing_key_file(p))

            p.write_text(TEST_KEY + "\n", encoding="utf-8")
            os.chmod(p, 0o644)
            self.assertIsNone(load_pairing_key_file(p))

            os.chmod(p, 0o600)
            self.assertEqual(load_pairing_key_file(p), TEST_KEY)

            sym = Path(tmp) / "link_key"
            sym.symlink_to(p)
            self.assertIsNone(load_pairing_key_file(sym))

            p.write_text("short_key\n", encoding="utf-8")
            self.assertIsNone(load_pairing_key_file(p))

        # 密钥缺失锁定态：拒绝 auth，但无条件放行 stop
        locked = GatewayEngine(TEST_PROFILE, None)
        w = locked.on_connect(1, "10.0.0.2", 1.0)
        nonce = w.replies[0][1]["body"]["nonce"]
        proof = compute_auth_proof(TEST_KEY, nonce, "cli", False, 1, 1000)
        r_auth = locked.on_message(1, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 1000,
                                       "body": {"client_id": "cli", "proof": proof, "takeover": False}}, 1.0)
        self.assertEqual(r_auth.replies[0][1]["body"]["code"], "BACKEND_UNAVAILABLE")
        self.assertIn(1, r_auth.close_conns)

        locked.on_connect(2, "10.0.0.2", 2.0)
        r_stop = locked.on_message(2, {"type": "stop"}, 2.0)
        self.assertEqual(r_stop.replies[0][1]["type"], "ack")
        self.assertEqual(r_stop.hw_commands, ({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)},))

    def test_handshake_timeout_one_time_nonce_and_rate_limit(self) -> None:
        eng = GatewayEngine(TEST_PROFILE, TEST_KEY)
        eng.on_connect(1, "10.0.0.5", 0.0)
        self.assertEqual(eng.on_tick(2.9).close_conns, ())
        self.assertEqual(eng.on_tick(3.1).close_conns, (1,))

        # 连续 5 次错误摘要触发 30 秒 IP 冻结，冻结期间 stop 仍放行
        for i in range(5):
            cid = 10 + i
            eng.on_connect(cid, "10.0.0.8", 10.0 + i)
            r = eng.on_message(cid, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 1000,
                                     "body": {"client_id": "bad", "proof": "f" * 64, "takeover": False}}, 10.0 + i)
            self.assertEqual(r.replies[0][1]["body"]["code"], "AUTH_FAILED")

        w_frozen = eng.on_connect(20, "10.0.0.8", 16.0)
        r_stop = eng.on_message(20, {"type": "stop"}, 16.0)
        self.assertEqual(r_stop.hw_commands, ({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)},))

        nonce20 = w_frozen.replies[0][1]["body"]["nonce"]
        good_proof = compute_auth_proof(TEST_KEY, nonce20, "ok", False, 1, 16000)
        r_lim = eng.on_message(20, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 16000,
                                    "body": {"client_id": "ok", "proof": good_proof, "takeover": False}}, 16.0)
        self.assertEqual(r_lim.replies[0][1]["body"]["code"], "RATE_LIMITED")

        # 冻结期满后恢复鉴权
        w_unfrozen = eng.on_connect(21, "10.0.0.8", 45.0)
        n21 = w_unfrozen.replies[0][1]["body"]["nonce"]
        p21 = compute_auth_proof(TEST_KEY, n21, "ok", False, 1, 45000)
        r_ok = eng.on_message(21, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 45000,
                                   "body": {"client_id": "ok", "proof": p21, "takeover": False}}, 45.0)
        self.assertEqual(r_ok.replies[0][1]["type"], "auth_ok")

    def test_takeover_video_ticket_revocation_and_disconnect_stop(self) -> None:
        eng, ticket1 = _authed_engine(10.0, "192.168.149.20")
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket1}", "192.168.149.20", None),
                         (True, 200, "rgb_main"))
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket1}", "192.168.149.20", "etc_passwd")[1], 400)
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket1}", "192.168.149.99", "rgb_main")[1], 403)
        self.assertEqual(eng.authorize_video_request("Bearer wrong", "192.168.149.20", "rgb_main")[1], 401)

        # 启动行驶后，第二台设备显式 takeover：先全车停机、作废旧票据、通知旧连接关闭
        eng.on_message(1, {"v": 1, "type": "drive", "seq": 2, "ts_ms": 10100,
                           "body": {"vx_mps": 0.15, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.1)
        w2 = eng.on_connect(2, "192.168.149.21", 10.2)
        n2 = w2.replies[0][1]["body"]["nonce"]
        p2 = compute_auth_proof(TEST_KEY, n2, "pad-02", True, 1, 10200)
        r_take = eng.on_message(2, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 10200,
                                    "body": {"client_id": "pad-02", "proof": p2, "takeover": True}}, 10.2)
        self.assertEqual(r_take.hw_commands, ({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)},))
        self.assertEqual(r_take.revoked_video_tickets, (ticket1,))
        self.assertEqual(r_take.close_conns, (1,))
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket1}", "192.168.149.20", "rgb_main")[1], 401)

        ticket2 = [f for cid, f in r_take.replies if cid == 2 and f["type"] == "auth_ok"][0]["body"]["video_ticket"]
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket2}", "192.168.149.21", "self_driving"),
                         (True, 200, "self_driving"))

        # 新控制者断网：立即全车停机并作废 ticket2
        r_disc = eng.on_disconnect(2, 11.0)
        self.assertEqual(r_disc.hw_commands, ({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)},))
        self.assertEqual(r_disc.revoked_video_tickets, (ticket2,))
        self.assertEqual(eng.mode, "stopped")

    def test_drive_watchdog_rearm_and_in_flight_servo_and_mission_timeouts(self) -> None:
        eng, _ = _authed_engine(10.0)
        r_drv = eng.on_message(1, {"v": 1, "type": "drive", "seq": 2, "ts_ms": 10100,
                                   "body": {"vx_mps": 0.5, "vy_mps": -0.0, "wz_radps": -0.9}}, 10.1)
        self.assertEqual(r_drv.hw_commands, ({"kind": "drive", "vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": -0.5},))
        self.assertEqual(math.copysign(1.0, r_drv.hw_commands[0]["vy_mps"]), 1.0)

        # 超过 0.50 s 未续发 drive -> 看门狗跳闸停轮并持续重发零速（事件只发一次）
        r_tick = eng.on_tick(10.65)
        self.assertIn({"kind": "zero_chassis"}, r_tick.hw_commands)
        self.assertEqual(len(r_tick.replies), 1)
        self.assertTrue(eng.watchdog_tripped)
        r_tick2 = eng.on_tick(10.70)
        self.assertIn({"kind": "zero_chassis"}, r_tick2.hw_commands)
        self.assertEqual(r_tick2.replies, ())

        r_blocked = eng.on_message(1, {"v": 1, "type": "drive", "seq": 3, "ts_ms": 10700,
                                       "body": {"vx_mps": 0.1, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.7)
        self.assertEqual(r_blocked.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")

        r_rearm = eng.on_message(1, {"v": 1, "type": "drive", "seq": 4, "ts_ms": 10750,
                                     "body": {"vx_mps": 0.0, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.75)
        self.assertEqual(r_rearm.replies[0][1]["type"], "ack")
        self.assertFalse(eng.watchdog_tripped)

        # 机械臂点动角速度裁剪（90 度至少需 1.50 s）与在途 0.60 s 断流原地驻停
        eng.update_telemetry(10.8, arm_joints_deg=(0.0, 0.0, 0.0, 0.0, 0.0))
        r_jog = eng.on_message(1, {"v": 1, "type": "arm_jog", "seq": 5, "ts_ms": 10800,
                                   "body": {"joint": 1, "target_deg": 90.0, "duration_s": 0.30}}, 10.8)
        self.assertTrue(r_jog.replies[0][1]["body"]["clamped"])
        self.assertAlmostEqual(r_jog.hw_commands[0]["duration_s"], 1.50)

        r_arm_to = eng.on_tick(11.45)
        self.assertIn({"kind": "stop_servos", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_arm_to.hw_commands)
        self.assertEqual(r_arm_to.replies[0][1]["body"]["event"], "ARM_TIMEOUT_STOP")

        # 自主模式超过 0.60 s 无保活自动退出并全车停机
        eng.on_message(1, {"v": 1, "type": "set_mode", "seq": 6, "ts_ms": 12000,
                           "body": {"mode": "auto", "mission": "lidar_avoid"}}, 12.0)
        r_auto_to = eng.on_tick(12.65)
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_auto_to.hw_commands)
        self.assertEqual(eng.mode, "manual")

    def test_rolling_clock_drift_calibration_and_low_battery_cutoff(self) -> None:
        eng, _ = _authed_engine(10.0)
        # 模拟长连接每拍客户端晶振快 30 ms，连续 25 拍累计漂移 750 ms 仍平滑跟踪不误判
        seq = 1
        srv_s = 10.0
        cli_ms = 10000
        for _ in range(25):
            seq += 1
            srv_s += 1.0
            cli_ms += 1030
            r = eng.on_message(1, {"v": 1, "type": "drive", "seq": seq, "ts_ms": cli_ms,
                                   "body": {"vx_mps": 0.05, "vy_mps": 0.0, "wz_radps": 0.0}}, srv_s)
            self.assertEqual(r.replies[0][1]["type"], "ack")

        # 突发 600 ms 网络积压延迟立即触发 STALE_COMMAND 并全车停机
        seq += 1
        r_stale = eng.on_message(1, {"v": 1, "type": "drive", "seq": seq, "ts_ms": cli_ms + 100,
                                     "body": {"vx_mps": 0.05, "vy_mps": 0.0, "wz_radps": 0.0}}, srv_s + 0.70)
        self.assertEqual(r_stale.replies[0][1]["body"]["code"], "STALE_COMMAND")
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_stale.hw_commands)

        # 低压告警与截止停机保护
        eng.update_telemetry(srv_s + 1.0, battery_mv=10100)
        self.assertIn("LOW_BATTERY", eng.build_state_frame(srv_s + 1.0)["body"]["faults"])
        r_cut = eng.update_telemetry(srv_s + 1.1, battery_mv=9500)
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_cut.hw_commands)
        seq += 1
        r_low = eng.on_message(1, {"v": 1, "type": "drive", "seq": seq, "ts_ms": cli_ms + 1100,
                                   "body": {"vx_mps": 0.05, "vy_mps": 0.0, "wz_radps": 0.0}}, srv_s + 1.1)
        self.assertEqual(r_low.replies[0][1]["body"]["code"], "BACKEND_UNAVAILABLE")

        # 双向晶振漂移：客户端时钟比车端慢（2000 ppm 即每秒慢 2 ms，连续 200 拍历时 2000 秒累计偏慢 4000 ms）同样平滑跟踪
        eng_slow, _ = _authed_engine(100.0)
        s_seq, s_srv, s_cli = 1, 100.0, 100000
        for _ in range(200):
            s_seq += 1
            s_srv += 10.0
            s_cli += 9980
            r_s = eng_slow.on_message(1, {"v": 1, "type": "drive", "seq": s_seq, "ts_ms": s_cli,
                                          "body": {"vx_mps": 0.05, "vy_mps": 0.0, "wz_radps": 0.0}}, s_srv)
            self.assertEqual(r_s.replies[0][1]["type"], "ack")

    def test_adversarial_unauthed_inputs_never_raise(self) -> None:
        eng, _ = _authed_engine(10.0, "192.168.149.20")
        eng.on_connect(50, "10.0.0.50", 10.1)

        # 1. 嵌套 2 万层 JSON 数组（防 RecursionError）
        r_deep = eng.on_message(50, "[" * 20000 + "]" * 20000, 10.1)
        self.assertEqual(r_deep.replies[0][1]["body"]["code"], "BAD_JSON")

        # 2. 5000 位超大整数（防 Python int 字符串转换上限 ValueError）
        r_huge = eng.on_message(50, '{"v": 1, "big": ' + ("9" * 5000) + "}", 10.1)
        self.assertEqual(r_huge.replies[0][1]["body"]["code"], "BAD_JSON")

        # 3. 64 个非 ASCII 字符的 proof（防 hmac.compare_digest 抛 TypeError）
        r_non_ascii = eng.on_message(50, {
            "v": 1, "type": "auth", "seq": 1, "ts_ms": 10100,
            "body": {"client_id": "bad-01", "proof": "中" * 64, "takeover": False},
        }, 10.1)
        self.assertEqual(r_non_ascii.replies[0][1]["body"]["code"], "AUTH_FAILED")

        # 4. 非 ASCII 视频票据 HTTP 头（防 hmac.compare_digest 抛 TypeError）
        ok, status, _ = eng.authorize_video_request("Bearer " + ("中" * 64), "192.168.149.20", "rgb_main")
        self.assertFalse(ok)
        self.assertEqual(status, 401)

    def test_stop_hold_redundant_zeros_active_close_cleanup_and_unknown_arm_slew(self) -> None:
        eng, ticket = _authed_engine(10.0, "192.168.149.20")
        # 未知关节遥测时：arm_jog J1 到 120 度按最坏 240 度 / 60 deg/s 拉长到 4.00 s；arm_pose 同样按最大跨度拉长
        r_jog = eng.on_message(1, {"v": 1, "type": "arm_jog", "seq": 2, "ts_ms": 10100,
                                   "body": {"joint": 1, "target_deg": 120.0, "duration_s": 0.20}}, 10.1)
        self.assertTrue(r_jog.replies[0][1]["body"]["clamped"])
        self.assertAlmostEqual(r_jog.hw_commands[0]["duration_s"], 4.00)

        r_pose = eng.on_message(1, {"v": 1, "type": "arm_pose", "seq": 3, "ts_ms": 10200,
                                    "body": {"pose": "stow"}}, 10.2)
        self.assertGreaterEqual(r_pose.hw_commands[0]["duration_s"], 240.0 / 60.0)

        # 行驶中收到已移除/未知连接（如鉴权超时刚清掉的 conn_id=999）发来的 stop：仍放行且后续 1.0 s 每拍补发零速
        eng.on_message(1, {"v": 1, "type": "drive", "seq": 4, "ts_ms": 10300,
                           "body": {"vx_mps": 0.15, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.3)
        r_ghost_stop = eng.on_message(999, {"type": "stop"}, 10.4)
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_ghost_stop.hw_commands)
        for dt in (0.05, 0.20, 0.50, 0.95):
            self.assertIn({"kind": "zero_chassis"}, eng.on_tick(10.4 + dt).hw_commands)
        self.assertNotIn({"kind": "zero_chassis"}, eng.on_tick(11.50).hw_commands)

        # 自主模式下不补发零速抢底盘
        eng.on_message(1, {"v": 1, "type": "set_mode", "seq": 5, "ts_ms": 11600,
                           "body": {"mode": "auto", "mission": "lidar_avoid"}}, 11.6)
        self.assertNotIn({"kind": "zero_chassis"}, eng.on_tick(11.65).hw_commands)

        # 活跃会话误重发 auth 触发引擎关闭连接：必须同步全车停机、作废票据、清空 active_conn_id，且无连接期间 1.0 s 持续补零速
        r_dup_auth = eng.on_message(1, {
            "v": 1, "type": "auth", "seq": 6, "ts_ms": 11700,
            "body": {"client_id": "pad-01", "proof": "a" * 64, "takeover": False},
        }, 11.7)
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_dup_auth.hw_commands)
        self.assertEqual(r_dup_auth.revoked_video_tickets, (ticket,))
        self.assertIsNone(eng.active_conn_id)
        self.assertEqual(eng.authorize_video_request(f"Bearer {ticket}", "192.168.149.20", "rgb_main")[1], 401)
        self.assertIn({"kind": "zero_chassis"}, eng.on_tick(11.8).hw_commands)

        # 新手机不带 takeover 即可正常连入，不会卡在 CONTROLLER_BUSY
        w_new = eng.on_connect(2, "192.168.149.22", 12.0)
        n_new = w_new.replies[0][1]["body"]["nonce"]
        p_new = compute_auth_proof(TEST_KEY, n_new, "pad-02", False, 1, 12000)
        r_new = eng.on_message(2, {"v": 1, "type": "auth", "seq": 1, "ts_ms": 12000,
                                   "body": {"client_id": "pad-02", "proof": p_new, "takeover": False}}, 12.0)
        self.assertEqual(r_new.replies[0][1]["type"], "auth_ok")

    def test_stop_requires_zero_drive_rearm_across_scenarios_a_to_d(self) -> None:
        """覆盖持续 150 ms 行驶指令流下的 A~D 四种急停与跳闸重武装场景。"""
        eng, _ = _authed_engine(10.0, "192.168.149.20")
        eng.on_connect(2, "192.168.149.30", 10.0)  # 旁路未鉴权设备

        # 场景 A：控制者以 0.2 m/s 行驶中，旁路设备发 stop；20 ms 后控制者下一帧非零行驶及点动/整臂均被拒
        r_d1 = eng.on_message(1, {"v": 1, "type": "drive", "seq": 2, "ts_ms": 10000,
                                  "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.00)
        self.assertEqual(r_d1.replies[0][1]["type"], "ack")

        r_bystop = eng.on_message(2, {"type": "stop"}, 10.05)
        self.assertIn({"kind": "full_stop", "servo_ids": (1, 2, 3, 4, 5, 10)}, r_bystop.hw_commands)
        # 旁路连接只拿最小 ack，当前活跃控制者同步收到一条 state 通知（watchdog_tripped 为 True）
        self.assertEqual([f["type"] for cid, f in r_bystop.replies if cid == 2], ["ack"])
        ctrl_push = [f for cid, f in r_bystop.replies if cid == 1]
        self.assertEqual(len(ctrl_push), 1)
        self.assertEqual(ctrl_push[0]["type"], "state")
        self.assertTrue(ctrl_push[0]["body"]["chassis"]["watchdog_tripped"])

        r_a_drv = eng.on_message(1, {"v": 1, "type": "drive", "seq": 3, "ts_ms": 10070,
                                     "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.07)
        self.assertEqual(r_a_drv.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")
        self.assertEqual(r_a_drv.hw_commands, ())

        r_a_jog = eng.on_message(1, {"v": 1, "type": "arm_jog", "seq": 4, "ts_ms": 10100,
                                     "body": {"joint": 1, "target_deg": 10.0, "duration_s": 0.5}}, 10.10)
        self.assertEqual(r_a_jog.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")

        r_a_pose = eng.on_message(1, {"v": 1, "type": "arm_pose", "seq": 5, "ts_ms": 10120,
                                      "body": {"pose": "home"}}, 10.12)
        self.assertEqual(r_a_pose.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")

        # 控制者松手发送全零速 drive 后恢复行驶
        r_a_zero = eng.on_message(1, {"v": 1, "type": "drive", "seq": 6, "ts_ms": 10200,
                                      "body": {"vx_mps": 0.0, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.20)
        self.assertEqual(r_a_zero.replies[0][1]["type"], "ack")
        r_a_go = eng.on_message(1, {"v": 1, "type": "drive", "seq": 7, "ts_ms": 10350,
                                    "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.35)
        self.assertEqual(r_a_go.replies[0][1]["type"], "ack")

        # 场景 B：控制者自己发普通 stop（不带 latch_estop），50 ms 后发非零行驶同样被拒，零速归零后恢复
        eng.on_message(1, {"v": 1, "type": "stop", "seq": 8, "ts_ms": 10500, "body": {}}, 10.50)
        r_b_drv = eng.on_message(1, {"v": 1, "type": "drive", "seq": 9, "ts_ms": 10550,
                                     "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.55)
        self.assertEqual(r_b_drv.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")
        eng.on_message(1, {"v": 1, "type": "drive", "seq": 10, "ts_ms": 10700,
                           "body": {"vx_mps": 0.0, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.70)
        r_b_go = eng.on_message(1, {"v": 1, "type": "drive", "seq": 11, "ts_ms": 10850,
                                    "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 10.85)
        self.assertEqual(r_b_go.replies[0][1]["type"], "ack")

        # 场景 C：控制者发 stop 且 latch_estop=true -> 返回 ESTOP_ACTIVE；clear_estop 后仍需零速归零才放行非零行驶
        eng.on_message(1, {"v": 1, "type": "stop", "seq": 12, "ts_ms": 11000,
                           "body": {"latch_estop": True}}, 11.00)
        r_c_estop = eng.on_message(1, {"v": 1, "type": "drive", "seq": 13, "ts_ms": 11150,
                                       "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 11.15)
        self.assertEqual(r_c_estop.replies[0][1]["body"]["code"], "ESTOP_ACTIVE")
        eng.on_message(1, {"v": 1, "type": "clear_estop", "seq": 14, "ts_ms": 11300, "body": {}}, 11.30)
        r_c_latch = eng.on_message(1, {"v": 1, "type": "drive", "seq": 15, "ts_ms": 11350,
                                       "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 11.35)
        self.assertEqual(r_c_latch.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")
        eng.on_message(1, {"v": 1, "type": "drive", "seq": 16, "ts_ms": 11500,
                           "body": {"vx_mps": 0.0, "vy_mps": 0.0, "wz_radps": 0.0}}, 11.50)
        r_c_go = eng.on_message(1, {"v": 1, "type": "drive", "seq": 17, "ts_ms": 11650,
                                    "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 11.65)
        self.assertEqual(r_c_go.replies[0][1]["type"], "ack")

        # 场景 D：看门狗已跳闸等待松手归零时，旁路设备发 stop 绝不清除已有跳闸锁，后续非零行驶仍被拒
        eng.on_tick(12.25)
        self.assertTrue(eng.watchdog_tripped)
        eng.on_message(2, {"type": "stop"}, 12.30)
        self.assertTrue(eng.watchdog_tripped)
        self.assertTrue(eng.rearm_required)
        r_d_drv = eng.on_message(1, {"v": 1, "type": "drive", "seq": 18, "ts_ms": 12350,
                                     "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 12.35)
        self.assertEqual(r_d_drv.replies[0][1]["body"]["code"], "WATCHDOG_LATCHED")
        eng.on_message(1, {"v": 1, "type": "drive", "seq": 19, "ts_ms": 12500,
                           "body": {"vx_mps": 0.0, "vy_mps": 0.0, "wz_radps": 0.0}}, 12.50)
        self.assertFalse(eng.watchdog_tripped)
        self.assertFalse(eng.rearm_required)
        r_d_go = eng.on_message(1, {"v": 1, "type": "drive", "seq": 20, "ts_ms": 12650,
                                    "body": {"vx_mps": 0.2, "vy_mps": 0.0, "wz_radps": 0.0}}, 12.65)
        self.assertEqual(r_d_go.replies[0][1]["type"], "ack")


if __name__ == "__main__":
    unittest.main()
