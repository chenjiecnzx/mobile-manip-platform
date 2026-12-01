"""tools/check_repo.py 的单元测试。

所有违规测试样本均在测试运行时现场拼接生成，不在仓库源码中存储违规字面量，
也不读取或依赖本机真实的禁用词表文件。
"""
from __future__ import annotations

import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import check_repo


# 1x1 透明 PNG（用于测试素材登记与厂家指纹拦截，自建字节流）
TINY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2db40000000049454e44ae426082"
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _init_temp_repo(root: Path) -> None:
    _git(root, "init")
    _git(root, "config", "user.name", "Test Bot")
    _git(root, "config", "user.email", "bot@users.noreply.github.com")


class BannedWordsConfigTest(unittest.TestCase):
    def test_missing_local_file_warns_and_returns_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "not_found.txt"
            words, warning = check_repo.load_banned_words(env={}, banned_words_file=missing)
            self.assertEqual(words, [])
            self.assertIsNotNone(warning)
            self.assertIn("跳过禁用词检查", warning or "")

    def test_ci_missing_or_empty_secret_raises_error(self) -> None:
        for env in ({"CI": "true"}, {"CI": "true", "BANNED_WORDS": "  \n \n"}, {"GITHUB_ACTIONS": "true"}):
            with self.assertRaises(check_repo.ConfigError):
                check_repo.load_banned_words(env=env)

    def test_ci_loads_words_from_env(self) -> None:
        env = {"CI": "true", "BANNED_WORDS": "占位禁用词甲\n\n占位禁用词乙\n"}
        words, warning = check_repo.load_banned_words(env=env)
        self.assertEqual(words, ["占位禁用词甲", "占位禁用词乙"])
        self.assertIsNone(warning)


class ContentRuleUnitTest(unittest.TestCase):
    def _scan_text(
        self,
        text: str,
        rel_path: str = "notes.md",
        banned_words: tuple[str, ...] = (),
    ) -> list[check_repo.Violation]:
        return check_repo.check_file_blob(
            rel_path,
            text.encode("utf-8"),
            banned_words=banned_words,
            registered_assets={},
        )

    def test_banned_word_in_content_and_path_never_leaks_word(self) -> None:
        w1 = "内部代号" + "甲乙丙"
        w2 = "保密单位" + "丁戊己"
        w3 = "AcMe" + "Lab"
        bad_path = f"docs/{w1}_说明.md"
        violations = self._scan_text(
            f"第一行安全\n第二行提到{w2}\n第三行拼接英文 myacmelabxyz 与大写 ACMELAB\n",
            rel_path=bad_path,
            banned_words=(w1, w2, w3),
        )
        self.assertEqual(len(violations), 3)
        self.assertEqual(violations[0].rule, "禁用词")
        self.assertIn("第 1 个禁用词", violations[0].detail)
        self.assertEqual((violations[1].line, violations[1].rule), (2, "禁用词"))
        self.assertIn("第 2 个禁用词", violations[1].detail)
        self.assertEqual((violations[2].line, violations[2].rule), (3, "禁用词"))
        self.assertIn("第 3 个禁用词", violations[2].detail)
        # 无论 detail 还是脱敏后的路径都不能包含禁用词原文
        safe_path = check_repo.sanitize_path(bad_path, (w1, w2, w3))
        for v in violations:
            for w in (w1, w2, w3, w3.lower(), w3.upper()):
                self.assertNotIn(w, v.detail)
        self.assertNotIn(w1, safe_path)

    def test_phone_detected_but_hex_packets_not_false_positive(self) -> None:
        phone = "1" + "3800138000"
        hits = self._scan_text(f"联系电话：{phone}\n")
        self.assertEqual([(v.line, v.rule) for v in hits], [(1, "个人信息")])

        # 紧邻字母或数字的长串（如串口十六进制帧、长整数）不能误报
        hex_line = 'FRAME = bytes.fromhex("aa55' + phone + 'ff")'
        long_num = "9" + phone + "0"
        self.assertEqual(self._scan_text(f"{hex_line}\n{long_num}\n"), [])

    def test_email_blocks_regular_allows_noreply_and_ssh_ip(self) -> None:
        regular_email = "student" + "@" + "university.edu.cn"
        hits = self._scan_text(f"邮箱 {regular_email}\n")
        self.assertEqual([(v.line, v.rule) for v in hits], [(1, "个人信息")])

        safe_lines = (
            "12345+dev@users.noreply.github.com\n"
            "noreply@github.com\n"
            "ssh ubuntu@192.168.149.1\n"
        )
        self.assertEqual(self._scan_text(safe_lines), [])

    def test_secret_patterns(self) -> None:
        sk = "sk-" + "A1b2C3d4E5f6G7h8I9j0"
        aws = "AK" + "IA" + "IOSFODNN7EXAMPLE"
        gh = "ghp_" + "x" * 36
        pem_head = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
        py_pwd = "wifi_pass" + 'word = "' + '123456"'
        py_triple = "api_" + 'key = """' + 'triple_secret"""'
        json_tok = '{"auth_to' + 'ken": "' + 'abcxyz", "mode": "auto"}'

        for idx, sample in enumerate((sk, aws, gh, pem_head, py_pwd, py_triple, json_tok), 1):
            with self.subTest(case=idx):
                hits = self._scan_text(sample + "\n")
                self.assertTrue(any(v.rule == "密钥" for v in hits), f"未拦住样本 #{idx}")

        # 空字符串占位、尖括号占位符与普通循环变量名不应误报
        safe_code = (
            'empty = {"token": "", "name": "robot"}\n'
            'hello = {"type": "hello", "token": "<配对令牌>"}\n'
            'auth = {"api_' + 'key": "<YOUR_API_KEY>", "pass' + 'word": "<口令>"}\n'
            'for token in ("NaN", "Infinity"):\n    pass\n'
        )
        self.assertEqual(self._scan_text(safe_code, rel_path="sample.py"), [])

        # 未闭合或尖括号外拼接像真值的，以及混合高危特征的占位符，仍须拦截
        like_real_1 = '{"type": "hello", "to' + 'ken": "tok_live_12345"}'
        like_real_2 = '{"type": "hello", "to' + 'ken": "<tag>real_secret"}'
        like_real_3 = '{"type": "hello", "to' + 'ken": "<unclosed"}'
        like_real_4 = '{"type": "hello", "to' + 'ken": "<sk-' + 'A1b2C3d4E5f6G7h8I9j0>"}'
        for idx, bad_sample in enumerate((like_real_1, like_real_2, like_real_3, like_real_4), 1):
            with self.subTest(like_real=idx):
                hits = self._scan_text(bad_sample + "\n")
                self.assertTrue(any(v.rule == "密钥" for v in hits), f"未拦住像真值样本 #{idx}")

    def test_dot_directory_path_keeps_leading_dot(self) -> None:
        self.assertEqual(check_repo._normalize_rel_path(".probe/a.md"), ".probe/a.md")
        self.assertEqual(check_repo._normalize_rel_path("./.github/workflows/ci.yml"), ".github/workflows/ci.yml")
        self.assertEqual(check_repo._normalize_rel_path("././.probe/a.md"), ".probe/a.md")

        secret_word = "点目录" + "测试词"
        hits = self._scan_text(f"提及 {secret_word}\n", rel_path=".probe/a.md", banned_words=(secret_word,))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].path, ".probe/a.md")

    def test_binary_extensions_and_large_files(self) -> None:
        for bad_name in ("app.APK", "RobotRemote.apk.1.1", "libkinematics.so.1", "model.onnx", "cert.pem"):
            hits = check_repo.check_file_blob(bad_name, b"stub", banned_words=(), registered_assets={})
            self.assertTrue(any(v.rule == "二进制或大文件" for v in hits), bad_name)

        oversized = b"a" * (check_repo.MAX_FILE_BYTES + 1)
        hits = check_repo.check_file_blob("big.txt", oversized, banned_words=(), registered_assets={})
        self.assertEqual([v.rule for v in hits], ["二进制或大文件"])

        raw_elf = b"\x7fELF\x02\x01\x01\x00"
        hits = check_repo.check_file_blob("runner_bin", raw_elf, banned_words=(), registered_assets={})
        self.assertEqual([v.rule for v in hits], ["二进制或大文件"])

    def test_asset_registration_and_vendor_hash_block(self) -> None:
        self.assertEqual(len(check_repo.VENDOR_BLOB_SHA1S), 16)
        png_sha1 = check_repo.git_blob_sha1(TINY_PNG)

        # 1. 未登记图片被拦
        hits = check_repo.check_file_blob("ui/icon.png", TINY_PNG, banned_words=(), registered_assets={})
        self.assertEqual([v.rule for v in hits], ["未登记素材"])

        # 2. 已登记但 SHA-1 不一致被拦
        wrong_ledger = (
            "## 素材表\n\n"
            "| 文件路径 | git blob SHA-1 | 来源 | 许可证 | 用途 |\n"
            "|---|---|---|---|---|\n"
            f"| ui/icon.png | {'0' * 40} | 自绘 | CC0-1.0 | 占位图标 |\n"
        )
        reg_wrong, issues = check_repo.parse_asset_ledger(wrong_ledger)
        self.assertEqual(issues, [])
        hits = check_repo.check_file_blob("ui/icon.png", TINY_PNG, banned_words=(), registered_assets=reg_wrong)
        self.assertEqual([v.rule for v in hits], ["未登记素材"])

        # 3. 正确登记后放行
        good_ledger = wrong_ledger.replace("0" * 40, png_sha1)
        reg_good, issues = check_repo.parse_asset_ledger(good_ledger)
        self.assertEqual(issues, [])
        hits = check_repo.check_file_blob("ui/icon.png", TINY_PNG, banned_words=(), registered_assets=reg_good)
        self.assertEqual(hits, [])

        # 4. 即使登记在台账里，只要命中厂家图片指纹仍一律拦截
        hits = check_repo.check_file_blob(
            "ui/icon.png",
            TINY_PNG,
            banned_words=(),
            registered_assets=reg_good,
            vendor_sha1s=frozenset({png_sha1}),
        )
        self.assertEqual([v.rule for v in hits], ["厂家图片指纹"])


class GitIntegrationTest(unittest.TestCase):
    def test_staged_checks_index_blob_not_unstaged_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            banned_file = repo / "words.txt"
            secret_word = "横向保密词" + "测试"
            banned_file.write_text(secret_word + "\n", encoding="utf-8")

            # 暂存干净版本，随后在工作区写入违规内容但不 git add
            doc = repo / "说明文档.md"
            doc.write_text("这是干净的已暂存内容\n", encoding="utf-8")
            _git(repo, "add", "说明文档.md")
            doc.write_text(f"工作区未暂存改动含有 {secret_word}\n", encoding="utf-8")

            staged_hits, _, _ = check_repo.check_repository(
                repo, staged=True, env={}, banned_words_file=banned_file
            )
            self.assertEqual(staged_hits, [], "--staged 不应误报工作区未暂存内容")

            # --all 读取已跟踪文件的当前内容，应拦下该修改
            all_hits, _, _ = check_repo.check_repository(
                repo, staged=False, env={}, banned_words_file=banned_file
            )
            self.assertEqual(len(all_hits), 1)
            self.assertEqual(all_hits[0].rule, "禁用词")

            # 将违规改动 git add 进暂存区，再把工作区改回干净：--staged 仍必须拦下暂存区里的违规 blob
            _git(repo, "add", "说明文档.md")
            doc.write_text("工作区表面改回干净但暂存区仍是脏的\n", encoding="utf-8")
            staged_hits_dirty, _, _ = check_repo.check_repository(
                repo, staged=True, env={}, banned_words_file=banned_file
            )
            self.assertEqual(len(staged_hits_dirty), 1)
            self.assertEqual(staged_hits_dirty[0].rule, "禁用词")

    def test_staged_asset_with_staged_ledger_passes_together(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            banned_file = repo / "words.txt"
            banned_file.write_text("占位词\n", encoding="utf-8")

            img = repo / "placeholder.png"
            img.write_bytes(TINY_PNG)
            _git(repo, "add", "placeholder.png")

            # 只暂存图片、未暂存台账：拦截
            hits, _, _ = check_repo.check_repository(
                repo, staged=True, env={}, banned_words_file=banned_file
            )
            self.assertEqual([v.rule for v in hits], ["未登记素材"])

            # 补齐台账并一并暂存：放行
            sha1 = check_repo.git_blob_sha1(TINY_PNG)
            ledger = repo / check_repo.LEDGER_REL_PATH
            ledger.write_text(
                "# 授权台账\n\n## 素材表\n\n"
                "| 文件路径 | git blob SHA-1 | 来源 | 许可证 | 用途 |\n"
                "|---|---|---|---|---|\n"
                f"| placeholder.png | {sha1} | 自制 | CC0-1.0 | 测试图标 |\n",
                encoding="utf-8",
            )
            _git(repo, "add", check_repo.LEDGER_REL_PATH)
            hits_after, _, _ = check_repo.check_repository(
                repo, staged=True, env={}, banned_words_file=banned_file
            )
            self.assertEqual(hits_after, [])

            # 提交后若单独暂存删除 授权台账.md，--staged 也应拦下孤立的已跟踪素材
            _git(repo, "commit", "-m", "add registered asset")
            _git(repo, "rm", check_repo.LEDGER_REL_PATH)
            hits_orphan, _, _ = check_repo.check_repository(
                repo, staged=True, env={}, banned_words_file=banned_file
            )
            self.assertEqual([v.rule for v in hits_orphan], ["未登记素材"])

    def test_dot_directory_checked_from_disk_in_all_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            banned_file = repo / "words.txt"
            secret_word = "磁盘点目录" + "禁用词"
            banned_file.write_text(secret_word + "\n", encoding="utf-8")

            dot_file = repo / ".probe" / "a.md"
            dot_file.parent.mkdir()
            dot_file.write_text("初始干净内容\n", encoding="utf-8")
            plain_file = repo / "probe" / "a.md"
            plain_file.parent.mkdir()
            plain_file.write_text("不带点号的同名目录保持干净\n", encoding="utf-8")
            _git(repo, "add", ".probe/a.md", "probe/a.md")
            _git(repo, "commit", "-m", "add dot and plain dirs")

            dot_file.write_text(f"修改后含 {secret_word}\n", encoding="utf-8")
            hits, _, _ = check_repo.check_repository(repo, staged=False, env={}, banned_words_file=banned_file)
            self.assertEqual(len(hits), 1)
            self.assertEqual((hits[0].path, hits[0].rule), (".probe/a.md", "禁用词"))

    def test_commit_msg_commits_range_and_text_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_temp_repo(repo)
            banned_file = repo / "words.txt"
            secret_word = "提交消息" + "禁用词"
            banned_file.write_text(secret_word + "\n", encoding="utf-8")

            # 1. commit-msg 文件：仅当剪切线后紧跟 Git 自带说明行时才截断；手写剪切线绕过不予截断
            msg_ok = repo / "MSG_OK"
            msg_ok.write_text(
                f"正常提交说明\n{check_repo.GIT_SCISSORS_LINE}\n"
                f"{check_repo.GIT_SCISSORS_NOTICE}\n"
                f"# diff 里哪怕提到 {secret_word} 也已截断\n",
                encoding="utf-8",
            )
            hits_ok, _, _ = check_repo.check_commit_msg_file(msg_ok, env={}, banned_words_file=banned_file)
            self.assertEqual(hits_ok, [])

            msg_bypass = repo / "MSG_BYPASS"
            msg_bypass.write_text(
                f"试图手写剪切线\n{check_repo.GIT_SCISSORS_LINE}\n后面夹带 {secret_word}\n",
                encoding="utf-8",
            )
            hits_bypass, _, _ = check_repo.check_commit_msg_file(msg_bypass, env={}, banned_words_file=banned_file)
            self.assertEqual([(v.line, v.rule) for v in hits_bypass], [(3, "禁用词")])

            msg_bad = repo / "MSG_BAD"
            phone = "1" + "3900139000"
            msg_bad.write_text(f"包含 {secret_word}\n联系 {phone}\n", encoding="utf-8")
            hits_bad, _, _ = check_repo.check_commit_msg_file(msg_bad, env={}, banned_words_file=banned_file)
            self.assertEqual([(v.line, v.rule) for v in hits_bad], [(1, "禁用词"), (2, "个人信息")])

            # 2. --commits 检查 base..head 范围内的每条提交信息
            readme = repo / "README.md"
            readme.write_text("base\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "base commit")
            base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            readme.write_text("second\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", f"bad commit with {secret_word}")
            head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

            range_hits, _, _ = check_repo.check_commit_range(
                repo, f"{base_sha}..{head_sha}", env={}, banned_words_file=banned_file
            )
            self.assertEqual(len(range_hits), 1)
            self.assertEqual(range_hits[0].rule, "禁用词")

            # 3. --text-env 检查 PR 标题与描述
            pr_env = {"PR_TITLE": "正常标题", "PR_BODY": f"描述里误写 {secret_word}\n"}
            env_hits, _, _ = check_repo.check_text_envs(
                ["PR_TITLE", "PR_BODY"], env=pr_env, banned_words_file=banned_file
            )
            self.assertEqual([(v.path, v.rule) for v in env_hits], [("env:PR_BODY", "禁用词")])

    def test_outside_git_repo_exits_2_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = Path.cwd()
            stderr = io.StringIO()
            try:
                os.chdir(tmp)
                with contextlib.redirect_stderr(stderr):
                    code = check_repo.main(["--all"])
            finally:
                os.chdir(old_cwd)
            self.assertEqual(code, 2)
            err_text = stderr.getvalue()
            self.assertIn("不在 Git 仓库中", err_text)
            self.assertNotIn("Traceback", err_text)

    def test_current_repository_passes_all_mode(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        # 若本机没有词表文件，传入占位词表以确保 CI 环境（无本机文件）也能稳定跑过本测试
        local_default = Path.home() / ".config" / "mmp-platform" / "banned_words.txt"
        env = dict(os.environ)
        env.pop("CI", None)
        env.pop("GITHUB_ACTIONS", None)
        with tempfile.TemporaryDirectory() as tmp:
            fallback = Path(tmp) / "fallback_words.txt"
            fallback.write_text("__mmp_test_" + "placeholder_banned_word__\n", encoding="utf-8")
            word_file = local_default if local_default.is_file() else fallback
            hits, _, _ = check_repo.check_repository(
                repo_root, staged=False, env=env, banned_words_file=word_file
            )
            self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
