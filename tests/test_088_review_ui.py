"""0.8.8 Qt review hub: actual sidebar/task entries and exact native routes."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QDialog, QPushButton, QTabWidget

import archive
import batch_ui
import catalog
import main
from physical import MoveStore
import recycle_ui
import review_data
from review_data import ReviewRecord
import review_ui
import task_agent
from workspace import Workspace


def card(category, project, title, state, route, ref="", scope="", reversible=False):
    return ReviewRecord(
        category,
        project,
        title,
        state,
        "2026-12-19 09:00:00",
        "E:\\source\\before.txt",
        "E:\\destination\\after.txt",
        "只核对本条；不覆盖。",
        route,
        ref,
        scope,
        reversible,
    )


class ReviewHubTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.store = self.base / "store"
        self.scope = self.base / "Source"
        self.child = self.scope / "Alternative"
        self.child.mkdir(parents=True)
        a = self.child / "test.txt"
        a.write_text("simple test")
        self.cat = catalog.Catalog(
            roots=[str(self.scope)],
            agents=[],
            items=[
                catalog.Entry(
                    path=str(a),
                    n=a.stat().st_size,
                    stamp=a.stat().st_mtime_ns,
                    kind="文档",
                    group=str(self.child),
                )
            ],
        )
        for m, k, v in (
            (archive, "STORE", self.store),
            (main, "STORE", self.store),
            (task_agent, "SEAL", self.store / "task-record.key"),
        ):
            match = patch.object(m, k, v)
            match.start()
            self.addCleanup(match.stop)
        ws = Workspace()
        ws.commit(self.cat)
        self.window = main.Window(
            QSettings(str(self.base / "test-ui.ini"), QSettings.IniFormat)
        )
        self.addCleanup(self.window.close)
        self.window.show()

    def sample(self):
        return [
            card(
                "项目层级",
                "Project A",
                "Alternative",
                "建议待确认",
                "hierarchy",
                str(self.child),
            ),
            card(
                "批量整理",
                "Project A",
                "Run archive",
                "已执行",
                "batch",
                "batch-" + "0" * 32,
                reversible=True,
            ),
            card(
                "回收站",
                "Project B",
                "Old copy",
                "冲突",
                "recycle",
                "recycle-" + "1" * 32,
            ),
            card(
                "索引记录",
                "Project B",
                "Pinned grouping",
                "已确认",
                "history",
                "logical:1",
            ),
            card("跨设备", "remote", "Cached group", "需核对", "device", "remote"),
            card(
                "任务文件",
                "Project C",
                "Document edit",
                "已回退",
                "history",
                "file:old.intent",
            ),
        ]

    def test_original_sidebar_and_task_controls_open_single_hub(self):
        w = self.window
        seen = []

        def examine(d):
            seen.append((type(d), d.windowTitle(), review_ui.lookup(d.category)))
            return QDialog.Rejected

        with patch.object(review_ui.ReviewDialog, "exec", examine):
            w.pending_btn.click()
            w.show_task_chat()
            w.task_mode.setCurrentIndex(recycle_ui.MODE)
            w.task_review_btn.click()
        self.assertEqual(
            seen,
            [
                (review_ui.ReviewDialog, "审核与回退", ""),
                (review_ui.ReviewDialog, "审核与回退", "回收站"),
            ],
        )
        self.assertFalse((self.store / "physical-history").exists())
        self.assertFalse((self.store / "batch-organize").exists())
        self.assertFalse((self.store / "recycle-bin").exists())

    def test_color_text_and_intersection_of_type_project_state_search(self):
        w = self.window
        with patch.object(review_data, "collect", return_value=(self.sample(), [])):
            d = review_ui.ReviewDialog(w)
        self.addCleanup(d.close)
        d.show()
        d.state.setCurrentIndex(d.state.findData(""))
        self.assertEqual(d.table.rowCount(), 6)
        for n, theme in enumerate(
            ("suggested", "done", "attention", "closed", "attention", "closed")
        ):
            cell = d.table.item(n, 0)
            self.assertEqual(
                cell.background().color().name(), review_ui.PALETTE[theme][2].lower()
            )
            self.assertIn(self.sample()[n].state, cell.text())
            self.assertEqual(cell.data(Qt.AccessibleTextRole), self.sample()[n].state)
        for combo, key in (
            (d.category, "批量整理"),
            (d.project, "Project A"),
            (d.state, "已执行"),
        ):
            combo.setCurrentIndex(combo.findData(key))
        d.search.setText("source before.txt")
        self.assertEqual(d.table.rowCount(), 1)
        self.assertIn("before.txt", d.detail.toPlainText())
        self.assertIn("after.txt", d.detail.toPlainText())
        self.assertTrue(d.open_button.isEnabled())
        self.assertTrue(d.tools_button.isVisible())
        d.search.setText("never matches")
        self.assertEqual(d.table.rowCount(), 0)
        self.assertFalse(d.open_button.isEnabled())

    def test_large_history_renders_one_bounded_page(self):
        recs = [
            card("任务文件", "X", "Old row " + str(i), "已回退", "history")
            for i in range(78)
        ]
        with patch.object(
            review_data, "collect", return_value=(recs, ["仓库账本暂时不可读"])
        ):
            d = review_ui.ReviewDialog(self.window)
        self.addCleanup(d.close)
        d.state.setCurrentIndex(d.state.findData(""))
        self.assertEqual(d.table.rowCount(), 60)
        self.assertIn("仓库账本", d.summary.text())
        d.next.click()
        self.assertEqual(d.table.rowCount(), 18)
        d.back.click()
        self.assertEqual(d.table.rowCount(), 60)

    def test_routes_exact_batch_not_other_or_locked_entries(self):
        w = self.window
        r = self.sample()
        with (
            patch.object(batch_ui, "restore") as bulk,
            patch.object(recycle_ui, "restore") as trash,
        ):
            w.review_route("batch", r[1])
            bulk.assert_called_once_with(w, batch_id=r[1].ref)
            w.review_route("recycle", r[2])
            trash.assert_not_called()
            self.assertEqual(w.task_mode.currentIndex(), recycle_ui.MODE)
            w.snapshot = True
            w.review_route("batch", r[1])
            bulk.assert_called_once()
            w.snapshot = False
        with patch.object(w, "show_devices") as devices:
            w.review_route("device", r[4])
            devices.assert_called_once()
        with patch.object(w, "pending") as old:
            w.review_route("hierarchy", r[0])
            old.assert_called_once_with(focus=str(self.child))

    @unittest.skipUnless(os.name == "nt", "Windows file operation scope")
    def test_physical_navigation_highlights_original_row_without_execute(self):
        w = self.window
        f = self.scope / "a.txt"
        f.write_text("old")
        db = MoveStore(self.base / "physical.sqlite")
        db.enable(str(self.scope))
        ident = db.queue_move(str(self.scope), "Fixture", "Trial", "a.txt", "b.txt")
        w.physical.store = db
        r = card(
            "实体整理",
            "Fixture",
            "Move",
            "中断待同步",
            "physical",
            str(ident),
            str(self.scope),
        )
        w.review_route("physical", r)
        self.assertEqual(w.task_tabs.currentIndex(), 1)
        self.assertEqual(w.physical.selected()["id"], ident)
        self.assertTrue(f.is_file())
        self.assertFalse((self.scope / "b.txt").exists())

    def test_selected_older_logical_record_does_not_act_on_latest(self):
        cat = self.window.storage.load()
        cat.parents[str(self.child)] = ""
        self.window.storage.commit(cat)
        cat.parents[str(self.child)] = str(self.scope)
        self.window.storage.commit(cat)
        self.window.cat = cat

        def inspect(dialog):
            tabs = dialog.findChild(QTabWidget)
            self.assertEqual(tabs.currentIndex(), 1)
            buttons = [
                b
                for b in tabs.currentWidget().findChildren(QPushButton)
                if b.text() == "回退最近一步"
            ]
            self.assertEqual(len(buttons), 1)
            self.assertFalse(buttons[0].isEnabled())
            return QDialog.Rejected

        with patch.object(QDialog, "exec", inspect):
            self.window.history_dialog(focus="logical:1")
        self.assertEqual(Workspace().load().parents[str(self.child)], str(self.scope))

    def test_empty_sources_not_created_even_from_legacy_history_navigation(self):
        with patch.object(catalog, "APP", self.base):
            d = review_ui.ReviewDialog(self.window, "回收站")
            self.addCleanup(d.close)
            self.assertEqual(d.table.rowCount(), 0)
        with patch.object(QDialog, "exec", return_value=QDialog.Rejected):
            self.window.history_dialog()
        for p in (
            "physical-history",
            "batch-organize",
            "recycle-bin",
            "task-record.key",
        ):
            self.assertFalse((self.store / p).exists())
