import unittest
from pathlib import Path
from unittest.mock import patch
from tests import test_087_recycle as fixtures
import recycle_batch as r
import recycle_approval as a
import recycle_transfer as transfer
from workspace import Workspace
import catalog


class NewFlow(unittest.TestCase):
    def setUp(self):
        fixtures.RecycleTests.setUp(self)
        for mod, attr, value in (
            (r.safety, "volume", lambda p: "fixture"),
            (r.safety, "not_in_use", lambda *args: None),
            (r.batch, "not_in_use", lambda *args: None),
        ):
            stub = patch.object(mod, attr, value)
            stub.start()
            self.addCleanup(stub.stop)

    def local(self):
        return r.plan(self.scope, self.scope, "local", None)

    def test_transfer_restore(self):
        plan = self.local()
        self.assertEqual(plan["items"][0]["status"], "ready", plan)
        uid = a.stage(plan)
        self.assertFalse(self.vault.exists())
        original = r.check_scopes

        def split(scope, main, vault, expect=None):
            s, m, v, ids = original(scope, main, vault)
            ids[3] = "source-disk"
            return s, m, v, ids

        with patch.object(r, "check_scopes", split):
            result = a.approve([uid])
            self.assertEqual(result[0]["status"], "已执行", result)
            self.assertFalse(self.older.exists())
            self.assertEqual(r.restore(uid)[0][0], "restored")
            self.assertEqual(
                (self.older / "README.md").read_text(), "Old released file"
            )
            self.assertEqual(len(Workspace().load().items), 3)

    def test_partial(self):
        w = Workspace()
        c = w.load()
        for name in ["Atlas-0.8.8", "Atlas-0.8.9"]:
            p = self.scope / name
            p.mkdir()
            f = p / "README.md"
            f.write_text(name)
            c.items.append(
                catalog.Entry(
                    path=str(f),
                    n=f.stat().st_size,
                    stamp=f.stat().st_mtime_ns,
                    kind="文档",
                    group=str(p),
                )
            )
        w.commit(c)
        plan = self.local()
        uid = a.stage(plan)
        self.assertEqual(len(plan["items"]), 2)
        row = next(x for x in plan["items"] if Path(x["source"]) == self.older)
        self.assertFalse(a.preflight({uid: [999]})["ok"])
        result = a.approve({uid: [row["id"]]})
        self.assertEqual(result[0]["status"], "已执行", result)
        self.assertTrue((self.scope / "Atlas-0.8.8").exists())
        self.assertFalse(self.older.exists())
        self.assertEqual(r.restore(uid)[0][0], "restored")

    def test_hold(self):
        (self.scope / "consumer.txt").write_text("tool-v1")
        uid = a.stage(self.local())
        self.assertEqual(a.entries()[0]["state"], "需核对")
        self.assertFalse(a.preflight([uid])["ok"])
        a.dismiss(uid)
        self.assertEqual(a.entries()[0]["state"], "已忽略")
        self.assertTrue(self.older.exists())

    def test_copy_error_preserves_original(self):
        snap = r.journal.inspect(self.older)
        manifest = transfer.portable(snap, r.old.hashes(self.older, snap))
        with patch.object(transfer.os, "fsync", side_effect=OSError("test")):
            with self.assertRaises(r.MoveHold):
                transfer.transfer(
                    self.older, self.vault, dict(portable=manifest), lambda: True
                )
        self.assertTrue((self.older / "README.md").exists())
        self.assertFalse(self.vault.exists())

    def test_agent_submission(self):
        import atlas_cleanup

        rows = atlas_cleanup.candidates(self.scope, self.scope)
        data = atlas_cleanup.propose(
            self.scope, self.scope, [dict(path=rows[0]["path"], reason="older")]
        )
        self.assertTrue(data["batch"])
        self.assertEqual(a.entries()[0]["state"], "待批准")
        self.assertTrue(self.older.exists())
        self.assertFalse(self.vault.exists())
        with self.assertRaises(ValueError):
            atlas_cleanup.propose(
                self.scope, self.scope, [dict(path="../outside", reason="invalid")]
            )

    def test_copy_origin(self):
        import shutil

        other = self.scope / "tool-v1 - 副本"
        shutil.copytree(self.older, other)
        self.assertEqual(
            r.safety.successor_for(other, r.journal.inspect(other)), self.older
        )
        (other / "README.md").write_text("independent work")
        with self.assertRaises(r.MoveHold):
            r.safety.successor_for(other, r.journal.inspect(other))

    def test_top_and_partial(self):
        tools = r.journal.Tools(self.scope, None, False)
        result = tools.run(dict(tool="search", query="tool", top=True))
        self.assertEqual(
            [row["path"] for row in result["items"]], ["tool-v1", "tool-v2"]
        )
        with patch.object(r.journal, "MAX_ENTRIES", 2):
            page = tools.search("")
            self.assertTrue(page["partial"])
            self.assertEqual(len(page["items"]), 2)

    def test_family_preview(self):
        import recycle_ui

        self.assertEqual(
            recycle_ui.cleanup_family(
                "帮我把Projects中所有老版本atlas项目删除,只保留最新版项目."
            ),
            "atlas",
        )
        self.assertIsNone(recycle_ui.cleanup_family("不要删除旧版atlas，只保留最新版"))
        plan = r.plan(
            self.scope, self.scope, "清理tool旧版，只保留最新版", None, family="tool"
        )
        self.assertEqual(plan["retained"], ["tool-v2"])
        self.assertEqual([row["source"] for row in plan["items"]], [str(self.older)])
        self.assertFalse(self.vault.exists())

    def test_navigation(self):
        import harness, json

        folder = self.older / "src"
        folder.mkdir()
        file = folder / "demo.md"
        file.write_text("sample")
        tools = r.journal.Tools(self.scope, None, False)
        root = tools.run(dict(tool="list_dir", id=0))
        item = next(row for row in root["items"] if row["path"] == self.older.name)
        uid = item["id"]
        self.assertFalse(
            tools.run(dict(tool="search", id=uid, query="demo", depth=1))["items"]
        )
        tree = tools.run(dict(tool="tree", id=uid, depth=2))
        self.assertEqual(len(tree["items"]), 3)
        match = tools.run(dict(tool="search", id=uid, query="demo", depth=2))["items"][
            0
        ]
        self.assertEqual(tools.run(dict(tool="stat", id=match["id"]))["bytes"], 6)
        with self.assertRaises(r.MoveHold):
            tools.run(dict(tool="list_dir", id=match["id"]))
        with self.assertRaises(r.MoveHold):
            tools.run(dict(tool="index_search", query="README"))
        tools.index_entries = self.cat.items
        found = tools.run(dict(tool="index_search", id=uid, query="README"))
        self.assertEqual(len(found["items"]), 1)
        (self.older / "README.md").write_text("changed")
        self.assertEqual(
            tools.run(dict(tool="index_search", id=uid, query="README"))["skipped"], 1
        )
        actions = iter(
            [
                dict(tool="index_search", query="README"),
                dict(tool="list_dir", id=0),
                dict(tool="stat", id=0),
                dict(tool="finish", message="ok"),
            ]
        )
        result = harness.execute(
            self.scope,
            None,
            "browse",
            False,
            lambda *_: json.dumps(next(actions)),
            index_entries=self.cat.items,
        )
        self.assertEqual(result["status"], "finished", result)

    def test_manual_shared_link(self):
        import os, _winapi

        env = self.base / ".venv"
        env.mkdir()
        sentinel = env / "keep.txt"
        sentinel.write_text("keep")
        for root in (self.older, self.newer):
            (root / ".venv").mkdir()
        with (
            patch.object(
                Path, "is_junction", lambda p: p.name == ".venv" and p.exists()
            ),
            patch.object(os, "readlink", return_value=str(env)),
            patch.object(
                _winapi,
                "CreateJunction",
                side_effect=lambda src, dst: Path(dst).mkdir(),
            ),
        ):
            uid = a.stage(self.local())
            self.assertEqual(a.entries()[0]["state"], "需核对")
            row = a.entries()[0]["plan"]["items"][0]
            updated, _ = a.revise(uid, "manual", [row["id"]])
            self.assertFalse(a.preflight([uid])["ok"])
            self.assertTrue(self.older.exists())
            self.assertFalse(self.vault.exists())
            self.assertEqual(a.entries()[0]["state"], "待批准")
            result = a.approve([updated])
            self.assertEqual(result[0]["status"], "已执行", result)
            self.assertFalse(self.older.exists())
            restored = r.restore(updated)
            self.assertEqual(restored[0][0], "restored", restored)
            self.assertTrue((self.older / ".venv").exists())
            self.assertEqual(sentinel.read_text(), "keep")

    def test_refresh_and_keep(self):
        uid = a.stage(self.local())
        ws = Workspace()
        cat = ws.load()
        cat.notes[str(self.scope)] = "update"
        ws.commit(cat)
        self.assertFalse(a.preflight([uid])["ok"])
        new, _ = a.revise(uid, "check", [])
        self.assertTrue(a.preflight([new])["ok"])
        a.revise(new, "keep", [1])
        self.assertFalse(a.preflight([new])["ok"])
        self.assertTrue(self.older.exists())

    def test_review_buttons(self):
        import main, review_ui, time
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication, QMessageBox

        app = QApplication.instance() or main.app()
        uid = a.stage(self.local())
        w = main.Window(QSettings(str(self.base / "prefs.ini"), QSettings.IniFormat))
        d = review_ui.ReviewDialog(w, "回收站")
        self.addCleanup(w.close)
        self.addCleanup(d.close)

        def wait():
            end = time.monotonic() + 20
            while d._check and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.01)
            self.assertIsNone(d._check)

        with (
            patch.object(QMessageBox, "warning") as warning,
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
        ):
            d.show()
            self.assertTrue(d.approve_items.isEnabled())
            d.toggle.click()
            self.assertFalse(d.approve_items.isEnabled())
            d.recheck.click()
            wait()
            self.assertNotEqual(d.current.ref, uid)
            self.assertTrue(d.approve_items.isEnabled())
            d.keep.click()
            wait()
            warning.assert_not_called()
            self.assertTrue(self.older.exists())
            self.assertFalse(self.vault.exists())
