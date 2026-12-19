"""0.8.9 Qt selection, one approval, and actual recycle effects on synthetic paths."""

import os
import time
import unittest
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QDialog, QMessageBox, QPushButton

import main
import recycle_approval
import recycle_batch
import review_ui
from tests.test_089_recycle_approval import ApprovalTests as Fixture


@unittest.skipUnless(os.name == "nt", "Windows recycle")
class PendingReviewTests(Fixture):
    def window(self):
        w = main.Window(
            QSettings(str(self.base / "approval-ui.ini"), QSettings.IniFormat)
        )
        self.addCleanup(w.close)
        w.show()
        return w

    def wait_check(self, d):
        end = time.monotonic() + 25
        while d._check is not None and time.monotonic() < end:
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertIsNone(d._check)

    def test_hub089_empty_and_compact_no_old_footer(self):
        w = self.window()
        d = review_ui.ReviewDialog(w, "回收站")
        self.addCleanup(d.close)
        d.show()
        self.assertEqual(review_ui.lookup(d.state), "待批准")
        self.assertIn("没有待批准的回收方案", d.summary.text())
        self.assertFalse(d.approve_button.isEnabled())
        self.assertFalse(d.pager.isVisible())
        buttons = {x.text() for x in d.findChildren(QPushButton)}
        self.assertFalse(
            buttons & {"原层级审核…", "原变更账本…", "还原旧任务清单…", "跨设备页…"}
        )
        self.assertNotIn("原层级审核", " ".join(buttons))
        self.assertFalse(self.vault.exists())
        self.assertFalse((self.store / "recycle-pending").exists())

    def test_hub089_two_plans_one_confirmation_and_real_rollback(self):
        a, b, other = self.stages()
        w = self.window()
        seen = []

        def confirm(message):
            seen.append(message.text())
            self.assertIn("2 份方案", message.text())
            self.assertIn("2 个目录", message.text())
            self.assertIn(str(self.older), message.detailedText())
            self.assertIn(str(other), message.detailedText())
            self.assertFalse(self.vault.exists())
            self.assertTrue(self.older.exists())
            self.assertTrue(other.exists())
            return QMessageBox.Yes

        def drive(d):
            self.assertEqual(d.table.rowCount(), 2)
            d.table.selectAll()
            self.assertEqual(len(d.selected_records()), 2)
            self.assertTrue(d.approve_button.isEnabled())
            d.approve_button.click()
            self.wait_check(d)
            self.assertEqual(d.target[0], "approve")
            self.assertEqual(set(d.target[1]), {a["batch"], b["batch"]})
            return QDialog.Accepted

        with (
            patch.object(QMessageBox, "exec", confirm),
            patch.object(review_ui.ReviewDialog, "exec", drive),
            patch.object(
                w,
                "task",
                side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
            ),
        ):
            w.pending_btn.click()
        self.assertEqual(len(seen), 1)
        self.assertFalse(self.older.exists())
        self.assertFalse(other.exists())
        self.assertIn("批量批准结果", w.task_transcript.toPlainText())
        for p in (a, b):
            self.assertTrue(
                any(t == "restored" for t, _ in recycle_batch.restore(p["batch"]))
            )
        self.assertTrue(self.older.exists())
        self.assertTrue(other.exists())

    def test_hub089_mixed_selection_rejected_and_no_keeps_pending(self):
        p = self.planned()
        recycle_approval.stage(p)
        w = self.window()
        # A plain directory no longer creates a second record. Give this test
        # an actual conflicting proposal to exercise mixed selection.
        w.recommendations[str(self.older)] = ("", "另作顶层项目")
        d = review_ui.ReviewDialog(w)
        self.addCleanup(d.close)
        self.assertEqual(d.table.rowCount(), 1)
        self.assertIn("待批准", d.table.item(0, 0).text())
        self.assertEqual(
            d.table.item(0, 0).background().color().name(),
            review_ui.PALETTE["suggested"][2].lower(),
        )
        with patch.object(QMessageBox, "exec", return_value=QMessageBox.No) as asked:
            d.approve_button.click()
            self.wait_check(d)
        self.assertEqual(asked.call_count, 1)
        self.assertIsNone(d.target)
        self.assertTrue(self.older.exists())
        self.assertFalse(self.vault.exists())
        self.assertEqual(recycle_approval.entries()[0]["state"], "待批准")

        d.state.setCurrentIndex(d.state.findData(""))
        self.assertGreater(d.table.rowCount(), 1)
        d.table.selectAll()
        self.assertGreater(len(d.selected_records()), 1)
        self.assertFalse(d.approve_button.isEnabled())
        d.search.setText("tool-v1")
        self.assertTrue(any(r.can_approve for r in d.matches))


def load_tests(loader, standard_tests, pattern):
    return unittest.TestSuite(
        PendingReviewTests(n)
        for n in loader.getTestCaseNames(PendingReviewTests)
        if n.startswith("test_hub089_")
    )
