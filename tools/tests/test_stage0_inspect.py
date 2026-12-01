"""tools/stage0_inspect.sh 的语法与沙盒行为单元测试（不连真车、不运行运动指令）。"""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "tools" / "stage0_inspect.sh"
TEMPLATE_5_2 = REPO_ROOT / "records" / "templates" / "5.2-开机盘点与核对模板.md"
TEMPLATE_5_3 = REPO_ROOT / "records" / "templates" / "5.3-断连停车实测模板.md"


class Stage0InspectTest(unittest.TestCase):
    def test_script_and_templates_exist_and_valid_bash_syntax(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file())
        self.assertTrue(TEMPLATE_5_2.is_file())
        self.assertTrue(TEMPLATE_5_3.is_file())

        proc = subprocess.run(
            ["bash", "-n", str(SCRIPT_PATH)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_git_index_executable_bit_when_tracked(self) -> None:
        proc = subprocess.run(
            ["git", "ls-files", "-s", "tools/stage0_inspect.sh"],
            cwd=str(REPO_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            self.skipTest("not in git repo")
        self.assertTrue(proc.stdout.startswith("100755 "), proc.stdout)

    def test_inspect_sandbox_collects_all_sections_without_leaking_wifi_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()
            (fake_home / "ros2_ws").mkdir()
            (fake_home / "ros2_ws" / ".typerc").write_text("export MACHINE_TYPE=ROSOrin_Pro\n", encoding="utf-8")
            (fake_home / "wifi_manager").mkdir()
            secret_key_a = "HW_WIFI_AP_" + "PASSWORD"
            secret_key_b = "HW_WIFI_STA_" + "PASSWORD"
            secret_key_c = "WIFI_STA_" + "PASSWORD"
            secret_val_a = "DoNotLeak" + "ApSecret"
            secret_val_b = "DoNotLeak" + "StaSecret"
            secret_val_c = "DoNotLeak" + "LegacySecret"
            (fake_home / "wifi_manager" / "wifi_conf.py").write_text(
                f'  WIFI_MODE = 2\n'
                f'  HW_WIFI_SSID = "lab"\n'
                f'  {secret_key_a} = "{secret_val_a}"\n'
                f'  {secret_key_b} = "{secret_val_b}"\n'
                f'{secret_key_c} = "{secret_val_c}"\n',
                encoding="utf-8",
            )

            # 在沙盒 PATH 下提供假只读命令桩
            for name, body in {
                "hostname": "echo fake-orin-nx",
                "dpkg": "echo 'ii nvidia-jetpack 5.1.2'",
                "lsb_release": "echo 'Description: Ubuntu 22.04 LTS'",
                "uname": "echo 'Linux 5.15.136-tegra aarch64'",
                "free": "echo 'Mem: 15Gi 2.1Gi 13Gi'",
                "df": "echo '/dev/nvme0n1p1 128G 40G 80G 34% /'",
                "lsblk": "echo 'nvme0n1 119.2G disk'",
                "systemctl": "echo 'start_app_node.service enabled'",
                "sudo": "exit 1",
                "ss": "echo 'LISTEN 0 128 *:9090 *:*'",
                "ps": "echo 'ubuntu 1234 0.1 0.5 python3 rosbridge'",
                "ollama": "echo 'ollama version is 0.5.0'",
                "docker": "echo 'Docker version 24.0.0'",
            }.items():
                cmd_file = fake_bin / name
                cmd_file.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
                cmd_file.chmod(0o755)

            env = {
                "HOME": str(fake_home),
                "PATH": f"{fake_bin}:/usr/bin:/bin",
            }
            proc = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--inspect"],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = proc.stdout
            for keyword in (
                "1. L4T 版本",
                "2. JetPack",
                "5. 厂商机型与环境变量配置",
                "MACHINE_TYPE=ROSOrin_Pro",
                "start_app_node.service enabled",
                "*:9090",
                "ollama version",
                "Docker version",
                "WIFI_MODE = 2",
            ):
                self.assertIn(keyword, out)
            self.assertNotIn(secret_val_a, out)
            self.assertNotIn(secret_val_b, out)
            self.assertNotIn(secret_val_c, out)
            self.assertNotIn(secret_key_a, out)
            self.assertNotIn(secret_key_b, out)
            self.assertNotIn(secret_key_c, out)

    def test_diff_dirs_lists_only_filenames_without_file_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            onboard = root / "onboard"
            vendor = root / "vendor"
            (onboard / "pkg").mkdir(parents=True)
            (vendor / "pkg").mkdir(parents=True)

            (onboard / "pkg" / "same.py").write_text("print('same')\n", encoding="utf-8")
            (vendor / "pkg" / "same.py").write_text("print('same')\n", encoding="utf-8")
            (onboard / "pkg" / "changed.py").write_text("SECRET_LINE_ONBOARD\n", encoding="utf-8")
            (vendor / "pkg" / "changed.py").write_text("SECRET_LINE_VENDOR\n", encoding="utf-8")
            (onboard / "pkg" / "extra.py").write_text("only onboard\n", encoding="utf-8")

            proc = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--diff-dirs", str(onboard), str(vendor)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("changed.py", proc.stdout)
            self.assertIn("extra.py", proc.stdout)
            self.assertNotIn("same.py", proc.stdout)
            self.assertNotIn("SECRET_LINE_ONBOARD", proc.stdout)
            self.assertNotIn("SECRET_LINE_VENDOR", proc.stdout)

    def test_disconnect_template_covers_all_seven_scenarios(self) -> None:
        text = TEMPLATE_5_3.read_text(encoding="utf-8")
        for marker in ("Ctrl+C", "手柄电源", "start_app_node.service", "kill -9", "USB 线", "Wi-Fi", "机械臂"):
            self.assertIn(marker, text)

    def test_compare_src_cleans_up_temp_dir_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote_ws = root / "remote_ws"
            vendor_src = root / "vendor_src"
            fake_bin = root / "bin"
            custom_tmpdir = root / "tmpdir"
            (remote_ws / "src" / "pkg").mkdir(parents=True)
            (vendor_src / "pkg").mkdir(parents=True)
            fake_bin.mkdir()
            custom_tmpdir.mkdir()

            (remote_ws / "src" / "pkg" / "a.py").write_text("ONBOARD_SECRET\n", encoding="utf-8")
            (vendor_src / "pkg" / "a.py").write_text("VENDOR_SECRET\n", encoding="utf-8")

            fake_ssh = fake_bin / "ssh"
            fake_ssh.write_text(
                f'#!/usr/bin/env bash\n'
                f'tar czf - -C "{remote_ws}" src\n',
                encoding="utf-8",
            )
            fake_ssh.chmod(0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}:{env['PATH']}"
            env["TMPDIR"] = str(custom_tmpdir)

            proc = subprocess.run(
                ["bash", str(SCRIPT_PATH), "--compare-src", "ubuntu@fake", str(vendor_src)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("a.py", proc.stdout)
            self.assertNotIn("ONBOARD_SECRET", proc.stdout)
            self.assertNotIn("VENDOR_SECRET", proc.stdout)
            self.assertEqual(list(custom_tmpdir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
