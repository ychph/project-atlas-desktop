"""Project Atlas 0.8.6 run outputs: real Qt file map with synthetic projects."""

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import archive
from catalog import Catalog, Entry
import main
from workspace import Workspace


class RunOutputView(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.atlas = self.root / "Atlas-0.8.6"
        self.project = self.root / "Demo"
        self.enterContext(
            patch.dict(os.environ, ATLAS_OUTPUT_PROJECT=str(self.project))
        )
        self.output = self.project / "output"
        self.other = self.root / "Other" / "Demo"
        self.store = self.atlas / "archives"
        self.store.mkdir(parents=True)
        records = []

        def add(project, name, kind="文档", brief=""):
            p = project / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"immutable content")
            st = p.stat()
            records.append(
                Entry(
                    path=str(p),
                    n=st.st_size,
                    stamp=st.st_mtime_ns,
                    kind=kind,
                    group=str(project),
                    brief=brief,
                )
            )

        add(self.project, "README.md", brief="introductory normal notes")
        add(self.project, "src/core.py", "代码与数据")
        add(self.project, "config/predict.toml", "代码与数据")
        add(self.project, "output-other/prefix-peer.txt")
        add(self.project, "output/report/rare-run.txt", brief="needle-in-brief")
        for n in range(166):
            add(self.project, f"output/stage/result-{n:03}.json", "代码与数据")
        add(self.other, "output/other-project-run.txt")
        self.entries = records
        self.cat = Catalog(
            roots=[str(self.root)],
            agents=[],
            parents={str(self.project): ""},
            items=records,
        )
        for module, symbol, value in [
            (main, "APP", self.atlas),
            (main, "STORE", self.store),
            (archive, "STORE", self.store),
        ]:
            h = patch.object(module, symbol, value)
            h.start()
            self.addCleanup(h.stop)
        writer = Workspace()
        writer.commit(self.cat)
        self.version = writer.version
        self.window = main.Window(
            QSettings(str(self.root / "layout.ini"), QSettings.IniFormat)
        )
        self.addCleanup(self.window.close)
        self.window.show()
        self.select(self.project)

    def select(self, project, tab=1):
        self.window.select(self.window.node_by_key[str(project)])
        self.window.tabs.setCurrentIndex(tab)
        self.qt.processEvents()

    def test_collapsed_first_preserves_prefix_sibling_and_normal_overview(self):
        w = self.window
        self.assertEqual(w.output_dir, self.output)
        self.assertFalse(w.output_open)
        self.assertTrue(w.output_strip.isVisible())
        self.assertIn("167 项", w.output_caption.text())
        self.assertEqual(w.grid.rowCount(), 4)
        self.assertEqual(w.grid.item(0, 0).text(), "README.md")
        self.assertIn("prefix-peer.txt", {e.p.name for e in w.rows})
        self.assertNotIn("output", {x[0] for x in w.map.nodes})
        self.assertIn("运行产物", w.over.toPlainText())
        self.assertNotIn("rare-run.txt", w.over.toPlainText())

    def test_relocated_atlas_still_folds_only_known_project(self):
        from run_output_view import partition

        # New Project Atlas versions can live in a separate OtherApps workspace.
        moved = self.root / "OtherApps" / "Atlas-0.9.0"
        chat = self.root / "Documents" / "Examples"
        project = chat / "Projects" / "Demo"
        other = chat / "Other" / "Demo"

        def row(path):
            return Entry(path=str(path), group=str(project), n=12, stamp=3, kind="文档")

        artifact = row(project / "output" / "run" / "test.md")
        sibling = row(project / "output-other" / "test.md")
        source = row(project / "src" / "test.md")
        foreign = row(other / "output" / "test.md")
        with patch.dict(os.environ, ATLAS_OUTPUT_PROJECT=str(project)):
            base, core, runs = partition(
                moved, str(project), [artifact, sibling, source, foreign]
            )
            self.assertEqual(base, project / "output")
            self.assertEqual(core, [sibling, source, foreign])
            self.assertEqual(runs, [artifact])
            self.assertEqual(
                partition(moved, str(other), [foreign]), (None, [foreign], [])
            )

    def test_search_while_collapsed_hits_filename_path_and_brief(self):
        w = self.window
        for search in ("rare-run", "output" + os.sep + "report", "needle-in-brief"):
            with self.subTest(search=search):
                w.search.setText(search)
                w.search.returnPressed.emit()
                self.assertFalse(w.output_open)
                self.assertEqual([e.p.name for e in w.rows], ["rare-run.txt"])
                self.assertIn("本次搜索命中 1 项", w.output_caption.text())
        w.search.clear()
        w.table()
        self.assertEqual(w.grid.rowCount(), 4)

    def test_user_reveal_and_return_uses_existing_page_limit(self):
        w = self.window
        w.tabs.setCurrentIndex(0)
        w.output_overview.click()
        self.assertEqual(w.tabs.currentIndex(), 1)
        self.assertTrue(w.output_open)
        self.assertEqual(w.map.stack[0][0], self.output)
        self.assertIn("运行产物", w.crumb.text())
        self.assertTrue(w.up.isEnabled())
        self.assertEqual(w.grid.rowCount(), 150)
        w.turn(1)
        self.assertEqual(w.grid.rowCount(), 17)
        self.assertTrue(all(e.p.is_relative_to(self.output) for e in w.rows))
        w.up.click()
        self.assertFalse(w.output_open)
        self.assertEqual(w.grid.rowCount(), 4)

    def test_switch_project_and_reopen_reset_without_reclassifying(self):
        w = self.window
        w.output_toggle.click()
        self.assertTrue(w.output_open)
        self.select(self.other)
        self.assertFalse(w.output_strip.isVisible())
        self.assertEqual([e.p.name for e in w.rows], ["other-project-run.txt"])
        self.select(self.project)
        self.assertFalse(w.output_open)
        self.assertEqual(w.grid.rowCount(), 4)
        live = Workspace()
        c = live.load()
        self.assertEqual(live.version, self.version)
        self.assertEqual(c.parents, self.cat.parents)
        self.assertEqual(
            {e.path: e.group for e in c.items}, {e.path: e.group for e in self.entries}
        )

    def test_mode_changes_never_move_or_write_files(self):
        w = self.window

        def snapshot():
            return {
                str(x.relative_to(self.root)): (
                    x.stat().st_mtime_ns,
                    hashlib.sha256(x.read_bytes()).digest(),
                )
                for p in (self.project, self.other)
                for x in p.rglob("*")
                if x.is_file()
            }

        before = snapshot()
        for display in range(3):
            w.display.setCurrentIndex(display)
            w.output_toggle.click()
            self.assertTrue(w.output_open)
            w.search.setText("rare-run")
            w.table()
            self.assertEqual(
                len(w.filtered), 1 if display != 1 else len(w.map.stack[0][1])
            )
            w.search.clear()
            w.output_toggle.click()
        self.assertEqual(snapshot(), before)
        self.assertEqual(Workspace().peek(), self.version)
