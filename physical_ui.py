"""Owner UI for scoped physical moves; never opened/scanned automatically."""

import time
import sqlite3
from pathlib import Path, PureWindowsPath

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QTreeWidgetItemIterator,
    QVBoxLayout,
    QWidget,
)
from physical import MoveHold, MoveStore

STATUS = {
    "intent": "中断需核对",
    "moved": "已移动 · 可撤回",
    "accepted": "已认可",
    "rolled_back": "已回退",
    "not_moved": "未移动",
    "conflict": "冲突 · 需你决定",
    "arranged_pending": "已安排 · 可撤回",
    "arranged_accepted": "收件箱安排已认可",
}
KINDS = {
    "move": "移动",
    "rollback": "回退",
    "evacuate": "收入冲突文件",
    "arrange": "从收件箱安排",
}
TREE_STATUS = {
    **STATUS,
    "intent": "需核对",
    "moved": "可撤回",
    "conflict": "有冲突",
    "arranged_pending": "待认可",
    "arranged_accepted": "已认可",
}


def caption(value):
    x = QLabel(value)
    x.setTextFormat(Qt.PlainText)
    x.setWordWrap(True)
    return x


def button(text, call):
    b = QPushButton(text)
    b.clicked.connect(call)
    return b


class PhysicalPage(QWidget):
    def __init__(self, db, owner=None):
        super().__init__(owner)
        self.setObjectName("physicalPage")
        self.store = MoveStore(db)
        self.scope = ""
        self.by_id = {}
        self.moving = False
        body = QVBoxLayout(self)
        body.setContentsMargins(18, 16, 18, 12)
        body.setSpacing(9)

        header = QFrame()
        header.setObjectName("physicalHeader")
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(15, 12, 15, 12)
        header_layout.setSpacing(4)
        mark = caption("ATLAS  /  本地实体整理")
        mark.setObjectName("physicalEyebrow")
        headline = QHBoxLayout()
        title = caption("整理结果")
        title.setObjectName("physicalTitle")
        headline.addWidget(title, 1)
        self.scope_combo = QComboBox()
        self.scope_combo.setMinimumWidth(180)
        self.scope_combo.setToolTip("快速切换已启用的实体整理工作区")
        self.scope_combo.currentIndexChanged.connect(self.choose_existing_scope)
        headline.addWidget(self.scope_combo)
        self.disable_btn = button("暂停试行", self.close_scope)
        headline.addWidget(self.disable_btn)
        enable = button("选择工作区…", self.enable)
        enable.setObjectName("physicalPrimary")
        headline.addWidget(enable)
        self.scope_label = caption("未启用实体整理。可先选一个较小的本机目录。")
        self.scope_label.setObjectName("physicalSub")
        self.scope_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        header_layout.addWidget(mark)
        header_layout.addLayout(headline)
        header_layout.addWidget(self.scope_label)
        body.addWidget(header)

        self.totals_bar = QWidget()
        totals = QHBoxLayout(self.totals_bar)
        totals.setContentsMargins(0, 0, 0, 0)
        totals.setSpacing(7)
        self.chips = {}
        for key, title, tone, tip in (
            (
                "pending",
                "可撤回",
                "warn",
                "已移动、仍可撤回的操作；无需逐项认可才能继续",
            ),
            ("blockers", "需你决定", "danger", "中断待核对或已记录冲突，不会自动重放"),
            ("accepted", "已认可", "ok", "已进入检查点的移动"),
            ("inbox", "收件箱", "plain", "回退冲突中保全、尚待安排或确认的文件"),
            ("checkpoint", "检查点", "plain", "经用户认可的最新逻辑检查点"),
        ):
            card = QFrame()
            card.setObjectName("physicalChip")
            card.setToolTip(tip)
            flow = QVBoxLayout(card)
            flow.setContentsMargins(10, 5, 10, 5)
            flow.setSpacing(0)
            name = caption(title)
            name.setObjectName("physicalChipName")
            value = caption("0")
            value.setObjectName("physicalChipNumber")
            value.setProperty("tone", tone)
            value.setAccessibleName(title + "：0")
            flow.addWidget(name)
            flow.addWidget(value)
            totals.addWidget(card, 1)
            self.chips[key] = (title, value)
        body.addWidget(self.totals_bar)
        self.notes = caption("")
        self.notes.setObjectName("physicalSub")
        self.notes.setVisible(False)
        body.addWidget(self.notes)

        self.form_toggle = self.disclosure("试行移动一项", self.toggle_move_form)
        body.addWidget(self.form_toggle, 0, Qt.AlignLeft)
        self.move_form = QFrame()
        self.move_form.setObjectName("physicalPane")
        form = QFormLayout(self.move_form)
        form.setContentsMargins(12, 9, 12, 9)
        self.project = QLineEdit()
        self.project.setPlaceholderText("例如：作业研究")
        self.batch = QLineEdit()
        self.batch.setPlaceholderText("例如：第一批材料")
        self.source = QLineEdit()
        self.source.setPlaceholderText("工作区内已有的普通文件")
        self.dest = QLineEdit()
        self.dest.setPlaceholderText("工作区内新路径，父目录须已存在")
        form.addRow("项目", self.project)
        form.addRow("批次", self.batch)
        src_row = QHBoxLayout()
        src_row.setContentsMargins(0, 0, 0, 0)
        src_row.addWidget(self.source, 1)
        self.source_browse = button("浏览…", self.browse_source)
        src_row.addWidget(self.source_browse)
        dst_row = QHBoxLayout()
        dst_row.setContentsMargins(0, 0, 0, 0)
        dst_row.addWidget(self.dest, 1)
        self.dest_browse = button("浏览…", self.browse_dest)
        dst_row.addWidget(self.dest_browse)
        form.addRow("来源相对路径", src_row)
        form.addRow("目标相对路径", dst_row)
        self.start_btn = button("移动这一项", self.start)
        form.addRow("", self.start_btn)
        body.addWidget(self.move_form)
        self.move_form.hide()

        self.split = QSplitter(Qt.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.split.setHandleWidth(8)
        body.addWidget(self.split, 1)

        left = QFrame()
        left.setObjectName("physicalPane")
        ll = QVBoxLayout(left)
        ll.setContentsMargins(10, 10, 10, 8)
        ll.setSpacing(6)
        index_title = caption("项目与批次")
        index_title.setObjectName("physicalPanelTitle")
        ll.addWidget(index_title)
        self.find = QLineEdit()
        self.find.setPlaceholderText("搜索项目、批次或文件名")
        self.find.setAccessibleName("搜索整理记录")
        self.find.setClearButtonEnabled(True)
        self.find.textChanged.connect(lambda _: self.repaint_items())
        ll.addWidget(self.find)
        focus_search = QShortcut(QKeySequence("Ctrl+F"), self)
        focus_search.setContext(Qt.WidgetWithChildrenShortcut)
        focus_search.activated.connect(self.find.setFocus)
        self.filter = QComboBox()
        self.filter.addItems(["需要复核", "收件箱", "全部记录"])
        self.filter.setAccessibleName("按状态筛选整理记录")
        self.filter.currentIndexChanged.connect(lambda _: self.repaint_items())
        ll.addWidget(self.filter)
        self.count = caption("")
        self.count.setObjectName("physicalSub")
        ll.addWidget(self.count)
        self.tree = QTreeWidget()
        self.tree.setObjectName("physicalTree")
        self.tree.setAccessibleName("项目与批次记录")
        self.tree.setHeaderLabels(["项目 / 批次 / 操作", "状态"])
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.itemSelectionChanged.connect(self.selection)
        ll.addWidget(self.tree, 1)
        self.tree_empty = caption("")
        self.tree_empty.setObjectName("physicalImpact")
        ll.addWidget(self.tree_empty)
        self.split.addWidget(left)

        right = QFrame()
        right.setObjectName("physicalPane")
        rl = QVBoxLayout(right)
        rl.setContentsMargins(11, 10, 11, 8)
        rl.setSpacing(6)

        sc = QScrollArea()
        sc.setObjectName("physicalScroll")
        sc.setWidgetResizable(True)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        panel = QWidget()
        panel.setObjectName("physicalScrollBody")
        dl = QVBoxLayout(panel)
        dl.setContentsMargins(2, 2, 3, 2)
        dl.setSpacing(8)
        self.detail_title = caption("先从项目或批次选一条")
        self.detail_title.setObjectName("physicalSelected")
        self.badge = caption("")
        self.badge.setObjectName("physicalBadge")
        self.context = caption("")
        self.context.setObjectName("physicalSub")
        dl.addWidget(self.badge, 0, Qt.AlignLeft)
        dl.addWidget(self.detail_title)
        dl.addWidget(self.context)

        self.compare = QWidget()
        self.compare_layout = QBoxLayout(QBoxLayout.LeftToRight, self.compare)
        self.compare_layout.setContentsMargins(0, 0, 0, 0)
        self.compare_layout.setSpacing(7)
        self.before = self.path_cell("移动前", "physicalBefore")
        self.after = self.path_cell("移动后", "physicalAfter")
        self.compare_layout.addWidget(self.before[0], 1)
        self.compare_layout.addWidget(self.after[0], 1)
        dl.addWidget(self.compare)
        self.impact = caption("")
        self.impact.setObjectName("physicalImpact")
        dl.addWidget(self.impact)
        self.details_toggle = self.disclosure("查看完整路径和日志", self.toggle_details)
        dl.addWidget(self.details_toggle, 0, Qt.AlignLeft)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setAccessibleName("完整路径和操作日志")
        self.detail.setMinimumHeight(115)
        self.detail.setMaximumHeight(185)
        dl.addWidget(self.detail)
        self.detail.hide()
        dl.addStretch(1)
        sc.setWidget(panel)
        rl.addWidget(sc, 1)

        actions = QHBoxLayout()
        self.accept_btn = button("认可此结果", self.adopt)
        self.accept_btn.setObjectName("physicalPrimary")
        self.back_btn = button("撤回…", self.rollback)
        self.check_btn = button("核对两端", self.reconcile)
        self.check_btn.setObjectName("physicalPrimary")
        self.draft_btn = button("编辑草案…", self.edit_draft)
        self.arrange_btn = button("审核安排…", self.arrange)
        actions.addStretch(1)
        for b in (
            self.check_btn,
            self.draft_btn,
            self.arrange_btn,
            self.back_btn,
            self.accept_btn,
        ):
            actions.addWidget(b)
        rl.addLayout(actions)
        self.split.addWidget(right)
        self.split.setStretchFactor(0, 1)
        self.split.setStretchFactor(1, 2)
        self.split.setSizes([300, 580])
        self.refresh_scopes()
        self.reload()

    def set_simple_mode(self, enabled):
        self.totals_bar.setHidden(enabled)
        self.count.setHidden(enabled)

    def refresh_scopes(self):
        try:
            scopes = self.store.scopes() if self.store.path.exists() else []
        except (MoveHold, OSError, sqlite3.Error):
            scopes = []
        self.scope_combo.blockSignals(True)
        try:
            self.scope_combo.clear()
            self.scope_combo.addItem("已启用工作区…", "")
            for sc in scopes:
                self.scope_combo.addItem(sc, sc)
            idx = self.scope_combo.findData(self.scope) if self.scope else 0
            self.scope_combo.setCurrentIndex(max(0, idx))
        finally:
            self.scope_combo.blockSignals(False)

    def choose_existing_scope(self):
        chosen = self.scope_combo.currentData()
        if not chosen or chosen == self.scope:
            return
        self.scope = chosen
        for field in (self.project, self.batch, self.source, self.dest):
            field.clear()
        self.scope_label.setText(chosen)
        self.notify("已切换至已启用工作区。未自动扫描或移动任何文件。")
        self.reload()

    def browse_source(self):
        if not self.scope:
            return
        chosen, _ = QFileDialog.getOpenFileName(self, "选择来源文件", self.scope)
        if not chosen:
            return
        try:
            rel = Path(chosen).relative_to(Path(self.scope)).as_posix()
        except ValueError:
            self.notify("请选择当前工作区内的文件。", error=True)
            return
        self.source.setText(rel)

    def browse_dest(self):
        if not self.scope:
            return
        chosen = QFileDialog.getExistingDirectory(self, "选择目标目录", self.scope)
        if not chosen:
            return
        try:
            rel_dir = Path(chosen).relative_to(Path(self.scope)).as_posix()
        except ValueError:
            self.notify("请选择当前工作区内的目标目录。", error=True)
            return
        name = (
            Path(self.source.text().strip()).name if self.source.text().strip() else ""
        )
        if rel_dir == ".":
            self.dest.setText(name)
        else:
            self.dest.setText(f"{rel_dir}/{name}" if name else rel_dir)

    @staticmethod
    def disclosure(title, fn):
        control = QToolButton()
        control.setObjectName("physicalDisclosure")
        control.setText(title)
        control.setCheckable(True)
        control.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        control.setArrowType(Qt.RightArrow)
        control.toggled.connect(fn)
        return control

    @staticmethod
    def path_cell(heading, object_name):
        card = QFrame()
        card.setObjectName(object_name)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(10, 7, 10, 7)
        layout.setSpacing(2)
        title = caption(heading)
        title.setObjectName("physicalSub")
        value = caption("")
        value.setObjectName("physicalFileName")
        folder = caption("")
        folder.setObjectName("physicalSub")
        layout.addWidget(title)
        layout.addWidget(value)
        layout.addWidget(folder)
        return card, title, value, folder

    def toggle_move_form(self, expanded):
        self.form_toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.move_form.setVisible(expanded)

    def toggle_details(self, expanded):
        self.details_toggle.setArrowType(Qt.DownArrow if expanded else Qt.RightArrow)
        self.detail.setVisible(expanded)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        narrow = event.size().width() < 720
        self.compare_layout.setDirection(
            QBoxLayout.TopToBottom if narrow else QBoxLayout.LeftToRight
        )
        orientation = Qt.Vertical if event.size().width() < 615 else Qt.Horizontal
        if self.split.orientation() != orientation:
            self.split.setOrientation(orientation)
            self.split.setSizes(
                [250, 380] if orientation == Qt.Vertical else [285, 555]
            )
            QTimer.singleShot(0, self.scroll_selected)

    def scroll_selected(self):
        item = self.tree.currentItem()
        if item:
            self.tree.scrollToItem(item)

    def ask(self, title, message):
        return (
            QMessageBox.question(
                self, title, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            )
            == QMessageBox.Yes
        )

    def notify(self, message, error=False):
        self.notes.setText(message)
        self.notes.setVisible(bool(message))
        if error:
            QMessageBox.warning(self, "未完成", message)

    def safe_call(self, fn):
        try:
            return fn()
        except (MoveHold, OSError, sqlite3.Error) as exc:
            self.notify(str(exc)[:240], error=True)
            return None

    def enable(self):
        folder = QFileDialog.getExistingDirectory(self, "选择 Windows 本机试行目录")
        if not folder:
            return
        if self.ask(
            "启用实体整理试行",
            f"确认仅对以下单卷目录启用？\n{folder}\n\n"
            "只有手动点击移动的普通文件才会被改位置。"
            "将逐个记录改动前身份与位置；无覆盖、无永久删除。",
        ):
            scope = self.safe_call(lambda: self.store.enable(folder))
            if scope:
                if self.scope != scope:
                    for field in (self.project, self.batch, self.source, self.dest):
                        field.clear()
                self.scope = scope
                self.scope_label.setText(scope)
                self.refresh_scopes()
                self.notify("范围已启用。未自动扫描或移动任何文件。")
                self.reload()

    def close_scope(self):
        self.scope = ""
        self.scope_label.setText("未启用实体整理。可先选一个较小的本机目录。")
        self.refresh_scopes()
        self.notify("已关闭试行，账本已保留。")
        self.reload()

    def start(self):
        if not self.scope:
            return

        def run():
            id = self.store.queue_move(
                self.scope,
                self.project.text(),
                self.batch.text(),
                self.source.text(),
                self.dest.text(),
            )
            status = self.store.execute(id)
            self.notify(f"操作 #{id}：" + STATUS[status] + "。确认前可回退。")
            self.reload(id)

        self.safe_call(run)

    def reload(self, focus=None):
        current = self.selected()
        try:
            rev, rows = self.store.listing(self.scope)
        except (MoveHold, OSError, sqlite3.Error) as exc:
            self.notify("账本暂不可读：" + str(exc)[:160])
            rev, rows = 0, []
        self.by_id = {r["id"]: r for r in rows}
        ordinary = [r for r in rows if r["kind"] in ("move", "arrange")]
        values = {
            "pending": sum(r["status"] == "moved" for r in ordinary),
            "blockers": sum(r["status"] in ("intent", "conflict") for r in rows),
            "accepted": sum(r["status"] == "accepted" for r in ordinary),
            "inbox": sum(
                r["kind"] == "evacuate" and r["status"] in ("moved", "arranged_pending")
                for r in rows
            ),
            "checkpoint": rev,
        }
        for key, (name, label_) in self.chips.items():
            label_.setText(str(values[key]))
            label_.setAccessibleName(f"{name}：{values[key]}")
        self.disable_btn.setEnabled(bool(self.scope))
        self.start_btn.setEnabled(bool(self.scope))
        self.source_browse.setEnabled(bool(self.scope))
        self.dest_browse.setEnabled(bool(self.scope))
        self.form_toggle.setEnabled(bool(self.scope))
        if not self.scope:
            self.form_toggle.setChecked(False)
        target = focus if focus is not None else current["id"] if current else None
        self.repaint_items(target)

    def repaint_items(self, focus=None):
        old = self.tree.currentItem()
        old_key = (
            ("action", self.selected()["id"])
            if self.selected()
            else old.data(0, Qt.UserRole + 1)
            if old
            else None
        )
        if focus is not None:
            old_key = ("action", focus)
        old_key = tuple(old_key) if old_key is not None else None
        expanded = set()
        iterator = QTreeWidgetItemIterator(self.tree)
        while iterator.value():
            item = iterator.value()
            if item.isExpanded() and (key := item.data(0, Qt.UserRole + 1)) is not None:
                expanded.add(tuple(key))
            iterator += 1
        self.tree.blockSignals(True)
        total = 0
        try:
            self.tree.clear()
            branches = {}
            selector = self.filter.currentIndex()
            words = self.find.text().casefold().split()
            chosen = None
            for r in self.by_id.values():
                kind, state = r["kind"], r["status"]
                if selector == 0 and not (
                    state in ("intent", "conflict")
                    or state == "moved"
                    and kind in ("move", "arrange")
                ):
                    continue
                if selector == 1 and not (
                    kind == "evacuate"
                    and state
                    in ("moved", "arranged_pending", "arranged_accepted", "conflict")
                ):
                    continue
                name = PureWindowsPath(r["destination"]).name
                terms = f"{r['project']} {r['batch']} {name} #{r['id']} {STATUS[state]}".casefold()
                if not all(w in terms for w in words):
                    continue
                total += 1
                if r["project"] not in branches:
                    p = QTreeWidgetItem([r["project"], ""])
                    pkey = ("project", r["project"])
                    p.setData(0, Qt.UserRole + 1, pkey)
                    p.setFont(0, self.emphasis())
                    self.tree.addTopLevelItem(p)
                    p.setExpanded(pkey in expanded or bool(words))
                    branches[r["project"]] = (p, {})
                    if pkey == old_key:
                        chosen = p
                p, groups = branches[r["project"]]
                if r["batch"] not in groups:
                    group = QTreeWidgetItem([r["batch"], ""])
                    gkey = ("batch", r["project"], r["batch"])
                    group.setData(0, Qt.UserRole + 1, gkey)
                    p.addChild(group)
                    group.setExpanded(gkey in expanded or bool(words))
                    groups[r["batch"]] = group
                    if gkey == old_key:
                        chosen = group
                group = groups[r["batch"]]
                item = QTreeWidgetItem([f"{KINDS[kind]} · {name}", TREE_STATUS[state]])
                item.setData(0, Qt.UserRole, r["id"])
                item.setToolTip(
                    0, f"#{r['id']} · {r['project']} / {r['batch']} · {name}"
                )
                item.setToolTip(1, STATUS[state])
                if state in ("intent", "conflict"):
                    item.setForeground(1, QColor("#8a3731"))
                elif state in ("accepted", "arranged_accepted"):
                    item.setForeground(1, QColor("#176552"))
                elif state == "moved":
                    item.setForeground(1, QColor("#78480e"))
                group.addChild(item)
                if old_key == ("action", r["id"]):
                    p.setExpanded(True)
                    group.setExpanded(True)
                    chosen = item

            for p, groups in branches.values():
                p.setText(1, f"{sum(b.childCount() for b in groups.values())} 项")
                for b in groups.values():
                    b.setText(1, f"{b.childCount()} 项")
            if chosen is not None:
                self.tree.setCurrentItem(chosen)
            self.tree.setUpdatesEnabled(True)
        finally:
            self.tree.blockSignals(False)
        self.tree.setVisible(total > 0)
        self.tree_empty.setVisible(total == 0)
        if not self.scope:
            msg = "先选择并启用一个本机工作区。未启用时不会移动任何文件。"
        elif self.find.text().strip():
            msg = "没有符合搜索词的记录。可以清空搜索，或切换状态筛选。"
        elif self.filter.currentIndex() == 1:
            msg = "收件箱为空。回退遇到占位时，只有经你确认的保全动作才会出现在这里。"
        else:
            msg = "这里暂时没有记录。你可以试行一项移动，或查看全部记录。"
        self.tree_empty.setText(msg)
        self.count.setText(
            f"当前显示 {total} 项 · 检查点 {self.chips['checkpoint'][1].text()}"
        )
        self.selection()

    def emphasis(self):
        font = self.tree.font()
        font.setWeight(QFont.Weight.DemiBold)
        return font

    def selected(self):
        it = self.tree.currentItem()
        return self.by_id.get(it.data(0, Qt.UserRole)) if it else None

    def badge_mode(self, text, tone="plain"):
        self.badge.setText(text)
        self.badge.setVisible(bool(text))
        self.badge.setProperty("tone", tone)
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)

    def part(self, cell, path, title):
        _, head, value, folder = cell
        p = PureWindowsPath(path)
        head.setText(title)
        value.setText(p.name or path)
        labels = p.parts[:-1]
        folder.setText(
            ("… / " if len(labels) > 2 else "") + " / ".join(labels[-2:])
            if labels
            else "工作区根目录"
        )
        value.setToolTip(path)
        folder.setToolTip(path)

    def impact_for(self, r):
        if r["status"] == "moved" and r["kind"] in ("move", "arrange"):
            chain = []
            seen = {r["id"]}
            prior = r["parent"]
            while prior and prior not in seen:
                step = self.by_id.get(prior)
                if (
                    not step
                    or step["file_id"] != r["file_id"]
                    or step["status"] != "moved"
                ):
                    break
                chain.append(step)
                seen.add(prior)
                prior = step["parent"]
            children = [
                row
                for row in self.by_id.values()
                if row["parent"] == r["id"]
                and row["status"] in ("moved", "accepted", "intent", "conflict")
            ]
            if children:
                ids = "、".join("#" + str(c["id"]) for c in children[:6])
                return (
                    f"同一文件还有后续操作 {ids}。先处理后续结果；从这里不能直接撤回。"
                )
            predecessors = "、".join("#" + str(step["id"]) for step in chain[:8])
            approval = (
                f"认可时同时纳入同一文件的前序 {predecessors}。"
                if chain
                else "认可时只纳入这一项。"
            )
            return approval + "同批次其他文件不受影响。撤回会先核对两处，遇占位会停下。"
        if r["status"] in ("intent", "conflict"):
            return "此项未完全核实。不会自动重放或覆盖任何位置。可核对两端，冲突时保留现状。"
        if r["kind"] == "evacuate":
            return "这是回退冲突中保全的文件。安排建议只是草案；审核后才移动，不覆盖。"
        if r["status"] == "accepted":
            return "已纳入检查点。试行版不会撤回或再次搬动该已认可文件。"
        return "历史记录，仅供核对。"

    def selection(self):
        r = self.selected()
        move = bool(r and r["status"] == "moved" and r["kind"] in ("move", "arrange"))
        inbox = bool(r and r["kind"] == "evacuate" and r["status"] == "moved")
        enabled = (
            (self.accept_btn, move),
            (self.back_btn, move),
            (self.check_btn, bool(r and r["status"] == "intent")),
            (self.draft_btn, inbox),
            (self.arrange_btn, bool(inbox and r["proposed"])),
        )
        for b, yes in enabled:
            b.setVisible(yes)
            b.setEnabled(yes)
        self.details_toggle.setVisible(bool(r))
        self.detail.setVisible(bool(r) and self.details_toggle.isChecked())
        self.compare.setVisible(bool(r))
        if not r:
            item = self.tree.currentItem()
            key = item.data(0, Qt.UserRole + 1) if item else None
            if key:
                family = [
                    row
                    for row in self.by_id.values()
                    if row["project"] == key[1]
                    and (len(key) < 3 or row["batch"] == key[2])
                ]
                name = key[-1]
                pending = sum(
                    row["kind"] in ("move", "arrange") and row["status"] == "moved"
                    for row in family
                )
                accepted = sum(row["status"] == "accepted" for row in family)
                blocked = sum(row["status"] in ("intent", "conflict") for row in family)
                self.badge_mode("批次概览" if len(key) == 3 else "项目概览")
                self.detail_title.setText(name)
                self.context.setText(
                    f"{len(family)} 条记录 · 可撤回 {pending} · 需你决定 {blocked} · 已认可 {accepted}"
                )
                self.impact.setText(
                    "展开后选择一条操作。查看项目或批次不会一次性认可或撤回整组文件。"
                )
            else:
                self.badge_mode("")
                self.detail_title.setText("先从项目或批次选一条")
                self.context.setText(
                    "这里会并排显示移动前后的位置、可撤回状态和影响范围。"
                )
                self.impact.setText(
                    "查看记录不会移动文件。普通移动不必逐条认可；要保留当前结果时再推进检查点。"
                )
            self.detail.clear()
            return

        status = r["status"]
        kind = r["kind"]
        tone = (
            "danger"
            if status in ("intent", "conflict")
            else "ok"
            if status in ("accepted", "arranged_accepted")
            else "warn"
            if status == "moved"
            else "plain"
        )
        title = "收件箱 · 已保全" if inbox else STATUS[status]
        self.badge_mode(title, tone)
        self.detail_title.setText(PureWindowsPath(r["destination"]).name)
        self.context.setText(
            f"#{r['id']} · {r['project']} / {r['batch']} · {KINDS[kind]}"
        )
        self.part(self.before, r["source"], "移动前")
        self.part(
            self.after,
            r["destination"],
            "拟到位置"
            if status in ("intent", "conflict", "not_moved")
            else "历史目标"
            if status == "rolled_back"
            else "移动后",
        )
        self.impact.setText(self.impact_for(r))
        self.detail.setPlainText(
            f"来源：{Path(r['scope']) / r['source']}\n目标：{Path(r['scope']) / r['destination']}\n"
            f"真实前序：{r['parent'] or '无'} · 相关操作：{r['relates'] or '无'}\n"
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['created']))}\n"
            f"安排草案：{r['proposed'] or '无'}\n{r['note']}"
        )

    def adopt(self):
        r = self.selected()
        if not r or not self.ask(
            "确认移动结果",
            f"确认 #{r['id']} 的结果 {r['destination']}？\n仅确认实际前序，同批次独立操作仍待复核。",
        ):
            return

        def run():
            ids, cp = self.store.accept(r["id"])
            self.notify(f"检查点推进至 {cp}；已确认 " + "、".join(f"#{i}" for i in ids))
            self.reload()

        self.safe_call(run)

    def rollback(self):
        r = self.selected()
        if not r:
            return

        def run():
            old, occupant = self.store.inspect_rollback(r["id"])
            if occupant is not None:
                if not self.ask(
                    "原位置被占用",
                    f"原位置：{old}\n占位文件：{occupant[2]} 字节。是否将它搬进可恢复收件箱，再尝试回退？"
                    "\n不会删除占位文件。受管理的文件不会被自动搬开。",
                ):
                    return
                extra = self.store.queue_evacuate(r["id"], occupant)
                if self.store.execute(extra) != "moved":
                    self.notify(f"收件箱动作 #{extra} 须先核对，尚未回退。")
                    self.reload(extra)
                    return
            elif not self.ask(
                "回退此项",
                f"审核后把原文件移回：\n{old}\n若有新增冲突，将停下，不覆盖。",
            ):
                return
            id = self.store.queue_rollback(r["id"])
            status = self.store.execute(id)
            self.notify(
                "已回退；如有冲突收件可在收件箱查看。"
                if status == "moved"
                else f"操作 #{id} 需核对。"
            )
            self.reload(id)

        self.safe_call(run)

    def reconcile(self):
        r = self.selected()
        if not r:
            return

        def run():
            status = self.store.reconcile(r["id"])
            self.notify("核对结果：" + STATUS[status] + "。未自动重试。")
            self.reload(r["id"])

        self.safe_call(run)

    def edit_draft(self):
        r = self.selected()
        if not r:
            return
        src = PureWindowsPath(r["source"])
        hint = str(src.with_name(src.stem + "-待整理" + src.suffix))
        proposed, ok = QInputDialog.getText(
            self,
            "收件箱安排草案",
            "建议目标（仅草案，不立即移动）",
            text=r["proposed"] or hint,
        )
        if ok and self.safe_call(lambda: self.store.draft(r["id"], proposed)):
            self.notify("草案已保存。文件仍在收件箱，未自动移动。")
            self.reload(r["id"])

    def arrange(self):
        r = self.selected()
        if (
            not r
            or not r["proposed"]
            or not self.ask(
                "审核收件箱安排",
                f"来源：{r['destination']}\n安排到：{r['proposed']}\n不会覆盖。安排后仍须确认结果。",
            )
        ):
            return

        def run():
            id = self.store.queue_arrange(r["id"], r["proposed"])
            status = self.store.execute(id)
            self.notify(f"操作 #{id}：" + STATUS[status])
            self.filter.setCurrentIndex(0)
            self.reload(id)

        self.safe_call(run)
