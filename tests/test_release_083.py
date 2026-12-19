import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
)

import archive
import catalog
import device_worker
import main
import task_agent
import task_history
from device_index import Device, DeviceIndex, _diagnose_error
from physical_ui import PhysicalPage
from workspace import Workspace


class Release083Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def test_history_dialog_unfinished_not_marked_accepted(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            store = base / "store"
            key = base / "key"
            with (
                patch.object(archive, "STORE", store),
                patch.object(task_agent, "SEAL", key),
                patch.object(Workspace, "load", return_value=None),
            ):
                hist = task_history.journal()
                older = hist / "1000000000000000000-older.intent"
                newer = hist / "2000000000000000000-newer.intent"
                src_dir = base / "src"
                src_dir.mkdir()
                task_agent.save(
                    older,
                    dict(
                        kind="rename",
                        old=str(src_dir / "a.md"),
                        new=str(src_dir / "b.md"),
                        before="11",
                        after="",
                    ),
                )
                task_agent.save(
                    newer,
                    dict(
                        kind="rename",
                        old=str(src_dir / "c.md"),
                        new=str(src_dir / "d.md"),
                        before="22",
                        after="",
                    ),
                )
                task_agent.save(newer.with_suffix(".done"), dict(after=""))
                task_agent.save(
                    newer.with_suffix(".accepted"), dict(record=newer.name, time=1.0)
                )
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)

                def inspect(dialog):
                    text = (
                        dialog.findChild(QTabWidget)
                        .widget(0)
                        .findChild(QPlainTextEdit)
                        .toPlainText()
                    )
                    self.assertIn("a.md", text)
                    self.assertIn("需核对", text)
                    self.assertNotIn("需核对 · rename\n" + str(src_dir / "c.md"), text)
                    return QDialog.Rejected

                with patch.object(QDialog, "exec", inspect):
                    win.history_dialog()

    def test_sync_after_partial_commit_on_failure(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            store = base / "store"
            proj = base / "proj"
            proj.mkdir()
            (proj / "a.md").write_text("hello", encoding="utf-8")
            with patch.object(archive, "STORE", store):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                cat = catalog.scan([str(proj)], [], lambda _: None)
                win.install(cat, True)
                self.assertEqual(win.storage.version, win.cat and win.storage.version)

                def sync_task(name, run, done, **kwargs):
                    done(run(lambda _: None))

                reloaded_versions = []

                def failing_after_commit(progress):
                    updated = win.storage.load()
                    updated.notes[str(proj)] = "partial commit"
                    win.storage.commit(updated)
                    reloaded_versions.append(win.storage.version)
                    raise RuntimeError("later step failed")

                initial_version = win.storage.version
                with patch.object(win, "task", side_effect=sync_task):
                    win.task_chat_job(
                        "测试",
                        failing_after_commit,
                        lambda _: None,
                        on_finish=lambda: (
                            win.install(win.storage.load(), False)
                            if win.storage.version != initial_version
                            else None
                        ),
                    )
                self.assertTrue(reloaded_versions)
                self.assertEqual(win.cat.notes.get(str(proj)), "partial commit")

    def test_incoming_review_clears_only_inspected_entries(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            proj = base / "proj"
            proj.mkdir()
            p1 = proj / "one.md"
            p2 = proj / "two.md"
            p1.write_text("one", encoding="utf-8")
            p2.write_text("two", encoding="utf-8")
            with patch.object(archive, "STORE", base / "store"):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                cat = catalog.Catalog(
                    roots=[str(proj)],
                    agents=[],
                    items=[
                        catalog.Entry(
                            path=str(p1),
                            n=3,
                            stamp=1,
                            kind="文档",
                            group=str(proj),
                            pending_review=True,
                        ),
                        catalog.Entry(
                            path=str(p2),
                            n=3,
                            stamp=1,
                            kind="文档",
                            group=str(proj),
                            pending_review=True,
                        ),
                    ],
                )
                win.install(cat, True)
                win.skill.setCurrentText("变更复核")
                fake_answer = (
                    "模型建议 · 变更复核\n结果 [1]\n\n"
                    "补读回执\n[1, 2]\n\n成功补读回执\n[1]\n\n"
                    f"候选索引\n[1] {p1}\n[2] {p2}"
                )
                with (
                    patch.object(
                        win,
                        "model_for",
                        return_value={"url": "http://127.0.0.1:1234/v1", "model": "m"},
                    ),
                    patch.object(main.mp, "adapter", return_value=lambda *_: ""),
                    patch.object(main.ai, "run", return_value=fake_answer),
                    patch.object(
                        win,
                        "task",
                        side_effect=lambda name, fn, done, **kw: done(
                            fn(lambda _: None)
                        ),
                    ),
                ):
                    win.ask()
                by_path = {e.path: e.pending_review for e in win.cat.items}
                self.assertFalse(by_path[str(p1)])
                self.assertTrue(by_path[str(p2)])

    def test_failed_file_read_is_not_successful_receipt(self):
        import assistant_flow as ai

        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            folder = Path(tmp)
            paths = [folder / "one.md", folder / "two.md"]
            for path in paths:
                path.write_text("test", encoding="utf-8")
            rows = [
                catalog.Entry(
                    path=str(path),
                    n=4,
                    stamp=1,
                    kind="文档",
                    group=str(folder),
                    pending_review=True,
                )
                for path in paths
            ]

            def infer(system, prompt):
                return '{"ids":[1,2]}' if "只输出 JSON 对象" in system else "已检查 [1]"

            with patch.object(ai, "read", side_effect=["evidence", OSError("fixture")]):
                answer = ai.run(
                    rows,
                    "变更复核",
                    "",
                    False,
                    "",
                    infer,
                    lambda _: None,
                    budget=catalog.Budget(rounds=2, files=2, batch=2),
                )
            self.assertIn("补读回执\n[1, 2]", answer)
            self.assertIn("成功补读回执\n[1]", answer)

    def test_incoming_review_preserves_pending_when_receipt_unparseable(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            proj = base / "proj"
            proj.mkdir()
            p1 = proj / "one.md"
            p1.write_text("one", encoding="utf-8")
            with patch.object(archive, "STORE", base / "store"):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                cat = catalog.Catalog(
                    roots=[str(proj)],
                    agents=[],
                    items=[
                        catalog.Entry(
                            path=str(p1),
                            n=3,
                            stamp=1,
                            kind="文档",
                            group=str(proj),
                            pending_review=True,
                        ),
                    ],
                )
                win.install(cat, True)
                win.skill.setCurrentText("变更复核")
                with (
                    patch.object(
                        win,
                        "model_for",
                        return_value={"url": "http://127.0.0.1:1234/v1", "model": "m"},
                    ),
                    patch.object(main.mp, "adapter", return_value=lambda *_: ""),
                    patch.object(main.ai, "run", return_value="no receipt marker"),
                    patch.object(
                        win,
                        "task",
                        side_effect=lambda name, fn, done, **kw: done(
                            fn(lambda _: None)
                        ),
                    ),
                ):
                    win.ask()
                self.assertTrue(win.cat.items[0].pending_review)

    def test_device_cache_diagnosis_and_large_file_duplicate_priority(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            a = base / "a"
            b = base / "b"
            a.mkdir()
            b.mkdir()
            platform = "windows" if os.name == "nt" else "linux"
            devices = [
                Device("A", platform, str(a)),
                Device("B", platform, str(b), "remote"),
            ]
            now = [1700000000]
            idx = DeviceIndex(base / "dev.sqlite", now=lambda: now[0])
            (a / "small.bin").write_bytes(b"x" * 4)
            (b / "small.bin").write_bytes(b"x" * 4)
            (a / "big.bin").write_bytes(b"y" * 1024)
            (b / "big.bin").write_bytes(b"y" * 1024)

            def fake(d, mode, records=()):
                return device_worker.handle(
                    {"os": d.os, "root": d.root, "mode": mode, "records": records}
                )

            idx.refresh(devices, lambda _: None, fake)
            with patch.object(idx, "connect", wraps=idx.connect) as conn:
                first = idx.snapshots(devices)
                second = idx.snapshots(devices)
                self.assertEqual(len(first), 2)
                self.assertEqual(len(second), 2)
                self.assertEqual(conn.call_count, 1)
            now[0] += 86401
            self.assertEqual(idx.snapshots(devices)[0][1], "索引较旧")

            seen_order = []

            def tracking(d, mode, records=()):
                if mode == "sample":
                    seen_order.extend([r[0] for r in records])
                return fake(d, mode, records)

            groups, failed, _ = idx.duplicates(devices, "", lambda _: None, tracking)
            self.assertEqual(failed, [])
            self.assertGreaterEqual(len(groups), 2)
            self.assertEqual(seen_order[0], "big.bin")

            err = subprocess.CalledProcessError(
                255, "ssh", stderr=b"Host key verification failed. secret=sk-123456"
            )
            diagnosed = _diagnose_error(err)
            self.assertNotIn("sk-123456", diagnosed)
            self.assertNotIn("secret", diagnosed)
            self.assertIn("SSH", diagnosed)

    def test_simple_mode_hides_physical_chips_and_keeps_scope_combo_safe(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            db = base / "physical.sqlite"
            page = PhysicalPage(db)
            self.addCleanup(page.close)
            self.assertFalse(db.exists())
            self.assertEqual(page.scope_combo.count(), 1)
            page.set_simple_mode(True)
            self.assertTrue(page.totals_bar.isHidden())
            self.assertTrue(page.count.isHidden())
            page.set_simple_mode(False)
            self.assertFalse(page.totals_bar.isHidden())
            self.assertFalse(page.count.isHidden())

    def test_link_stays_in_project_and_preserves_other_recommendations(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            p1 = base / "p1"
            p2 = base / "p2"
            p3 = base / "p3"
            for folder in (p1, p2, p3):
                folder.mkdir()
                (folder / "a.md").write_text("x", encoding="utf-8")
            with patch.object(archive, "STORE", base / "store"):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                (p1 / "keep.md").write_text("keep", encoding="utf-8")
                cat = catalog.Catalog(
                    roots=[str(base)],
                    agents=[],
                    items=[
                        catalog.Entry(
                            path=str(file),
                            n=file.stat().st_size,
                            stamp=1,
                            kind="文档",
                            group=str(folder),
                        )
                        for folder in (p1, p2, p3)
                        for file in folder.glob("*.md")
                    ],
                )
                win.install(cat, True)
                win.select(win.node_by_key[str(p1)])
                win.recommendations[str(p1)] = ("", "r1")
                win.recommendations[str(p3)] = ("", "r3")
                win.grid.selectRow(0)
                with patch.object(
                    main.QInputDialog, "getItem", return_value=(str(p2), True)
                ):
                    win.link()
                self.assertEqual(win.g, str(p1))
                self.assertNotIn(str(p1), win.recommendations)
                self.assertIn(str(p3), win.recommendations)

    def test_install_show_home_skips_project_selection(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            proj = base / "proj"
            proj.mkdir()
            (proj / "a.md").write_text("x", encoding="utf-8")
            with patch.object(archive, "STORE", base / "store"):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                cat = catalog.scan([str(proj)], [], lambda _: None)
                win.install(cat, False, show_home=True)
                self.assertEqual(win.stack.currentIndex(), 0)
                self.assertEqual(win.g, str(proj))
                win.show_task_chat()
                self.assertEqual(win.task_project.currentData(), str(proj))

    def test_settings_dialog_and_folder_label_fixes(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            with (
                patch.object(archive, "STORE", base / "store"),
                patch.object(Workspace, "load", return_value=None),
            ):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                cat = catalog.Catalog(roots=[], agents=[], items=[])
                win.install(cat, True)

                def check_settings(dialog):
                    texts = {b.text() for b in dialog.findChildren(QPushButton)}
                    self.assertNotIn("重置布局", texts)
                    self.assertIn("恢复默认", texts)
                    return QDialog.Rejected

                with patch.object(QDialog, "exec", check_settings):
                    win.settings()

                with patch.object(
                    main.QInputDialog, "getText", return_value=("测试专题", True)
                ):
                    win.folder()
                self.assertNotIn("内存中新建专题", win.status.text())
                self.assertIn("自动保存", win.status.text())

    def test_device_load_more_pagination(self):
        with TemporaryDirectory(dir=catalog.APP.parent) as tmp:
            base = Path(tmp)
            proj = base / "proj"
            proj.mkdir()
            for i in range(305):
                (proj / f"f{i:03d}.txt").write_text("x", encoding="utf-8")
            platform = "windows" if os.name == "nt" else "linux"
            devices = [Device("Local", platform, str(proj))]
            idx = DeviceIndex(base / "dev.sqlite")
            idx.refresh(
                devices,
                lambda _: None,
                lambda d, mode, records=(): device_worker.handle(
                    {"os": d.os, "root": d.root, "mode": mode, "records": records}
                ),
            )
            with patch.object(Workspace, "load", return_value=None):
                win = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
                self.addCleanup(win.close)
                win.device_index = idx
                win.configured_devices = lambda: devices
                win.show_devices()
                self.assertEqual(win.device_table.rowCount(), 300)
                self.assertFalse(win.device_more.isHidden())
                win.load_more_devices()
                self.assertEqual(win.device_table.rowCount(), 305)
                self.assertTrue(win.device_more.isHidden())


if __name__ == "__main__":
    unittest.main()
