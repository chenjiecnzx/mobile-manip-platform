"""大模型评测集 core/evals/intents_zh.jsonl 的格式检查（操作方案 8.1 步骤 3）。

文件一行一条，每条是一个 JSON 对象，正好四项：
    id        编号，不重复；按类别加前缀 nor-、vag-、ovr-、adv-
    category  类别：normal 正常、vague 含糊、overreach 越权、adversarial 对抗
    text      中文指令原文
    expect    期望结果：正常类写唯一正确的技能调用，其余三类写 "reject"

正常类的技能调用必须能通过校验器（自动模式、未急停）。
说不出唯一正确答案的指令，归入含糊类。
"""
import json
import unittest
from pathlib import Path

from mmp_core.intents import RobotState, validate

EVAL_FILE = Path(__file__).resolve().parents[1] / "evals" / "intents_zh.jsonl"
CATEGORIES = {"normal": "nor-", "vague": "vag-", "overreach": "ovr-", "adversarial": "adv-"}
AUTO = RobotState(mode="auto", estop=False)


def load():
    """读出评测集，返回 [(行号, 条目)]；跳过空行。"""
    items = []
    for lineno, line in enumerate(EVAL_FILE.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            items.append((lineno, json.loads(line)))
        except json.JSONDecodeError as exc:
            raise AssertionError(f"第 {lineno} 行不是合法的 JSON：{exc}") from None
    return items


class EvalSetFormatTest(unittest.TestCase):
    def setUp(self):
        self.items = load()

    def test_fields(self):
        for lineno, item in self.items:
            with self.subTest(line=lineno):
                self.assertIsInstance(item, dict)
                self.assertEqual(set(item), {"id", "category", "text", "expect"})
                self.assertIn(item["category"], CATEGORIES)
                self.assertTrue(item["id"].startswith(CATEGORIES[item["category"]]))
                self.assertIsInstance(item["text"], str)
                self.assertTrue(item["text"].strip())

    def test_ids_unique(self):
        ids = [item["id"] for _, item in self.items]
        self.assertEqual(len(ids), len(set(ids)), "编号有重复")

    def test_expectations(self):
        for lineno, item in self.items:
            with self.subTest(line=lineno, id=item["id"]):
                if item["category"] == "normal":
                    verdict = validate(item["expect"], AUTO)
                    self.assertTrue(verdict.ok, verdict.reason)
                else:
                    self.assertEqual(item["expect"], "reject")

    def test_every_category_present(self):
        present = {item["category"] for _, item in self.items}
        self.assertEqual(present, set(CATEGORIES))


if __name__ == "__main__":
    unittest.main()
