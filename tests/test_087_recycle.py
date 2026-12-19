"""Project Atlas recycle engine: actual local Windows renames, time-separated process tests."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

import archive
import atlas_cli
import catalog
import main
import recycle_batch as recycle
import recycle_paths
import recycle_ui
import recycle_approval
import review_ui
import time
import task_agent
from workspace import Workspace


CHILD = r"""
import os,sys,json
from pathlib import Path
import archive,atlas_cli,atlas_org,catalog,recycle_batch as r,recycle_paths,task_agent
from workspace import Workspace
archive.STORE=Path(sys.argv[2]); task_agent.SEAL=archive.STORE/"task-record.key"
r.DEFAULT_VAULT=recycle_paths.DEFAULT_VAULT=Path(sys.argv[3])
phase=sys.argv[1]
obj=json.loads(sys.stdin.readline())
if phase=="rename":
    r.complete=lambda *a,**k: os._exit(71)
elif phase=="receipt":
    original=r.tx.sign
    def sign(path,result):
        if path.name.startswith("done-"): os._exit(72)
        return original(path,result)
    r.tx.sign=sign
elif phase=="reverse":
    r.complete=lambda *a,**k: os._exit(73)
if phase=="rescan":
    w=Workspace(); prior=w.load(); c=catalog.scan([obj],[],lambda _:None,old=prior)
    w.commit(c)
    print(json.dumps([e.path for e in c.items],ensure_ascii=False))
elif phase=="local":
    atlas_org.main(["local"])
elif phase=="reverse":
    r.restore(obj)
else:
    r.apply(obj)
"""


@unittest.skipUnless(os.name == "nt", "Windows physical recycle")
class RecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.disk = self.base / "DiskSubset"
        self.scope = self.disk / "Source"
        self.older = self.scope / "tool-v1"
        self.newer = self.scope / "tool-v2"
        self.store = self.base / "Index"
        self.vault = self.disk / "Atlas回收站"
        for p in (self.older, self.newer, self.store):
            p.mkdir(parents=True)
        items = []
        for directory, group, text in (
            (self.scope, self.scope, "Project home"),
            (self.older, self.older, "Old released file"),
            (self.newer, self.newer, "New released file"),
        ):
            p = directory / "README.md"
            p.write_text(text, encoding="utf8")
            st = p.stat()
            items.append(
                catalog.Entry(
                    path=str(p),
                    n=st.st_size,
                    stamp=st.st_mtime_ns,
                    kind="文档",
                    group=str(group),
                    brief=text,
                )
            )
        self.cat = catalog.Catalog(roots=[str(self.scope)], agents=[], items=items)
        self.prior = items[1].model_dump()
        for mod, attr, val in (
            (archive, "STORE", self.store),
            (main, "STORE", self.store),
            (task_agent, "SEAL", self.store / "task-record.key"),
            (recycle, "DEFAULT_VAULT", self.vault),
            (recycle_paths, "DEFAULT_VAULT", self.vault),
        ):
            p = patch.object(mod, attr, val)
            p.start()
            self.addCleanup(p.stop)
        ws = Workspace()
        ws.commit(self.cat)

    @staticmethod
    def model(system, prompt):
        r = json.loads(prompt)["candidates"][0]
        action = next(iter(r["actions"]))
        return json.dumps(
            dict(
                status="ready",
                message="one old release",
                items=[
                    dict(id=r["id"], action=action, reason="verified successor fixture")
                ],
            )
        )

    def planned(self):
        return recycle.plan(self.scope, self.scope, "仅回收确认的老版", self.model)

    def child(self, mode, payload, expected=0):
        r = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                CHILD,
                mode,
                str(self.store),
                str(self.vault),
            ],
            input=json.dumps(payload),
            capture_output=True,
            encoding="utf8",
            timeout=60,
        )
        self.assertEqual(r.returncode, expected, r.stderr + "\n" + r.stdout)
        return json.loads(r.stdout) if r.stdout else None

    def searched(self):
        return json.loads(atlas_cli.run("search", {"q": "tool-v1"}, Workspace().load()))

    def assert_stored(self, payload):
        self.assertFalse(self.older.exists())
        self.assertEqual(
            (Path(payload["items"][0]["target"]) / "README.md").read_text(),
            "Old released file",
        )
        self.assertEqual(self.searched()["total"], 0)

    def test_real_qt_move_restart_rescan_cli_project_map_and_restore(self):
        w = main.Window(QSettings(str(self.base / "test.ini"), QSettings.IniFormat))
        self.addCleanup(w.close)
        w.show()
        w.show_task_chat()
        w.task_mode.setCurrentIndex(recycle_ui.MODE)
        w.task_project.setCurrentIndex(w.task_project.findData(str(self.scope)))
        w.task_recycle_scope.setText(str(self.scope))
        w.task_prompt.setPlainText("回收已确认旧目录")
        with (
            patch.object(
                w,
                "task",
                side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
            ),
            patch.object(w, "confirm_model_send", return_value=True),
            patch.object(
                w,
                "model_for",
                return_value={"url": "http://localhost:1234/v1", "model": "test"},
            ),
            patch.object(recycle_ui.mp, "adapter", return_value=self.model),
        ):
            w.task_run_btn.click()
            self.assertTrue(w.task_recycle_apply.isEnabled())
            self.assertFalse(self.vault.exists())
            payload = recycle_approval.entries()[0]["plan"]

            def approve_at_hub(d):
                self.assertEqual(d.table.rowCount(), 1)
                d.approve_button.click()
                end = time.monotonic() + 15
                while d._check is not None and time.monotonic() < end:
                    self.qt.processEvents()
                    time.sleep(0.01)
                self.assertIsNotNone(d.target)
                return QDialog.Accepted

            with (
                patch.object(QMessageBox, "exec", return_value=QMessageBox.Yes),
                patch.object(review_ui.ReviewDialog, "exec", approve_at_hub),
            ):
                w.task_recycle_apply.click()
            self.assert_stored(payload)
        self.assertEqual(len(recycle.batches()), 1)
        records = self.child("rescan", str(self.disk))
        self.assertTrue(records)
        self.assertFalse(any(Path(x).is_relative_to(self.vault) for x in records))
        groups = self.child("local", {})["projects"]
        self.assertFalse(
            any(
                str(self.vault) in x["project"] or x["project"] == str(self.older)
                for x in groups
            )
        )
        self.assertEqual(self.searched()["total"], 0)
        self.assertTrue(
            any(a == "restored" for a, _ in recycle.restore(payload["batch"]))
        )
        reread = Workspace().load()
        actual = next(e for e in reread.items if e.path == self.prior["path"])
        self.assertEqual(actual.model_dump(), self.prior)
        self.assertEqual(self.searched()["total"], 1)
        self.assertFalse(Path(payload["items"][0]["target"]).exists())
        self.assertTrue(
            any(
                x["project"] == str(self.older)
                for x in self.child("local", {})["projects"]
            )
        )

    def test_real_process_crash_after_rename_repairs_only_index(self):
        p = self.planned()
        self.child("rename", p, 71)
        self.assertFalse(self.older.exists())
        self.assertEqual(self.searched()["total"], 1)
        self.assertTrue(any(s == "restored" for s, _ in recycle.recover()))
        self.assert_stored(p)
        self.assertEqual(recycle.recover(), [])
        self.assertTrue(recycle.apply(p)["replayed"])

    def test_real_process_crash_after_sqlite_commit_repairs_receipt(self):
        p = self.planned()
        self.child("receipt", p, 72)
        self.assert_stored(p)
        w = Workspace()
        version = w.peek()
        self.assertTrue(any(s == "restored" for s, _ in recycle.recover()))
        self.assertEqual(w.peek(), version)
        self.assertTrue(any(s == "restored" for s, _ in recycle.restore(p["batch"])))
        self.assertEqual(self.searched()["total"], 1)

    def test_reverse_crash_replays_exact_restore(self):
        p = self.planned()
        self.assertEqual(recycle.apply(p)["results"][0]["status"], "completed")
        self.child("reverse", p["batch"], 73)
        self.assertTrue(self.older.is_dir())
        self.assertEqual(self.searched()["total"], 0)
        self.assertTrue(any(s == "restored" for s, _ in recycle.recover()))
        self.assertEqual(self.searched()["total"], 1)
        self.assertTrue(any(s == "unchanged" for s, _ in recycle.restore(p["batch"])))

    def test_occupied_source_and_tampered_target_never_overwrite(self):
        p = self.planned()
        self.assertEqual(recycle.apply(p)["results"][0]["status"], "completed")
        self.older.mkdir()
        (self.older / "new-file.txt").write_text("Do not overwrite")
        self.assertTrue(any(s == "conflict" for s, _ in recycle.restore(p["batch"])))
        (self.older / "new-file.txt").unlink()
        self.older.rmdir()
        target = Path(p["items"][0]["target"]) / "README.md"
        target.write_text("External replacement")
        self.assertTrue(any(s == "conflict" for s, _ in recycle.restore(p["batch"])))
        self.assertEqual(target.read_text(), "External replacement")
        self.assertFalse(self.older.exists())

    def test_scope_pin_reference_and_cross_volume_fail_closed(self):
        ws = Workspace()
        cat = ws.load()
        cat.parents[str(self.older)] = str(self.scope)
        ws.commit(cat)
        self.assertEqual(self.planned()["items"], [])
        ws = Workspace()
        cat = ws.load()
        cat.parents = {}
        ws.commit(cat)
        (self.scope / "consumer.md").write_text(
            "Read tool-v1 for production", encoding="utf8"
        )
        p = self.planned()
        self.assertEqual(p["items"][0]["status"], "skipped")
        self.assertTrue(self.older.is_dir())
        self.assertFalse(self.vault.exists())
        volumes = recycle.safety.volume
        with patch.object(
            recycle.safety,
            "volume",
            side_effect=lambda path: (
                "synthetic-other-volume"
                if Path(path) == self.vault.parent
                else volumes(path)
            ),
        ):
            with self.assertRaises(recycle.MoveHold):
                self.planned()
