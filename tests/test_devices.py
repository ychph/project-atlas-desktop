import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import device_worker
from device_index import Device, DeviceIndex, load_devices, transport


class DeviceTests(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "Windows recycle directory")
    def test_scanners_agree_on_per_user_recycle_directory(self):
        import recycle_paths

        vault = Path.home() / "Atlas回收站"
        for check in (recycle_paths.reserved, device_worker.in_recycle_bin):
            self.assertTrue(check(vault))
            self.assertTrue(check(vault / "old" / "README.md"))
            self.assertFalse(check(self.root / vault.name))

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.a = self.root / "machine-a"
        self.b = self.root / "machine-b"
        self.a.mkdir()
        self.b.mkdir()
        platform = "windows" if os.name == "nt" else "linux"
        self.devices = [
            Device("桌面", platform, str(self.a)),
            Device("服务器", platform, str(self.b), "fixture"),
        ]
        self.now = 1700000000
        self.idx = DeviceIndex(self.root / "device-index.sqlite", now=lambda: self.now)
        self.progress = lambda _: None

    def fake(self, d, mode, records=()):
        return device_worker.handle(
            {"os": d.os, "root": d.root, "mode": mode, "records": records}
        )

    def test_refresh_search_offline_recovery(self):
        (self.a / "论文.txt").write_text("hello", encoding="utf-8")
        (self.b / "论文副本.txt").write_text("world", encoding="utf-8")
        (self.b / ".env").write_text("excluded", encoding="utf-8")
        self.idx.refresh(self.devices, self.progress, self.fake)
        self.assertEqual(
            [r[1] for r in self.idx.search(self.devices, "论文")],
            ["论文.txt", "论文副本.txt"],
        )
        self.assertFalse(self.idx.search(self.devices, ".env"))
        self.now += 86401
        self.assertEqual(self.idx.snapshots(self.devices)[0][1], "索引较旧")

        def offline(d, mode, records=()):
            if d.ssh:
                raise subprocess.TimeoutExpired("ssh", 1)
            return self.fake(d, mode, records)

        self.idx.refresh(self.devices, self.progress, offline)
        self.assertEqual(self.idx.search(self.devices, "副本")[0][3], "连接或扫描超时")
        (self.b / "论文副本.txt").rename(self.b / "旧稿.txt")
        self.idx.refresh(self.devices, self.progress, self.fake)
        self.assertFalse(self.idx.search(self.devices, "副本"))
        self.assertEqual(self.idx.search(self.devices, "旧稿")[0][3], "已索引")

    def test_duplicate_hashes_filter_same_size_and_stale_file(self):
        body = b"x" * (9 * device_worker.CHUNK)
        (self.a / "first.txt").write_bytes(body)
        identical = self.b / "other-name.txt"
        identical.write_bytes(body)
        # The changed byte falls between the three sampled regions.
        i = 2 * device_worker.CHUNK
        (self.b / "same-size.txt").write_bytes(body[:i] + b"y" + body[i + 1 :])
        self.idx.refresh(self.devices, self.progress, self.fake)
        groups, failed, capped = self.idx.duplicates(
            self.devices, "", self.progress, self.fake
        )
        names = [[entry[0] for _, entry in group] for group in groups]
        self.assertEqual(names, [["first.txt", "other-name.txt"]])
        self.assertEqual(failed, [])
        self.assertFalse(capped)
        identical.write_bytes(b"new")
        groups, failed, _ = self.idx.duplicates(
            self.devices, "", self.progress, self.fake
        )
        self.assertEqual(groups, [])
        self.assertEqual(failed, ["服务器"])

    def test_python_env_and_cache_auto_discovery_without_hiding_source(self):
        stuff = self.a
        for path in [
            "alternate/lib/python3.12/site-packages",
            "second/conda-meta",
            "src/env",
            "__pycache__",
            "outside/lib/python3.12/site-packages",
            "datasets",
        ]:
            (stuff / path).mkdir(parents=True, exist_ok=True)
        for name in [
            "alternate/pyvenv.cfg",
            "alternate/lib/python3.12/site-packages/module.py",
            "second/conda-meta/history",
            "second/pkg.py",
            "src/env/keep.py",
            "__pycache__/cache.pyc",
            "outside/lib/python3.12/site-packages/package.py",
            "datasets/sample.bin",
        ]:
            (stuff / name).write_bytes(b"file")
        out = device_worker.handle(
            {
                "os": self.devices[0].os,
                "root": str(stuff),
                "mode": "scan_report",
                "prune_data": True,
            }
        )
        self.assertEqual([r[0] for r in out["rows"]], ["src/env/keep.py"])
        self.assertEqual(
            out["skipped"], {"python_environment": 3, "cache": 1, "data": 1}
        )

    def test_multiple_roots_same_host_do_not_count_as_cross_device_duplicates(self):
        (self.a / "first.txt").write_bytes(b"same")
        (self.b / "second.txt").write_bytes(b"same")
        names = [
            {
                "name": "group " + str(i),
                "os": d.os,
                "root": d.root,
                "ssh": "same-machine",
            }
            for i, d in enumerate(self.devices)
        ]
        cfg = self.root / "devices.json"
        cfg.write_text(json.dumps(names), encoding="utf-8")
        devices = load_devices(cfg)
        self.idx.refresh(devices, self.progress, self.fake)
        self.assertEqual(
            self.idx.duplicates(devices, "", self.progress, self.fake)[0], []
        )

    def test_invalid_scope_and_ssh_command(self):
        cfg = self.root / "devices.json"
        cfg.write_text(
            json.dumps([{"name": "x", "os": "linux", "root": "/", "ssh": "lab"}]),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_devices(cfg)
        d = Device("fixture", "linux", "/home/selected project", "lab")
        with patch(
            "device_index.subprocess.run",
            return_value=subprocess.CompletedProcess([], 0, b"[]"),
        ) as run:
            self.assertEqual(transport(d, "scan"), [])
        args = run.call_args.args[0]
        self.assertEqual(args[-2:], ["lab", "python3 -I -B -"])
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn(b"/home/selected project", run.call_args.kwargs["input"])
        self.assertNotIn("/home/selected project", args)

    def test_two_org_views_keep_project_path_and_offline_scope(self):
        from PySide6.QtCore import QSettings, Qt
        from PySide6.QtWidgets import QApplication
        from main import Window, app
        from workspace import Workspace

        _app = QApplication.instance() or app()
        platform = self.devices[0].os
        names = ["sample_source", "sample", "suite-distill", "not-classified"]
        hosts = ["one", "two", "one", "one"]
        devices = []
        for name, host in zip(names, hosts):
            folder = self.root / name
            folder.mkdir()
            (folder / "same.py").write_text(name)
            devices.append(
                Device(
                    name,
                    platform,
                    str(folder),
                    host,
                    family="Demo A"
                    if name.startswith("sample")
                    else "Demo B"
                    if name.startswith("suite")
                    else "",
                )
            )
        self.idx.refresh(devices, self.progress, self.fake)

        def offline(d, mode, records=()):
            if d.ssh == "two":
                raise subprocess.TimeoutExpired("ssh", 1)
            return self.fake(d, mode, records)

        self.idx.refresh(devices, self.progress, offline)
        with patch.object(Workspace, "load", return_value=None):
            win = Window(QSettings(str(self.root / "group.ini"), QSettings.IniFormat))
            win.device_index = self.idx
            win.configured_devices = lambda: devices
            win.show_devices()
            win.device_filter.setText("same.py")
            row_titles = lambda: {
                win.device_tree.topLevelItem(i).text(0): win.device_tree.topLevelItem(i)
                for i in range(win.device_tree.topLevelItemCount())
            }
            self.assertEqual(set(row_titles()), {"全部范围", "one", "two"})
            self.assertEqual(win.device_table.rowCount(), 4)
            root_item = row_titles()["two"].child(0)
            win.device_tree.setCurrentItem(root_item)
            self.assertEqual(win.device_table.rowCount(), 1)
            self.assertIn("超时", root_item.text(1))
            win.device_view.setCurrentIndex(1)
            self.assertEqual(win.device_filter.text(), "same.py")
            self.assertEqual(
                win.device_tree.currentItem().data(0, Qt.UserRole), [devices[1].key]
            )
            self.assertEqual(win.device_table.rowCount(), 1)
            self.assertEqual(
                set(row_titles()),
                {"全部范围", "Demo A", "Demo B", "未分类"},
            )
            sample = row_titles()["Demo A"]
            self.assertEqual(sample.childCount(), 2)
            win.device_tree.setCurrentItem(sample)
            self.assertEqual(win.device_table.rowCount(), 2)
            self.assertTrue(
                any("超时" in win.device_table.item(i, 2).text() for i in range(2))
            )
            win.device_tree.setCurrentItem(row_titles()["全部范围"])
            self.assertEqual(win.device_table.rowCount(), 4)
            win.close()

    def test_ui_search_uses_index_and_simple_mode_retains_device_state(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication
        from main import Window, app
        from workspace import Workspace

        _app = QApplication.instance() or app()
        (self.a / "hello.py").write_text("# fixture", encoding="utf-8")
        self.idx.refresh(self.devices, self.progress, self.fake)
        with patch.object(Workspace, "load", return_value=None):
            win = Window(QSettings(str(self.root / "layout.ini"), QSettings.IniFormat))
            win.device_index = self.idx
            win.configured_devices = lambda: self.devices
            win.show_devices()
            win.device_filter.setText("hello")
            self.assertEqual(win.device_table.rowCount(), 1)
            self.assertEqual(win.device_table.item(0, 0).text(), "桌面")
            self.assertTrue(win.device_table.item(0, 1).text().endswith("hello.py"))
            self.assertEqual(win.device_table.item(0, 2).text(), "已索引")
            win.simple.setChecked(True)
            self.assertTrue(win.device_table.isColumnHidden(3))
            self.assertFalse(win.device_table.isColumnHidden(0))
            self.assertFalse(win.device_table.isColumnHidden(2))
            win.close()
