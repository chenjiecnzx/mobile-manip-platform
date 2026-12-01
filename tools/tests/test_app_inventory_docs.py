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

APP_README = REPO_ROOT / "app" / "README.md"
APP_INVENTORY = REPO_ROOT / "app" / "接口清单.md"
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
            "app/gateway/",
            "app/android/",
            "cn.orinlab.rosorin",
            "0.3.5",
            "android-34",
            "~/.local/share/mmp-platform/robot-remote-restored",
        ):
            self.assertIn(marker, text)
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/Volumes/", text)

    def test_app_inventory_covers_all_vendor_sha1s_and_static_markers(self) -> None:
        self.assertTrue(APP_INVENTORY.is_file())
        text = APP_INVENTORY.read_text(encoding="utf-8")

        for sha1 in check_repo.VENDOR_BLOB_SHA1S:
            self.assertIn(sha1, text, f"缺少 VENDOR_BLOB_SHA1S 中的哈希: {sha1}")

        for img_name in EXPECTED_APK_IMAGES:
            self.assertIn(img_name, text, f"缺少图片台账条目: {img_name}")

        for marker in (
            "静态阅读，待实测",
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
        self.assertIn("### 3.5 验收点", text)
        for task_id in ("| A0 |", "| S1 |", "| A1 |", "| A2 |", "| A3 |", "| A4 |", "| A5 |"):
            self.assertIn(task_id, text)


if __name__ == "__main__":
    unittest.main()
