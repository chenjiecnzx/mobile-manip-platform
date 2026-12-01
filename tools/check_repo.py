#!/usr/bin/env python3
"""仓库合规护栏检查器（兼容 Python 3.10+，仅用标准库）。

支持检查模式：
- --staged：检查 Git 暂存区即将提交的索引对象（不读工作区未暂存修改）。
- --all：检查仓库内所有已跟踪文件。
- --commit-msg <file>：检查提交信息文件（用于 commit-msg 钩子）。
- --commits <range>：检查指定 Git 提交范围（如 base..head）内每条提交信息。
- --text-env <ENV>：检查指定环境变量文本（如 PR_TITLE、PR_BODY），可重复指定。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple

MAX_FILE_BYTES = 1024 * 1024  # 单文件体积上限：1 MiB（1048576 字节）
LEDGER_REL_PATH = "授权台账.md"
DEFAULT_BANNED_WORDS_DISPLAY = "~/.config/mmp-platform/banned_words.txt"
GIT_SCISSORS_LINE = "# ------------------------ >8 ------------------------"
GIT_SCISSORS_NOTICE = "# Do not modify or remove the line above."

FORBIDDEN_EXTENSIONS: FrozenSet[str] = frozenset({
    ".apk", ".aab", ".so", ".hex", ".bin", ".img", ".jks", ".keystore",
    ".p12", ".pem", ".db3", ".mcap", ".pt", ".onnx", ".engine", ".gguf",
})
ASSET_EXTENSIONS: FrozenSet[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".avif", ".tif", ".tiff",
    ".ttf", ".otf", ".woff", ".woff2", ".eot", ".ttc",
    ".mp3", ".wav", ".ogg", ".flac", ".aac", ".m4a", ".opus", ".mid", ".midi",
})

# RobotRemote 0.3.5 中与厂家 App 逐字节相同的 16 个图片指纹（git blob SHA-1）
VENDOR_BLOB_SHA1S: FrozenSet[str] = frozenset({
    "3577323d3e8cf61824074b6dc63cf0b22c5696d7", "3bb2eb71892f7af7ec38aa0b5134675e8f42da70",
    "3c107a835cfa6eac819bf02c821b03ca0e687eb3", "4df64bc6d6e7b79f28c87d9f04c66818017cbdb2",
    "6f2096d10bde1e70214e0a7ee6ce74f332a3d1b1", "730759135caba079f87145f0d1a2def10ce3f19b",
    "8b4e24b2869ad4c2af65963fcce204e9ad2a4f97", "a5f7696efcd2550c7cbadb80c7c971e1f0fa4d36",
    "b088d0f9b722f172004bf5e6050bb7f266d0d8a3", "b0de67a6edf16b88e39d4a7cc46d9922fe932478",
    "bc3f10cd464631a5ff4a1167e520ddb8019201f9", "d548dce90d1977abe7ca0454eb02e52a3f12f86e",
    "dad182f698bb0e5b46fc04c851eed988e57b6bf0", "dc0f14329180a9c132183afa17e973474504817d",
    "f5a377ff4d1d7cb7063c73ee29ff02a08c48a3d9", "fba02db4ee02a3137663a1719407a0adc7e57ad5",
})

PHONE_RE = re.compile(r"(?<![A-Za-z0-9])1\d{10}(?![A-Za-z0-9])")
EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}(?![A-Za-z0-9])"
)
SECRET_RULES: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{16,}"), "疑似 sk- 密钥"),
    (re.compile(r"(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"), "疑似 AWS 访问密钥"),
    (re.compile(r"(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "疑似 GitHub 令牌"),
    (re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"), "疑似私钥块"),
)
SECRET_ASSIGN_RE = re.compile(
    r"""(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]*(?:api_key|secret|token|password)['"]?\s*[:=]\s*('''|\"\"\"|'|\")((?:\\.|(?!\1)[^\r\n])+)\1"""
)
# 文档和协议示例中的尖括号占位符（如 "<配对令牌>"），整串只含单一 <...> 时放行
PLACEHOLDER_SECRET_RE = re.compile(r"^<[^<>\r\n]+>$")
SHA1_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
PLACEHOLDER_VALUES = frozenset({"", "-", "todo", "tbd", "unknown", "待定", "待查", "未知", "无"})


class ConfigError(Exception):
    """检查器配置缺失、环境无效或 Git 调用失败。"""


@dataclass(frozen=True)
class Violation:
    """单条违规记录；line 为行号（文件级检查固定为 1）。"""

    path: str
    line: int
    rule: str
    detail: str


@dataclass(frozen=True)
class AssetRecord:
    """授权台账.md 中登记的一条素材记录。"""

    path: str
    sha1: str
    source: str
    license: str
    line: int


def git_blob_sha1(data: bytes) -> str:
    """计算与 git hash-object 一致的 blob SHA-1。"""
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


def _normalize_rel_path(path: str) -> str:
    norm = unicodedata.normalize("NFC", path.strip())
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def sanitize_path(text: str, banned_words: Sequence[str]) -> str:
    """输出前将文本或路径中命中的禁用词替换为序号占位符，避免公开日志泄露词表。"""
    safe = text
    for idx, word in enumerate(banned_words, 1):
        if word:
            safe = re.sub(re.escape(word), f"<禁用词#{idx}>", safe, flags=re.IGNORECASE)
    return safe


def load_banned_words(
    env: Optional[Mapping[str, str]] = None,
    banned_words_file: Optional[Path] = None,
) -> Tuple[List[str], Optional[str]]:
    """读取禁用词列表，返回 (词列表, 警告信息)。CI 下缺失直接抛 ConfigError。"""
    env_map = os.environ if env is None else env
    is_ci = (
        env_map.get("CI", "").lower() in {"1", "true", "yes"}
        or env_map.get("GITHUB_ACTIONS", "").lower() == "true"
    )
    env_raw = env_map.get("BANNED_WORDS")
    if env_raw is not None:
        words = [line.strip() for line in env_raw.splitlines() if line.strip()]
        if words:
            return words, None
        if is_ci:
            raise ConfigError("错误：CI 环境中 BANNED_WORDS 为空或未配置仓库密钥")
    if is_ci:
        raise ConfigError("错误：CI 环境中未提供 BANNED_WORDS 环境变量")

    path = (
        Path.home() / ".config" / "mmp-platform" / "banned_words.txt"
        if banned_words_file is None
        else banned_words_file
    )
    if not path.is_file():
        return [], f"警告：未找到禁用词表 {DEFAULT_BANNED_WORDS_DISPLAY}，跳过禁用词检查"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"错误：无法读取本机禁用词表（{exc.__class__.__name__}）") from exc

    words = [line.strip() for line in text.splitlines() if line.strip()]
    if not words:
        return [], f"警告：禁用词表 {DEFAULT_BANNED_WORDS_DISPLAY} 为空，跳过禁用词检查"
    return words, None


def parse_asset_ledger(markdown_text: str) -> Tuple[Dict[str, AssetRecord], List[Violation]]:
    """解析 授权台账.md 中的“## 素材表”小节，返回已登记素材字典及台账格式问题。"""
    records: Dict[str, AssetRecord] = {}
    issues: List[Violation] = []
    in_asset_section = False

    for lineno, raw_line in enumerate(markdown_text.splitlines(), 1):
        stripped = raw_line.strip()
        if stripped.startswith("## "):
            in_asset_section = stripped.startswith("## 素材")
            continue
        if not in_asset_section or not stripped.startswith("|"):
            continue
        cells = [c.strip().strip("`").strip() for c in stripped.strip("|").split("|")]
        if not cells or cells[0] == "文件路径" or all(set(c) <= {"-", ":", " "} for c in cells):
            continue
        if len(cells) < 5:
            issues.append(Violation(LEDGER_REL_PATH, lineno, "未登记素材", "素材表列数不足 5 列"))
            continue
        rel_path, sha1, source, lic = _normalize_rel_path(cells[0]), cells[1].lower(), cells[2], cells[3]
        if not rel_path:
            issues.append(Violation(LEDGER_REL_PATH, lineno, "未登记素材", "素材表文件路径为空"))
        elif not SHA1_HEX_RE.match(sha1):
            issues.append(Violation(LEDGER_REL_PATH, lineno, "未登记素材", "素材表 git blob SHA-1 格式无效"))
        elif source.lower() in PLACEHOLDER_VALUES or lic.lower() in PLACEHOLDER_VALUES:
            issues.append(Violation(LEDGER_REL_PATH, lineno, "未登记素材", "素材表缺少有效的来源或许可证声明"))
        else:
            records[rel_path] = AssetRecord(rel_path, sha1, source, lic, lineno)
    return records, issues


def _run_git(repo_root: Path, args: Sequence[str]) -> bytes:
    try:
        proc = subprocess.run(["git", *args], cwd=repo_root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except FileNotFoundError as exc:
        raise ConfigError("错误：未找到 git 命令，无法执行仓库检查") from exc
    if proc.returncode != 0:
        raise ConfigError(f"git {' '.join(args)} 执行失败：{proc.stderr.decode('utf-8', errors='replace').strip()}")
    return proc.stdout


def find_repo_root(cwd: Optional[Path] = None) -> Path:
    """定位当前所在 Git 仓库根目录；不在仓库中时抛 ConfigError。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except FileNotFoundError as exc:
        raise ConfigError("错误：未找到 git 命令，无法执行仓库检查") from exc
    top = proc.stdout.strip()
    if proc.returncode != 0 or not top:
        raise ConfigError("错误：当前目录不在 Git 仓库中，请在仓库目录内运行")
    return Path(top)


def collect_target_files(repo_root: Path, staged: bool) -> Tuple[List[Tuple[str, bytes]], Optional[str]]:
    """收集待查文件 [(相对路径, 字节内容)] 与对应版本的 授权台账.md 文本。"""
    files: List[Tuple[str, bytes]] = []
    if staged:
        raw = _run_git(repo_root, ["diff", "--cached", "--raw", "-z", "--no-renames", "--diff-filter=AMT"])
        parts = raw.split(b"\0")
        idx = 0
        while idx + 1 < len(parts) and parts[idx]:
            dst_mode, _, dst_sha = parts[idx].decode("utf-8").lstrip(":").split(" ")[1:4]
            rel_path = _normalize_rel_path(parts[idx + 1].decode("utf-8"))
            idx += 2
            if dst_mode != "160000":
                files.append((rel_path, _run_git(repo_root, ["cat-file", "blob", dst_sha])))
        probe = subprocess.run(
            ["git", "cat-file", "blob", f":{LEDGER_REL_PATH}"],
            cwd=repo_root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False,
        )
        return files, (probe.stdout.decode("utf-8", errors="replace") if probe.returncode == 0 else None)

    for entry in _run_git(repo_root, ["ls-files", "--stage", "-z"]).split(b"\0"):
        if not entry:
            continue
        meta_bytes, path_bytes = entry.split(b"\t", 1)
        mode, sha, _ = meta_bytes.decode("ascii").split(" ")
        if mode == "160000":
            continue
        rel_path = _normalize_rel_path(path_bytes.decode("utf-8"))
        disk_path = repo_root / rel_path
        data = (
            disk_path.read_bytes()
            if mode != "120000" and disk_path.is_file()
            else _run_git(repo_root, ["cat-file", "blob", sha])
        )
        files.append((rel_path, data))
    ledger_path = repo_root / LEDGER_REL_PATH
    return files, (ledger_path.read_text(encoding="utf-8") if ledger_path.is_file() else None)


def check_text_lines(label: str, text: str, banned_words: Sequence[str]) -> List[Violation]:
    """逐行扫描纯文本中的禁用词、个人信息与密钥。"""
    violations: List[Violation] = []
    lowered_words = [(idx, w.lower()) for idx, w in enumerate(banned_words, 1) if w]
    for lineno, line in enumerate(text.splitlines(), 1):
        line_lower = line.lower()
        for idx, w_lower in lowered_words:
            if w_lower in line_lower:
                violations.append(Violation(label, lineno, "禁用词", f"命中第 {idx} 个禁用词"))
        if PHONE_RE.search(line):
            violations.append(Violation(label, lineno, "个人信息", "疑似手机号（1 开头 11 位数字）"))
        for match in EMAIL_RE.finditer(line):
            addr = match.group(0).lower()
            if "noreply" not in addr and "no-reply" not in addr:
                violations.append(Violation(label, lineno, "个人信息", "疑似电子邮箱（非 noreply）"))
                break
        for pattern, rule_label in SECRET_RULES:
            if pattern.search(line):
                violations.append(Violation(label, lineno, "密钥", rule_label))
        for match in SECRET_ASSIGN_RE.finditer(line):
            if not PLACEHOLDER_SECRET_RE.match(match.group(2).strip()):
                violations.append(Violation(label, lineno, "密钥", "疑似硬编码密钥或口令赋值"))
                break
    return violations


def strip_commit_scissors(message: str) -> str:
    """仅当剪切线下一行是 Git 自带说明行时，截断剪切线及之后的 diff 内容。"""
    lines = message.splitlines()
    for idx, line in enumerate(lines):
        if line == GIT_SCISSORS_LINE and idx + 1 < len(lines) and lines[idx + 1] == GIT_SCISSORS_NOTICE:
            return "\n".join(lines[:idx])
    return message


def check_file_blob(
    rel_path: str,
    data: bytes,
    banned_words: Sequence[str],
    registered_assets: Mapping[str, AssetRecord],
    vendor_sha1s: FrozenSet[str] = VENDOR_BLOB_SHA1S,
) -> List[Violation]:
    """检查单个文件的路径、体积、类型、指纹与正文内容。"""
    norm_path = _normalize_rel_path(rel_path)
    violations: List[Violation] = []

    for idx, word in enumerate(banned_words, 1):
        if word and word.lower() in norm_path.lower():
            violations.append(Violation(norm_path, 1, "禁用词", f"文件路径命中第 {idx} 个禁用词"))

    sha1 = git_blob_sha1(data)
    if sha1 in vendor_sha1s:
        violations.append(Violation(norm_path, 1, "厂家图片指纹", f"命中已知厂家素材指纹 ({sha1[:12]}...)"))
    if len(data) > MAX_FILE_BYTES:
        violations.append(
            Violation(norm_path, 1, "二进制或大文件", f"大小 {len(data)} 字节超过上限 {MAX_FILE_BYTES} 字节（1 MiB）")
        )

    hit_forbidden = next((s.lower() for s in Path(norm_path).suffixes if s.lower() in FORBIDDEN_EXTENSIONS), None)
    if hit_forbidden is not None:
        violations.append(Violation(norm_path, 1, "二进制或大文件", f"禁止入库的文件后缀 {hit_forbidden}"))

    is_asset = Path(norm_path).suffix.lower() in ASSET_EXTENSIONS
    if is_asset:
        rec = registered_assets.get(norm_path)
        if rec is None:
            violations.append(Violation(norm_path, 1, "未登记素材", f"素材未在 {LEDGER_REL_PATH} 的素材表中登记"))
        elif rec.sha1 != sha1:
            violations.append(Violation(norm_path, 1, "未登记素材", f"实际 SHA-1 ({sha1}) 与 {LEDGER_REL_PATH} 登记值不一致"))

    if b"\x00" in data:
        if not is_asset and hit_forbidden is None:
            violations.append(Violation(norm_path, 1, "二进制或大文件", "检测到二进制内容（含空字节）"))
        return violations
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        if not is_asset and hit_forbidden is None:
            violations.append(Violation(norm_path, 1, "二进制或大文件", "文件不是合法的 UTF-8 文本"))
        return violations

    violations.extend(check_text_lines(norm_path, text, banned_words))
    return violations


def check_repository(
    repo_root: Path,
    staged: bool,
    env: Optional[Mapping[str, str]] = None,
    banned_words_file: Optional[Path] = None,
    vendor_sha1s: FrozenSet[str] = VENDOR_BLOB_SHA1S,
) -> Tuple[List[Violation], List[str], Optional[str]]:
    """对仓库执行护栏检查，返回 (违规列表, 禁用词表, 警告信息)。"""
    banned_words, warning = load_banned_words(env=env, banned_words_file=banned_words_file)
    files, ledger_text = collect_target_files(repo_root, staged=staged)
    registered_assets, ledger_issues = parse_asset_ledger(ledger_text) if ledger_text is not None else ({}, [])

    violations: List[Violation] = []
    target_paths = {rel_path for rel_path, _ in files}
    if LEDGER_REL_PATH in target_paths or not staged:
        violations.extend(ledger_issues)

    if staged:
        for entry in _run_git(repo_root, ["ls-files", "--stage", "-z"]).split(b"\0"):
            if not entry:
                continue
            meta_bytes, path_bytes = entry.split(b"\t", 1)
            idx_path = _normalize_rel_path(path_bytes.decode("utf-8"))
            if idx_path in target_paths or Path(idx_path).suffix.lower() not in ASSET_EXTENSIONS:
                continue
            idx_sha = meta_bytes.decode("ascii").split(" ")[1]
            rec = registered_assets.get(idx_path)
            if rec is None or rec.sha1 != idx_sha:
                violations.append(Violation(idx_path, 1, "未登记素材", f"已跟踪素材在暂存的 {LEDGER_REL_PATH} 中缺失或指纹不符"))

    for rel_path, data in files:
        violations.extend(check_file_blob(rel_path, data, banned_words, registered_assets, vendor_sha1s))
    return violations, banned_words, warning


def check_commit_msg_file(
    msg_path: Path,
    env: Optional[Mapping[str, str]] = None,
    banned_words_file: Optional[Path] = None,
) -> Tuple[List[Violation], List[str], Optional[str]]:
    """检查 commit-msg 钩子传入的提交信息文件。"""
    banned_words, warning = load_banned_words(env=env, banned_words_file=banned_words_file)
    try:
        raw = msg_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"错误：无法以 UTF-8 读取提交信息文件 {msg_path}（{exc.__class__.__name__}）") from exc
    cleaned = strip_commit_scissors(raw)
    return check_text_lines("commit-msg", cleaned, banned_words), banned_words, warning


def check_commit_range(
    repo_root: Path,
    rev_range: str,
    env: Optional[Mapping[str, str]] = None,
    banned_words_file: Optional[Path] = None,
) -> Tuple[List[Violation], List[str], Optional[str]]:
    """检查 Git 提交范围（如 base..head）内每一条提交的完整信息。"""
    banned_words, warning = load_banned_words(env=env, banned_words_file=banned_words_file)
    out = _run_git(repo_root, ["log", "-z", "--format=%H%x1f%B", rev_range])
    violations: List[Violation] = []
    for record in out.split(b"\0"):
        if not record:
            continue
        sha_bytes, msg_bytes = record.split(b"\x1f", 1)
        sha = sha_bytes.decode("ascii", errors="replace")[:12]
        message = msg_bytes.decode("utf-8", errors="replace")
        violations.extend(check_text_lines(f"commit:{sha}", message, banned_words))
    return violations, banned_words, warning


def check_text_envs(
    env_names: Sequence[str],
    env: Optional[Mapping[str, str]] = None,
    banned_words_file: Optional[Path] = None,
) -> Tuple[List[Violation], List[str], Optional[str]]:
    """检查指定环境变量中的文本内容（用于 PR 标题与描述，避免 shell 注入）。"""
    env_map = os.environ if env is None else env
    banned_words, warning = load_banned_words(env=env_map, banned_words_file=banned_words_file)
    violations: List[Violation] = []
    for name in env_names:
        if name not in env_map:
            raise ConfigError(f"错误：未找到环境变量 {name}")
        violations.extend(check_text_lines(f"env:{name}", env_map[name], banned_words))
    return violations, banned_words, warning


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="检查仓库文件、提交信息与 PR 文本是否符合护栏规则。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="只检查 Git 暂存区即将提交的内容")
    mode.add_argument("--all", action="store_true", help="检查仓库内所有已跟踪文件")
    mode.add_argument("--commit-msg", type=Path, metavar="FILE", help="检查提交信息文件（用于 commit-msg 钩子）")
    mode.add_argument("--commits", metavar="RANGE", help="检查指定提交范围（如 base..head）内各提交信息")
    mode.add_argument("--text-env", action="append", metavar="ENV", help="检查指定环境变量中的文本内容")
    args = parser.parse_args(argv)

    try:
        if args.commit_msg is not None:
            violations, banned_words, warning = check_commit_msg_file(args.commit_msg)
        elif args.text_env is not None:
            violations, banned_words, warning = check_text_envs(args.text_env)
        elif args.commits is not None:
            violations, banned_words, warning = check_commit_range(find_repo_root(), args.commits)
        else:
            violations, banned_words, warning = check_repository(find_repo_root(), staged=args.staged)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if warning:
        print(warning, file=sys.stderr)
    if violations:
        for v in violations:
            safe_path = sanitize_path(v.path, banned_words)
            safe_detail = sanitize_path(v.detail, banned_words)
            print(f"{safe_path}:{v.line}: [{v.rule}] {safe_detail}", file=sys.stderr)
        print(f"仓库护栏检查未通过：共发现 {len(violations)} 处问题。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
