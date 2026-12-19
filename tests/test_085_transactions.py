"""0.8.5 real process interruption and Task Chat index-path integration."""

import json
import os
import subprocess
import sys
import unittest

from tests.test_batch_organize import BatchChat as Fixture
from catalog import Entry
import batch_organize as batch
import batch_recovery as recovery
from workspace import Workspace


CHILD = r"""
import os, sys, json
from pathlib import Path
import archive, task_agent, batch_organize as b
mode=sys.argv[1]
archive.STORE=Path(sys.argv[2])
task_agent.SEAL=archive.STORE/"task-record.key"
b.manual_and_task_paths=lambda:()
input_=json.loads(sys.stdin.readline())
if mode=="disk":
    b.recovery.forward=lambda *a,**k: os._exit(73)
elif mode=="index":
    b.recovery.logical=lambda *a,**k: os._exit(74)
elif mode=="reverse":
    b.recovery.reverse=lambda *a,**k: os._exit(75)
if mode=="reverse":
    b.rollback(input_)
else:
    b.apply(input_)
"""


@unittest.skipUnless(os.name == "nt", "Windows fixed volume")
class TransactionTests(Fixture):
    def setUp(self):
        super().setUp()
        self.target = self.primary / "experiments" / self.experiment.name
        ws = Workspace()
        cat = ws.load()
        self.original = []
        for path in sorted(self.experiment.iterdir()):
            st = path.stat()
            self.original.append(
                Entry(
                    path=str(path),
                    n=st.st_size,
                    stamp=st.st_mtime_ns,
                    group=str(self.experiment),
                    kind="文档",
                    brief="prior excerpt",
                )
            )
        cat.items += self.original
        ws.commit(cat)

    def plan(self, action):
        def model(_system, raw):
            values = json.loads(raw)["candidates"]
            name = {
                "experiment": self.experiment.name,
                "archive": self.old.name,
                "detach": self.branch.name,
            }[action]
            row = next(
                r
                for r in values
                if r["path"].split("/")[-1] == name and action in r["actions"]
            )
            return json.dumps(
                dict(
                    status="ready",
                    message="batch test",
                    items=[dict(id=row["id"], action=action, reason="fixture")],
                )
            )

        return batch.plan(self.scope, self.primary, self.vault, "test", True, model)

    def crash(self, mode, obj, code):
        run = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c", CHILD, mode, str(self.store)],
            input=json.dumps(obj),
            encoding="utf8",
            capture_output=True,
            timeout=40,
        )
        self.assertEqual(run.returncode, code, run.stderr + "\n" + run.stdout)

    def paths_under(self, p):
        return sorted(
            [e for e in Workspace().load().items if e.p.is_relative_to(p)],
            key=lambda e: e.path.casefold(),
        )

    def assert_forward(self):
        self.assertFalse(self.experiment.exists())
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.paths_under(self.experiment))
        forward = self.paths_under(self.target)
        self.assertEqual(len(forward), 4)
        self.assertTrue(
            all(
                e.brief == "prior excerpt" and e.group == str(self.target)
                for e in forward
            )
        )

    def test_085_ui_updates_working_path_and_reverts_original_metadata(self):
        w = self.page()
        w.task_run_btn.click()
        self.doit(w)
        self.assert_forward()
        self.assertTrue(any(e.p.is_relative_to(self.target) for e in w.cat.items))
        uid = batch.batches()[0][0]
        result = batch.rollback(uid)
        self.assertTrue(any(status == "restored" for status, _ in result))
        self.assertEqual(self.paths_under(self.experiment), self.original)
        self.assertFalse(self.paths_under(self.target))
        self.assertFalse(self.target.exists())

    def test_085_real_crash_after_rename_recover_and_backend_replay(self):
        payload = self.plan("experiment")
        self.crash("disk", payload, 73)
        self.assertTrue(self.target.is_dir())
        self.assertEqual(self.paths_under(self.experiment), self.original)
        w = self.page()
        w.task_batch_recover.click()
        self.assert_forward()
        self.assertIn("已同步", w.task_transcript.toPlainText())
        self.assertEqual(batch.recover(), [])
        replay = batch.apply(payload)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["results"][0]["status"], "completed")
        self.assert_forward()

    def test_085_real_crash_after_reverse_rename_then_recover(self):
        payload = self.plan("experiment")
        self.assertEqual(batch.apply(payload)["results"][0]["status"], "completed")
        self.crash("reverse", payload["batch"], 75)
        self.assertTrue(self.experiment.is_dir())
        self.assertEqual(len(self.paths_under(self.target)), 4)
        self.assertTrue(any(status == "restored" for status, _ in batch.recover()))
        self.assertEqual(self.paths_under(self.experiment), self.original)
        self.assertFalse(self.paths_under(self.target))
        self.assertEqual(batch.recover(), [])
        self.assertTrue(
            any(status == "unchanged" for status, _ in batch.rollback(payload["batch"]))
        )

    def test_085_real_crash_after_logical_commit_before_receipt(self):
        payload = self.plan("detach")
        self.crash("index", payload, 74)
        ws = Workspace()
        self.assertEqual(ws.load().parents[str(self.branch)], "")
        self.assertEqual(len(ws.history()), 1)
        log = self.store / "batch-organize" / payload["batch"]
        self.assertFalse((log / "logical.json").exists())
        self.assertIsNotNone(ws.event(recovery.key(log, "detach")))
        self.assertTrue(any(status == "restored" for status, _ in batch.recover()))
        self.assertTrue((log / "logical.json").is_file())
        self.assertTrue(
            any(status == "restored" for status, _ in batch.rollback(payload["batch"]))
        )
        self.assertNotIn(str(self.branch), Workspace().load().parents)

    def test_085_external_file_change_prevents_repair_or_countermove(self):
        payload = self.plan("experiment")
        self.crash("disk", payload, 73)
        (self.target / "metrics.json").write_text('{"score":0.0}', encoding="utf8")
        self.assertTrue(any(status == "conflict" for status, _ in batch.recover()))
        self.assertEqual(self.paths_under(self.experiment), self.original)
        self.assertTrue(self.target.is_dir())
        self.assertFalse(self.experiment.exists())
        self.assertEqual(batch.apply(payload)["results"][0]["status"], "conflict")

    def test_085_exact_batch_and_equivalent_archive_replays(self):
        p = self.plan("archive")
        r = batch.apply(p)
        self.assertEqual(r["results"][0]["status"], "completed")
        z = next(self.vault.glob("Atlas-*/\u5df2\u6821\u9a8c\u65e7\u7248\u672c.zip"))
        self.assertTrue(batch.apply(p)["replayed"])
        equivalent = self.plan("archive")
        self.assertNotEqual(p["batch"], equivalent["batch"])
        self.assertEqual(batch.apply(equivalent)["results"][0]["status"], "completed")
        self.assertEqual(len(list(self.vault.iterdir())), 1)
        z.write_bytes(b"corrupt")
        self.assertEqual(batch.apply(p)["results"][0]["status"], "conflict")
        self.assertEqual(z.read_bytes(), b"corrupt")


def load_tests(loader, standard_tests, pattern):
    # Reuse the real Qt fixtures without rerunning original regression methods.
    return unittest.TestSuite(
        TransactionTests(n)
        for n in loader.getTestCaseNames(TransactionTests)
        if n.startswith("test_085_")
    )
