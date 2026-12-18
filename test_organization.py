import copy
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from device_index import load_devices
from organization import Organization, PlanConflict, scope_id


class OrganizationTests(unittest.TestCase):
    def setUp(self):
        f = TemporaryDirectory()
        self.addCleanup(f.cleanup)
        self.base = Path(f.name)
        self.cfg = self.base / "devices.json"
        self.docs = [
            {"name": "A", "os": "linux", "root": "/home/me/alpha", "ssh": "one"},
            {"name": "B", "os": "linux", "root": "/home/me/beta", "ssh": "two"},
            {
                "name": "C",
                "os": "linux",
                "root": "/home/me/pinned",
                "ssh": "two",
                "family": "我手工决定",
            },
        ]
        self.save_config()
        self.d = load_devices(self.cfg)
        self.org = Organization(self.base)
        with closing(sqlite3.connect(self.base / "devices.sqlite")) as db, db:
            db.execute(
                "CREATE TABLE device_snapshots(key TEXT PRIMARY KEY, scanned REAL, entries TEXT, failed REAL, reason TEXT)"
            )
            for d in self.d:
                db.execute(
                    "INSERT INTO device_snapshots VALUES(?,?,?,?,?)",
                    (d.key, 1, json.dumps([["src/main.py", 7, 19]]), None, None),
                )
        self.original = (self.base / "devices.sqlite").read_bytes()

    def save_config(self):
        self.cfg.write_text(json.dumps(self.docs), encoding="utf8")

    def proposal(self, *changes):
        s = self.org.state()
        return {
            "base_revision": s["revision"],
            "scope_signature": s["scope_signature"],
            "changes": [
                {"scope_id": scope_id(self.d[i]), "family": family}
                for i, family in changes
            ],
        }

    def test_read_preview_pins_and_never_write_legacy_index(self):
        state = self.org.state()
        self.assertEqual(len(state["scopes"]), 3)
        self.assertEqual(
            next(s for s in state["scopes"] if s["name"] == "C")["pinned"],
            "manual_config",
        )
        page = self.org.candidates("main", limit=2)
        self.assertEqual(len(page["records"]), 2)
        self.assertEqual(page["next_offset"], 2)
        later = self.org.candidates("main", offset=page["next_offset"], limit=2)
        self.assertEqual(len(later["records"]), 1)
        self.assertNotIn("body", later["records"][0])
        plan = self.org.preview(self.proposal((0, "项目甲")))
        self.assertEqual(plan["changes"][0]["before"], "未分类")
        self.assertEqual(plan["changes"][0]["after"], "项目甲")
        self.assertFalse(self.org.path.exists())
        self.assertEqual((self.base / "devices.sqlite").read_bytes(), self.original)
        for invalid in [self.proposal((2, "绕过")), self.proposal((0, "x"), (0, "y"))]:
            with self.assertRaises(PlanConflict):
                self.org.preview(invalid)
        invalid = self.proposal((0, "x"))
        invalid["changes"][0]["target_path"] = "/tmp/not-a-scope"
        with self.assertRaises(PlanConflict):
            self.org.preview(invalid)

    def test_tamper_idempotence_confirmed_pin_undo(self):
        plan = self.org.preview(self.proposal((0, "项目甲")))
        forged = copy.deepcopy(plan)
        forged["changes"][0]["after"] = "替换"
        for payload, token in [(forged, plan["plan_id"]), (plan, "wrong")]:
            with self.assertRaises(PlanConflict):
                self.org.apply_approved(payload, token)
        self.assertFalse(self.org.path.exists())
        key = plan["plan_id"]
        self.assertEqual(self.org.apply_approved(plan, key)["status"], "applied")
        self.assertEqual(
            Organization(self.base).apply_approved(plan, key)["status"],
            "already_applied",
        )
        self.assertEqual(
            next(d.family for d in self.org.viewed_devices() if d.name == "A"), "项目甲"
        )
        with self.assertRaises(PlanConflict):
            self.org.preview(self.proposal((0, "代理不能解锁")))
        self.assertEqual(
            Organization(self.base).undo_approved(key, key)["status"], "undone"
        )
        self.assertEqual(self.org.undo_approved(key, key)["status"], "already_undone")
        self.assertEqual(self.org.apply_approved(plan, key)["status"], "already_undone")
        self.assertEqual(
            next(d.family for d in self.org.viewed_devices() if d.name == "A"), ""
        )
        self.assertEqual((self.base / "devices.sqlite").read_bytes(), self.original)
        self.assertEqual(self.org.state()["revision"], 2)

    def test_stale_after_operator_change_and_never_undo_older_decision(self):
        first = self.org.preview(self.proposal((0, "第一个")))
        stale = self.org.preview(self.proposal((1, "过期预览")))
        self.org.apply_approved(first, first["plan_id"])
        with self.assertRaises(PlanConflict):
            self.org.apply_approved(stale, stale["plan_id"])
        second = self.org.preview(self.proposal((1, "第二个")))
        self.org.apply_approved(second, second["plan_id"])
        with self.assertRaises(PlanConflict):
            self.org.undo_approved(first["plan_id"], first["plan_id"])
        self.docs[1]["family"] = "人工重定"
        self.save_config()
        self.assertEqual(
            next(d.family for d in self.org.viewed_devices() if d.name == "B"),
            "人工重定",
        )
        with self.assertRaises(PlanConflict):
            self.org.undo_approved(second["plan_id"], second["plan_id"])

    def test_logical_ui_default_cancel_then_approved(self):
        from PySide6.QtCore import QSettings
        from PySide6.QtWidgets import QApplication

        from main import Window, app
        from workspace import Workspace

        _qt = QApplication.instance() or app()
        plan = self.org.preview(self.proposal((0, "逻辑项目族")))
        f = self.base / "plan.json"
        f.write_text(json.dumps(plan), encoding="utf8")
        with patch.object(Workspace, "load", return_value=None):
            w = Window(QSettings(str(self.base / "settings.ini"), QSettings.IniFormat))
            w.organization = self.org
            w.device_index.path = self.base / "devices.sqlite"
            with patch(
                "main.QFileDialog.getOpenFileName", return_value=(str(f), "JSON")
            ):
                with patch.object(w, "confirm_organization", return_value=False):
                    w.review_organization()
                self.assertFalse(self.org.path.exists())
                with patch.object(w, "confirm_organization", return_value=True):
                    w.review_organization()
            self.assertEqual(self.org.state()["revision"], 1)
            w.device_view.setCurrentIndex(1)
            titles = [
                w.device_tree.topLevelItem(i).text(0)
                for i in range(w.device_tree.topLevelItemCount())
            ]
            self.assertIn("逻辑项目族", titles)
            with patch.object(w, "confirm_organization", return_value=True):
                w.undo_organization()
            self.assertEqual(self.org.state()["revision"], 2)
            self.assertEqual((self.base / "devices.sqlite").read_bytes(), self.original)
            w.close()
