import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog import APP
from physical import MoveHold
from recycle_safety import check_candidate, volume
from task_agent import inspect


@unittest.skipUnless(os.name == "nt", "Windows native volume + per-file ownership")
class RecycleSafetyTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(dir=APP.parent)
        self.addCleanup(scratch.cleanup)
        self.src = Path(scratch.name) / "Work"
        self.old = self.src / "solver-v1"
        self.new = self.src / "solver-v2"
        for p in (self.old, self.new):
            p.mkdir(parents=True)
            (p / "README.md").write_text(
                "Self-contained implementation.", encoding="utf8"
            )
            (p / "engine.py").write_text("def score(x): return x+1\n", encoding="utf8")

    def check(self):
        return check_candidate(self.src, self.new, self.old, inspect(self.old))

    def test_same_volume_and_numeric_structure_match(self):
        self.assertEqual(volume(self.old), volume(self.new))
        self.assertTrue(volume(self.old).startswith("\\\\?\\volume{"))
        self.assertEqual(self.check(), self.new)
        self.assertTrue(self.old.exists())
        self.assertTrue(self.new.exists())
        self.assertEqual(volume(Path(self.src.anchor)), volume(self.old))
        with self.assertRaises(MoveHold):
            check_candidate(
                Path(self.src.anchor), self.new, self.old, inspect(self.old)
            )

    def test_references_in_other_files_are_held_and_not_changed(self):
        p = self.new / "README.md"
        p.write_text("input: ../solver-v1/engine.py", encoding="utf-8")
        with self.assertRaisesRegex(MoveHold, "提及"):
            self.check()
        self.assertTrue(self.old.exists())
        p.write_text("independent version", encoding="utf-8")
        q = self.old / "README.md"
        q.write_text("input: ../../shared/data.txt", encoding="utf-8")
        with self.assertRaisesRegex(MoveHold, "外部"):
            self.check()

    def test_source_main_repo_and_link_are_safe_holds(self):
        with self.assertRaises(MoveHold):
            check_candidate(self.src, self.old, self.old, inspect(self.old))
        marker = self.src / ".git"
        marker.write_text("gitdir: E:/somewhere", encoding="utf8")
        with self.assertRaisesRegex(MoveHold, "工作树"):
            self.check()
        marker.unlink()
        other = self.src.parent / "shared"
        os.link(self.old / "README.md", other)
        try:
            with self.assertRaises(MoveHold):
                self.check()
        finally:
            other.unlink()

    def test_worktree_root_above_selected_scope_still_blocks(self):
        marker = self.src.parent / ".git"
        marker.write_text("gitdir: E:/remote-metadata", encoding="utf8")
        with self.assertRaisesRegex(MoveHold, "工作树"):
            self.check()

    def test_native_junction_cannot_be_volume_scope_or_reference(self):
        target = self.src.parent / "Elsewhere"
        target.mkdir()
        protected = target / "marker.txt"
        protected.write_text("must not be traversed", encoding="utf8")
        junction = self.src / "Junction"
        shell = os.path.join(
            os.environ["SystemRoot"],
            "System32",
            "WindowsPowerShell",
            "v1.0",
            "powershell.exe",
        )
        cp = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:FIXTURE_LINK -Target $env:FIXTURE_TARGET | Out-Null",
            ],
            env=dict(
                os.environ, FIXTURE_LINK=str(junction), FIXTURE_TARGET=str(target)
            ),
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(cp.returncode, 0, cp.stderr)
        try:
            with self.assertRaises(MoveHold):
                volume(junction)
            with self.assertRaises(MoveHold):
                self.check()
            self.assertEqual(
                protected.read_text(encoding="utf8"), "must not be traversed"
            )
        finally:
            junction.rmdir()

    def test_no_structurally_matching_successor(self):
        (self.new / "engine.py").rename(self.new / "renamed.py")
        with self.assertRaisesRegex(MoveHold, "结构"):
            self.check()

    def test_parse_unknown_reference_files_without_showing_or_reading_secrets(self):
        protected = self.new / ".env"
        protected.write_text("not a real secret", encoding="utf-8")
        with patch(
            "recycle_safety.read_text",
            side_effect=AssertionError("should not read any secrets"),
        ) as attempt:
            # The candidate inspecting the successor rejects this before dependency reads.
            with self.assertRaises(MoveHold):
                self.check()
            self.assertEqual(attempt.call_count, 0)

    def test_reject_live_file_usage(self):
        script = "import sys; f=open(sys.argv[1],'rb'); print('OPEN',flush=True); sys.stdin.read()"
        with subprocess.Popen(
            [sys.executable, "-B", "-c", script, str(self.old / "engine.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        ) as p:
            try:
                self.assertEqual(p.stdout.readline().strip(), b"OPEN")
                with self.assertRaisesRegex(MoveHold, "占用"):
                    self.check()
            finally:
                p.stdin.close()
                p.wait(timeout=10)

    def test_unknown_opaque_format_in_scope_blocks_candidate(self):
        p = self.src / "launcher.unknown"
        p.write_bytes(b"content may reference legacy")
        with self.assertRaisesRegex(MoveHold, "格式"):
            self.check()
