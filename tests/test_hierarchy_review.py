import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QLineEdit,
    QListWidget,
    QPushButton,
)

import archive
import catalog
import hierarchy
import hierarchy_review
import main
import review_data
import review_ui
from workspace import Workspace


class Decisions(unittest.TestCase):
    def setUp(self):
        p = Path.cwd() / "Projects"
        self.keys = [
            str(p),
            str(p / "Example"),
            str(p / "Example" / "src"),
            str(p / "Example-v2"),
            str(p / "Example - 副本"),
            str(p / "Example-tools"),
            str(p / "Archive" / "Example-v3"),
        ]
        self.parents = hierarchy.forest(self.keys, {})

    def test_nested_paths_and_prefixes_are_not_conflicts(self):
        root, app, src, version, copy, tools, elsewhere = self.keys
        reasons, hints = hierarchy.assess(self.parents, {}, {})
        self.assertEqual(set(reasons), {version, copy})
        self.assertEqual(self.parents[src], app)
        self.assertEqual(hints[version][0], app)
        self.assertEqual(hints[copy][0], app)
        self.assertNotIn(tools, reasons)
        self.assertNotIn(elsewhere, reasons)
        self.assertEqual(self.parents[version], root)

    def test_agreement_and_conflicts_preserve_manual_rules(self):
        root, app, src, version, copy, tools, other = self.keys
        pins = {copy: "", tools: src}
        parents = hierarchy.forest(self.keys, pins)
        advice = {
            version: (root, "一致"),
            src: ("", "顶层"),
            copy: (root, "已锁定"),
            app: (src, "下级"),
            other: ("unknown", "不存在"),
            tools: ("", "不覆盖"),
        }
        reasons, hints = hierarchy.assess(parents, pins, advice)
        self.assertEqual(list(reasons), [src])
        self.assertEqual(hints[src][0], "")
        self.assertEqual(pins, {copy: "", tools: src})
        self.assertEqual(parents[copy], "")

    def test_broken_pin_and_cut_edge_require_attention(self):
        root, app, src = self.keys[:3]
        pins = {app: src, root: "unknown"}
        parents = hierarchy.forest([root, app, src], pins)
        reasons, hints = hierarchy.assess(parents, pins, {src: ("", "同意")})
        self.assertEqual(set(reasons), {src, root})
        self.assertFalse(hints)

    def test_model_reply_cannot_choose_descendants_unseen_or_duplicate_ids(self):
        keys = self.keys
        ids = dict(enumerate(["", *keys]))
        raw = json.dumps(
            [
                [1, 2, "下级"],
                [2, 2, "自身"],
                [3, 0, "顶层"],
                [4, 1, "重复"],
                [4, 2, "重复"],
                [5, 100, "越界"],
                [6, False, "非法"],
                [7, 0, "未选"],
            ]
        )
        rows = hierarchy_review._parse(raw, ids, keys[:6], self.parents)
        self.assertEqual(rows, {keys[2]: ("", "顶层")})

    def test_batch_pages_allow_only_supplied_ids_and_no_raw_paths(self):
        keys = [str(Path.cwd() / f"Test-{i}") for i in range(55)]
        parents = hierarchy.forest(keys, {})
        captions = {g: Path(g).name + r" | C:\private\secrets" for g in keys}
        prompts = []

        def model(_, raw):
            payload = json.loads(raw)
            self.assertNotIn("private", raw)
            self.assertNotIn(str(Path.cwd()), raw)
            self.assertLessEqual(len(payload["projects"]), 40)
            prompts.append(payload)
            return json.dumps([[i, 0, "保留"] for i, _, _ in payload["review"]])

        result, errors = hierarchy_review.analyze(
            keys[-10:], parents, captions, {}, model, lambda _: None
        )
        self.assertEqual(set(result), set(keys[-10:]))
        self.assertFalse(errors)
        self.assertEqual(len(prompts), 2)
        for bad in ("garbage", "[]", "{}"):
            result, _ = hierarchy_review.analyze(
                keys[:3], parents, captions, {}, lambda *_: bad, lambda _: None
            )
            self.assertEqual(result, {})


class ReviewWindow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or main.app()

    def setUp(self):
        temp = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        store = base / "index"
        for module in (archive, main):
            stub = patch.object(module, "STORE", store)
            stub.start()
            self.addCleanup(stub.stop)
        p = base / "Projects"
        self.root, self.app, self.version, self.copy, self.pinned = [
            str(k) for k in (p, p / "App", p / "App-v1", p / "App - 副本", p / "App-v3")
        ]
        rows = []
        for key in (self.root, self.app, self.version, self.copy, self.pinned):
            file = Path(key) / "note.txt"
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("test", encoding="utf8")
            rows.append(
                catalog.Entry(path=str(file), n=4, stamp=1, kind="文档", group=key)
            )
        cat = catalog.Catalog(
            roots=[self.root], agents=[], items=rows, parents={self.pinned: ""}
        )
        Workspace().commit(cat)
        self.w = main.Window(QSettings(str(base / "ui.ini"), QSettings.IniFormat))
        self.addCleanup(self.w.close)

    def test_focus_filtered_selection_and_empty_hub(self):
        w = self.w
        self.assertEqual(set(w.pending_keys), {self.version, self.copy})
        entries = []
        review_data.hierarchy(w, entries.append)
        self.assertEqual({e.ref for e in entries}, set(w.pending_keys))
        self.assertTrue(all(e.after == self.app for e in entries))
        version = w.storage.peek()

        def inspect(dialog):
            items = dialog.findChild(QListWidget)
            self.assertEqual(items.count(), 2)
            items.selectAll()
            self.assertEqual(len(items.selectedItems()), 2)
            dialog.findChild(QLineEdit).setText("App-v1")
            self.assertEqual(len(items.selectedItems()), 1)
            btn = next(
                b
                for b in dialog.findChildren(QPushButton)
                if b.text().startswith("接受建议")
            )
            self.assertEqual(btn.text(), "接受建议（1）")
            dialog.findChild(QLineEdit).clear()
            dialog.findChild(QComboBox).setCurrentIndex(2)
            self.assertEqual(items.count(), 1)
            self.assertFalse(btn.isEnabled())
            return QDialog.Rejected

        with patch.object(QDialog, "exec", inspect):
            w.pending(focus=self.copy)
        w.recommendations = {k: (self.root, "目录一致") for k in w.pending_keys}
        with patch.object(review_data, "collect", return_value=([], [])):
            hub = review_ui.ReviewDialog(w)
        self.assertFalse(w.pending_keys)
        self.assertTrue(hub.hierarchy_button.isEnabled())
        hub.hierarchy_button.click()
        self.assertEqual(hub.target, ("hierarchy_list", None))
        self.assertEqual(version, w.storage.peek())

    def test_batch_suggestions_and_keep_are_one_reversible_entry(self):
        w = self.w
        for suggested, target in ((True, self.app), (False, self.root)):
            with (
                patch.object(QDialog, "exec", return_value=QDialog.Accepted),
                patch.object(
                    w,
                    "task",
                    side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
                ),
            ):
                w.confirm_hierarchy(QDialog(w), list(w.pending_keys), suggested)
            self.assertEqual(
                w.cat.parents,
                {self.pinned: "", self.version: target, self.copy: target},
            )
            self.assertEqual(Workspace().load().parents, w.cat.parents)
            self.assertFalse(w.pending_keys)
            changes = [r for r in w.storage.history() if r[-1] == "pending"]
            self.assertEqual(len(changes), 1)
            w.install(w.storage.resolve(w.cat, changes[0][0], False), False)
            self.assertEqual(w.cat.parents, {self.pinned: ""})
            self.assertEqual(len(w.pending_keys), 2)
            self.assertTrue(
                all(Path(e.path).read_text() == "test" for e in w.cat.items)
            )

    def test_cancel_stale_and_cyclic_batch_never_partially_apply(self):
        w = self.w
        with (
            patch.object(QDialog, "exec", return_value=QDialog.Rejected),
            patch.object(w, "task") as task,
        ):
            w.confirm_hierarchy(QDialog(w), list(w.pending_keys), True)
            task.assert_not_called()
        for changes in (
            {self.version: self.copy, self.copy: self.version},
            {self.pinned: self.app},
            {self.root: self.copy},
            {self.copy: "missing"},
        ):
            with self.assertRaises(ValueError):
                hierarchy.prepare_batch(w.cat, w.groups, w.parents, changes)
        other = Workspace()
        other.commit(other.load())
        with (
            patch.object(QDialog, "exec", return_value=QDialog.Accepted),
            patch.object(
                w,
                "task",
                side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "另一窗口"):
                w.confirm_hierarchy(QDialog(w), list(w.pending_keys), True)
        self.assertFalse(w.storage.history())
        self.assertEqual(w.cat.parents, {self.pinned: ""})
        self.assertEqual(Workspace().load().parents, w.cat.parents)

    def test_analysis_needs_consent_and_does_not_commit(self):
        w = self.w
        version = w.storage.peek()
        calls = []

        def model(_, payload):
            calls.append(payload)
            review = json.loads(payload)["review"]
            return json.dumps([[g, current, "保留"] for g, current, _ in review])

        with (
            patch.object(w, "model_for", return_value={"url": "test", "model": "test"}),
            patch.object(main.mp, "adapter", return_value=model),
            patch.object(w, "confirm_model_send", side_effect=[False, True]),
            patch.object(
                w,
                "task",
                side_effect=lambda n, run, done, **kw: done(run(lambda _: None)),
            ),
            patch.object(w, "pending"),
        ):
            w.analyze_hierarchy(QDialog(w), list(w.pending_keys))
            self.assertFalse(calls)
            w.analyze_hierarchy(QDialog(w), [*w.pending_keys, self.pinned])
        self.assertEqual(len(calls), 1)
        self.assertFalse(w.pending_keys)
        self.assertEqual(set(w.recommendations), {self.copy, self.version})
        self.assertEqual(w.storage.peek(), version)
        self.assertEqual(w.cat.parents, {self.pinned: ""})
