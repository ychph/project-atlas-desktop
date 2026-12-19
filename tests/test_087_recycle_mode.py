import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
import main
import recycle_ui


class RecycleModeTest(unittest.TestCase):
    def test_preview_is_single_use_and_stale_prompt_cannot_apply(self):
        calls = []

        def job(name, fn, show, on_finish=None):
            calls.append(name)
            show(fn(lambda _: None))

        item = dict(
            id=1,
            source=r"E:\work\older",
            target=r"E:\Atlas回收站\older",
            status="ready",
            detail="checked",
            reason="model",
        )

        def apply(plan, _):
            calls.append(plan["batch"])
            return {"batch": plan["batch"], "results": [dict(item, status="completed")]}

        backend = SimpleNamespace(
            DEFAULT_VAULT=r"E:\Atlas回收站",
            plan=lambda *_: dict(batch="test", message="preview", items=[item]),
            apply=apply,
        )
        _app = QApplication.instance() or main.app()
        with (
            TemporaryDirectory() as td,
            patch("main.Workspace.load", return_value=None),
            patch("recycle_ui.engine", return_value=backend),
            patch("recycle_ui.mp.adapter", return_value=lambda *_: {}),
        ):
            w = main.Window(
                QSettings(str(Path(td) / "layout.ini"), QSettings.IniFormat)
            )
            try:
                self.assertTrue(w.windowTitle().endswith("0.9.0"))
                w.task_chat_job = job
                w.model_for = lambda _: {
                    "url": "http://localhost:1234/v1",
                    "model": "test",
                }
                w.confirm_model_send = lambda *_: True
                w.task_project.addItem("example", "E:/work")
                w.task_project.setCurrentIndex(w.task_project.count() - 1)
                w.task_mode.setCurrentIndex(recycle_ui.MODE)
                self.assertTrue(w.task_target_row.isHidden())
                w.task_recycle_scope.setText("E:/work")
                w.task_prompt.setPlainText("check")
                staged = []
                with patch(
                    "recycle_approval.stage",
                    side_effect=lambda plan: staged.append(plan) or plan["batch"],
                ):
                    w.run_task_chat()
                    self.assertTrue(w.task_recycle_apply.isEnabled())
                    w.task_prompt.setPlainText("changed")
                    self.assertFalse(w.task_recycle_apply.isEnabled())
                    w.run_task_chat()
                self.assertEqual(
                    len(staged), 2
                )  # The proposal is persisted, not an authorization.
                with patch.object(w, "open_review") as open_review:
                    w.task_recycle_apply.click()
                    open_review.assert_called_once_with("回收站")
                self.assertEqual(calls, ["回收站预览", "回收站预览"])
                self.assertIn("待批准方案", w.task_transcript.toPlainText())
                w.task_mode.setCurrentIndex(2)
                self.assertTrue(w.task_recycle_options.isHidden())
                self.assertFalse(w.task_target_row.isHidden())
            finally:
                w.close()
