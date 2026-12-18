import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from PySide6.QtCore import QSettings

import catalog
import main
from physical import MoveHold
from task_chat import execute, restore
from workspace import Workspace


def fake(status="ready"):
    def invoke(system, user):
        ids = {r["name"]: r["id"] for r in json.loads(user)["candidates"]}
        return json.dumps(
            dict(
                status=status,
                message="已找到版本",
                items=[
                    dict(id=ids["old-v1"], action="zip", reason="包含文档"),
                    dict(id=ids["prototype"], action="quarantine", reason="仅原型笔记"),
                ]
                if status == "ready"
                else [],
            )
        )

    return invoke


@unittest.skipUnless(os.name == "nt", "Windows local tasks")
class TaskChatTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.source = self.base / "fixture"
        self.dest = self.base / "destination"
        self.dest.mkdir()
        for sub in ["old-v1", "prototype", "latest", "legacy-with-dependency"]:
            p = self.source / sub
            p.mkdir(parents=True)
            (p / "note.txt").write_bytes(sub.encode())
        (self.source / "legacy-with-dependency" / ".venv").mkdir()
        (self.source / "references-2024.pdf").write_bytes(b"lookalike")

    def run_fixture(self):
        return execute(self.source, self.dest, "归集旧版本，简单的隔离", True, fake())

    def test_archive_restore_conflicts_and_hash(self):
        r = self.run_fixture()
        batch = Path(r["batch"])
        record = batch / "任务记录.json"
        old = batch / "quarantine" / "prototype" / "note.txt"
        self.assertEqual(r["archived"], ["old-v1"])
        self.assertEqual(r["moved"], ["prototype"])
        self.assertGreaterEqual(r["skipped"], 1)
        self.assertFalse((self.source / "prototype").exists())
        with ZipFile(batch / "旧版本.zip") as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(z.namelist(), ["old-v1/", "old-v1/note.txt"])
            self.assertEqual(z.read("old-v1/note.txt"), b"old-v1")
        self.assertTrue((self.source / "old-v1" / "note.txt").exists())
        self.assertTrue((self.source / "latest" / "note.txt").exists())
        (self.source / "prototype").mkdir()
        self.assertEqual(restore(self.source, record)["held"], ["prototype"])
        (self.source / "prototype").rmdir()
        st = old.stat()
        old.write_bytes(b"prototype".upper())
        os.utime(old, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(restore(self.source, record)["held"], ["prototype"])
        self.assertTrue(old.exists())
        old.write_bytes(b"prototype")
        os.utime(old, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(restore(self.source, record)["restored"], ["prototype"])
        self.assertEqual(restore(self.source, record)["unchanged"], ["prototype"])

    def test_no_changes_on_clarification_or_failure(self):
        self.assertEqual(
            execute(self.source, self.dest, "归集？", True, fake("ask")),
            {"message": "已找到版本"},
        )
        with self.assertRaises(MoveHold):
            execute(self.source, self.dest, "归集", False, fake())
        with self.assertRaises(MoveHold):
            execute(self.source, self.source / "prototype", "归集", True, fake())
        self.assertEqual(list(self.dest.iterdir()), [])
        with patch("task_chat.zip_files", side_effect=MoveHold("离线模拟校验失败")):
            with self.assertRaises(MoveHold):
                self.run_fixture()
        self.assertFalse(list(self.dest.rglob("旧版本.zip")))
        self.assertTrue((self.source / "prototype" / "note.txt").is_file())

    def test_window_actual_page(self):
        _qt = main.QApplication.instance() or main.app()
        key = str(self.source)
        cat = catalog.Catalog(
            roots=[],
            agents=[],
            items=[
                catalog.Entry(
                    path=str(self.source / "old-v1" / "note.txt"),
                    n=3,
                    stamp=1,
                    group=key,
                    kind="文档",
                )
            ],
        )
        with patch.object(Workspace, "load", return_value=cat):
            w = main.Window(
                QSettings(str(self.base / "fixture.ini"), QSettings.IniFormat)
            )
        self.addCleanup(w.close)
        w.show()
        w.show_task_chat()
        self.assertEqual(w.task_project.currentData(), key)
        self.assertFalse(w.task_allow.isChecked())
        w.task_mode.setCurrentIndex(1)
        w.task_destination.setText(str(self.dest))
        w.task_allow.setChecked(True)
        w.task_prompt.setText("归集较旧版本")

        def synchronous(name, run, done, **kwargs):
            done(run(lambda _: None))

        with (
            patch.object(main.ai, "adapter", return_value=fake()),
            patch.object(w, "task", side_effect=synchronous),
        ):
            w.run_task_chat()
        _qt.processEvents()
        self.assertIn("已校验 ZIP", w.task_transcript.toPlainText())
        self.assertIn("已隔离", w.task_transcript.toPlainText())
