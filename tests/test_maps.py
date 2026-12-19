import unittest
from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import QRectF

import archive
from assistant_flow import run
from blocks import buckets, divide
from catalog import APP, Budget, Catalog, Entry
from hierarchy import forest, options, ordered


def sample():
    return [
        Entry(
            path=str(APP / "demo" / str(i % 3) / f"{i}.md"),
            stamp=i,
            n=i * 100,
            kind="文档",
            group=str(APP / "demo"),
        )
        for i in range(30)
    ]


class Maps(unittest.TestCase):
    def test_hierarchy(self):
        x, y, z = [str(APP / s) for s in ["demo", "demo/sub", "other"]]
        f = forest([x, y, z], {z: y})
        self.assertEqual(f[y], x)
        self.assertNotIn(z, options(f, x))
        self.assertEqual(ordered(f), [(x, 0), (y, 1), (z, 2)])
        self.assertEqual(len(ordered(forest(f, {x: y}))), 3)

    def test_map_paths_keep_directory_boundaries(self):
        base = APP / "demo"
        paths = [
            base / "one" / "two" / "file.txt",
            base / "one" / "other.txt",
            base / "root.md",
            APP / "demo-other" / "one" / "test.md",
        ]
        data = [
            Entry(path=str(p), group=str(base), n=5, stamp=i, kind="文档")
            for i, p in enumerate(paths)
        ]
        nodes = buckets(data, base, False)
        self.assertEqual(
            [(n, folder, len(rows)) for n, folder, rows, _ in nodes],
            [("one", True, 2), ("root.md", False, 1), ("其他位置", True, 1)],
        )
        self.assertEqual(buckets(data[:2], base / "one", True)[0][:2], ("two", True))

    def test_area(self):
        data = sample()
        for by_size in (False, True):
            items = buckets(data, APP / "demo", by_size)
            boxes = list(divide(items, QRectF(0, 0, 400, 200)))
            self.assertEqual(len(boxes), 3)
            total = sum(x[3] for x in items)
            for rect, node in boxes:
                self.assertAlmostEqual(
                    rect.width() * rect.height() / 80000, node[3] / total
                )

    def test_limits_and_stop(self):
        for budget, rounds, n in [
            (Budget(rounds=8, batch=1, files=12), 8, 7),
            (Budget(rounds=12, files=3, batch=1), 4, 3),
            (Budget(rounds=24, files=40, batch=1), 24, 23),
        ]:
            calls = []

            def infer(s, p):
                calls.append(1)
                return '{"ids":[1,' + str(len(calls)) + "]}"

            with patch("assistant_flow.read", return_value="evidence") as rd:
                run(
                    sample(),
                    "项目概览",
                    "",
                    False,
                    "",
                    infer,
                    lambda _: None,
                    budget=budget,
                )
                self.assertEqual(len(calls), rounds)
                self.assertEqual(rd.call_count, n)
        with patch("assistant_flow.read") as read:
            ans = run(
                sample(),
                "项目归类",
                "",
                False,
                "",
                lambda s, p: '{"ids":[]}',
                lambda _: None,
                budget=Budget(rounds=7),
            )
            read.assert_not_called()
            self.assertIn("2 次推理", ans)

    def test_old_archives(self):
        c = Catalog.model_validate({"roots": [], "agents": []})
        self.assertEqual(c.parents, {})
        self.assertEqual(c.budgets, {})

    def test_persist(self):
        import tempfile

        with (
            tempfile.TemporaryDirectory(dir=APP) as root,
            patch.object(archive, "STORE", Path(root) / "archives"),
        ):
            c = Catalog(
                roots=[],
                agents=[],
                items=sample(),
                folders=["专题 · A"],
                parents={str(APP / "demo"): "专题 · A"},
                budgets={"项目归类": Budget(rounds=11)},
            )
            self.assertEqual(c, archive.load(Path(archive.save(c)) / "catalog.sqlite"))
