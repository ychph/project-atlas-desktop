"""Unified read-only queue. All state-changing actions route to their original ledger."""

import sqlite3
from pathlib import Path
import recycle_approval as approval
from PySide6.QtCore import Qt, QThread
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QDialogButtonBox,
    QListWidget,
    QListWidgetItem,
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import review_data

PAGE = 60
CATEGORIES = (
    "项目层级",
    "索引记录",
    "任务文件",
    "实体整理",
    "批量整理",
    "回收站",
    "跨设备",
)
PALETTE = {
    "suggested": ("◇", "#174E8C", "#E7F1FF"),
    "attention": ("!", "#754313", "#FFF1D8"),
    "done": ("✓", "#116548", "#DDF6EB"),
    "closed": ("–", "#475569", "#EDF1F5"),
}
ATTENTION = (
    "待复核",
    "需核对",
    "待核对",
    "冲突",
    "中断",
    "待同步",
    "无法",
    "待处理",
    "有冲突",
    "部分",
    "待复查",
    "暂定",
    "失效",
    "过期",
)
CLOSED = (
    "已确认",
    "已回退",
    "已还原",
    "已锁定",
    "已跳过",
    "已中止",
    "未移动",
    "固定",
    "历史",
    "已撤销",
)
SUGGESTIONS = ("建议", "预览", "未执行", "未应用", "只读", "待批准")
DONE = ("已执行", "已完成", "已应用", "已校验", "已移入", "已验证", "已归档", "已保留")


def tone(state):
    if any(x in state for x in ATTENTION):
        return "attention"
    if any(x in state for x in CLOSED):
        return "closed"
    if any(x in state for x in SUGGESTIONS):
        return "suggested"
    if any(x in state for x in DONE):
        return "done"
    return "closed"


def short_text(text, length=130):
    flat = " ".join(str(text).split())
    return flat if len(flat) <= length else flat[: length - 1] + "…"


def batch_can_open_restore(rec):
    return bool(rec.ref) and bool(getattr(rec, "can_request_batch_restore", False))


def action_name(rec):
    state = rec.state
    if rec.route == "hierarchy":
        return "打开此项目的层级审核"
    if rec.route == "history":
        return (
            "查看原变更账本（仅查阅）"
            if tone(state) == "closed"
            else "打开原账本的核对与回退"
        )
    if rec.route == "physical":
        return "定位到实体整理记录"
    if rec.route in ("batch", "recycle"):
        return "核对此批次并回退…" if batch_can_open_restore(rec) else "打开原批次工具"
    if rec.route == "device":
        return "打开跨设备审核"
    return ""


def hline(*items):
    w = QWidget()
    l = QHBoxLayout(w)
    l.setContentsMargins(0, 0, 0, 0)
    l.setSpacing(8)
    for v in items:
        if v is None:
            l.addStretch()
        else:
            widget, n = v if isinstance(v, tuple) else (v, 0)
            l.addWidget(widget, n)
    return w


def plain(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    return label


def lookup(combo):
    return combo.currentData() or ""


class ApprovalCheck(QThread):
    def __init__(self, ids, parent):
        super().__init__(parent)
        self.ids = tuple(ids)
        self.choices = None
        self.review = None
        self.error = ""

    def run(self):
        import recycle_approval

        try:
            self.review = recycle_approval.preflight(
                self.choices if self.choices is not None else self.ids
            )
        except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError) as exc:
            self.error = str(exc)[:350]


class Revision(QThread):
    def __init__(self, parent, uid, mode, ids):
        super().__init__(parent)
        self.args = (uid, mode, ids)
        self.error = ""
        self.result = None

    def run(self):
        try:
            self.result = approval.revise(*self.args)
        except Exception as exc:
            self.error = str(exc)[:400]


class ReviewDialog(QDialog):
    def __init__(self, owner, category=""):
        super().__init__(owner)
        self.owner = owner
        self.records = []
        self.matches = []
        self.page = 0
        self.target = None
        self.current = None
        self._check = None
        self._cancel_check = False
        self.default_pending = category in ("", "回收站")
        self.first_fill = True
        self.setObjectName("reviewHub")
        self.setWindowTitle("审核与回退")
        self.resize(1100, 660)
        self.setMinimumSize(780, 480)

        l = QVBoxLayout(self)
        l.setContentsMargins(20, 16, 20, 15)
        l.setSpacing(10)
        heading = plain("审核与回退")
        heading.setObjectName("hero")
        self.refresh_button = QPushButton("刷新记录")
        self.refresh_button.clicked.connect(self.reload)
        self.approve_button = QPushButton("批量批准")
        self.approve_button.setObjectName("primary")
        self.approve_button.setAutoDefault(False)
        self.approve_button.setEnabled(False)
        self.approve_button.clicked.connect(self.approve_selected)
        close = QPushButton("关闭")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        self.hierarchy_button = QPushButton("层级复核")
        self.hierarchy_button.setAutoDefault(False)
        self.hierarchy_button.setToolTip("查看归属原因、批量分析或调整项目树")
        self.hierarchy_button.clicked.connect(lambda: self.native("hierarchy_list"))
        l.addWidget(
            hline(
                (heading, 1),
                self.hierarchy_button,
                self.approve_button,
                self.refresh_button,
                close,
            )
        )
        lead = plain(
            "集中查看各类整理记录。核对后，回到对应账本操作；不同类型不会一起撤销。"
        )
        lead.setWordWrap(True)
        lead.setObjectName("hint")
        l.addWidget(lead)
        legend = QHBoxLayout()
        legend.setSpacing(12)
        for t, tokens in (
            ("建议 / 预览", "suggested"),
            ("需复核 / 冲突", "attention"),
            ("已执行 / 完成", "done"),
            ("已确认 / 已回退", "closed"),
        ):
            sign, fg, bg = PALETTE[tokens]
            q = plain(f"{sign} {t}")
            q.setAccessibleName(t)
            q.setStyleSheet(
                f"color:{fg};background:{bg};border-radius:5px;padding:4px 9px;"
            )
            legend.addWidget(q)
        legend.addStretch()
        l.addLayout(legend)
        self.category = QComboBox()
        self.category.setAccessibleName("类型")
        self.category.addItem("全部类型", "")
        for x in CATEGORIES:
            self.category.addItem(x, x)
        self.project = QComboBox()
        self.project.setAccessibleName("项目")
        self.project.setMinimumContentsLength(14)
        self.project.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.state = QComboBox()
        self.state.setAccessibleName("状态")
        self.search = QLineEdit()
        self.search.setAccessibleName("搜索审核记录")
        self.search.setPlaceholderText("搜索标题、项目、路径或状态")
        self.search.setClearButtonEnabled(True)
        l.addWidget(hline(self.category, self.project, self.state, (self.search, 1)))
        self.summary = plain()
        self.summary.setObjectName("hint")
        self.summary.setWordWrap(True)
        l.addWidget(self.summary)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        self.table = QTableWidget(0, 4)
        self.table.setAccessibleName("审核记录列表")
        self.table.setHorizontalHeaderLabels(
            ["状态", "类型", "项目 / 事项", "时间（UTC）"]
        )
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        list_panel = QWidget()
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.addWidget(self.table, 1)
        self.back = QPushButton("上一页")
        self.next = QPushButton("下一页")
        self.back.clicked.connect(lambda: self.turn(-1))
        self.next.clicked.connect(lambda: self.turn(1))
        self.pages = plain()
        self.pager = hline(self.back, self.next, self.pages, None)
        list_layout.addWidget(self.pager)
        split.addWidget(list_panel)
        panel = QWidget()
        panel_l = QVBoxLayout(panel)
        panel_l.setContentsMargins(14, 2, 0, 0)
        panel_l.setSpacing(7)
        self.detail_title = plain("选择一条记录")
        self.detail_title.setObjectName("hero")
        self.detail_title.setWordWrap(True)
        panel_l.addWidget(self.detail_title)
        self.detail_state = plain()
        self.detail_state.setWordWrap(True)
        panel_l.addWidget(self.detail_state)
        self.options = QListWidget()
        self.options.setAccessibleName("勾选回收目录")
        self.options.setMinimumHeight(120)
        self.options.itemChanged.connect(self.sync_actions)
        self.options.currentItemChanged.connect(self.show_reason)
        self.toggle = QPushButton("全选 / 取消全选")
        self.toggle.clicked.connect(self.toggle_rows)
        panel_l.addWidget(self.toggle)
        panel_l.addWidget(self.options, 2)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setAccessibleName("选中记录的原状、结果与限制")
        panel_l.addWidget(self.detail, 1)
        self.open_button = QPushButton("打开对应账本")
        self.open_button.setAutoDefault(False)
        self.open_button.clicked.connect(self.activate)
        self.tools_button = QPushButton("仅打开原批次工具")
        self.tools_button.clicked.connect(self.go_to_batch_tools)
        self.ignore_button = QPushButton("忽略方案")
        self.ignore_button.clicked.connect(self.ignore_plan)
        panel_l.addWidget(
            hline(self.open_button, self.tools_button, self.ignore_button)
        )
        self.manual = QPushButton("人工核对")
        self.keep = QPushButton("保留原位")
        self.recheck = QPushButton("重新检查")
        self.approve_items = QPushButton("批准所选")
        self.approve_items.setObjectName("primary")
        self.manual.clicked.connect(lambda: self.revise("manual"))
        self.keep.clicked.connect(lambda: self.revise("keep"))
        self.recheck.clicked.connect(lambda: self.revise("check"))
        self.approve_items.clicked.connect(self.approve_selected)
        self.actions = hline(self.manual, self.keep, self.recheck)
        panel_l.addWidget(self.actions)
        panel_l.addWidget(self.approve_items)
        split.addWidget(panel)
        split.setSizes([640, 390])
        l.addWidget(split, 1)

        self.category.setCurrentIndex(max(0, self.category.findData(category)))
        self.category.currentIndexChanged.connect(self.filter_category)
        self.project.currentIndexChanged.connect(self.filter)
        self.state.currentIndexChanged.connect(self.filter)
        self.search.textChanged.connect(self.filter)
        self.table.itemSelectionChanged.connect(self.selection)
        self.reload()

    def filter_category(self, *_):
        if lookup(self.category) == "项目层级":
            self.state.setCurrentIndex(0)
        self.filter()

    def reload(self):
        if hasattr(self.owner, "refresh_hierarchy"):
            self.owner.refresh_hierarchy()
        self.hierarchy_button.setText(
            f"层级复核（{len(getattr(self.owner, 'pending_keys', []))}）"
        )
        records, errs = review_data.collect(self.owner)
        self.records = list(records)
        self.errors = list(errs)
        self._fill(
            self.project, "全部项目", [r.project for r in self.records if r.project]
        )
        self._fill(self.state, "全部状态", ["待批准", *(r.state for r in self.records)])
        if self.first_fill:
            self.first_fill = False
            if self.default_pending:
                initial = (
                    "需核对"
                    if (
                        self.default_pending
                        and not any(r.can_approve for r in records)
                        and any(
                            r.route == "recycle_proposal" and r.state == "需核对"
                            for r in records
                        )
                    )
                    else "待批准"
                )
                self.state.setCurrentIndex(self.state.findData(initial))
        self.filter()

    @staticmethod
    def _fill(combo, title, values):
        value = lookup(combo)
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem(title, "")
            for item in sorted(set(values), key=str.casefold):
                combo.addItem(short_text(item, 80), item)
            combo.setCurrentIndex(max(0, combo.findData(value)))
        finally:
            combo.blockSignals(False)

    def filter(self, *_):
        category, project, state = map(
            lookup, (self.category, self.project, self.state)
        )
        terms = self.search.text().casefold().split()
        hits = []
        for r in self.records:
            if (
                category
                and r.category != category
                or project
                and r.project != project
                or state
                and r.state != state
            ):
                continue
            if terms and not all(
                word
                in " ".join(
                    (
                        r.category,
                        r.project,
                        r.title,
                        r.state,
                        r.before,
                        r.after,
                        r.detail,
                        r.ref,
                    )
                ).casefold()
                for word in terms
            ):
                continue
            hits.append(r)
        self.matches = hits
        ready = sum(r.can_approve for r in self.records)
        held = sum(
            r.route == "recycle_proposal" and r.state == "需核对" for r in self.records
        )
        msg = f"{len(hits):,} 条匹配 · {ready:,} 份待批准方案"
        if held:
            msg += f" · {held} 份回收建议需核对"
        if state == "待批准" and not hits:
            msg += (
                " · 当前筛选未命中"
                if ready
                else " · 没有待批准的回收方案。任务对话中验证通过的回收预览会列在这里。"
            )
        if getattr(self.owner, "snapshot", False):
            msg += " · 历史快照，本地回退不可操作"
        if getattr(self.owner, "dirty", False):
            msg += " · 有未保存的索引"
        if self.errors:
            msg += " · " + short_text("；".join(self.errors), 170)
        self.summary.setText(msg)
        self.summary.setToolTip(
            f"已载入 {len(self.records):,} 条；每类最多 {review_data.MAX} 条。\n"
            + "\n".join(self.errors)
        )
        self.page = 0
        self.fill_rows()

    def turn(self, delta):
        self.page = max(0, min(self.page + delta, (len(self.matches) - 1) // PAGE))
        self.fill_rows()

    def fill_rows(self):
        rows = self.matches[self.page * PAGE : (self.page + 1) * PAGE]
        self.table.blockSignals(True)
        try:
            self.table.clearSelection()
            self.table.clearContents()
            self.table.setRowCount(len(rows))
            for i, r in enumerate(rows):
                sign, fg, bg = PALETTE[tone(r.state)]
                vals = (
                    f"{sign} {r.state}",
                    r.category,
                    short_text(
                        " · ".join(dict.fromkeys(t for t in (r.project, r.title) if t)),
                        150,
                    ),
                    r.when,
                )
                for j, t in enumerate(vals):
                    cell = QTableWidgetItem(t)
                    cell.setToolTip(
                        (r.project + "\n" + r.title).strip() if j == 2 else t
                    )
                    if j == 0:
                        cell.setForeground(QColor(fg))
                        cell.setBackground(QColor(bg))
                        cell.setData(Qt.AccessibleTextRole, r.state)
                    self.table.setItem(i, j, cell)
            if rows:
                self.table.selectRow(0)
        finally:
            self.table.blockSignals(False)
        pages = max(1, (len(self.matches) + PAGE - 1) // PAGE)
        self.pager.setVisible(pages > 1)
        self.pages.setText(f"{self.page + 1} / {pages}")
        self.back.setEnabled(self.page > 0)
        self.next.setEnabled(self.page + 1 < pages)
        self.selection()

    def selection(self):
        row = self.table.currentRow()
        pos = self.page * PAGE + row
        rec = self.matches[pos] if row >= 0 and pos < len(self.matches) else None
        self.current = rec
        chosen = self.selected_records()
        eligible = bool(chosen) and all(
            r.can_approve and r.state == "待批准" for r in chosen
        )
        locked = any(
            getattr(self.owner, k, False) for k in ("job", "dirty", "snapshot")
        )
        self.approve_button.setEnabled(eligible and not locked and self._check is None)
        self.approve_button.setText(
            f"批量批准（{len(chosen)}）" if eligible else "批量批准"
        )
        self.approve_button.setToolTip(
            "批准所选回收方案；多选请用 Ctrl / Shift，每页单独提交。"
            if eligible
            else "只能批准待批准的回收方案；项目待复核、历史或已执行项不属批准。"
        )
        self.tools_button.setVisible(
            bool(
                rec
                and rec.route in ("batch", "recycle")
                and batch_can_open_restore(rec)
            )
        )
        active = bool(
            rec
            and rec.route == "recycle_proposal"
            and rec.state in ("待批准", "需核对", "已过期")
            and len(chosen) == 1
            and chosen[0] == rec
        )
        self.ignore_button.setVisible(active)
        self.open_button.setVisible(not active)
        self.toggle.setVisible(active)
        self.options.setVisible(active)
        self.actions.setVisible(active)
        self.approve_items.setVisible(active)
        self.options.blockSignals(True)
        self.options.clear()
        self.plan = None
        if active:
            try:
                self.plan = approval.read_plan(
                    approval.safe_root(approval.root() / approval.identifier(rec.ref))
                )["plan"]
                for r in self.plan["items"]:
                    ready = r["status"] == "ready" and rec.state == "待批准"
                    label = (
                        "已过期"
                        if rec.state == "已过期"
                        else "可批准"
                        if ready
                        else "需核对"
                    )
                    item = QListWidgetItem(
                        label + "  ·  " + Path(r["source"]).name, self.options
                    )
                    item.setData(Qt.UserRole, r["id"])
                    item.setToolTip(r["source"] + "\n" + r["detail"])
                    item.setCheckState(Qt.Checked if ready else Qt.Unchecked)
                self.options.setCurrentRow(0)
            except (OSError, ValueError, RuntimeError, KeyError, TypeError):
                self.plan = None
        self.options.blockSignals(False)
        self.sync_actions()
        self.ignore_button.setEnabled(not locked and self._check is None)
        self.detail_title.setText(rec.title if rec else "没有匹配记录")
        if rec is None:
            self.detail_state.setText("")
            self.detail.clear()
            self.open_button.setText("打开对应账本")
            self.open_button.setEnabled(False)
            return
        sign, fg, bg = PALETTE[tone(rec.state)]
        self.detail_state.setText(f"{sign} {rec.state}  ·  {rec.category}")
        self.detail_state.setStyleSheet(
            f"color:{fg};background:{bg};border-radius:5px;padding:4px 8px;"
        )
        content = [rec.project]
        if len(chosen) > 1 and not eligible:
            content.insert(0, "请单选一份回收方案，再勾选右侧目录进行人工核对。")
        if rec.when:
            content.append("时间：" + rec.when)
        if rec.before:
            content.extend(("", "原状 / 来源", rec.before))
        if rec.after:
            content.extend(("", "建议、结果或目标", rec.after))
        if rec.detail:
            content.extend(("", "核对与限制", rec.detail))
        if rec.ref:
            content.extend(("", "记录号：" + rec.ref))
        self.detail.setPlainText("\n".join(content).strip() or "暂无相应记录细节。")
        if self.plan:
            self.show_reason(self.options.currentItem())
        name = action_name(rec)
        self.open_button.setText(name or "仅作记录")
        self.open_button.setEnabled(
            bool(name) and self._check is None and not getattr(self.owner, "job", None)
        )

    def toggle_rows(self):
        rows = [self.options.item(i) for i in range(self.options.count())]
        state = (
            Qt.Unchecked
            if all(r.checkState() == Qt.Checked for r in rows)
            else Qt.Checked
        )
        self.options.blockSignals(True)
        for row in rows:
            row.setCheckState(state)
        self.options.blockSignals(False)
        self.sync_actions()

    def selected_items(self):
        if not self.plan:
            return []
        ids = {
            self.options.item(i).data(Qt.UserRole)
            for i in range(self.options.count())
            if self.options.item(i).checkState() == Qt.Checked
        }
        return [r for r in self.plan["items"] if r["id"] in ids]

    def show_reason(self, item, *_):
        if item and self.plan:
            r = next(x for x in self.plan["items"] if x["id"] == item.data(Qt.UserRole))
            self.detail.setPlainText(
                r["source"]
                + "\n"
                + r["reason"]
                + "\n"
                + r["detail"]
                + ("\n共享环境：" + r["junction"][0] if r.get("junction") else "")
                + ("\n已过期，请先重新检查。" if self.current.state == "已过期" else "")
            )

    def sync_actions(self, *_):
        self.hierarchy_button.setEnabled(
            bool(getattr(self.owner, "groups", {}))
            and self._check is None
            and not any(
                getattr(self.owner, k, False) for k in ("job", "dirty", "snapshot")
            )
        )
        rows = self.selected_items()
        enabled = bool(
            self.plan
            and self._check is None
            and not any(
                getattr(self.owner, k, False) for k in ("job", "dirty", "snapshot")
            )
        )
        valid = enabled and self.current.state != "已过期"
        self.options.setEnabled(enabled)
        self.toggle.setEnabled(enabled)
        self.keep.setEnabled(enabled and bool(rows))
        self.recheck.setEnabled(enabled)
        self.manual.setEnabled(valid and any(r["status"] == "skipped" for r in rows))
        can = valid and bool(rows) and all(r["status"] == "ready" for r in rows)
        self.approve_items.setEnabled(can)
        if self.plan:
            self.approve_button.setEnabled(can)
        self.approve_items.setText(f"批准所选（{len(rows)}）" if can else "批准所选")
        self.approve_items.setToolTip(
            "请只勾选可批准目录。需核对的项目请先点人工核对。"
        )

    def revise(self, mode):
        if self._check or not self.plan:
            return
        rows = self.selected_items()
        if mode == "manual":
            rows = [r for r in rows if r["status"] == "skipped"]
            lines = []
            for row in rows:
                p = Path(row["source"])
                try:
                    target = approval.native.jr.binding(p)[0]
                    newer = approval.native.jr.successor(p)
                    lines.append(
                        f"{p}\n保留新版 {newer.name}\n仅移除联接，保留共享环境 {target}"
                    )
                except approval.native.ERRORS as exc:
                    lines.append(str(p) + "\n" + row["detail"] + " · " + str(exc))
            note = "请确认旧版不再被依赖，独有内容可随原目录一起回收。包含配置、数据库、凭据文件和旧账本。\n本次只复核，不移动。其他阻塞条件仍须通过。\n\n"
            if (
                QMessageBox.question(
                    self,
                    "人工核对",
                    note + "\n\n".join(lines),
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
        elif mode == "keep":
            if (
                QMessageBox.question(
                    self,
                    "保留原位",
                    f"从本次方案排除所选 {len(rows)} 个目录？原文件不会移动。",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
        self._check = Revision(self, self.current.ref, mode, [r["id"] for r in rows])
        self.summary.setText("正在核对原方案与当前索引，不会移动文件…")
        self.refresh_button.setEnabled(False)
        self.ignore_button.setEnabled(False)
        self.sync_actions()
        self._check.finished.connect(self.revised)
        self._check.start()

    def revised(self):
        thread = self._check
        self._check = None
        self.refresh_button.setEnabled(True)
        self.reload()
        if thread.error or not thread.result:
            QMessageBox.warning(self, "未更新方案", thread.error or "请重新检查")
            return
        uid, note = thread.result
        if uid:
            self.search.clear()
            self.project.setCurrentIndex(0)
            self.category.setCurrentIndex(self.category.findData("回收站"))
            record = next((r for r in self.records if r.ref == uid), None)
            if record:
                self.state.setCurrentIndex(self.state.findData(record.state))
                self.filter()
                pos = self.matches.index(record)
                self.page = pos // PAGE
                self.fill_rows()
                self.table.selectRow(pos % PAGE)
        self.summary.setText(note)

    def selected_records(self):
        ids = sorted({r.row() for r in self.table.selectionModel().selectedRows()})
        start = self.page * PAGE
        return [self.matches[start + i] for i in ids if start + i < len(self.matches)]

    def reject(self):
        if isinstance(self._check, Revision):
            self.summary.setText("正在更新审核记录，请稍候。")
            return
        if self._check is not None:
            self._cancel_check = True
            self.summary.setText("已取消这次批准，等待只读检查退出。没有移动文件。")
            return
        super().reject()

    def ignore_plan(self):
        import recycle_approval as approval

        if self.current and self._check is None:
            try:
                approval.dismiss(self.current.ref)
            except approval.native.ERRORS as exc:
                QMessageBox.warning(self, "未忽略", str(exc))
            self.reload()

    def choose_items(self, plans):
        dialog = QDialog(self)
        dialog.setWindowTitle("选择要批准的目录")
        dialog.resize(760, 390)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            plain("未勾选的目录保留原位。此方案批准后，如需处理其余目录，请重新生成。")
        )
        box = QListWidget()
        layout.addWidget(box)
        for uid, rows in plans.items():
            for row in rows:
                item = QListWidgetItem(
                    row["source"] + "\n" + row.get("reason", ""), box
                )
                item.setData(Qt.UserRole, (uid, row["id"]))
                item.setCheckState(Qt.Checked)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        choices = {}
        if dialog.exec() == QDialog.Accepted:
            for i in range(box.count()):
                item = box.item(i)
                if item.checkState() == Qt.Checked:
                    uid, n = item.data(Qt.UserRole)
                    choices.setdefault(uid, []).append(n)
        return choices

    def approve_selected(self):
        selected = self.selected_records()
        if (
            not self.approve_button.isEnabled()
            or not selected
            or not all(r.can_approve and r.state == "待批准" for r in selected)
        ):
            return
        check = ApprovalCheck([r.ref for r in selected], self)
        import recycle_approval as approval

        try:
            plans = {
                uid: [
                    r
                    for r in approval.read_plan(
                        approval.safe_root(approval.root() / approval.identifier(uid))
                    )["plan"]["items"]
                    if r["status"] == "ready"
                ]
                for uid in check.ids
            }
        except approval.native.ERRORS as exc:
            QMessageBox.warning(self, "无法读取方案", str(exc))
            return
        if self.plan and len(selected) == 1:
            check.choices = {selected[0].ref: [r["id"] for r in self.selected_items()]}
        elif any(len(rows) > 1 for rows in plans.values()):
            check.choices = self.choose_items(plans)
            if not check.choices:
                return
        self._check = check
        self.sync_actions()
        self._cancel_check = False
        self.summary.setText("正在只读复核所选方案，不进行移动…")
        self.approve_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        check.finished.connect(self.approval_checked)
        check.start()

    def approval_checked(self):
        check = self._check
        self._check = None
        if check is None:
            return
        if self._cancel_check:
            self._cancel_check = False
            super().reject()
            return
        review = check.review
        ids = check.ids
        self.refresh_button.setEnabled(True)
        if check.error or review is None:
            QMessageBox.warning(self, "没有批准", check.error or "无法读取核对结果。")
            self.reload()
            return
        if tuple(r.ref for r in self.selected_records()) != ids or getattr(
            self.owner, "job", None
        ):
            self.summary.setText("所选方案或任务状态已改变，请重新核对。")
            self.selection()
            return
        if not review["ok"]:
            QMessageBox.warning(self, "没有批准", "\n".join(review["errors"])[:1500])
            self.reload()
            return
        summary = "\n\n".join(
            r["source"] + "\n→ " + r["target"] for r in review["directories"]
        )
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Warning)
        dialog.setWindowTitle("确认批量批准回收方案")
        dialog.setText(
            f"回收站：{review['proposal_count']} 份方案，共 {review['directory_count']} 个目录"
        )
        examples = "\n".join(
            r["source"] + " → " + r["target"] for r in review["directories"][:3]
        )
        more = (
            f"\n另外 {review['directory_count'] - 3} 个目录见详情。"
            if review["directory_count"] > 3
            else ""
        )
        dialog.setInformativeText(
            "移入当前用户目录下的 Atlas回收站。跨盘先复制并校验，成功后移除原件。"
            "冲突会跳过，不永久删除。\n\n" + examples + more
        )
        links = [
            r["junction"][0]
            for p in review["plans"]
            for r in p["items"]
            if r.get("junction")
        ]
        if links:
            dialog.setInformativeText(
                dialog.informativeText()
                + "\n仅移除 .venv 联接，保留共享环境。旧目录的配置和账本会一起移入回收站。"
            )
            summary += "\n保留共享环境：" + "、".join(sorted(set(links)))
        dialog.setDetailedText(summary)
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        dialog.setDefaultButton(QMessageBox.No)
        if dialog.exec() == QMessageBox.Yes:
            self.target = ("approve", check.choices or ids)
            self.accept()
        else:
            self.summary.setText("批量批准已取消，所选方案仍待批准。")
            self.selection()

    def activate(self):
        if self._check is None and self.current and self.open_button.isEnabled():
            self.target = (self.current.route, self.current)
            self.accept()

    def go_to_batch_tools(self):
        if (
            self._check is None
            and self.current
            and self.current.route in ("batch", "recycle")
        ):
            self.target = (self.current.route, None)
            self.accept()

    def native(self, route):
        self.target = (route, None)
        self.accept()
