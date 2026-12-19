"""Signed pending previews and one approval spanning original native recycle batches."""

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import catalog
import recycle_approval as pending
import recycle_batch as native
from tests.test_087_recycle import RecycleTests as Fixture
from workspace import Workspace


@unittest.skipUnless(os.name == "nt", "Windows same volume")
class ApprovalTests(Fixture):
    def second(self):
        scope = self.disk / "Second"
        old = scope / "variant-v1"
        new = scope / "variant-v2"
        for p in (old, new):
            p.mkdir(parents=True)
        roots = [scope, old, new]
        entries = []
        for d in roots:
            p = d / "README.md"
            p.write_text("Independent fixture data", encoding="utf8")
            stat = p.stat()
            entries.append(
                catalog.Entry(
                    path=str(p),
                    n=stat.st_size,
                    stamp=stat.st_mtime_ns,
                    kind="文档",
                    group=str(d),
                )
            )
        w = Workspace()
        c = w.load()
        c.items.extend(entries)
        c.roots.append(str(scope))
        w.commit(c)
        return scope, old

    def stages(self):
        scope, old = self.second()
        a = self.planned()
        b = native.plan(scope, scope, "回收另一个旧目录", self.model)
        for p in (a, b):
            self.assertEqual(p["items"][0]["status"], "ready", p)
            self.assertEqual(pending.stage(p), p["batch"])
        return a, b, old

    def test_089_read_only_empty_and_subprocess_restart(self):
        self.assertFalse((self.store / "recycle-pending").exists())
        self.assertEqual(pending.entries(), [])
        self.assertFalse((self.store / "recycle-pending").exists())
        p = self.planned()
        pending.stage(p)
        self.assertFalse(self.vault.exists())
        self.assertTrue(self.older.exists())
        sa = r"""
import json,sys,archive,recycle_batch,recycle_paths,task_agent,recycle_approval
from pathlib import Path
archive.STORE=Path(sys.argv[1])
task_agent.SEAL=archive.STORE/"task-record.key"
recycle_batch.DEFAULT_VAULT=recycle_paths.DEFAULT_VAULT=Path(sys.argv[2])
print(json.dumps([(x["uid"],x["state"]) for x in recycle_approval.entries()]))
"""
        got = subprocess.run(
            [
                sys.executable,
                "-B",
                "-X",
                "utf8",
                "-c",
                sa,
                str(self.store),
                str(self.vault),
            ],
            encoding="utf8",
            capture_output=True,
            check=True,
            timeout=30,
        )
        self.assertEqual(json.loads(got.stdout), [[p["batch"], "待批准"]])

    def test_089_true_multi_approval_and_independent_rollback(self):
        a, b, old = self.stages()
        preview = pending.preflight([b["batch"], a["batch"]])
        self.assertTrue(preview["ok"], preview["errors"])
        self.assertEqual(preview["directory_count"], 2)
        result = pending.approve([b["batch"], a["batch"]])
        self.assertEqual([x["batch"] for x in result], sorted([a["batch"], b["batch"]]))
        self.assertEqual([x["status"] for x in result], ["已执行", "已执行"])
        self.assertFalse(self.older.exists())
        self.assertFalse(old.exists())
        self.assertTrue(all(x["state"] == "已执行" for x in pending.entries()))
        with self.assertRaises(native.MoveHold):
            pending.approve([a["batch"]])
        self.assertTrue(any(x == "restored" for x, _ in native.restore(a["batch"])))
        self.assertTrue(any(x == "restored" for x, _ in native.restore(b["batch"])))
        self.assertTrue(self.older.exists())
        self.assertTrue(old.exists())

    def test_089_changed_source_rejects_entire_selection(self):
        a, b, old = self.stages()
        (old / "README.md").write_text("Changed")
        with self.assertRaises(native.MoveHold):
            pending.approve([a["batch"], b["batch"]])
        self.assertFalse(self.vault.exists())
        self.assertTrue(self.older.exists())
        self.assertTrue(old.exists())
        self.assertFalse(any((self.store / "recycle-pending").glob("*/claim.json")))

    def test_089_reject_selection_with_overlapping_sources(self):
        a, b = self.planned(), self.planned()
        for p in (a, b):
            pending.stage(p)
        with self.assertRaisesRegex(native.MoveHold, "重叠"):
            pending.approve([a["batch"], b["batch"]])
        self.assertFalse(self.vault.exists())

    def test_089_partial_revalidation_and_signed_consumption(self):
        a, b, old = self.stages()
        ids = sorted([a["batch"], b["batch"]])
        first = next(p for p in [a, b] if p["batch"] == ids[0])
        first_source = Path(first["items"][0]["source"])
        apply = native.apply

        def race(p, *args):
            if p["batch"] == ids[0]:
                (first_source / "README.md").write_text("Changed just after precheck")
            return apply(p, *args)

        with patch.object(native, "apply", side_effect=race):
            result = pending.approve(ids)
        self.assertEqual([x["status"] for x in result], ["执行需核对", "已执行"])
        self.assertTrue(first_source.exists())
        self.assertFalse(
            next(
                Path(p["items"][0]["source"]) for p in [a, b] if p["batch"] == ids[1]
            ).exists()
        )
        with self.assertRaises(native.MoveHold):
            pending.approve(ids)

    def test_089_unrelated_workspace_change_never_adopted_as_approval_version(self):
        a, b, old = self.stages()
        ids = sorted([a["batch"], b["batch"]])
        apply = native.apply

        def unrelated_edit(p, *args):
            result = apply(p, *args)
            if p["batch"] == ids[0]:
                w = Workspace()
                cat = w.load()
                cat.notes[str(self.scope)] = "Unrelated manual edit"
                w.commit(cat)
            return result

        with patch.object(native, "apply", side_effect=unrelated_edit):
            result = pending.approve(ids)
        self.assertEqual([x["status"] for x in result], ["已执行", "未批准"])
        unstarted = next(p for p in (a, b) if p["batch"] == ids[1])
        self.assertTrue(Path(unstarted["items"][0]["source"]).exists())
        self.assertFalse(
            (self.store / "recycle-pending" / ids[1] / "claim.json").exists()
        )

    def test_089_interrupted_claim_is_not_retried(self):
        p = self.planned()
        uid = pending.stage(p)

        def interrupt(*_):
            raise KeyboardInterrupt()

        with patch.object(native, "apply", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                pending.approve([uid])
        self.assertEqual(pending.entries()[0]["state"], "批准待核对")
        self.assertTrue(self.older.exists())
        self.assertFalse(self.vault.exists())
        with self.assertRaises(native.MoveHold):
            pending.approve([uid])


def load_tests(loader, standard_tests, pattern):
    return unittest.TestSuite(
        ApprovalTests(n)
        for n in loader.getTestCaseNames(ApprovalTests)
        if n.startswith("test_089_")
    )
