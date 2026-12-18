import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QLineEdit, QListWidget

import catalog
from main import Window, app
from physical_ui import PhysicalPage
from workspace import Workspace


def fixture_rows():
    def r(id, p, b, name, state, kind="move", parent=None, file_id=None):
        return dict(
            id=id,
            scope=r"C:\Synthetic\Review",
            project=p,
            batch=b,
            source="inbox/" + name,
            destination="sorted/" + name,
            file_id=file_id or str(id),
            evidence="[]",
            kind=kind,
            parent=parent,
            relates=None,
            status=state,
            created=time.time(),
            note="",
            proposed=None,
        )

    return [
        r(11, "论文实验", "整理初稿", "表格草稿.xlsx", "moved", file_id="11"),
        r(12, "论文实验", "整理初稿", "参考文献.md", "moved"),
        r(
            13,
            "论文实验",
            "归档结果",
            "表格草稿.xlsx",
            "moved",
            parent=11,
            file_id="11",
        ),
        r(14, "点云工具", "原型整理", "配置文件.json", "conflict"),
        r(15, "点云工具", "第一个检查点", "设计说明.md", "accepted"),
        r(16, "点云工具", "回退保全", "冲突备份.txt", "moved", kind="evacuate"),
    ]


class ReviewViewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._qt = QApplication.instance() or app()

    def test_physical_navigation_dependencies_empty_and_resize(self):
        with TemporaryDirectory() as tmp:
            page = PhysicalPage(Path(tmp) / "not-created.sqlite")
            page.resize(1000, 720)
            page.show()
            self._qt.processEvents()
            self.assertFalse(page.start_btn.isEnabled())
            self.assertTrue(page.tree_empty.isVisible())
            self.assertFalse(page.move_form.isVisible())
            self.assertFalse(page.detail.isVisible())
            with patch.object(page.store, "listing", return_value=(1, fixture_rows())):
                page.scope = "synthetic"
                page.reload(13)
                self.assertEqual(page.selected()["id"], 13)
                self.assertEqual(page.badge.text(), "已移动 · 可撤回")
                self.assertIn("#11", page.impact.text())
                self.assertNotIn("#12", page.impact.text())
                self.assertEqual(page.chips["pending"][1].text(), "3")
                self.assertEqual(page.chips["blockers"][1].text(), "1")
                self.assertEqual(page.chips["accepted"][1].text(), "1")
                self.assertEqual(page.chips["inbox"][1].text(), "1")
                self.assertIn("表格草稿", page.before[2].text())
                page.details_toggle.setChecked(True)
                self.assertTrue(page.detail.isVisible())
                self.assertIn("Synthetic", page.detail.toPlainText())
                page.find.setText("点云 配置")
                self.assertEqual(page.tree.topLevelItemCount(), 1)
                leaf = page.tree.topLevelItem(0).child(0).child(0)
                page.tree.setCurrentItem(leaf)
                self.assertEqual(page.selected()["id"], 14)
                self.assertIn("需你决定", page.badge.text())
                self.assertFalse(page.accept_btn.isEnabled())
                page.find.setText("无法匹配")
                self.assertTrue(page.tree_empty.isVisible())
                page.find.clear()
                page.filter.setCurrentIndex(1)
                self.assertEqual(page.tree.topLevelItemCount(), 1)
                page.resize(595, 880)
                self._qt.processEvents()
                self.assertEqual(page.split.orientation(), Qt.Vertical)
                self.assertLessEqual(page.minimumSizeHint().width(), 595)
            self.assertFalse(page.store.path.exists())
            page.close()

    def test_local_logical_pending_dialog_compare_without_writes(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(Workspace, "load", return_value=None),
        ):
            folder = Path(tmp)
            root = str(folder / "Research")
            child = str(folder / "Research" / "Drafts")
            w = Window(QSettings(str(folder / "layout.ini"), QSettings.IniFormat))
            cat = catalog.Catalog(
                roots=[],
                agents=[],
                items=[
                    catalog.Entry(
                        path=str(Path(g) / "test.md"),
                        n=9,
                        stamp=1,
                        group=g,
                        kind="文档",
                    )
                    for g in (root, child)
                ],
            )
            w.install(cat, False)
            w.recommendations[child] = ("", "请独立展示，便于查看")

            def inspect(dialog):
                q = dialog.findChild(QLineEdit)
                q.setText("Drafts")
                items = dialog.findChild(QListWidget)
                self.assertEqual(items.count(), 1)
                labels = {v.text() for v in dialog.findChildren(QLabel)}
                self.assertIn("当前上级", labels)
                self.assertIn("建议上级", labels)
                self.assertIn("Research", labels)
                self.assertIn("顶层 · 独立项目", labels)
                self.assertIn("这里只调整项目树的显示归属，不会移动磁盘文件。", labels)
                self.assertEqual(cat.parents, {})
                return QDialog.Rejected

            with patch.object(QDialog, "exec", inspect):
                w.pending()
            self.assertEqual(cat.parents, {})
            w.close()
