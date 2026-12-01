"""App 协议 v1 测试用例集 core/evals/app_protocol_v1.jsonl 的格式与覆盖完整性检查（任务 A2）。

验证目标：
1. 每一行均为合法 JSON，字段齐全、id 唯一；
2. 覆盖协议 v1 定义的全部 10 种客户端消息（C2S）与 6 种服务端消息（S2C）；
3. 每一种消息类型均同时包含合法样例（expect_ok=True）与非法样例（expect_ok=False）；
4. 所有合法样例的外层信封字段类型完整、数值有限且不含布尔冒充数值。
"""
from __future__ import annotations

import json
import math
import unittest
from pathlib import Path
from typing import Any, Dict, List, Tuple

CASES_FILE = Path(__file__).resolve().parents[1] / "evals" / "app_protocol_v1.jsonl"

C2S_TYPES = frozenset({
    "stop",
    "auth",
    "ping",
    "clear_estop",
    "set_mode",
    "mission_param",
    "drive",
    "arm_pose",
    "arm_jog",
    "gripper",
})

S2C_TYPES = frozenset({
    "welcome",
    "auth_ok",
    "ack",
    "error",
    "event",
    "state",
})

VALID_OK_CODES = frozenset({"OK", "CLAMPED"})
VALID_ERR_CODES = frozenset({
    "BAD_JSON",
    "BAD_ENVELOPE",
    "UNSUPPORTED_VERSION",
    "AUTH_REQUIRED",
    "AUTH_FAILED",
    "RATE_LIMITED",
    "CONTROLLER_BUSY",
    "REPLAY_SEQ",
    "STALE_COMMAND",
    "INVALID_ARGS",
    "ESTOP_ACTIVE",
    "WRONG_MODE",
    "MOTION_INTERLOCK",
    "BACKEND_UNAVAILABLE",
})


def load_cases() -> List[Tuple[int, Dict[str, Any]]]:
    items: List[Tuple[int, Dict[str, Any]]] = []
    for lineno, line in enumerate(CASES_FILE.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append((lineno, json.loads(line)))
        except json.JSONDecodeError as exc:
            raise AssertionError(f"第 {lineno} 行不是合法的 JSON：{exc}") from None
    return items


class AppProtocolV1CasesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertTrue(CASES_FILE.is_file(), f"缺少协议用例文件: {CASES_FILE}")
        self.items = load_cases()

    def test_case_schema_and_unique_ids(self) -> None:
        seen_ids = set()
        expected_keys = {"id", "direction", "msg_type", "context", "raw", "expect_ok", "expect_code", "note"}
        for lineno, item in self.items:
            with self.subTest(line=lineno):
                self.assertIsInstance(item, dict)
                self.assertEqual(set(item), expected_keys)
                case_id = item["id"]
                self.assertIsInstance(case_id, str)
                self.assertTrue(case_id.strip())
                self.assertNotIn(case_id, seen_ids, f"用例 id 重复: {case_id}")
                seen_ids.add(case_id)

                direction = item["direction"]
                self.assertIn(direction, ("c2s", "s2c"))
                msg_type = item["msg_type"]
                if direction == "c2s":
                    self.assertIn(msg_type, C2S_TYPES)
                else:
                    self.assertIn(msg_type, S2C_TYPES)

                self.assertIsInstance(item["context"], dict)
                self.assertIsInstance(item["raw"], (dict, str))
                self.assertIsInstance(item["expect_ok"], bool)
                self.assertIsInstance(item["note"], str)
                self.assertTrue(item["note"].strip())

                if item["expect_ok"]:
                    self.assertIn(item["expect_code"], VALID_OK_CODES)
                else:
                    self.assertIn(item["expect_code"], VALID_ERR_CODES)

    def test_every_message_type_has_valid_and_invalid_examples(self) -> None:
        for direction, type_set in (("c2s", C2S_TYPES), ("s2c", S2C_TYPES)):
            for msg_type in sorted(type_set):
                with self.subTest(direction=direction, msg_type=msg_type):
                    has_valid = any(
                        it["direction"] == direction and it["msg_type"] == msg_type and it["expect_ok"]
                        for _, it in self.items
                    )
                    has_invalid = any(
                        it["direction"] == direction and it["msg_type"] == msg_type and not it["expect_ok"]
                        for _, it in self.items
                    )
                    self.assertTrue(has_valid, f"{direction}:{msg_type} 缺少合法用例")
                    self.assertTrue(has_invalid, f"{direction}:{msg_type} 缺少非法用例")

    def test_valid_cases_have_sound_envelopes(self) -> None:
        for lineno, item in self.items:
            if not item["expect_ok"]:
                continue
            with self.subTest(line=lineno, id=item["id"]):
                raw = item["raw"]
                self.assertIsInstance(raw, dict)
                if item["direction"] == "c2s" and item["msg_type"] == "stop" and set(raw) == {"type"}:
                    self.assertEqual(raw["type"], "stop")
                    continue
                if item["direction"] == "c2s":
                    self.assertEqual(set(raw), {"v", "type", "seq", "ts_ms", "body"})
                else:
                    self.assertEqual(set(raw), {"v", "type", "seq", "ack_seq", "ts_ms", "body"})
                    self.assertNotIsInstance(raw["ack_seq"], bool)
                    self.assertIsInstance(raw["ack_seq"], int)
                    self.assertGreaterEqual(raw["ack_seq"], 0)

                self.assertEqual(raw["v"], 1)
                self.assertEqual(raw["type"], item["msg_type"])
                for int_key in ("seq", "ts_ms"):
                    val = raw[int_key]
                    self.assertNotIsInstance(val, bool)
                    self.assertIsInstance(val, int)
                self.assertGreaterEqual(raw["seq"], 1)
                self.assertIsInstance(raw["body"], dict)

                if item["msg_type"] == "drive":
                    for k in ("vx_mps", "vy_mps", "wz_radps"):
                        v = raw["body"][k]
                        self.assertNotIsInstance(v, bool)
                        self.assertIsInstance(v, (int, float))
                        self.assertTrue(math.isfinite(v))


if __name__ == "__main__":
    unittest.main()
