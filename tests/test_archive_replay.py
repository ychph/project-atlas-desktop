"""Windows archive replay tests using real ZIPs and synthetic data."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
import uuid
from zipfile import ZipFile
import batch_archive as replay
import catalog
from physical import MoveHold
import task_agent as ledger
import task_chat as old


@skipUnless(os.name == "nt", "Windows physical archive")
class ArchiveReplay(TestCase):
    def setUp(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.scope = self.base / "Source"
        self.source = self.scope / "Project-v1"
        self.vault = self.base / "Archive"
        self.logs = self.base / "Index"
        for d in (self.source, self.vault, self.logs):
            d.mkdir(parents=True)
        (self.source / "README.md").write_bytes(b"Only fictional test data.")
        (self.source / "empty").mkdir()
        seal = patch.object(ledger, "SEAL", self.logs / "task-record.key")
        seal.start()
        self.addCleanup(seal.stop)
        self.snap = ledger.inspect(self.source)
        self.approved = [
            (
                {"snapshot": self.snap, "hashes": old.hashes(self.source, self.snap)},
                self.source,
            )
        ]

    def make_log(self):
        log = self.logs / ("batch-" + uuid.uuid4().hex)
        log.mkdir()
        return log

    def archive(self, log):
        return replay.archive_batch(log, self.scope, self.vault, self.approved)

    def read(self, log, approved=None):
        return replay.verify_receipt(log, self.scope, self.vault, approved)

    def test_exact_and_equivalent_log_ids_reuse_full_archive(self):
        first, new = self.make_log(), self.make_log()
        archive = self.archive(first)
        with patch.object(
            replay.zip_task,
            "zip_files",
            side_effect=AssertionError("must not write again"),
        ):
            self.assertEqual(self.archive(first), archive)
            self.assertEqual(self.archive(new), archive)
            self.assertEqual(self.read(new), archive)
        self.assertEqual(list(self.vault.rglob("*.zip")), [archive])
        self.assertTrue((self.source / "README.md").is_file())
        with ZipFile(archive) as z:
            self.assertEqual(
                sorted(z.namelist()),
                ["Project-v1/", "Project-v1/README.md", "Project-v1/empty/"],
            )

    def test_missing_pack_refused_exact_or_equivalent(self):
        log = self.make_log()
        output = self.archive(log)
        output.unlink()
        for call in (
            lambda: self.read(log),
            lambda: self.archive(log),
            lambda: self.archive(self.make_log()),
        ):
            with self.assertRaisesRegex(MoveHold, "缺失"):
                call()
        self.assertFalse(list(self.vault.rglob("*.zip")))
        self.assertTrue((self.source / "README.md").is_file())

    def test_valid_crc_wrong_content_or_corrupt_refused(self):
        log = self.make_log()
        output = self.archive(log)
        data = (self.source / "README.md").read_bytes()
        with ZipFile(output, "w") as z:
            z.writestr("Project-v1/", b"")
            z.writestr("Project-v1/README.md", b"x" * len(data))
            z.writestr("Project-v1/empty/", b"")
        with ZipFile(output) as z:
            self.assertIsNone(z.testzip())
        for call in (lambda: self.archive(log), lambda: self.archive(self.make_log())):
            with self.assertRaisesRegex(MoveHold, "摘要"):
                call()
        output.write_bytes(b"corrupt")
        with self.assertRaisesRegex(MoveHold, "损坏"):
            self.read(log)
        self.assertEqual(data, (self.source / "README.md").read_bytes())

    def test_actual_exit_after_publish_before_receipt_resume(self):
        log = self.make_log()
        script = """
import os, sys
from pathlib import Path
import batch_archive as r, task_agent as l, task_chat as t
s, v, log = map(Path, sys.argv[1:])
l.SEAL = log.parent/"task-record.key"
p = s/"Project-v1"
snap=l.inspect(p)
original = r._atomic
def crash(at, data):
    if at.name == "zip.json":
        os._exit(53)
    return original(at, data)
r._atomic=crash
r.archive_batch(log, s, v, [({"snapshot":snap,"hashes":t.hashes(p,snap)},p)])
"""
        child = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                str(self.scope),
                str(self.vault),
                str(log),
            ],
            capture_output=True,
            timeout=25,
        )
        self.assertEqual(child.returncode, 53, child.stderr)
        self.assertFalse((log / "zip.json").exists())
        out = list(self.vault.rglob("*.zip"))
        self.assertEqual(len(out), 1)
        with patch.object(
            replay.zip_task,
            "zip_files",
            side_effect=AssertionError("must recover existing ZIP"),
        ):
            self.assertEqual(self.archive(log), out[0])
            self.assertEqual(self.read(log), out[0])
        self.assertTrue(self.source.exists())

    def test_verify_legacy_084_signed_receipt_without_repack(self):
        log = self.make_log()
        pack = self.vault / ("Atlas-" + log.name)
        pack.mkdir()
        expected = old.zip_files(
            pack, self.scope, [(self.source.name, self.snap, self.source)]
        )
        output = pack / replay.NAME
        (pack / "旧版本.zip").rename(output)
        ledger.save(log / "zip.json", {"path": str(output), "members": len(expected)})
        self.assertEqual(self.read(log, self.approved), output)
        with patch.object(
            replay.zip_task, "zip_files", side_effect=AssertionError("must not repack")
        ):
            self.assertEqual(self.archive(log), output)
        self.assertTrue(self.source.exists())
