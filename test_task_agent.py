import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from PySide6.QtCore import QSettings

import catalog
import main
import task_agent as agent
from workspace import Workspace


@unittest.skipUnless(os.name == "nt", "Windows local files")
class AgentTests(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.src = self.base / "fixture"
        self.dst = self.base / "output"
        self.src.mkdir()
        self.dst.mkdir()
        for name, data in [("a.txt", b"ab"), ("b.txt", b"ab"), ("c.txt", b"ac")]:
            (self.src / name).write_bytes(data)
        sealed = patch.object(agent, "SEAL", self.base / "fixture.key")
        sealed.start()
        self.addCleanup(sealed.stop)

    def run_actions(self, steps, allow=True):
        steps = iter(steps)

        def respond(system, user):
            step = next(steps)
            return json.dumps(
                step(json.loads(user)["receipts"]) if callable(step) else step
            )

        return agent.execute(self.src, self.dst, "文件整理", allow, respond)

    def test_compare_then_act_and_restore(self):
        r = self.run_actions(
            [
                {"tool": "search", "query": "txt"},
                {"tool": "compare", "ids": [1, 3]},
                lambda rows: (
                    {"tool": "compare", "ids": [1, 2]} if not rows[-1]["equal"] else {}
                ),
                lambda rows: (
                    {"tool": "move", "id": 2, "name": "duplicate.txt"}
                    if rows[-1]["equal"]
                    else {}
                ),
                {"tool": "pack", "ids": [2]},
                {"tool": "finish", "message": "完成"},
            ]
        )
        self.assertEqual(r["status"], "finished")
        batch = Path(r["batch"])
        with ZipFile(batch / r["receipts"][-1]["archive"]) as z:
            self.assertEqual(z.read("duplicate.txt"), b"ab")
        record = batch / "移动记录.json"
        (self.src / "b.txt").write_bytes(b"occupied")
        self.assertTrue(agent.restore(self.src, self.dst, record)["held"])
        (self.src / "b.txt").rename(self.src / "conflict.txt")
        self.assertTrue(agent.restore(self.src, self.dst, record)["restored"])
        self.assertTrue(agent.restore(self.src, self.dst, record)["unchanged"])
        self.assertEqual((self.src / "b.txt").read_bytes(), b"ab")

    def test_replan_and_undo(self):
        r = self.run_actions(
            [
                {"tool": "search", "query": "a.txt"},
                {"tool": "rename", "id": 1, "name": "c.txt"},
                lambda rows: (
                    {"tool": "rename", "id": 1, "name": "d.txt"}
                    if not rows[-1]["ok"]
                    else {}
                ),
                {"tool": "undo"},
                {"tool": "finish", "message": "撤回"},
            ]
        )
        self.assertEqual(r["status"], "retried")
        self.assertEqual(r["receipts"][1]["retried_at"], 3)
        self.assertEqual((self.src / "a.txt").read_bytes(), b"ab")
        self.assertEqual((self.src / "c.txt").read_bytes(), b"ac")

    def test_negative_and_bound(self):
        for item in ["../escape.txt", "NUL.txt", "a:b.txt", "D:/test.txt", "x.exe"]:
            r = self.run_actions(
                [
                    {"tool": "search", "query": ""},
                    {"tool": "move", "id": 1, "name": item},
                    {"tool": "finish", "message": "成功"},
                ]
            )
            self.assertEqual(r["status"], "blocked")
        r = self.run_actions(
            [
                {"tool": "search", "query": ""},
                {"tool": "move", "id": 1, "name": "x.txt"},
                {"tool": "shell"},
                {"tool": "delete"},
            ],
            False,
        )
        self.assertEqual(r["status"], "blocked")
        self.assertEqual(len(list(self.dst.iterdir())), 0)
        self.assertEqual(len(list(self.src.iterdir())), 3)
        self.assertEqual(
            self.run_actions([{"tool": "search", "query": ""}] * 20)["status"],
            "blocked",
        )

    def test_default_general_task_ui(self):
        _qt = main.QApplication.instance() or main.app()
        key = str(self.src)
        cat = catalog.Catalog(
            roots=[],
            agents=[],
            items=[
                catalog.Entry(
                    path=str(self.src / "a.txt"), n=2, stamp=1, group=key, kind="文档"
                )
            ],
        )
        with patch.object(Workspace, "load", return_value=cat):
            w = main.Window(
                QSettings(str(self.base / "fixture.ini"), QSettings.IniFormat)
            )
        self.addCleanup(w.close)
        w.show()
        w.show_task_chat()
        self.assertEqual(w.task_mode.currentIndex(), 0)
        w.task_prompt.setText("比对 a 和 b")

        def synchronous(name, run, done, **kwargs):
            done(run(lambda _: None))

        def model(system, user):
            r = json.loads(user)["receipts"]
            return json.dumps(
                [
                    {"tool": "search", "query": ""},
                    {"tool": "compare", "ids": [1, 2]},
                    {"tool": "finish", "message": "已对比"},
                ][len(r)]
            )

        with (
            patch.object(main.ai, "adapter", return_value=model),
            patch.object(w, "task", side_effect=synchronous),
        ):
            w.task_run_btn.click()
        _qt.processEvents()
        self.assertIn("内容相同", w.task_transcript.toPlainText())
        self.assertFalse(w.task_allow.isChecked())
        self.assertFalse(list(self.dst.iterdir()))
