"""Local real Task Chat window, synthetic files and deterministic model replies."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from contextlib import ExitStack
import os
import json

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import archive
import catalog
import main
import task_agent
import task_history
from organization_policy import agent_parent, agent_link
from workspace import Workspace


class TaskPermissions(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(
            self.stack.enter_context(TemporaryDirectory(dir=catalog.APP.parent))
        )
        self.source = self.base / "src"
        self.target = self.base / "parent"
        self.third = self.base / "independent"
        self.store = self.base / "store"
        for p in (self.source, self.target, self.third, self.store):
            p.mkdir()
        self.f = self.source / "fixture.txt"
        self.f.write_text("keep exact bytes", encoding="utf8")
        self.cat = catalog.Catalog(
            roots=[str(self.base)],
            agents=[],
            folders=[str(x) for x in (self.source, self.target, self.third)],
            items=[
                catalog.Entry(
                    path=str(self.f), n=16, stamp=1, group=str(self.source), kind="文档"
                )
            ],
        )
        for obj, key, repl in (
            (archive, "STORE", self.store),
            (main, "STORE", self.store),
            (task_agent, "SEAL", self.store / "task-record.key"),
        ):
            self.stack.enter_context(patch.object(obj, key, repl))
        self.ws = Workspace()
        self.ws.commit(self.cat)

    def page(self, provider):
        w = main.Window(QSettings(str(self.base / "ui.ini"), QSettings.IniFormat))
        self.addCleanup(w.close)
        self.stack.enter_context(
            patch.object(
                w,
                "task",
                side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
            )
        )
        self.stack.enter_context(
            patch.object(w, "confirm_model_send", return_value=True)
        )
        self.stack.enter_context(
            patch.object(
                w,
                "model_for",
                return_value={"url": "http://localhost:1234/v1", "model": "fixture"},
            )
        )
        self.stack.enter_context(
            patch.object(main.mp, "adapter", return_value=provider)
        )
        w.show()
        w.show_task_chat()
        w.task_project.setCurrentIndex(w.task_project.findData(str(self.source)))
        w.task_prompt.setPlainText("只在权限内执行合成测试。")
        return w

    def test_shared_parent_pin_and_file_link(self):
        source, target, third = map(str, (self.source, self.target, self.third))
        self.assertTrue(agent_parent(self.cat, source, target))
        self.assertFalse(agent_parent(self.cat, source, target))
        for t in ("", third):
            with self.assertRaisesRegex(ValueError, "明确决定"):
                agent_parent(self.cat, source, t)
        with self.assertRaisesRegex(ValueError, "循环"):
            agent_parent(self.cat, target, source)
        self.assertTrue(agent_link(self.cat, str(self.f), target))
        self.assertFalse(agent_link(self.cat, str(self.f), target))
        with self.assertRaisesRegex(ValueError, "明确决定"):
            agent_link(self.cat, str(self.f), third)

    def test_ordinary_task_blocks_accepted_pin_but_owner_can_change_it(self):
        source, target, third = map(str, (self.source, self.target, self.third))
        self.cat.parents[source] = target
        self.ws.commit(self.cat)
        self.ws.resolve(self.cat, self.ws.history()[0][0], True)
        caps = []

        def provider(sys, payload):
            p = json.loads(payload)
            if "capabilities" not in p:
                return "不要覆盖已有归属"
            caps.append(p["capabilities"])
            return json.dumps(
                {"tool": "finish", "message": "done"}
                if p["receipts"]
                else {"tool": "organize", "action": "parent", "target": third}
            )

        w = self.page(provider)
        self.assertFalse(w.task_organize.isChecked())
        w.task_index.setChecked(True)
        w.task_run_btn.click()
        self.assertNotIn("organize", caps[0])
        self.assertEqual(Workspace().load().parents, {source: target})
        caps.clear()
        w.task_organize.setChecked(True)
        w.task_prompt.setPlainText("尝试更换已确认归属")
        w.task_run_btn.click()
        self.assertIn("organize", caps[0])
        self.assertIn("明确决定", w.task_transcript.toPlainText())
        self.assertEqual(Workspace().load().parents, {source: target})
        self.assertFalse(w.task_organize.isChecked())
        w.set_parent(source, third)
        self.assertEqual(Workspace().load().parents, {source: third})

    def test_quarantine_needs_separate_opt_in_and_restores_bytes(self):
        first = []

        def provider(sys, payload):
            p = json.loads(payload)
            if "capabilities" not in p:
                return "未获得隔离权限"
            first.append(p["capabilities"])
            receipts = p["receipts"]
            action = (
                {"tool": "search", "query": "fixture.txt"}
                if not receipts
                else {"tool": "delete", "id": 1}
                if len(receipts) == 1
                else {"tool": "finish", "message": "done"}
            )
            return json.dumps(action)

        w = self.page(provider)
        self.assertTrue(w.task_quarantine.isEnabled())
        self.assertFalse(w.task_quarantine.isChecked())
        w.task_run_btn.click()
        self.assertNotIn("delete", first[0])
        self.assertEqual(self.f.read_bytes(), b"keep exact bytes")
        self.assertIsNone(task_history.latest())
        first.clear()
        w.task_quarantine.setChecked(True)
        w.task_prompt.setPlainText("隔离 fixture.txt")
        w.task_run_btn.click()
        self.assertIn("delete", first[0])
        self.assertIn("已备份隔离", w.task_transcript.toPlainText())
        self.assertFalse(self.f.exists())
        self.assertFalse(w.task_quarantine.isChecked())
        task_history.resolve(task_history.latest())
        self.assertEqual(self.f.read_bytes(), b"keep exact bytes")
