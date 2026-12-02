"""适配器单元测试包初始化：单独以 adapters/rosorin 为顶层跑单测时将仓库 core/ 加入搜索路径。"""
from __future__ import annotations

import sys
from pathlib import Path

_CORE_DIR = str(Path(__file__).resolve().parents[3] / "core")
if _CORE_DIR not in sys.path:
    sys.path.insert(0, _CORE_DIR)
