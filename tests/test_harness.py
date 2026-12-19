import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import archive
import catalog
import harness
import task_agent
import task_history
from workspace import Workspace


class HarnessTest(unittest.TestCase):
    def setUp(self):
        t = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.src = self.base / "src"
        self.dst = self.base / "dst"
        self.src.mkdir()
        self.dst.mkdir()
        self.a = self.src / "a.md"
        self.a.write_text("initial", encoding="utf8")
        for obj, key, value in [
            (archive, "STORE", self.base / "store"),
            (task_agent, "SEAL", self.base / "key"),
        ]:
            m = patch.object(obj, key, value)
            m.start()
            self.addCleanup(m.stop)

    def test_extended_call_budget(self):
        def plan(*args):
            return '{"tool":"plan","message":"continue"}'

        for limit in (16, 32, 128):
            result = harness.execute(None, None, "test", False, plan, budget=limit)
            self.assertEqual(result["calls"], limit)
            self.assertEqual(result["status"], "blocked")
        with self.assertRaises(ValueError):
            harness.execute(None, None, "test", False, plan, budget=129)

    def actions(self, *actions, allow_quarantine=False):
        stream = iter(
            [
                {"tool": "search", "query": "a.md"},
                *actions,
                {"tool": "finish", "message": "done"},
            ]
        )
        r = harness.execute(
            self.src,
            self.dst,
            "test",
            True,
            lambda s, u: json.dumps(next(stream)),
            readable=True,
            allow_quarantine=allow_quarantine,
        )
        self.assertEqual(r["status"], "finished", r)
        return r

    def test_two_histories(self):
        ws = Workspace()
        cat = catalog.scan([str(self.src)], [], lambda _: None)
        ws.commit(cat)
        cat.parents[str(self.src)] = ""
        ws.commit(cat)
        self.actions(
            dict(tool="read", id=1), dict(tool="edit", id=1, content="updated")
        )
        self.assertEqual(self.a.read_text(), "updated")
        cat = ws.resolve(cat, ws.history()[0][0], False)
        self.assertFalse(cat.parents)
        self.assertEqual(self.a.read_text(), "updated")
        task_history.resolve(task_history.latest())
        self.assertEqual(self.a.read_text(), "initial")
        self.actions(dict(tool="delete", id=1), allow_quarantine=True)
        self.assertFalse(self.a.exists())
        self.a.write_text("conflict")
        with self.assertRaises(ValueError):
            task_history.resolve(task_history.latest())
        self.a.rename(self.src / "other.md")
        task_history.resolve(task_history.latest())
        self.assertEqual(self.a.read_text(), "initial")

    def test_pack_move_write(self):
        self.actions(dict(tool="pack", ids=[1]), dict(tool="move", id=1, name="m.md"))
        self.assertTrue((self.dst / "m.md").exists())
        task_history.resolve(task_history.latest())
        task_history.resolve(task_history.latest())
        self.assertTrue(self.a.exists())
        self.actions(dict(tool="write", name="out.txt", content="yes"))
        task_history.resolve(task_history.latest(), True)
        self.assertIsNone(task_history.latest())

    def test_dialogue_review(self):
        replies = iter(
            ['{"tool":"shell"}', "仅回答问题", '{"tool":"answer","message":"ok"}']
        )
        r = harness.execute("", "", "问答", False, lambda s, u: next(replies))
        self.assertTrue(r["reviewed"])
        self.assertEqual(r["calls"], 3)
        self.assertFalse(archive.STORE.exists())
