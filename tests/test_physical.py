import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from physical import MoveHold, MoveStore, fingerprint


@unittest.skipUnless(os.name == "nt", "physical moves first ship on Windows")
class PhysicalTests(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name).resolve()
        self.root = self.base / "projects"
        self.root.mkdir()
        for folder in ("a", "b", "c", "sorted"):
            (self.root / folder).mkdir()
        self.store = MoveStore(self.base / "moves.sqlite")
        self.scope = self.store.enable(self.root)
        self.file("a/book.txt", b"draft")
        self.file("a/notes.txt", b"other")

    def file(self, name, data):
        (self.root / name).write_bytes(data)

    def read(self, name):
        return (self.root / name).read_bytes()

    def row(self, id):
        return next(r for r in self.store.listing(self.scope)[1] if r["id"] == id)

    def move(self, src, dst, batch="batch"):
        id = self.store.queue_move(self.scope, "project", batch, src, dst)
        self.assertEqual(self.store.execute(id), "moved")
        return id

    def test_only_actual_predecessor_adopted_not_sibling(self):
        a = self.move("a/book.txt", "b/book.txt")
        unlinked = self.move("a/notes.txt", "b/notes.txt")
        linked = self.move("b/book.txt", "c/book.txt", "later batch")
        self.assertEqual(self.row(linked)["parent"], a)
        self.assertEqual(self.store.accept(linked), ([linked, a], 1))
        self.assertEqual(self.row(a)["status"], "accepted")
        self.assertEqual(self.row(unlinked)["status"], "moved")
        self.assertEqual(self.read("c/book.txt"), b"draft")
        with self.assertRaises(MoveHold):
            self.store.queue_rollback(linked)
        with self.assertRaises(MoveHold):
            self.store.queue_move(
                self.scope, "project", "new", "c/book.txt", "sorted/book.txt"
            )
        back = self.store.queue_rollback(unlinked)
        self.assertEqual(self.store.execute(back), "moved")
        self.assertEqual(self.read("a/notes.txt"), b"other")
        self.assertEqual(self.store.listing(self.scope)[0], 1)
        with self.store._tx() as db:
            initial, accepted, cp = db.execute(
                "SELECT initial_path,accepted_path,checkpoint FROM bases WHERE initial_path='a/book.txt'"
            ).fetchone()
        self.assertEqual((initial, accepted, cp), ("a/book.txt", "c/book.txt", 1))

    def test_no_overwrite_escape_or_reparse(self):
        self.file("b/book.txt", b"already")
        with self.assertRaises(MoveHold):
            self.store.queue_move(self.scope, "p", "b", "a/book.txt", "b/book.txt")
        with self.assertRaises(MoveHold):
            self.store.queue_move(self.scope, "p", "b", "a/book.txt", "../escaped.txt")
        with self.assertRaises(MoveHold):
            self.store.queue_move(self.scope, "p", "b", "a/book.txt", "sorted/AUX.txt")
        with self.assertRaises(MoveHold):
            self.store.queue_move(
                self.scope, "p", "b", "a/book.txt", "sorted/x.txt:other"
            )
        self.assertEqual(self.read("b/book.txt"), b"already")
        self.file("a/package.dll", b"library")
        with self.assertRaises(MoveHold):
            self.store.queue_move(
                self.scope, "p", "b", "a/package.dll", "sorted/package.dll"
            )
        with self.assertRaises(MoveHold):
            self.store.enable(self.root / "a")
        self.assertEqual(self.store.enable(self.root), self.scope)
        old = Path.lstat

        def fake(path, *args, **kwargs):
            s = old(path, *args, **kwargs)
            if path.name == "sorted":
                return SimpleNamespace(st_mode=s.st_mode, st_file_attributes=0x400)
            return s

        with patch.object(Path, "lstat", fake):
            with self.assertRaises(MoveHold):
                self.store.queue_move(
                    self.scope, "p", "b", "a/book.txt", "sorted/book.txt"
                )

    def test_collision_to_reviewed_inbox_then_arrange_and_confirm(self):
        move = self.move("a/book.txt", "b/book.txt")
        self.file("a/book.txt", b"new occupant")
        origin, ev = self.store.inspect_rollback(move)
        self.assertTrue(origin.endswith("book.txt"))
        self.assertEqual(ev, fingerprint(origin))
        with self.assertRaises(MoveHold):
            self.store.queue_rollback(move)
        with self.assertRaises(MoveHold):
            self.store.queue_evacuate(move, [0, 0, 0, 0])
        inbox = self.store.queue_evacuate(move, ev)
        self.assertEqual(self.store.execute(inbox), "moved")
        recovered = self.row(inbox)["destination"]
        self.assertEqual(self.read(recovered), b"new occupant")
        back = self.store.queue_rollback(move)
        self.assertEqual(self.store.execute(back), "moved")
        self.assertEqual(self.read("a/book.txt"), b"draft")
        self.store.draft(inbox, "sorted/extra.txt")
        self.assertEqual(self.read(recovered), b"new occupant")
        with self.assertRaises(MoveHold):
            self.store.queue_arrange(inbox, "c/extra.txt")
        arranged = self.store.queue_arrange(inbox, "sorted/extra.txt")
        self.assertEqual(self.store.execute(arranged), "moved")
        retreat = self.store.queue_rollback(arranged)
        self.assertEqual(self.store.execute(retreat), "moved")
        self.assertEqual(self.read(recovered), b"new occupant")
        arranged = self.store.queue_arrange(inbox, "sorted/extra.txt")
        self.assertEqual(self.store.execute(arranged), "moved")
        self.assertEqual(self.store.accept(arranged), ([arranged], 1))
        self.assertEqual(self.read("sorted/extra.txt"), b"new occupant")
        self.assertEqual(self.read("a/book.txt"), b"draft")

    def test_crash_pre_and_post_rename_reconciles_without_replaying(self):
        queued = self.store.queue_move(self.scope, "p", "b", "a/book.txt", "b/book.txt")
        self.assertEqual(self.store.reconcile(queued), "not_moved")
        self.assertEqual(self.read("a/book.txt"), b"draft")
        queued = self.store.queue_move(self.scope, "p", "b", "a/book.txt", "b/book.txt")
        with patch.object(
            self.store, "_after", side_effect=RuntimeError("synthetic crash after move")
        ):
            with self.assertRaises(RuntimeError):
                self.store.execute(queued)
        self.assertEqual(self.row(queued)["status"], "intent")
        self.assertFalse((self.root / "a/book.txt").exists())
        self.assertEqual(self.read("b/book.txt"), b"draft")
        self.assertEqual(self.store.reconcile(queued), "moved")
        self.assertEqual(self.row(queued)["status"], "moved")

    def test_unknown_collision_holds_both_sides(self):
        queued = self.store.queue_move(self.scope, "p", "b", "a/book.txt", "b/book.txt")
        self.file("b/book.txt", b"arrived after plan")
        self.assertEqual(self.store.execute(queued), "intent")
        self.assertEqual(self.store.reconcile(queued), "conflict")
        self.assertEqual(self.read("a/book.txt"), b"draft")
        self.assertEqual(self.read("b/book.txt"), b"arrived after plan")

    def test_page_defaults_off_and_expands_only_selected_project(self):
        from PySide6.QtWidgets import QApplication
        from main import app
        from physical_ui import PhysicalPage

        _app = QApplication.instance() or app()
        page = PhysicalPage(self.base / "moves.sqlite")
        self.assertFalse(page.start_btn.isEnabled())
        self.assertFalse(page.accept_btn.isEnabled())
        self.assertEqual(page.tree.topLevelItemCount(), 0)
        page.scope = self.scope
        first = self.move("a/book.txt", "b/book.txt")
        second = self.move("a/notes.txt", "b/notes.txt", "batch 2")
        page.reload(first)
        self.assertEqual(page.tree.topLevelItemCount(), 1)
        self.assertEqual(page.tree.topLevelItem(0).childCount(), 2)
        self.assertTrue(page.tree.topLevelItem(0).child(0).isExpanded())
        self.assertFalse(page.tree.topLevelItem(0).child(1).isExpanded())
        self.assertEqual(page.selected()["id"], first)
        self.assertIn("检查点 0", page.count.text())
        self.assertTrue(page.accept_btn.isEnabled())
        with patch.object(page, "ask", return_value=False):
            page.adopt()
        self.assertEqual(self.row(first)["status"], "moved")
        self.assertEqual(self.row(second)["status"], "moved")
        page.close()
