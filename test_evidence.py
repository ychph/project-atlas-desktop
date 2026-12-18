import json
import unittest
from unittest.mock import patch

from archive import overview
from assistant_flow import run
from atlas_cli import run as query
from catalog import Budget, Catalog, Entry, health
from synthetic_cases import evaluate


class EvidenceTests(unittest.TestCase):
    def test_history_is_not_a_project_file(self):
        records = [
            Entry(path=p, n=1, stamp=1, kind=k, group=g, brief="irrelevant")
            for k, g, p in [
                ("会话", "g", r"C:\u\.dsh\sessions\old.jsonl.zstd"),
                ("会话", "待归类", r"C:\u\.codex\archived_sessions\old.jsonl"),
                (
                    "代码与数据",
                    "logs",
                    r"C:\u\.gemini\antigravity\brain\id\.system_generated\transcript.jsonl",
                ),
                ("其他", "db", r"C:\u\.gemini\antigravity\conversations\id.db"),
            ]
        ]
        c = Catalog(roots=[], agents=[], items=records)
        self.assertFalse(c.groups())
        self.assertEqual(c.evidence_for({"g"}), records[:1])
        self.assertNotIn("irrelevant", query("search", {"q": "irrelevant"}, c))
        self.assertNotIn("会话", overview("g", [], c))
        self.assertNotIn("old.jsonl", health(records, lambda _: None))

    def test_synthetic_packet_scope(self):
        observed = []

        def fake(s, t):
            d = json.loads(t)
            observed.append(d)
            if "现在只进行取证" in s:
                return json.dumps(
                    {"ids": [x["id"] for x in d["候选"] if x["类别"] == "会话"]}
                )
            return "仅用于测试 [1]"

        rows = list(evaluate(fake, ["with_history", "without_history"]))
        self.assertEqual(len(rows), 2)
        self.assertIn("蓝松鼠", observed[2]["补读"])
        self.assertNotIn("蓝松鼠", str(observed[-1]))
        self.assertNotIn("蓝松鼠", rows[0]["answer"])

    def test_bound_context_and_bad_reference(self):
        items = [
            Entry(path=f"{i}.txt", kind="文档", n=10, stamp=1, group="g")
            for i in range(40)
        ]

        def fake(s, t):
            d = json.loads(t)
            self.assertLessEqual(len(d["补读"]), 28000)
            return (
                '{"ids":' + json.dumps(list(range(1, 41))) + "}"
                if "现在只进行取证" in s
                else "结论 [999]"
            )

        with patch("assistant_flow.read", side_effect=lambda e, n: "字" * n):
            answer = run(
                items,
                "项目概览",
                "",
                False,
                "",
                fake,
                lambda _: None,
                budget=Budget(files=40, rounds=24, batch=12, chars=4000),
            )
        self.assertIn("不存在的引用", answer)
