import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PySide6.QtCore import QPointF, QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

import archive
import catalog
from hierarchy import descendants, forest
from main import APP, QApplication, Window, app
from workspace import Workspace


class LayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or app()

    def test_first_launch_has_no_selected_sources(self):
        with (
            TemporaryDirectory() as tmp,
            patch.object(Workspace, "load", return_value=None),
        ):
            w = Window(QSettings(tmp + "/layout.ini", QSettings.IniFormat))
            try:
                self.assertEqual(w.roots.count(), len(w.sources))
                self.assertTrue(
                    all(row.checkState() == Qt.Unchecked for row in w.sources.values())
                )
            finally:
                w.close()

    def test_simple_mode_hides_numbers_not_actions_and_persists(self):
        with (
            TemporaryDirectory(dir=APP) as tmp,
            patch.object(archive, "STORE", Path(tmp) / "archives"),
            patch.object(Workspace, "load", return_value=None),
        ):
            prefs = QSettings(tmp + "/layout.ini", QSettings.IniFormat)
            w = Window(prefs)
            self.assertFalse(w.simple.isChecked())
            self.assertFalse(w.grid.isColumnHidden(2))
            w.simple.setChecked(True)
            self.assertTrue(w.stats.isHidden())
            self.assertTrue(w.projects.isColumnHidden(1))
            self.assertTrue(w.grid.isColumnHidden(2))
            self.assertTrue(w.grid.isColumnHidden(3))
            self.assertFalse(w.grid.isColumnHidden(0))
            self.assertFalse(w.grid.isColumnHidden(1))
            self.assertFalse(w.actions.isHidden())
            self.assertFalse(w.selection.isHidden())
            w.reset_layout()
            self.assertTrue(w.grid.isColumnHidden(2))
            w.close()
            w = Window(QSettings(tmp + "/layout.ini", QSettings.IniFormat))
            self.assertTrue(w.simple.isChecked())
            w.simple.setChecked(False)
            self.assertFalse(w.stats.isHidden())
            self.assertFalse(w.projects.isColumnHidden(1))
            self.assertFalse(w.grid.isColumnHidden(2))
            self.assertFalse(w.grid.isColumnHidden(3))
            w.close()

    def test_split_and_switch(self):
        with (
            TemporaryDirectory(dir=APP) as tmp,
            patch.object(archive, "STORE", Path(tmp) / "archives"),
            patch.object(catalog, "APP", Path(tmp) / "other"),
        ):
            root = Path(tmp) / "main"
            sub = root / "tools" / "demo"
            sub.mkdir(parents=True)
            (root / "root.md").write_text("main")
            (sub / "a.md").write_text("demo")
            prefs = QSettings(tmp + "/layout.ini", QSettings.IniFormat)
            w = Window(prefs)
            w.install(catalog.scan([str(root)], [], lambda _: None), True)
            self.assertEqual(w.tabs.currentIndex(), 1)
            w.tabs.setCurrentIndex(3)
            w.set_parent(str(sub), "")
            self.assertEqual(w.tabs.currentIndex(), 3)
            self.assertEqual([e.p.name for e in w.items], ["a.md"])
            for idx in range(4):
                w.tabs.setCurrentIndex(idx)
                w.select(w.node_by_key[str(root)])
                self.assertEqual(w.tabs.currentIndex(), idx)
                self.assertEqual([e.p.name for e in w.items], ["root.md"])
                w.select(w.node_by_key[str(sub)])
                self.assertEqual(w.tabs.currentIndex(), idx)
            w.close()
            old = Workspace().load()
            (sub / "a.md").unlink()
            empty = catalog.scan(old.roots, [], lambda _: None, old)
            self.assertIn(str(sub), empty.parents)
            (sub / "new.md").write_text("new")
            nest = sub / "nested"
            nest.mkdir()
            (nest / "data.md").write_text("nested")
            updated = catalog.scan(old.roots, [], lambda _: None, empty)
            self.assertEqual(
                {e.p.name for e in updated.groups()[str(sub)]}, {"new.md", "data.md"}
            )
            self.assertEqual(
                descendants(forest(updated.groups(), updated.parents), str(root)),
                [str(root)],
            )
            w = Window(prefs)
            w.install(updated, True)
            w.set_parent(str(sub), None)
            self.assertEqual(set(w.groups), {str(root)})
            self.assertEqual(len(w.items), 3)
            self.assertNotIn(str(sub), Workspace().load().parents)
            w.close()

    def test_drag_confirm_and_cancel(self):
        with (
            TemporaryDirectory(dir=APP) as tmp,
            patch.object(archive, "STORE", Path(tmp) / "archives"),
        ):
            root = str(Path(tmp) / "root")
            child = str(Path(root) / "child")
            other = str(Path(tmp) / "other")
            cat = catalog.Catalog(
                roots=[],
                agents=[],
                items=[
                    catalog.Entry(
                        path=str(Path(k) / "a.md"), n=12, stamp=1, group=k, kind="文档"
                    )
                    for k in [root, child, other]
                ],
            )
            w = Window(QSettings(tmp + "/prefs.ini", QSettings.IniFormat))
            w.setAttribute(Qt.WA_DontShowOnScreen)
            w.show()
            w.install(cat, True)
            tree = w.projects
            tree.setAnimated(False)
            self.qt.processEvents()

            def drop(source, dest, confirm=False):
                tree.setCurrentItem(w.node_by_key[source])

                def run(*args):
                    event = Mock()
                    event.source.return_value = tree
                    if dest:
                        rect = tree.visualItemRect(w.node_by_key[dest])
                        event.position.return_value = QPointF(rect.center())
                        tree.dropEvent(event)
                    else:
                        w.top_drop.dropEvent(event)
                    return Qt.MoveAction

                def choose(box):
                    self.assertEqual(box.defaultButton().text(), "取消")
                    self.assertEqual(box.escapeButton(), box.defaultButton())
                    QTimer.singleShot(
                        0,
                        next(
                            b
                            for b in box.buttons()
                            if b.text() == ("确认调整" if confirm else "取消")
                        ).click,
                    )
                    return original(box)

                original = QMessageBox.exec
                with (
                    patch("main.QDrag") as drag,
                    patch.object(QMessageBox, "exec", choose),
                ):
                    drag.return_value.exec.side_effect = run
                    tree.startDrag(Qt.MoveAction)

            drop(root, child, True)
            drop(root, root, True)
            drop(child, other)
            self.assertEqual(Workspace().load().parents, {})
            self.assertEqual(w.parents[child], root)
            drop(child, other, True)
            self.assertEqual(Workspace().load().parents[child], other)
            drop(child, "", True)
            self.assertEqual(Workspace().load().parents[child], "")
            w.close()

    def test_custom_sources(self):
        with (
            TemporaryDirectory(dir=APP) as tmp,
            patch.object(archive, "STORE", Path(tmp) / "archives"),
            patch.object(catalog, "APP", Path(tmp) / "other"),
        ):
            root = Path(tmp) / "base"
            tools = root / "tools"
            proj = tools / "project"
            proj.mkdir(parents=True)
            (proj / "note.md").write_text("note")
            logs = root / "logs"
            logs.mkdir()
            (logs / "chat.jsonl").write_text("{}")
            (logs / "private.md").write_text("hidden")
            prefs = QSettings(tmp + "/prefs.ini", QSettings.IniFormat)
            w = Window(prefs)
            w.roots.clear()
            w.add_tool_rows([])
            w.set_root(str(root))
            for folder, role in [(tools, "工具工作区"), (logs, "会话记录")]:
                with (
                    patch(
                        "main.QInputDialog.getItem",
                        return_value=("特殊目录 · " + role, True),
                    ),
                    patch(
                        "main.QFileDialog.getExistingDirectory",
                        return_value=str(folder),
                    ),
                ):
                    w.add_root()
            self.assertEqual(len(w.special_dirs), 2)

            def sync(name, run, done, **kwargs):
                done(run(lambda _: None))

            with patch.object(w, "task", side_effect=sync):
                w.start_scan()
            self.assertEqual(set(w.groups), {str(proj)})
            self.assertEqual(len(w.cat.items), 2)
            w.close()
            w = Window(prefs)
            self.assertEqual(w.sources[logs].checkState(), Qt.Checked)
            w.sources[tools].setCheckState(Qt.Unchecked)
            with (
                patch.object(w, "task", side_effect=sync),
                patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            ):
                w.start_scan()
            self.assertFalse(w.cat.project_files())
            self.assertEqual(w.sources[tools].checkState(), Qt.Unchecked)
            w.close()

    def test_saved_sizes(self):
        with TemporaryDirectory(dir=APP) as tmp:
            prefs = QSettings(tmp + "/layout.ini", QSettings.IniFormat)

            def open_window():
                w = Window(prefs)
                w.setAttribute(Qt.WA_DontShowOnScreen)
                w.resize(1230, 810)
                w.show()
                self.qt.processEvents()
                return w

            w = open_window()
            for name, pos in [
                ("sidebar", 345),
                ("workspace", 320),
                ("files", 260),
                ("assistant", 128),
            ]:
                if name in ("files", "assistant"):
                    w.stack.setCurrentIndex(1)
                    w.tabs.setCurrentIndex(1 if name == "files" else 3)
                    self.qt.processEvents()
                pane = w.panes[name]
                before = pane.sizes()
                pane.moveSplitter(pos, 1)
                self.assertNotEqual(before, pane.sizes())
                QTest.mouseDClick(pane.handle(1), Qt.LeftButton)
                self.assertAlmostEqual(before[0], pane.sizes()[0], delta=2)
                pane.moveSplitter(pos, 1)
            w.grid.setColumnWidth(0, 180)
            self.assertFalse(prefs.allKeys())
            w.save_layout()
            expected = {k: v.sizes()[0] for k, v in w.panes.items()}
            w.close()
            w = open_window()
            for name, idx in [
                ("sidebar", 0),
                ("workspace", 0),
                ("files", 1),
                ("assistant", 3),
            ]:
                if idx:
                    w.stack.setCurrentIndex(1)
                    w.tabs.setCurrentIndex(idx)
                    self.qt.processEvents()
                self.assertAlmostEqual(
                    expected[name], w.panes[name].sizes()[0], delta=2, msg=name
                )
            self.assertEqual(w.grid.columnWidth(0), 180)
            self.assertGreater(w.focus.width(), 60)
            w.display.setCurrentIndex(1)
            self.assertTrue(w.grid.isHidden())
            w.reset_layout()
            self.assertFalse(w.grid.isHidden())
            self.assertEqual(w.grid.columnWidth(0), 225)
            w.close()
