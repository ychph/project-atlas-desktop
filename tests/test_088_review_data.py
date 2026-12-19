"""The common review uses existing receipts without creating new ones."""

from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import archive
import task_agent
from catalog import Catalog
from organization import Organization
from physical import MoveStore
from review_data import collect
from workspace import Workspace


class ReviewSources(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = self.root / "archives"
        self.db = MoveStore(self.root / "moves.sqlite")
        for mod, key, value in (
            (archive, "STORE", self.store),
            (task_agent, "SEAL", self.store / "task-record.key"),
        ):
            h = patch.object(mod, key, value)
            h.start()
            self.addCleanup(h.stop)
        self.w = SimpleNamespace(
            storage=Workspace(),
            pending_keys=[],
            parents={},
            groups={},
            recommendations={},
            physical=SimpleNamespace(store=self.db),
            organization=Organization(self.root),
        )

    def snapshot(self):
        return [
            (p.relative_to(self.root), p.read_bytes() if p.is_file() else None)
            for p in sorted(self.root.rglob("*"))
        ]

    def signed(self, where, value):
        target = self.store / where
        target.parent.mkdir(exist_ok=True, parents=True)
        task_agent.save(target, value)

    def test_empty_open_creates_nothing(self):
        self.assertEqual(collect(self.w), ([], []))
        self.assertEqual(self.snapshot(), [])

    def test_mixed_ledger_routes_and_read_only(self):
        p = self.root / "Studio"
        self.w.pending_keys = [str(p)]
        self.w.parents = {str(p): ""}
        self.w.groups = {str(p): []}
        self.w.storage.commit(Catalog(roots=[], agents=[]))
        self.w.storage.commit(Catalog(roots=[], agents=[], parents={str(p): ""}))
        catalog = self.w.storage.load()
        self.w.storage.resolve(catalog, self.w.storage.history()[0][0], True)
        name = "1790000000000000000-" + "a" * 32
        self.signed(
            "physical-history/" + name + ".intent",
            {
                "kind": "edit",
                "old": str(p / "actual.txt"),
                "new": str(p / "backup.txt"),
            },
        )
        self.signed("physical-history/" + name + ".done", {"record": name + ".intent"})
        self.signed(
            "physical-history/" + name + ".accepted", {"record": name + ".intent"}
        )
        bulk = "batch-" + "b" * 32
        recycle = "recycle-" + "c" * 32
        old = str(p / "tool-v1")
        dst = str(self.root / "vault" / "tool-v1")
        self.signed(
            "batch-organize/" + bulk + "/plan.json",
            {
                "main": str(p),
                "items": [{"id": 1, "action": "archive", "source": old, "target": dst}],
            },
        )
        self.signed(
            "batch-organize/" + bulk + "/result.json",
            {"results": [{"id": 1, "status": "completed", "detail": "historical ZIP"}]},
        )
        self.signed("batch-organize/" + bulk + "/zip.json", {"path": dst})
        self.signed(
            "recycle-bin/" + recycle + "/plan.json",
            {
                "main": str(p),
                "items": [{"id": 1, "action": "recycle", "source": old, "target": dst}],
            },
        )
        self.signed("recycle-bin/" + recycle + "/restored-01.json", {"step": 1})
        p.mkdir()
        self.db.enable(p)
        (p / "from.txt").write_text("test", encoding="utf8")
        self.db.queue_move(str(p), "Studio", "sample", "from.txt", "to.txt")
        self.w.organization = SimpleNamespace(
            state=lambda: {
                "scopes": [
                    {
                        "name": "server",
                        "scope_id": "remote",
                        "path": "/server/x",
                        "family": "x",
                        "status": "stale",
                        "pinned": "manual_config",
                    }
                ]
            }
        )
        before = self.snapshot()
        actual, errors = collect(self.w)
        self.assertEqual(errors, [])
        self.assertEqual(self.snapshot(), before)
        rows = {r.category: r for r in actual}
        self.assertEqual(len(rows), 7)
        self.assertEqual(
            (rows["索引记录"].state, rows["索引记录"].ref), ("已确认", "logical:1")
        )
        self.assertEqual(
            (rows["任务文件"].state, rows["任务文件"].ref),
            ("已确认", "file:" + name + ".intent"),
        )
        self.assertEqual(
            (rows["实体整理"].state, rows["实体整理"].scope), ("中断待同步", str(p))
        )
        self.assertEqual(
            (rows["批量整理"].state, rows["批量整理"].ref), ("已归档", bulk)
        )
        self.assertEqual(
            (rows["回收站"].state, rows["回收站"].ref), ("已回退", recycle)
        )
        self.assertEqual(rows["跨设备"].state, "配置固定")

    def test_corrupt_receipt_is_not_completed(self):
        name = "1790000000000000000-" + "a" * 32
        self.signed(
            "physical-history/" + name + ".intent",
            {"kind": "edit", "old": "C:/dir/old", "new": "C:/dir/new"},
        )
        (self.store / "physical-history" / (name + ".done")).write_text(
            "{}", encoding="utf8"
        )
        rows, _ = collect(self.w)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].state, "需核对")
