"""A1 交付文档一致性与素材台账覆盖单元测试。"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = REPO_ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import check_repo  # noqa: E402

ROOT_README = REPO_ROOT / "README.md"
APP_README = REPO_ROOT / "app" / "README.md"
APP_INVENTORY = REPO_ROOT / "app" / "接口清单.md"
PROTOCOL_DOC = REPO_ROOT / "app" / "协议v1设计.md"
PLAN_DOC = REPO_ROOT / "操作方案.md"

EXPECTED_APK_IMAGES = (
    "armicon.png",
    "back_arrow.png",
    "play_back_arrow.png",
    "camera_left_btn.png",
    "camera_right_btn.png",
    "deep_ball_back.png",
    "deep_left_arrow.png",
    "deep_right_arrow.png",
    "fullscreen.png",
    "hide.png",
    "play_hide.png",
    "left_press2.png",
    "left_unpress2.png",
    "play_contact_w.png",
    "play_video_take_photo.png",
    "video_take_photo.png",
    "right_press2.png",
    "right_unpress2.png",
    "rosorin_ball.png",
)


class AppInventoryDocsTest(unittest.TestCase):
    def test_app_readme_covers_g1_layout_and_boundaries(self) -> None:
        self.assertTrue(APP_README.is_file())
        text = APP_README.read_text(encoding="utf-8")
        for marker in (
            "app/README.md",
            "app/接口清单.md",
            "app/协议v1设计.md",
            "app/android/",
            "core/mmp_core/",
            "adapters/rosorin/",
            "0.3.5",
            "android-34",
            "build_apk.sh",
            "~/.local/share/mmp-platform/robot-remote-restored",
            "A2；上车等 H1~H3",
            "A2；联调等 A3",
            "A3、H6",
            "G2、G3、G4",
        ):
            self.assertIn(marker, text)
        self.assertNotIn("app/gateway/", text)
        self.assertNotIn("app/tests/", text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/Volumes/", text)

        root_text = ROOT_README.read_text(encoding="utf-8")
        self.assertIn("app/", root_text)

    def test_app_inventory_covers_all_vendor_sha1s_and_static_markers(self) -> None:
        self.assertTrue(APP_INVENTORY.is_file())
        text = APP_INVENTORY.read_text(encoding="utf-8")

        for sha1 in check_repo.VENDOR_BLOB_SHA1S:
            self.assertIn(sha1, text, f"缺少 VENDOR_BLOB_SHA1S 中的哈希: {sha1}")

        for img_name in EXPECTED_APK_IMAGES:
            self.assertIn(img_name, text, f"缺少图片台账条目: {img_name}")

        for marker in (
            "src_ros2-main.zip",
            "ecb9080d3ea47fed550c5ddaaa17c9aadf9e72c2",
            "静态阅读，待实测",
            "rosbridge 拒收",
            "src/example/example/self_driving/self_driving.py",
            "/controller/cmd_vel",
            "/app/cmd_vel",
            "/heartbeat",
            "/servo_controller",
            "heartbeat_stamp",
            "rosorin_drive_color",
            "rosorin_follow_color",
            "rosorin_speed",
            "wonderai-lab-decoded",
        ):
            self.assertIn(marker, text)

        self.assertNotIn("/Users/", text)
        self.assertNotIn("/Volumes/", text)

    def test_plan_doc_includes_app_and_gateway_line_table(self) -> None:
        self.assertTrue(PLAN_DOC.is_file())
        text = PLAN_DOC.read_text(encoding="utf-8")
        self.assertIn("### 3.4 App 与车端网关线", text)
        self.assertIn("| 编号 | 任务 | 依赖 | 交付 |", text)
        self.assertIn("### 3.5 验收点", text)
        for marker in (
            "| A0 |",
            "| S1 |",
            "| A1 |",
            "| A2 |",
            "| A3 |",
            "| A4 |",
            "| A5 |",
            "A2；上车等 H1~H3",
            "A2；联调等 A3",
            "A3、H6",
            "G2/G3/G4",
        ):
            self.assertIn(marker, text)
        self.assertNotIn("A5 之后", text)
        self.assertNotIn("S1 之后", text)

    def test_gitignore_excludes_local_controlapp_dir(self) -> None:
        gitignore_text = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("/controlAPP/", gitignore_text)

    def test_protocol_v1_doc_covers_gates_and_no_local_paths(self) -> None:
        self.assertTrue(PROTOCOL_DOC.is_file())
        text = PROTOCOL_DOC.read_text(encoding="utf-8")
        for marker in (
            "G1（接口和协议）",
            "G3（网络和鉴权）",
            "8765/tcp",
            "ROS_LOCALHOST_ONLY=1",
            "4000/tcp",
            "HMAC-SHA256",
            "compare_digest",
            "bus_servo_stop",
            "SetBusServoState",
            "SystemClock.elapsedRealtime()",
            "500 ms",
            "GatewayProfile",
            "0.50",
            "0.20",
            "静态阅读，待实测",
            "core/evals/app_protocol_v1.jsonl",
        ):
            self.assertIn(marker, text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/Volumes/", text)
        self.assertNotIn("->", text)
        self.assertNotIn("→", text)


if __name__ == "__main__":
    unittest.main()
