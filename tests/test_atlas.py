import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import zstandard

import archive
import assistant_flow as ai
import atlas_cli
import catalog
from catalog import Entry, health, read, scan, search_text, session


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=catalog.APP)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.root = self.work / "example"
        self.root.mkdir()
        a = patch.object(catalog, "APP", self.work / "not-scanned")
        a.start()
        self.addCleanup(a.stop)
        b = patch.object(archive, "STORE", self.work / "archives")
        b.start()
        self.addCleanup(b.stop)
        for n, t in [
            ("README.md", "项目目标" * 500),
            ("copy.md", "项目目标" * 500),
            ("auth.json", "secret"),
            (".env", "foo"),
            ("demo.py", "print(123)"),
        ]:
            (self.root / n).write_text(t, encoding="utf8")
        self.c = scan([str(self.root)], [], lambda _: None)

    def test_workspace_delta(self):
        from workspace import Workspace

        ws = Workspace()
        self.assertFalse(any(e.pending_review for e in self.c.items))
        self.c.links[str(self.root / "README.md")] = "专题"
        self.c.folders.append("专题")
        self.c.reports["专题"] = "旧记录"
        ws.commit(self.c)
        stale = Workspace()
        previous = stale.load()
        (self.root / "new.md").write_text("new", encoding="utf8")
        (self.root / "copy.md").write_text("changed", encoding="utf8")
        with patch("catalog.read", wraps=read) as reader:
            updated = scan(previous.roots, [], lambda _: None, previous)
            self.assertEqual(
                {c.args[0].p.name for c in reader.call_args_list}, {"new.md", "copy.md"}
            )
        self.assertEqual(
            {e.change for e in updated.items if e.pending_review}, {"新增", "修改"}
        )
        self.assertEqual(
            next(e.inferred for e in updated.items if e.p.name == "new.md"), "专题"
        )
        packets = []

        def fake(system, packet):
            packets.append(json.loads(packet))
            return "[]" if len(packets) == 1 else "待定 [1]"

        ai.run(updated.items, "变更复核", "", True, "", fake, lambda _: None)
        for packet in packets:
            self.assertEqual(len(packet["候选"]), 2)
            self.assertNotIn("README.md", str(packet))
        for e in updated.items:
            e.pending_review = False
        ws.commit(updated)
        with self.assertRaises(ValueError):
            stale.commit(previous)
        restored = Workspace().load()
        self.assertEqual(restored.reports, self.c.reports)
        with patch("catalog.read") as reader:
            again = scan(restored.roots, [], lambda _: None, restored)
            reader.assert_not_called()
        self.assertFalse(any(e.pending_review for e in again.items))
        with self.assertRaises(ValueError):
            ai.run(again.items, "变更复核", "", False, "", fake, lambda _: None)
        (self.root / "new.md").unlink()
        ws.commit(scan(again.roots, [], lambda _: None, again))
        self.assertNotIn("new.md", [e.p.name for e in ws.load().items])

    def test_read_only(self):
        self.assertEqual(len(self.c.items), 3)
        digest = lambda: {
            p.name: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
            for p in self.root.iterdir()
        }
        before = digest()
        self.assertIn("1 组", health(self.c.items, lambda _: None))
        self.assertIn("命中 2", search_text(self.c.items, "项目目标", lambda _: None))
        self.assertEqual(before, digest())
        self.assertFalse(archive.STORE.exists())

    def test_saved_versions(self):
        one = Path(archive.save(self.c))
        self.c.notes[str(self.root)] = "review"
        two = Path(archive.save(self.c))
        self.assertNotEqual(one, two)
        self.assertFalse(archive.load(one / "catalog.sqlite").notes)
        self.assertEqual(archive.load(two / "catalog.sqlite"), self.c)
        self.assertTrue((two / "P001/OVERVIEW.md").is_file())
        with self.assertRaises(ValueError):
            archive.load(self.root / "catalog.sqlite")

    def test_detect_changes(self):
        e = self.c.items[0]
        e.p.write_bytes(b"new")
        with self.assertRaises(ValueError):
            read(e)
        c = scan(self.c.roots, [], lambda _: None, self.c)
        self.assertIn(e.path, c.changes)
        self.assertEqual(next(r for r in c.items if r.path == e.path).n, 3)

    def test_session_formats(self):
        for ext, rows in [
            (
                "zstd",
                [
                    {"cwd": str(self.root)},
                    {"type": "user/message", "data": {"content": "test"}},
                ],
            ),
            (
                "zst",
                [
                    {"payload": {"cwd": str(self.root)}},
                    {
                        "type": "response_item",
                        "payload": {"role": "user", "content": [{"text": "test"}]},
                    },
                ],
            ),
        ]:
            p = self.root / ("log." + ext)
            p.write_bytes(
                zstandard.ZstdCompressor().compress(
                    "\n".join(json.dumps(r) for r in rows).encode()
                )
            )
            e = Entry(path=str(p), n=0, stamp=0, kind="会话", group="")
            self.assertEqual(session(e), "test")
            self.assertEqual(e.cwd, str(self.root))

    def test_no_network_or_model_access(self):
        for url in [
            "http://10.0.0.12:3000/v1",
            "https://example.com/v1",
            "http://localhost@evil.net/v1",
            "http://localhost:8000/other",
        ]:
            with self.assertRaises(ValueError):
                ai.endpoint(url)

    def test_agent_limited(self):
        calls = []

        def infer(system, text):
            calls.append(text)
            return '{"ids":[0,1,50000]}' if len(calls) == 1 else "ok"

        extra = self.c.items[0].model_copy(
            update={"kind": "会话", "brief": "PRIVATE", "path": "forbidden"}
        )
        with patch.object(ai, "read", return_value="read only") as r:
            ans = ai.run(
                self.c.items + [extra],
                "项目概览",
                "",
                False,
                "",
                infer,
                lambda _: None,
                budget=catalog.Budget(rounds=2),
            )
            self.assertEqual(len(calls), 2)
            r.assert_called_once()
            self.assertNotIn("PRIVATE", str(calls))
            self.assertIn("ok", ans)
        with self.assertRaises(ValueError):
            ai.run([extra], "文件溯源", "", False, "forbidden", infer, lambda _: None)

    def test_locator(self):
        def query(tool, q, **values):
            return json.loads(atlas_cli.run(tool, dict(q=q, **values), self.c))

        key = str(self.root)
        self.assertEqual(query("projects", "example")["results"][0]["project"], key)
        result = query("search", ".md", project=key, limit=1)
        self.assertEqual(result["next"], 1)
        name = result["results"][0]["path"]
        self.assertTrue(query("verify", name)["results"][0]["same_metadata"])
        Path(name).write_text("modified")
        self.assertFalse(query("verify", name)["results"][0]["same_metadata"])
        self.assertFalse(query("verify", str(self.root / ".env"))["results"])
        self.assertFalse(query("search", "zzzzzz-missing")["results"])

    def test_mcp_cache_revision(self):
        cache = {}

        def search(cat, offset=0):
            return json.loads(
                atlas_cli.run(
                    "search", {"q": ".md", "limit": 1, "offset": offset}, cat, cache
                )
            )

        first = search(self.c)
        second = search(self.c, 1)
        self.assertEqual(first["total"], 2)
        self.assertNotEqual(first["results"], second["results"])
        self.assertEqual(search(self.c.model_copy(update={"items": []}))["total"], 0)

    def test_tool_scope(self):
        for name in ("projects", "overview", "search"):
            m = {
                "method": "tools/call",
                "id": 7,
                "params": {"name": name, "arguments": {"q": "example"}},
            }
            self.assertIn(
                "example", atlas_cli.rpc(m, self.c)["result"]["content"][0]["text"]
            )
        m["params"]["name"] = "delete"
        self.assertTrue(atlas_cli.rpc(m, self.c)["result"]["isError"])

    def test_secret_redaction(self):
        self.assertNotIn("sensitive", catalog.redact("api_key=sensitive"))
        self.assertFalse(catalog.allowed(self.root / "auth.json"))

    def test_blocked_path(self):
        self.assertFalse(catalog.allowed(self.root / ".." / "example" / "README.md"))
        self.assertFalse(catalog.allowed(Path("//example/share/file.md")))


if __name__ == "__main__":
    unittest.main()
