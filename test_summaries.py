import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt

import atlas_summary as notes
import catalog
import main
from workspace import Workspace


class SummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = main.QApplication.instance() or main.app()

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.keys = [
            str(self.root / path) for path in ("course", "course/RL", "lab/RL")
        ]
        self.cat = catalog.Catalog(
            roots=[],
            agents=[],
            items=[
                catalog.Entry(
                    path=str(Path(g) / "test.md"), n=9, stamp=1, group=g, kind="文档"
                )
                for g in self.keys
            ],
        )
        (self.root / "devices.json").write_text(
            json.dumps(
                [
                    dict(name=host, root="/src/RL", os="linux", ssh=host)
                    for host in ("alpha", "beta")
                ]
            )
        )
        self.enterContext(patch.object(Workspace, "load", return_value=self.cat))
        self.enterContext(patch.object(main, "APP", self.root))
        self.current = notes.inventory(self.root)
        self.data = dict(
            revision=self.current["revision"],
            projects=[
                dict(
                    id=row["id"],
                    summary="几组入门级强化学习实验"
                    if row["path"] == self.keys[1]
                    else row.get("device", "本地") + " 的研究项目",
                )
                for row in self.current["projects"]
            ],
        )

    def test_guard(self):
        self.assertEqual(len(self.current["projects"]), 5)
        self.assertEqual(notes.update(self.data, False, self.root)["changed"], 5)
        self.assertFalse((self.root / notes.DB).exists())
        rows = self.data["projects"]
        for problem in [rows[0], dict(id="missing", summary="未知项目")] + [
            dict(id=rows[-1]["id"], summary=bad)
            for bad in ["", "bad\nline", "<img>", "x|y", "x" * 81, 123]
        ]:
            broken = dict(self.data, projects=rows[:-1] + [problem])
            with self.assertRaises(ValueError):
                notes.update(broken, True, self.root)
            self.assertFalse((self.root / notes.DB).exists())
        notes.update(self.data, True, self.root)
        with self.assertRaises(ValueError):
            notes.update(self.data, True, self.root)
        before = notes.read(self.root)
        self.cat.parents[self.keys[1]] = ""
        self.assertEqual(
            before,
            {p["id"]: p["summary"] for p in notes.inventory(self.root)["projects"]},
        )

    def test_tree_update_filter_and_device_views(self):
        w = main.Window(QSettings(str(self.root / "layout.ini"), QSettings.IniFormat))
        self.addCleanup(w.close)
        child = self.keys[1]
        self.assertEqual(w.node_by_key[child].text(0), "RL")
        notes.update(self.data, True, self.root)
        w.reload_summaries()
        w.show()
        w.select(w.node_by_key[child])
        self.qt.processEvents()
        expected = "RL | 几组入门级强化学习实验"
        self.assertEqual(w.node_by_key[child].text(0), expected)
        self.assertEqual(w.heading.text(), expected)
        self.assertEqual(w.node_by_key[child].data(0, Qt.UserRole), child)
        w.filter.setText("强化学习")
        self.assertEqual(set(w.node_by_key), set(self.keys[:2]))
        self.assertEqual(self.cat.parents, {})
        w.show_devices()
        for mode in [0, 1]:
            w.device_view.setCurrentIndex(mode)
            leaves = [
                group.child(i).text(0)
                for j in range(1, w.device_tree.topLevelItemCount())
                for group in [w.device_tree.topLevelItem(j)]
                for i in range(group.childCount())
            ]
            self.assertEqual(len(leaves), 2)
            for host in ["alpha", "beta"]:
                self.assertTrue(
                    any("RL | " + host + " 的研究项目" in line for line in leaves)
                )
