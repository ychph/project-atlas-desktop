"""0.8.4 main-window Task Chat experiments; deterministic provider, synthetic files only."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

import archive
import batch_organize as batch
import batch_ui
import catalog
import main
import task_agent
from workspace import Workspace


@unittest.skipUnless(os.name == "nt", "Windows fixed-volume checks")
class BatchChat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        self.context = ExitStack()
        self.addCleanup(self.context.close)
        self.base = Path(
            self.context.enter_context(TemporaryDirectory(dir=catalog.APP.parent))
        )
        self.scope = self.base / "Source"
        self.primary = self.scope / "Studio"
        self.old = self.primary / "tool-v1"
        self.successor = self.primary / "tool-v2"
        self.branch = self.primary / "Lab"
        self.experiment = self.scope / "Staging" / "experiments" / "exp-unique"
        self.vault = self.base / "ArchiveTarget"
        self.store = self.base / "Index"
        for p in (
            self.old,
            self.successor,
            self.branch,
            self.experiment,
            self.vault,
            self.store,
        ):
            p.mkdir(parents=True)
        for folder, value in (
            (self.primary, "main"),
            (self.old, "old verified code"),
            (self.successor, "current code"),
            (self.branch, "independent"),
        ):
            (folder / "README.md").write_text(value, encoding="utf8")
        self.make_bundle(self.experiment)
        self.context.enter_context(patch.object(archive, "STORE", self.store))
        self.context.enter_context(patch.object(main, "STORE", self.store))
        self.context.enter_context(
            patch.object(task_agent, "SEAL", self.store / "task-record.key")
        )
        self.context.enter_context(
            patch.object(batch, "manual_and_task_paths", return_value=())
        )
        self.catalog = catalog.Catalog(
            roots=[str(self.scope)],
            agents=[],
            items=[
                catalog.Entry(
                    path=str(self.primary / "README.md"),
                    n=5,
                    stamp=1,
                    group=str(self.primary),
                    kind="文档",
                ),
                catalog.Entry(
                    path=str(self.branch / "README.md"),
                    n=11,
                    stamp=1,
                    group=str(self.branch),
                    kind="文档",
                ),
            ],
        )
        Workspace().commit(self.catalog)

    def make_bundle(self, p):
        (p / "README.md").write_text(
            "Reproduce with config.json and the included data.", encoding="utf8"
        )
        (p / "config.json").write_text(
            '{"dataset":"data.csv","seed":4}', encoding="utf8"
        )
        (p / "data.csv").write_text("test,sample\n1,2\n", encoding="utf8")
        (p / "metrics.json").write_text('{"score": 0.72}', encoding="utf8")

    def model(self, system, raw):
        data = json.loads(raw)
        items = []
        for row in data["candidates"]:
            rel = row["path"]
            action = next(
                (
                    a
                    for suffix, a in (
                        ("tool-v1", "archive"),
                        ("exp-unique", "experiment"),
                        ("/Lab", "detach"),
                    )
                    if rel.endswith(suffix) and a in row["actions"]
                ),
                None,
            )
            if action is not None:
                items.append(dict(id=row["id"], action=action, reason="确定性测试"))
        return json.dumps(
            dict(status="ready", message="离线夹具", items=items), ensure_ascii=False
        )

    def page(self, bot=None, synchronous=True):
        w = main.Window(QSettings(str(self.base / "test.ini"), QSettings.IniFormat))
        self.addCleanup(w.close)
        if synchronous:
            self.context.enter_context(
                patch.object(
                    w,
                    "task",
                    side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
                )
            )
        self.context.enter_context(
            patch.object(w, "confirm_model_send", return_value=True)
        )
        self.context.enter_context(
            patch.object(
                w,
                "model_for",
                return_value={"url": "http://localhost:1234/v1", "model": "test"},
            )
        )
        self.context.enter_context(
            patch.object(batch_ui.mp, "adapter", return_value=bot or self.model)
        )
        w.show()
        w.show_task_chat()
        w.task_mode.setCurrentIndex(2)
        w.task_project.setCurrentIndex(w.task_project.findData(str(self.primary)))
        w.task_batch_scope.setText(str(self.scope))
        w.task_destination.setText(str(self.vault))
        w.task_batch_move.setChecked(True)
        w.task_prompt.setPlainText("统一归档，汇总不重复的实验，把独立子项目分开。")
        return w

    def wait(self, w):
        end = time.monotonic() + 20
        while w.job and time.monotonic() < end:
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertIsNone(w.job, "Qt worker did not complete")

    def doit(self, w):
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as ask:
            w.task_batch_apply.click()
        self.wait(w)
        self.assertEqual(ask.call_count, 1)  # no per-file confirmation
        self.assertFalse(w.task_batch_apply.isEnabled())

    def test_ui_all_three_real_apply_and_rollback(self):
        w = self.page(synchronous=False)
        w.task_run_btn.click()
        self.wait(w)
        self.assertTrue(w.task_batch_apply.isEnabled())
        self.assertFalse((self.store / "batch-organize").exists())
        self.assertEqual(list(self.vault.iterdir()), [])
        self.assertTrue(self.experiment.exists())
        self.assertNotIn(str(self.branch), Workspace().load().parents)
        self.doit(w)
        target = self.primary / "experiments" / self.experiment.name
        self.assertFalse(self.experiment.exists())
        self.assertEqual((target / "metrics.json").read_text(), '{"score": 0.72}')
        self.assertEqual(Workspace().load().parents[str(self.branch)], "")
        self.assertTrue((self.branch / "README.md").exists())
        archive_path = next(self.vault.glob("Atlas-*/已校验旧版本.zip"))
        with ZipFile(archive_path) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.read("Studio/tool-v1/README.md"), b"old verified code")
        self.assertTrue(self.old.exists())
        self.assertIn("已完成", w.task_transcript.toPlainText())
        self.assertIn("已成为索引顶层", w.task_transcript.toPlainText())
        self.assertIn("全目录已移动并校验", w.task_transcript.toPlainText())
        w.restore_task_chat = lambda: batch_ui.restore(w)

        def choose(_, __, ___, choices, *opts):
            return choices[0], True

        with (
            patch.object(batch_ui.QInputDialog, "getItem", side_effect=choose),
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ):
            w.restore_task_chat()
        self.wait(w)
        self.assertTrue(self.experiment.exists())
        self.assertFalse(target.exists())
        self.assertNotIn(str(self.branch), Workspace().load().parents)
        self.assertTrue(archive_path.exists())
        self.assertIn("已恢复", w.task_transcript.toPlainText())
        # Replaying a previous rollback does not touch another directory or new files.
        uid = batch.batches()[0][0]
        again = batch.rollback(uid)
        self.assertTrue(any(r[0] == "unchanged" for r in again))
        self.assertTrue(self.successor.exists())

    def test_changed_preview_is_partial_and_confirmed_baseline_is_protected(self):
        w = self.page()
        w.task_run_btn.click()
        (self.experiment / "metrics.json").write_text('{"score": 0.1}', encoding="utf8")
        self.doit(w)
        self.assertTrue(self.experiment.exists())
        self.assertIn("冲突", w.task_transcript.toPlainText())
        self.assertTrue(list(self.vault.glob("Atlas-*/已校验旧版本.zip")))
        ws = Workspace()
        cat = ws.load()
        hist = next(r for r in ws.history() if r[-1] == "pending")
        ws.resolve(cat, hist[0], True)
        r = batch.rollback(batch.batches()[0][0])
        self.assertTrue(any(t == "conflict" and "基线" in s for t, s in r))
        self.assertEqual(Workspace().load().parents[str(self.branch)], "")

    def test_rollback_refuses_occupied_origin_and_rechecks_content(self):
        w = self.page()
        w.task_run_btn.click()
        self.doit(w)
        uid = batch.batches()[0][0]
        target = self.primary / "experiments" / self.experiment.name
        self.experiment.mkdir()
        self.assertTrue(any(t == "conflict" for t, _ in batch.rollback(uid)))
        self.assertTrue(target.exists())
        self.assertTrue(self.experiment.exists())
        self.experiment.rename(self.base / "occupied-retained")
        original = (target / "metrics.json").read_bytes()
        old_stat = (target / "metrics.json").stat()
        (target / "metrics.json").write_bytes(b"X" * len(original))
        os.utime(
            target / "metrics.json", ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns)
        )
        self.assertTrue(any(t == "conflict" for t, _ in batch.rollback(uid)))
        self.assertTrue(target.exists())
        (target / "metrics.json").write_bytes(original)
        os.utime(
            target / "metrics.json", ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns)
        )
        self.assertTrue(any(t == "restored" for t, _ in batch.rollback(uid)))
        self.assertTrue(self.experiment.exists())

    def test_reject_model_paths_and_scope_change_revokes_preview(self):
        w = self.page(
            lambda *_: (
                '{"status":"ready","message":"x","items":[{"id":1,"action":"move","reason":"x","path":".."}]}'
            )
        )
        w.task_run_btn.click()
        self.assertFalse(w.task_batch_apply.isEnabled())
        self.assertEqual(list(self.vault.iterdir()), [])
        self.assertTrue(self.experiment.exists())
        with patch.object(batch_ui.mp, "adapter", return_value=self.model):
            w.task_run_btn.click()
            self.assertTrue(w.task_batch_apply.isEnabled())
        w.task_batch_move.setChecked(False)
        self.assertFalse(w.task_batch_apply.isEnabled())
        self.assertIsNone(w.batch_pending)
        w.task_batch_apply.click()
        self.assertEqual(list(self.vault.iterdir()), [])

    def test_duplicate_dependency_and_existing_pin_are_not_applied(self):
        duplicate = self.primary / "experiments" / "already-stored"
        duplicate.mkdir(parents=True)
        self.make_bundle(duplicate)
        ws = Workspace()
        cat = ws.load()
        cat.parents[str(self.branch)] = str(self.primary)
        ws.commit(cat)
        p = batch.plan(self.scope, self.primary, self.vault, "整理", True, self.model)
        self.assertFalse(any(r["action"] == "detach" for r in p["items"]))
        r = batch.apply(p)
        self.assertTrue(
            any(
                x["status"] == "conflict" and "相同" in x["detail"]
                for x in r["results"]
            )
        )
        self.assertTrue(self.experiment.exists())
        (self.experiment / "config.json").write_text(
            '{"dataset":"../shared.csv"}', encoding="utf8"
        )
        p = batch.plan(self.scope, self.primary, self.vault, "整理", True, self.model)
        exp = next(r for r in p["items"] if r["action"] == "experiment")
        self.assertEqual(exp["status"], "skipped")
        self.assertIn("外部", exp["detail"])

    def test_windows_file_in_use_preserves_experiment(self):
        w = self.page()
        w.task_run_btn.click()
        self.assertTrue(w.task_batch_apply.isEnabled())
        path = self.experiment / "metrics.json"
        code = "import sys; f=open(sys.argv[1], 'rb'); print('READY',flush=True); sys.stdin.read()"
        with subprocess.Popen(
            [sys.executable, "-B", "-c", code, str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as held:
            try:
                self.assertEqual(held.stdout.readline().strip(), b"READY")
                self.doit(w)
            finally:
                held.stdin.close()
                held.wait(timeout=10)
        self.assertTrue(path.is_file())
        self.assertIn("占用", w.task_transcript.toPlainText())
        self.assertTrue(list(self.vault.glob("Atlas-*/已校验旧版本.zip")))

    def test_operator_denies_batch_no_changes(self):
        w = self.page()
        w.task_run_btn.click()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.No):
            w.task_batch_apply.click()
        self.assertTrue(w.task_batch_apply.isEnabled())
        self.assertTrue(self.experiment.exists())
        self.assertEqual(list(self.vault.iterdir()), [])
        self.assertFalse((self.store / "batch-organize").exists())


if __name__ == "__main__":
    unittest.main()
