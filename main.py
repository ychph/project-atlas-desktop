import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath

from PySide6.QtCore import QMimeData, QPoint, QSettings, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QDrag, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

import assistant_flow as ai
import batch_ui
import recycle_ui
import review_ui
from run_output_view import partition as partition_run_outputs
import model_profiles as mp
import atlas_summary as summaries
import everything
import harness
import shared_env
import task_agent
import task_chat
import task_history
from archive import STORE, load, overview, rank, save, title
from blocks import Blocks
from catalog import (
    APP,
    SOURCES,
    SPECIAL_TYPES,
    Budget,
    allowed,
    health,
    is_history_path,
    read,
    scan,
    search_text,
    size,
)
from device_index import DeviceIndex, organize_snapshots
import hierarchy
import hierarchy_review
from hierarchy import descendants, forest, options, ordered
from organization import Organization, read_json_file, scope_id
from physical_ui import PhysicalPage
from workspace import Workspace


def label(t="", style=""):
    w = QLabel(t)
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    return w


def btn(t, fn, style=""):
    w = QPushButton(t)
    w.setObjectName(style)
    w.setCursor(Qt.PointingHandCursor)
    w.clicked.connect(lambda: fn())
    return w


def box(horizontal=False, style="", pad=0, gap=10):
    w = QFrame()
    w.setObjectName(style)
    l = (QHBoxLayout if horizontal else QVBoxLayout)(w)
    l.setContentsMargins(pad, pad, pad, pad)
    l.setSpacing(gap)
    return w, l


def row(*args):
    w, l = box(True)
    for i in args:
        if i is None:
            l.addStretch()
        elif type(i) == tuple:
            l.addWidget(*i)
        else:
            l.addWidget(i)
    return w


def field(hint):
    w = QLineEdit()
    w.setPlaceholderText(hint)
    w.setClearButtonEnabled(True)
    return w


def viewer(text=""):
    w = QPlainTextEdit()
    w.setReadOnly(True)
    w.setPlainText(text)
    return w


def date(n):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(n))


def choice(t, v):
    x = QListWidgetItem(t)
    x.setData(Qt.UserRole, v)
    x.setToolTip(v)
    return x


class Cancelled(Exception):
    pass


class Job(QThread):
    status = Signal(str)

    def __init__(self, fn):
        super().__init__()
        self.last = 0.0
        self.fn = fn
        self.error = ""
        self.value = None

    def update(self, t):
        if self.isInterruptionRequested():
            raise Cancelled()
        if time.monotonic() - self.last > 0.08:
            self.last = time.monotonic()
            self.status.emit(t)

    def run(self):
        try:
            self.value = self.fn(self.update)
        except Cancelled:
            self.error = "已取消"
        except Exception as ex:
            self.error = (
                str(ex)[:180]
                if type(ex) == ValueError
                else f"{type(ex).__name__} · 任务未完成，请检查数据与连接"
            )


class Pane(QSplitter):
    def __init__(self, direction, sizes):
        super().__init__(direction)
        self.defaults = sizes
        self.setChildrenCollapsible(False)
        self.setHandleWidth(10)

    def initialize(self, state):
        handle = self.handle(1)
        handle.setToolTip("拖动调整大小 · 双击恢复默认比例")
        handle.installEventFilter(self)
        self.setSizes(self.defaults)
        if state:
            self.restoreState(state)

    def eventFilter(self, obj, event):
        if event.type() == event.Type.MouseButtonDblClick and obj == self.handle(1):
            self.setSizes(self.defaults)
            return True
        return super().eventFilter(obj, event)


class ProjectTree(QTreeWidget):
    requested = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDropIndicatorShown(False)
        self.setAutoExpandDelay(650)
        self.parents = {}
        self.drag_key = ""
        self.target = None
        self.allowed_targets = set()
        self.destination = None

    def startDrag(self, supported):
        item = self.currentItem()
        if not item:
            return
        key = item.data(0, Qt.UserRole)
        self.drag_key = key
        self.allowed_targets = set(options(self.parents, key)) - {self.parents[key]}
        self.destination = None
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData("application/x-atlas-project", b"internal")
        drag.setMimeData(mime)
        drag.setPixmap(self.viewport().grab(self.visualItemRect(item)))
        drag.setHotSpot(QPoint(0, -14))
        try:
            # Never let Qt remove or insert a row. Only the confirmed catalog edit may do that.
            drag.exec(Qt.MoveAction)
        finally:
            self.highlight(None)
            self.drag_key = ""
            self.allowed_targets.clear()
            drag.deleteLater()
        if self.destination is not None:
            self.requested.emit(key, self.destination)

    def highlight(self, item):
        if self.target is not item:
            self.target = item
            self.viewport().update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.target is not None:
            painter = QPainter(self.viewport())
            rect = self.visualItemRect(self.target).adjusted(1, 1, -2, -2)
            painter.setPen(QColor("#67efc9"))
            painter.setBrush(QColor(60, 210, 175, 55))
            painter.drawRoundedRect(rect, 5, 5)
            painter.end()

    def dragEnterEvent(self, event):
        if event.source() is self and self.drag_key:
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        if event.source() is not self or not self.drag_key:
            event.ignore()
            return
        super().dragMoveEvent(event)
        item = self.itemAt(event.position().toPoint())
        if item and item.data(0, Qt.UserRole) in self.allowed_targets:
            self.highlight(item)
            event.acceptProposedAction()
        else:
            self.highlight(None)
            event.ignore()

    def dragLeaveEvent(self, event):
        self.highlight(None)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        item = self.itemAt(event.position().toPoint())
        if (
            event.source() is self
            and item
            and item.data(0, Qt.UserRole) in self.allowed_targets
        ):
            self.destination = item.data(0, Qt.UserRole)
            event.acceptProposedAction()
        else:
            event.ignore()
        self.highlight(None)


class TopDrop(QLabel):
    def __init__(self, tree):
        super().__init__("↑   拖到这里移至顶层")
        self.tree = tree
        self.setAlignment(Qt.AlignCenter)
        self.setAcceptDrops(True)
        self.setToolTip("拖到另一个项目上可更换上级，松开后需要确认")
        self.mark(False)

    def mark(self, active):
        color = "#69e6c7" if active else "#90b4bf"
        self.setStyleSheet(
            f"color:{color};border:1px dashed {color};border-radius:6px;padding:4px;font-size:12px;"
        )

    def dragEnterEvent(self, event):
        if event.source() is self.tree and "" in self.tree.allowed_targets:
            self.mark(True)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.mark(False)
        event.accept()

    def dropEvent(self, event):
        self.mark(False)
        if event.source() is self.tree and "" in self.tree.allowed_targets:
            self.tree.destination = ""
            event.acceptProposedAction()
        else:
            event.ignore()


class TaskInput(QPlainTextEdit):
    def text(self):
        return self.toPlainText()

    def setText(self, text):
        self.setPlainText(text)


class Window(QMainWindow):
    def open_review(self, category=""):
        dialog = review_ui.ReviewDialog(self, category)
        if dialog.exec() == QDialog.Accepted and dialog.target:
            self.review_route(*dialog.target)

    def open_task_review(self):
        active = {1: "任务文件", 2: "批量整理", recycle_ui.MODE: "回收站"}
        self.open_review(active.get(self.task_mode.currentIndex(), ""))

    def review_route(self, route, record=None):
        if self.job:
            self.status.setText("另一个任务尚未结束")
            return
        locked = self.dirty or self.snapshot
        if route == "approve":
            if locked:
                self.status.setText("请先返回已保存的工作索引")
                return
            self.show_task_chat()
            self.task_tabs.setCurrentIndex(0)
            self.task_mode.setCurrentIndex(recycle_ui.MODE)
            recycle_ui.approve(self, record)
            return
        if locked and route in ("hierarchy", "hierarchy_list"):
            self.status.setText("请先返回已保存的工作索引")
            return
        if route == "hierarchy_list":
            self.pending()
        elif route == "hierarchy" and record:
            if record.ref in self.groups:
                self.pending(focus=record.ref)
            else:
                self.status.setText("该项目不在当前索引中")
        elif route in ("native_history", "history"):
            self.history_dialog(focus=record.ref if record else "")
        elif route == "physical" and record:
            if locked:
                self.status.setText("请先返回已保存的工作索引")
                return
            self.show_physical()
            page = self.physical
            page.refresh_scopes()
            selected = page.scope_combo.findData(record.scope)
            if selected <= 0 or not record.ref.isdigit():
                self.status.setText("找不到该原始实体工作区或记录")
                return
            page.scope_combo.setCurrentIndex(selected)
            page.choose_existing_scope()
            page.find.clear()
            page.filter.setCurrentIndex(2)
            page.reload(focus=int(record.ref))
        elif route in ("batch", "recycle"):
            if locked:
                self.status.setText("请先返回已保存的工作索引")
                return
            self.show_task_chat()
            self.task_tabs.setCurrentIndex(0)
            self.task_mode.setCurrentIndex(2 if route == "batch" else recycle_ui.MODE)
            if record and review_ui.batch_can_open_restore(record):
                (batch_ui.restore if route == "batch" else recycle_ui.restore)(
                    self, batch_id=record.ref
                )
        elif route == "device":
            self.show_devices()
        elif route == "manifest":
            if locked:
                self.status.setText("请先返回已保存的工作索引")
                return
            self.show_task_chat()
            self.task_tabs.setCurrentIndex(0)
            if self.task_mode.currentIndex() not in (0, 1):
                self.task_mode.setCurrentIndex(0)
                self.task_transcript.appendPlainText(
                    "\n如需旧版本归集的任务清单，请切到「旧版本归集」模式，再从审核入口打开。"
                )
            elif self.task_project.currentData() and (
                self.task_mode.currentIndex() == 1 or self.task_destination.text()
            ):
                self.restore_task_chat()
            else:
                self.task_transcript.appendPlainText(
                    "\n选择旧任务对应的源项目与需要的目标目录，再从审核入口打开原任务清单。"
                )

    def history_dialog(self, focus=""):
        d = QDialog(self)
        d.setWindowTitle("变更记录与回退")
        d.resize(820, 520)
        layout = QVBoxLayout(d)
        tabs = QTabWidget()
        layout.addWidget(tabs)
        for logical in (False, True):
            page, l = box(pad=12)
            tabs.addTab(page, "项目与文件关系" if logical else "任务文件操作")
            lines = []
            current = None
            if logical:
                for i, t, a, b, state in self.storage.history():
                    if current is None and state == "pending":
                        current = i
                    state = {
                        "pending": "可回退",
                        "accepted": "已确认",
                        "undone": "已回退",
                    }.get(state, state)
                    lines.append(f"#{i}  {t} UTC  {state}")
                    for k in a:
                        if a[k] == b[k]:
                            continue
                        if isinstance(a[k], dict):
                            for key in a[k].keys() | b[k].keys():
                                if a[k].get(key) != b[k].get(key):
                                    lines.append(
                                        f"{k} · {key}   {a[k].get(key)} → {b[k].get(key)}"
                                    )
                        else:
                            lines.append(f"{k} · {a[k]} → {b[k]}")
            else:
                current = task_history.latest()
                locked = False
                for path in task_history.records()[:100]:
                    locked = locked or path.with_suffix(".accepted").exists()
                    try:
                        item = task_agent.read(path)
                    except Exception:
                        lines.append(path.name + " · 记录校验失败")
                        continue
                    if path.with_suffix(".undone").exists():
                        state = "已回退"
                    elif path.with_suffix(".aborted").exists():
                        state = "已中止"
                    elif not path.with_suffix(".done").exists():
                        state = "需核对"
                    elif locked:
                        state = "已确认"
                    else:
                        state = "已执行"
                    marker = "▶ " if current and path == current else ""
                    stamp = time.strftime(
                        "%Y-%m-%d %H:%M:%S",
                        time.localtime(int(path.stem.split("-")[0]) / 1e9),
                    )
                    lines.append(
                        f"{marker}{stamp} · {state} · {item['kind']}\n{item['old']} → {item['new']}"
                    )
            expected = (
                ("logical:" + str(current))
                if logical
                else ("task:" + current.name)
                if current
                else ""
            )
            same_ref = (
                not focus
                or focus == expected
                or (expected.startswith("task:") and focus == "file:" + expected[5:])
            )
            if focus and not same_ref:
                current = None
            preview_text = (
                "当前没有可回退或确认的未确认项"
                if same_ref
                else "当前所选记录不是该账本的最新待确认项；不执行其他记录。"
            )
            if current:
                if logical:
                    preview_text = f"当前待处理：逻辑变更 #{current}"
                else:
                    try:
                        cur = task_agent.read(current)
                        preview_text = (
                            f"当前待处理：{cur['kind']} · {cur['old']} → {cur['new']}"
                        )
                    except Exception:
                        preview_text = f"记录 {current.name} 校验失败；不能操作。"
                        current = None
            preview_label = label(preview_text, "hint")
            preview_label.setWordWrap(True)
            l.addWidget(viewer("\n".join(lines) or "暂无记录"), 1)
            l.addWidget(preview_label)

            def resolve(accept, logical=logical, current=current):
                if not current:
                    return
                if (
                    accept
                    and QMessageBox.question(
                        d,
                        "更新回退基线",
                        "此前的未确认操作将锁定，不能再通过回退按钮撤销。继续？",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    != QMessageBox.Yes
                ):
                    return
                if (
                    focus
                    and not accept
                    and QMessageBox.question(
                        d,
                        "回退所选记录",
                        "只尝试回退刚核对的记录；遇到冲突会保留现场。继续？",
                        QMessageBox.Yes | QMessageBox.No,
                        QMessageBox.No,
                    )
                    != QMessageBox.Yes
                ):
                    return
                try:
                    if logical:
                        self.install(
                            self.storage.resolve(self.cat, current, accept), False
                        )
                        self.show_task_chat()
                    else:
                        task_history.resolve(current, accept)
                    d.accept()
                    self.status.setText(
                        "已确认基线" if accept else "已回退，实体变更可重新扫描核对"
                    )
                except Exception as exc:
                    QMessageBox.warning(d, "未执行", str(exc)[:180])

            back = btn("回退最近一步", lambda f=resolve: f(False))
            accept = btn("确认当前基线", lambda f=resolve: f(True))
            for button in (back, accept):
                button.setEnabled(
                    bool(current) and not self.snapshot and not self.dirty
                )
            l.addWidget(
                row(
                    label(
                        "确认当前基线将不可逆锁定本类此前未确认的回退记录（备份文件仍保留）。",
                        "hint",
                    ),
                    None,
                    back,
                    accept,
                )
            )
        if focus.startswith("logical:"):
            tabs.setCurrentIndex(1)
        d.exec()

    def organize_task(self, a, files):
        from organization_policy import agent_link, agent_parent

        ws = Workspace()
        cat = ws.load()
        if (
            not cat
            or ws.version != self.task_version
            or self.storage.version != self.task_version
        ):
            raise ValueError("索引已变化")
        groups = cat.groups()
        source = str(files.source)
        if source not in groups:
            raise ValueError("未知项目")
        action = a.get("action")
        target = a.get("target")
        if action == "environment" and set(a) == {"tool", "action", "id", "reason"}:
            reason = a["reason"]
            if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 180:
                raise ValueError("请简述环境标记依据")
            directory = files.get(a["id"])
            if (
                not directory.is_relative_to(files.source)
                or directory == files.source
                or not directory.is_dir()
            ):
                raise ValueError("只可建议标记所选项目内的子目录")
            shared_env.mark(cat, directory, reason.strip(), suggest=True)
            self.storage.commit(cat)
            self.task_version = self.storage.version
            return dict(
                before=files.label(directory),
                after="环境标记建议已提交，请到共享环境确认，项目树未改变",
            )
        if action == "parent" and set(a) == {"tool", "action", "target"}:
            changed = agent_parent(cat, source, target, groups)
        elif action in ("link", "relate"):
            required = {
                "tool",
                "action",
                "id",
                "target" if action == "link" else "other",
            }
            if set(a) != required:
                raise ValueError("无效关系参数")
            path = str(files.get(a["id"]))
            indexed = {e.path for e in cat.project_files()}
            if path not in indexed:
                raise ValueError("需先扫描文件")
            if action == "link":
                changed = agent_link(cat, path, target, groups)
            else:
                target = str(files.get(a["other"]))
                if path == target or target not in indexed:
                    raise ValueError("关联目标无效")
                previous = cat.relations.get(path, [])
                changed = target not in previous
                if changed:
                    cat.relations[path] = sorted(set(previous) | {target})
        else:
            raise ValueError("无效关系")
        if changed:
            self.storage.commit(cat)
            self.task_version = self.storage.version
        return dict(
            before=action,
            after=str(target or "顶层") if changed else "与当前决定相同，未写入",
        )

    def clear_task(self):
        self.task_history = []
        self.task_scope = None
        self.reset_task_grants()
        self.task_transcript.clear()
        self.task_prompt.clear()

    def task_devices(self, q):
        rows = self.device_index.search(self.configured_devices(), q, limit=24)
        return [
            f"{d.name} · {n} · {size(amount)} · {status} · {stamp}"
            for d, n, amount, status, stamp in rows
        ]

    def model_for(self, task):
        return mp.resolve(
            self.preferences, task, self.url.text(), self.model.currentText()
        )

    def task_model_settings(self):
        task = ("通用任务", "旧版本归集", "批量整理", "回收站")[
            self.task_mode.currentIndex()
        ]
        if self.stack.currentIndex() != self.task_chat_page:
            task = self.skill.currentText()
        try:
            mp.Manager(self, task).exec()
        except ValueError as exc:
            QMessageBox.warning(self, "模型管理", str(exc))
        self.refresh_model_hint()

    def refresh_model_hint(self, *_):
        for label_widget, task in [
            (
                self.model_hint,
                ("通用任务", "旧版本归集", "批量整理", "回收站")[
                    self.task_mode.currentIndex()
                ],
            ),
            (self.analysis_hint, self.skill.currentText()),
        ]:
            try:
                p = self.model_for(task)
                text = (
                    ("已分配" if "id" in p else "手填")
                    + " · "
                    + (p["model"] or "尚未选择模型")
                    + " · "
                    + p["url"]
                )
            except ValueError as exc:
                text = str(exc)
            label_widget.setText(text)
            label_widget.setToolTip(text)

    def confirm_model_send(self, purpose, url=None):
        url = url or self.url.text()
        if ai.is_cloud(url):
            service = {
                ai.ROUTER_HOST: "OpenRouter",
                ai.GLM_HOST: "智谱 GLM",
                ai.DEEPSEEK_HOST: "DeepSeek",
            }[ai.endpoint(url)[1]] + " 云端 API"
        elif url.rstrip("/").endswith((":18364/v1", ":18038/v1")):
            service = "转发的模型服务"
        else:
            return True
        return (
            QMessageBox.question(
                self,
                service,
                purpose
                + "将发送至 "
                + service
                + "。请确认内容不含敏感信息，是否继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        )

    def __init__(self, preferences=None):
        super().__init__()
        self.setWindowTitle("项目图谱  ·  0.9.0")

        self.resize(1230, 810)
        self.setMinimumSize(1000, 650)
        screen = QApplication.primaryScreen().availableGeometry()
        self.resize(min(screen.width() - 20, 1230), min(screen.height() - 52, 810))
        self.cat = None
        self.budgets = {k: Budget() for k in ai.SKILLS}
        self.once = {}
        self.node_by_key = {}
        self.parents = {}
        self.recommendations = {}
        self.hierarchy_reasons = {}
        self.hierarchy_suggestions = {}
        self.groups = {}
        self.summaries = {}
        self.summary_stamp = None
        self.g = ""
        self.job = None
        self.checks = {}
        self.rows = []
        self.dirty = False
        self.storage = Workspace()
        self.snapshot = False
        base, l = box()
        self.setCentralWidget(base)
        self.shell = Pane(Qt.Horizontal, [276, self.width() - 286])
        l.addWidget(self.shell, 1)
        rail, r = box(False, "rail", 18, 12)
        rail.setMinimumWidth(222)
        self.shell.addWidget(rail)
        r.addWidget(label("项目图谱", "brand"))
        r.addWidget(label("文件地图  /  只读审阅     0.9.0", "sub"))
        r.addSpacing(12)
        r.addWidget(btn("  ⌂     工作区与来源", self.home, "side"))
        r.addWidget(btn("  跨设备文件", self.show_devices, "side"))
        r.addWidget(btn("  任务对话", self.show_task_chat, "side"))
        self.project_count = label("项目  /  0", "sub")
        r.addSpacing(8)
        r.addWidget(row((self.project_count, 1), btn("＋ 专题", self.folder, "side")))
        self.pending_keys = []
        self.filter = field("筛选项目或一句话摘要")
        self.filter.setObjectName("dark")
        self.filter.textChanged.connect(self.list_projects)
        r.addWidget(self.filter)
        self.projects = ProjectTree()
        self.projects.requested.connect(self.confirm_move)
        self.top_drop = TopDrop(self.projects)
        r.setSpacing(9)
        r.addWidget(self.top_drop)
        self.projects.setHeaderHidden(True)
        self.projects.setIndentation(15)
        self.projects.setAnimated(True)
        self.projects.setColumnCount(2)
        self.projects.header().setStretchLastSection(False)
        self.projects.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.projects.header().resizeSection(1, 46)
        self.projects.setExpandsOnDoubleClick(False)
        self.projects.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.projects.setObjectName("projects")
        r.addWidget(self.projects, 1)
        self.projects.itemClicked.connect(self.select)
        self.projects.itemActivated.connect(self.select)
        self.pending_btn = btn("  审核与回退", self.open_review, "side")
        r.addWidget(self.pending_btn)
        r.addWidget(btn("  任务设置", self.settings, "side"))
        r.addWidget(btn("  ＋    导出独立快照", self.persist, "side"))
        r.addWidget(label("手动授权   ·   无监听端口", "sub"))
        self.stack = QStackedWidget()
        self.shell.addWidget(self.stack)
        self.shell.setStretchFactor(1, 1)
        self.build_home()
        self.build_project()
        self.build_devices()
        self.build_task_chat()
        self.status = label("待命   ·   仅在手动启动后读取所选范围", "hint")
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.panes = dict(
            sidebar=self.shell,
            workspace=self.workspace,
            files=self.views,
            assistant=self.chat,
        )
        self.preferences = (
            preferences
            if preferences is not None
            else QSettings("ProjectAtlas", "Layout")
        )
        try:
            limit = int(
                self.preferences.value("task_call_limit", harness.DEFAULT_CALLS)
            )
        except (TypeError, ValueError):
            limit = harness.DEFAULT_CALLS
        self.task_budget.setValue(
            limit if 2 <= limit <= harness.MAX_CALLS else harness.DEFAULT_CALLS
        )
        self.task_budget.valueChanged.connect(
            lambda n: self.preferences.setValue("task_call_limit", n)
        )
        for signal in (
            self.task_mode.currentIndexChanged,
            self.skill.currentTextChanged,
            self.url.textChanged,
            self.model.currentTextChanged,
        ):
            signal.connect(self.refresh_model_hint)
        self.refresh_model_hint()
        for name, pane in self.panes.items():
            pane.initialize(self.preferences.value(name))
        header = self.preferences.value("columns")
        if header:
            self.grid.horizontalHeader().restoreState(header)
        self.display.setCurrentIndex(self.preferences.value("display", 0, type=int))
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setMaximumWidth(125)
        self.bar.setTextVisible(False)
        self.bar.hide()
        self.cancel = btn("取消任务", self.stop)
        self.cancel.hide()
        self.simple = QCheckBox("简洁模式")
        self.simple.setToolTip("隐藏项目统计、文件大小与时间；文件路径和操作不变")
        self.simple.setChecked(self.preferences.value("simple_mode", False, type=bool))
        self.simple.toggled.connect(self.set_simple_mode)
        self.set_simple_mode(self.simple.isChecked(), save=False)
        l.addWidget(
            row(
                label("   "),
                (self.status, 1),
                self.bar,
                self.cancel,
                self.simple,
                btn("重置布局", self.reset_layout, "layout"),
                btn("保存布局", self.save_layout, "layout"),
                label("   "),
            )
        )
        self.change_display()
        self.summary_timer = QTimer(self)
        self.summary_timer.timeout.connect(self.reload_summaries)
        self.summary_timer.start(3000)
        self.reload_summaries()
        self.home()
        try:
            current = self.storage.load()
            if current is not None:
                self.install(current, False, show_home=True)
        except Exception:
            self.status.setText("未能恢复工作索引，原索引未被替换")

    def set_simple_mode(self, enabled, save=True):
        self.stats.setHidden(enabled)
        self.projects.setColumnHidden(1, enabled)
        self.device_table.setColumnHidden(3, enabled)
        for column in (2, 3):
            self.grid.setColumnHidden(column, enabled)
        self.update_project_counts()
        if hasattr(self, "filtered"):
            self.update_page_count()
        if hasattr(self, "physical"):
            self.physical.set_simple_mode(enabled)
        if hasattr(self, "history") and self.history.count():
            for i in range(self.history.count()):
                item = self.history.item(i)
                path = item.data(Qt.UserRole)
                if path:
                    p = Path(path)
                    try:
                        text = (
                            p.parent.name
                            if enabled
                            else p.parent.name + "    ·    " + size(p.stat().st_size)
                        )
                    except OSError:
                        text = p.parent.name
                    item.setText(text)
        if save:
            self.preferences.setValue("simple_mode", enabled)
            self.preferences.sync()
            if self.preferences.status() != QSettings.NoError:
                self.status.setText("简洁模式已切换，但无法保存偏好")

    def update_project_counts(self):
        simple = self.simple.isChecked()
        self.pending_btn.setText("  审核与回退")
        self.pending_btn.setToolTip(
            f"统一审核入口 · {len(self.pending_keys)} 组层级待复核"
        )
        self.project_count.setText(
            "项目树" if simple else f"项目树     /     {len(self.groups)} 组"
        )

    def update_page_count(self):
        pages = max(1, (len(self.filtered) + 149) // 150)
        number = f"{self.page + 1}/{pages}"
        self.counter.setText(
            number if self.simple.isChecked() else f"{len(self.filtered)} 项 · {number}"
        )

    def autosave(self):
        self.dirty = True
        if self.snapshot:
            self.status.setText("历史快照 · 修改需导出独立快照，工作索引保持不变")
            return
        try:
            self.storage.commit(self.cat)
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            self.status.setText("自动保存失败 · " + reason)
            return
        self.dirty = False
        self.status.setText("已自动保存 · 本地工作索引")

    def save_layout(self):
        for name, pane in self.panes.items():
            self.preferences.setValue(name, pane.saveState())
        self.preferences.setValue("columns", self.grid.horizontalHeader().saveState())
        self.preferences.setValue("display", self.display.currentIndex())
        self.preferences.sync()
        self.status.setText(
            "布局已保存，下次启动时生效"
            if self.preferences.status() == QSettings.NoError
            else "无法保存布局"
        )

    def reset_layout(self):
        self.display.setCurrentIndex(0)
        for pane in self.panes.values():
            pane.setSizes(pane.defaults)
        self.grid.horizontalHeader().restoreState(self.initial_columns)
        self.set_simple_mode(self.simple.isChecked(), save=False)
        self.status.setText("已恢复默认布局 · 点击保存布局可保留下次使用")

    def build_home(self):
        w, l = box(pad=18, gap=9)
        self.stack.addWidget(w)
        l.addWidget(row(label("工作区", "hero"), None, label("●   本地只读", "tag")))
        l.addWidget(
            label("手动扫描 · 自动保存本地索引和摘录（未加密） · 不移动原文件", "hint")
        )
        panel, p = box(style="panel", pad=14, gap=7)
        self.workspace = Pane(Qt.Vertical, [360, 220])
        l.addWidget(self.workspace, 1)
        self.workspace.addWidget(panel)
        p.addWidget(
            row(
                label("项目目录"),
                None,
                btn("共享环境", lambda: shared_env.manage(self)),
                btn("移出列表", self.remove_root),
                btn("＋ 添加目录", self.add_root),
            )
        )
        self.roots = QListWidget()
        self.roots.setMinimumHeight(76)
        p.addWidget(self.roots, 1)
        self.add_tool_rows([])
        p.addWidget(
            label("勾选工具目录参与扫描。会话仅作辅助线索，不显示在文件地图。", "hint")
        )
        p.addWidget(
            row(
                btn("查看扫描明细", self.details),
                btn("跨项目体检", self.inspect_all),
                None,
                btn("开始扫描   →", self.start_scan, "primary"),
            )
        )
        q, h = box(style="panel", pad=14, gap=7)
        self.workspace.addWidget(q)
        h.addWidget(row(label("独立快照"), None, btn("打开选中档案", self.restore)))
        self.history = QListWidget()
        self.history.itemDoubleClicked.connect(lambda _: self.restore())
        h.addWidget(self.history, 1)
        h.addWidget(
            label(
                "按版本保存到 Project Atlas / archives。档案仅供本机使用，打开后可再次扫描。",
                "hint",
            )
        )
        l.addWidget(
            row(
                label("项目演变   ·   预留功能，尚未启用", "hint"),
                None,
                btn(
                    "使用说明",
                    lambda: self.showtext(
                        "项目图谱", (APP / "README.md").read_text(encoding="utf8")
                    ),
                ),
            )
        )

    def build_project(self):
        w, l = box(pad=16, gap=8)
        self.stack.addWidget(w)
        self.category_button = btn("调整上级", self.assign)
        self.heading = label("", "hero")
        self.heading.setWordWrap(True)
        self.heading.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        l.addWidget(
            row(
                (self.heading, 1),
                self.category_button,
                btn("扫描明细", self.details),
                btn("运行项目体检", self.inspect, "primary"),
            )
        )
        self.location = label("", "hint")
        self.location.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.include = QCheckBox("包含子项目")
        self.include.clicked.connect(self.refresh_scope)
        l.addWidget(row((self.location, 1), self.include))
        stats = []
        self.numbers = []
        for name in ("索引文件", "已列大小", "文档", "代码与数据"):
            tile, b = box(style="stat", pad=13, gap=4)
            val = label("—", "figure")
            self.numbers.append(val)
            b.addWidget(val)
            b.addWidget(label(name, "hint"))
            stats.append((tile, 1))
        self.stats = row(*stats)
        l.addWidget(self.stats)
        self.tabs = QTabWidget()
        l.addWidget(self.tabs, 1)

        def tab(t):
            page, layout = box(pad=13)
            self.tabs.addTab(page, t)
            return layout

        o = tab("概览")
        self.over = viewer()
        o.addWidget(self.over, 1)
        self.output_dir = None
        self.output_open = False
        self.core_files = []
        self.output_files = []
        self.output_overview = btn("打开运行产物", self.open_output_from_overview)
        self.output_overview.hide()
        o.addWidget(
            row(
                label("摘录来自原文，未经过模型改写", "hint"),
                None,
                self.output_overview,
                btn("编辑项目备注", self.note),
            )
        )
        f = tab("文件地图")
        self.search = field("搜索文件名、路径或摘要")
        self.search.returnPressed.connect(self.table)
        self.delay = QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.setInterval(300)
        self.delay.timeout.connect(self.table)
        self.search.textEdited.connect(lambda _: self.delay.start())
        self.kind = QComboBox()
        self.kind.addItems(["全部", "待复核", "文档", "代码与数据", "其他"])
        self.kind.currentIndexChanged.connect(self.table)
        f.addWidget(
            row(
                (self.search, 1),
                self.kind,
                btn("筛选", self.table),
                btn("查正文", self.contents),
                btn("Everything", self.lookup),
            )
        )
        self.output_caption = label("", "hint")
        self.output_caption.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.output_toggle = btn("进入运行产物", self.toggle_run_output)
        self.output_strip = row((self.output_caption, 1), self.output_toggle)
        self.output_strip.hide()
        f.addWidget(self.output_strip)
        self.map = Blocks()
        self.map.changed.connect(self.breadcrumb)
        self.map.listing.connect(self.show_rows)
        self.axis = QComboBox()
        self.axis.addItems(["目录分块", "项目分块", "文件类型"])
        self.axis.currentIndexChanged.connect(self.table)
        self.mode = QComboBox()
        self.mode.addItems(["按文件数", "按大小"])
        self.mode.currentIndexChanged.connect(self.weigh)
        self.crumb = label("", "hint")
        self.crumb.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.up = btn("‹ 上一级", self.go_up)
        self.display = QComboBox()
        self.display.addItems(["地图＋列表", "仅地图", "仅列表"])
        self.display.currentIndexChanged.connect(self.change_display)
        f.addWidget(row(self.up, (self.crumb, 1), self.axis, self.mode, self.display))
        self.views = Pane(Qt.Horizontal, [440, 410])
        self.map.setMinimumWidth(150)
        self.views.addWidget(self.map)
        f.addWidget(self.views, 1)
        self.grid = QTableWidget(0, 4)
        self.grid.setHorizontalHeaderLabels(["文件名", "类别", "大小", "最后修改"])
        self.grid.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.grid.setSelectionMode(QAbstractItemView.SingleSelection)
        self.grid.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.grid.verticalHeader().hide()
        self.grid.setAlternatingRowColors(True)
        self.grid.setShowGrid(False)
        self.grid.setMinimumWidth(200)
        self.grid.setColumnWidth(0, 225)
        self.grid.setColumnWidth(1, 88)
        self.grid.setColumnWidth(2, 85)
        self.grid.setColumnWidth(3, 168)
        self.initial_columns = self.grid.horizontalHeader().saveState()
        self.grid.itemDoubleClicked.connect(lambda _: self.preview())
        self.grid.itemSelectionChanged.connect(self.file_status)
        self.views.addWidget(self.grid)
        self.selection = label("", "hint")
        self.selection.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        f.addWidget(self.selection)
        self.page = 0
        self.counter = label("", "hint")
        self.actions = row(
            self.counter,
            btn("‹", lambda: self.turn(-1)),
            btn("›", lambda: self.turn(1)),
            None,
            btn("预览", self.preview),
            btn("定位", self.reveal),
            btn("关联项目", self.link),
            btn("交给助手", self.focus_file),
        )
        f.addWidget(self.actions)
        self.map_hint = label(
            "色块面积表示文件数量。点击目录下钻，点击文件或其余条目查看列表，右键返回。",
            "hint",
        )
        f.addWidget(self.map_hint)
        d = tab("体检与记录")
        self.report = viewer()
        d.addWidget(self.report, 1)
        d.addWidget(label("体检仅比较本项目。原始文件不移动、不改名、不清理。", "hint"))
        self.tabs.setCurrentIndex(1)
        a = tab("分析助手")
        self.url = field("模型接口")
        self.url.setText(os.getenv("ATLAS_MODEL_URL", "http://127.0.0.1:1234/v1"))
        self.model = QComboBox()
        self.model.setEditable(True)
        self.model.setMinimumContentsLength(15)
        self.model.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.model.setEditText(os.getenv("ATLAS_MODEL", ""))
        self.model.lineEdit().setPlaceholderText("模型 ID")
        a.addWidget(
            row(
                (self.url, 1),
                (self.model, 1),
                btn("读取列表", self.get_models),
            )
        )
        self.analysis_hint = label("", "hint")
        self.analysis_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        a.addWidget(
            row((self.analysis_hint, 1), btn("配置模型", self.task_model_settings))
        )
        self.skill = QComboBox()
        self.skill.addItems(ai.SKILLS)
        self.consent = QCheckBox("本次允许查阅相关会话")
        self.focus = label("未指定文件", "hint")
        a.addWidget(
            row(
                self.skill,
                self.consent,
                (self.focus, 1),
                btn("清除指定", lambda: self.set_focus(None)),
            )
        )
        self.question = QPlainTextEdit()
        self.question.setPlaceholderText("可填写多行问题，留空按技能执行")
        self.question.setTabChangesFocus(True)
        self.question.setMinimumHeight(55)
        self.focus.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.limit_label = label("", "hint")
        self.limit_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.skill.currentIndexChanged.connect(self.limit_info)
        self.accept_btn = btn("审核归类建议", self.assign)
        a.addWidget(
            row(
                (self.limit_label, 1),
                self.accept_btn,
                btn("仅本次", lambda: self.settings(True)),
                btn("任务设置", self.settings),
            )
        )
        self.limit_info()
        self.answer = viewer(
            "选择技能并启动。模型会收到候选名称、短摘要和选中的正文片段。"
        )
        self.chat = Pane(Qt.Vertical, [85, 235])
        self.chat.addWidget(
            row((self.question, 1), btn("启动分析", self.ask, "primary"))
        )
        self.chat.addWidget(self.answer)
        a.addWidget(self.chat, 1)

    def build_devices(self):
        w, l = box(pad=18, gap=10)
        self.device_page = self.stack.addWidget(w)
        l.addWidget(
            row(label("跨设备文件", "hero"), None, label("按需更新 · 只读", "tag"))
        )
        self.device_index = DeviceIndex(APP / "devices.sqlite")
        self.organization = Organization(APP)
        self.device_view = QComboBox()
        self.device_view.addItems(["按服务器查看", "按相似项目查看"])
        self.device_view.currentIndexChanged.connect(self.reload_device_scope)
        self.device_limit = 300
        self._device_typing = False
        self.device_delay = QTimer(self)
        self.device_delay.setSingleShot(True)
        self.device_delay.setInterval(300)
        self.device_delay.timeout.connect(self.display_devices)
        self.device_filter = field("输入项目名或文件名")
        self.device_filter.textEdited.connect(self._device_filter_edited)
        self.device_filter.textChanged.connect(self._device_filter_changed)
        self.device_filter.returnPressed.connect(self.display_devices)
        l.addWidget(
            row(
                self.device_view,
                (self.device_filter, 1),
                btn("刷新配置设备", self.refresh_devices, "primary"),
                btn("校验重复文件", self.verify_devices),
            )
        )
        self.device_hint = label("", "hint")
        self.device_hint.setWordWrap(True)
        l.addWidget(self.device_hint)
        self.device_table = QTableWidget(0, 4)
        self.device_table.setHorizontalHeaderLabels(
            ["设备", "文件路径", "索引状态", "大小"]
        )
        self.device_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.device_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.device_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.device_table.setAlternatingRowColors(True)
        self.device_table.verticalHeader().hide()
        self.device_table.setColumnWidth(0, 130)
        self.device_table.setColumnWidth(2, 140)
        self.device_table.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.Stretch
        )
        self.device_tree = QTreeWidget()
        self.device_tree.setHeaderLabels(["范围", "索引状态"])
        self.device_tree.setMinimumWidth(200)
        self.device_tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.device_tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.device_tree.itemSelectionChanged.connect(self.display_devices)
        split = QSplitter(Qt.Horizontal)
        split.addWidget(self.device_tree)
        split.addWidget(self.device_table)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 3)
        split.setSizes([265, 650])
        l.addWidget(split, 2)
        self.device_more = btn("加载更多", self.load_more_devices)
        self.device_more.setVisible(False)
        l.addWidget(
            row(
                btn("审核组织方案…", self.review_organization),
                btn("撤销刚应用的归类…", self.undo_organization),
                None,
                self.device_more,
                btn("复制选中文件路径", self.copy_device_path),
            )
        )
        self.device_report = viewer(
            "重复检测只报告已验证的同内容文件，不删除、不同步。"
        )
        l.addWidget(self.device_report, 1)

    def build_task_chat(self):
        page, layout = box(pad=16, gap=8)
        self.task_tabs = QTabWidget()
        self.task_chat_page = self.stack.addWidget(self.task_tabs)
        self.task_tabs.addTab(page, "任务对话")
        self.physical = PhysicalPage(APP / "physical-moves.sqlite", self)
        self.task_tabs.addTab(self.physical, "实体整理 · 手动与回退")
        self.task_tabs.currentChanged.connect(self.reset_task_grants)
        self.task_history = []
        self.task_scope = None
        self.task_budget = QSpinBox()
        self.task_budget.setRange(2, harness.MAX_CALLS)
        self.task_budget.setValue(harness.DEFAULT_CALLS)
        self.task_budget.setToolTip(
            f"每轮最多调用模型 2–{harness.MAX_CALLS} 次，含独立复核。提前完成即停止。"
        )
        self.task_budget.setSuffix(" 次")
        model_hint = label("", "hint")
        model_hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.model_hint = model_hint
        layout.addWidget(
            row(
                (model_hint, 1),
                btn("配置模型", self.task_model_settings),
                btn("新对话", self.clear_task),
            )
        )
        self.task_mode = QComboBox()
        self.task_mode.addItems(
            [
                "通用任务",
                "旧版本归集 · 隔离与恢复",
                "批量整理 · 预览与回退",
                "回收站 · 旧目录",
            ]
        )
        self.task_guide = label("", "hint")
        self.task_guide.setWordWrap(True)
        layout.addWidget(row(self.task_mode, (self.task_guide, 1)))
        self.task_project = QComboBox()
        self.task_project.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.task_project.currentIndexChanged.connect(
            lambda _: self.task_project.setToolTip(
                str(self.task_project.currentData() or "")
            )
        )
        self.task_destination = field("选一个已存在的目标目录，与源项目互不包含")
        self.task_destination.setReadOnly(True)
        self.task_allow = QCheckBox("允许隔离明显简陋的旧版本（同盘、可按批恢复）")
        self.task_pending = None
        self.task_prompt = TaskInput()
        self.task_prompt.setTabChangesFocus(True)
        self.task_prompt.setMaximumHeight(92)
        self.task_prompt.setMinimumHeight(56)
        self.task_read = QCheckBox("读正文片段")
        self.task_index = QCheckBox("查询项目与设备索引")
        self.task_organize = QCheckBox("调整未锁定的项目关系")
        self.task_organize.setToolTip(
            "本轮允许查询项目名称并调整所选项目未锁定的逻辑关系、提交环境标记建议，不查询设备，不移动文件。"
        )
        self.task_quarantine = QCheckBox("允许隔离原件（可恢复）")
        self.task_quarantine.setToolTip(
            "仅限本次、所选本机项目内普通文件。移入同盘恢复区；不是永久删除，也不防磁盘损坏。"
        )
        self.task_transcript = viewer(
            "直接输入问题、写作要求或任务目标。选项目后可检索和比对文件。\n本轮权限按次授予。模型会收到问题、同范围近期对话和工具结果。"
        )

        def choose_destination():
            p = QFileDialog.getExistingDirectory(self, "选择目标目录")
            if p:
                self.task_destination.setText(p)

        self.task_run_btn = btn("发送并执行", self.run_task_chat, "primary")
        self.task_review_btn = btn("审核与回退", self.open_task_review)
        self.task_old_restore_btn = btn(
            "打开旧任务清单…", lambda: self.review_route("manifest")
        )
        self.task_source_label = label("源项目", "hint")
        layout.addWidget(row(self.task_source_label, (self.task_project, 1)))
        self.task_target_row = row(
            label("目标目录", "hint"),
            (self.task_destination, 1),
            btn("选择…", choose_destination),
        )
        layout.addWidget(self.task_target_row)
        self.task_reset_dest = btn("清除目标", self.task_destination.clear)
        layout.addWidget(
            row(
                self.task_read,
                self.task_index,
                self.task_allow,
                None,
                self.task_reset_dest,
            )
        )
        layout.addWidget(row(self.task_organize, self.task_quarantine, None))
        self.task_batch_options, batch_layout = box(pad=0, gap=5)
        self.task_batch_scope = field("选择覆盖待整理项目的本机范围")
        self.task_batch_scope.setReadOnly(True)

        def choose_scope():
            p = QFileDialog.getExistingDirectory(
                self, "选择整理范围（不要选 Project Atlas 自身的上级目录）"
            )
            if p:
                self.task_batch_scope.setText(p)

        batch_layout.addWidget(
            row(
                label("整理范围", "hint"),
                (self.task_batch_scope, 1),
                btn("选择…", choose_scope),
            )
        )
        self.task_batch_move = QCheckBox("允许通过可移植性检查的实验包同盘移动")
        self.task_batch_apply = btn(
            "授权并执行预览", lambda: batch_ui.apply(self), "primary"
        )
        self.task_batch_apply.setEnabled(False)
        self.batch_pending = None
        self.task_batch_scope.textChanged.connect(lambda: batch_ui.reset(self))
        self.task_batch_move.toggled.connect(lambda: batch_ui.reset(self))
        self.task_batch_recover = btn("同步中断记录…", lambda: batch_ui.recover(self))
        self.task_batch_recover.setToolTip(
            "核对已有签名账本并补齐索引或回执，不发起新的文件移动或回退。"
        )
        batch_layout.addWidget(
            row(
                self.task_batch_move,
                None,
                self.task_batch_recover,
                self.task_batch_apply,
            )
        )
        layout.addWidget(self.task_batch_options)
        self.task_recycle_options, recycle_layout = box(pad=0, gap=5)
        self.task_recycle_scope = field("选择包含主项目和旧目录的本机范围")
        self.task_recycle_scope.setReadOnly(True)
        self.task_recycle_scope.textChanged.connect(lambda: recycle_ui.reset(self))
        self.task_prompt.textChanged.connect(lambda: recycle_ui.reset(self))
        self.task_recycle_apply = btn(
            "查看待批准方案", lambda: recycle_ui.open_queue(self), "primary"
        )
        self.task_recycle_recover = btn(
            "同步中断记录…", lambda: recycle_ui.recover(self)
        )
        from recycle_paths import DEFAULT_VAULT

        self.task_recycle_target = label(f"回收站：{DEFAULT_VAULT}", "hint")
        self.task_recycle_target.setTextInteractionFlags(Qt.TextSelectableByMouse)
        recycle_layout.addWidget(
            row(
                label("整理范围", "hint"),
                (self.task_recycle_scope, 1),
                btn("选择", lambda: recycle_ui.choose_scope(self)),
            )
        )
        recycle_layout.addWidget(
            row(
                (self.task_recycle_target, 1),
                btn("本地检查", lambda: recycle_ui.propose(self, local=True)),
                self.task_recycle_recover,
                self.task_recycle_apply,
            )
        )
        layout.addWidget(self.task_recycle_options)
        layout.addWidget(self.task_transcript, 1)
        layout.addWidget(row((self.task_prompt, 1), self.task_run_btn))
        layout.addWidget(
            row(
                self.task_review_btn,
                self.task_old_restore_btn,
                None,
                label("通用调用上限", "hint"),
                self.task_budget,
            )
        )

        self.task_mode.currentIndexChanged.connect(self.change_task_mode)
        self.task_project.currentIndexChanged.connect(self.reset_task_grants)
        self.task_destination.textChanged.connect(self.reset_task_grants)
        self.change_task_mode()

    def reset_task_grants(self, *_):
        batch_ui.reset(self)
        recycle_ui.reset(self)
        self.task_pending = None
        self.task_allow.setChecked(False)
        self.task_read.setChecked(False)
        self.task_index.setChecked(False)
        self.task_organize.setChecked(False)
        self.task_quarantine.setChecked(False)
        has_scope = self.task_mode.currentIndex() == 0 and bool(
            self.task_project.currentData()
        )
        self.task_organize.setEnabled(has_scope)
        self.task_quarantine.setEnabled(has_scope)

    def change_task_mode(self, *_):
        self.reset_task_grants()
        mode = self.task_mode.currentIndex()
        general = mode == 0
        batch_mode = mode == 2
        recycle_mode = mode == recycle_ui.MODE
        self.task_recycle_options.setVisible(recycle_mode)
        self.task_old_restore_btn.setVisible(mode in (0, 1))
        self.task_target_row.setVisible(not recycle_mode)
        self.task_reset_dest.setVisible(not recycle_mode)
        self.task_batch_options.setVisible(batch_mode)
        self.task_read.setVisible(not (batch_mode or recycle_mode))
        self.task_index.setVisible(not (batch_mode or recycle_mode))
        self.task_source_label.setText(
            "主项目" if (batch_mode or recycle_mode) else "源项目"
        )
        self.task_destination.setPlaceholderText(
            "选择整理范围外的本机归档目录"
            if batch_mode
            else "选一个已存在的目标目录，与源项目互不包含"
        )
        self.task_run_btn.setText("生成整理预览" if batch_mode else "发送并执行")
        for widget in (self.task_budget, self.task_index, self.task_read):
            widget.setEnabled(general)
        self.task_organize.setVisible(general)
        self.task_quarantine.setVisible(general)
        self.task_guide.setText(
            "可直接问答或拟稿。选项目后才可改文件；磁盘操作立即生效，隔离须单独授权。"
            if general
            else "仅处理一级版本目录和版本 ZIP。校验后方可隔离，入包原件保留。"
        )
        if batch_mode:
            self.task_guide.setText(
                "查找旧版本、实验包与独立子项目。先预览，再授权一次。仅支持本机同盘搬动；不执行脚本。"
            )
        self.task_allow.setVisible(mode == 1)
        self.task_prompt.setPlaceholderText(
            "输入任务，可多行。例如：阅读 README 并整理一份入门指南"
            if general
            else "例如：把旧版归集成 ZIP，简陋的原型先隔离"
        )
        if batch_mode:
            self.task_prompt.setPlaceholderText(
                "例如：归档旧版，归并独特实验，把独立子项目升为顶层。"
            )

        if recycle_mode:
            self.task_run_btn.setText("生成回收站预览")
            self.task_guide.setText(
                "选主项目和共同上级目录。可直接本地检查，或输入要求让模型分析。批准前不会移动。"
            )
            self.task_prompt.setPlaceholderText(
                "例如：查看是否有已被新版替代、无依赖的旧目录可移入回收站。"
            )

    def show_task_chat(self):
        previous = (
            self.task_project.currentData()
            if self.stack.currentIndex() == self.task_chat_page
            else self.g
        )
        self.task_project.clear()
        self.task_project.addItem("不选项目 · 仅对话或授权查索引", "")
        if not self.snapshot:
            for key, depth in ordered(self.parents):
                if Path(key).is_absolute() and Path(key).is_dir():
                    self.task_project.addItem(
                        "  " * depth + self.project_caption(key), key
                    )
        self.task_project.setCurrentIndex(max(0, self.task_project.findData(previous)))
        self.stack.setCurrentIndex(self.task_chat_page)
        self.task_tabs.setCurrentIndex(0)

    def task_chat_job(self, title, fn, finished, on_finish=None):
        def run(progress):
            try:
                return (True, fn(progress))
            except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
                return (False, str(exc)[:260])

        def show(result):
            if on_finish:
                on_finish()
            if result[0]:
                finished(result[1])
            else:
                self.task_transcript.appendPlainText(
                    "\n未完成："
                    + result[1]
                    + "\n如果目标目录已有批次，请查看其任务记录再决定是否恢复。"
                )
                self.status.setText(title + "未完成")

        self.task(title, run, show, can_cancel=False)

    def run_task_chat(self):
        if self.task_mode.currentIndex() == recycle_ui.MODE:
            return recycle_ui.propose(self)
        if self.task_mode.currentIndex() == 2:
            return batch_ui.propose(self)
        source = self.task_project.currentData()
        dest = self.task_destination.text()
        prompt = self.task_prompt.text().strip()
        general = self.task_mode.currentIndex() == 0
        private = (
            self.cat.private_dirs() + list(self.cat.environment_paths())
            if self.cat
            else []
        )
        if any(
            Path(raw).is_relative_to(folder)
            for raw in (source, dest)
            if raw
            for folder in private
        ) or (
            not general
            and source
            and any(folder.is_relative_to(source) for folder in private)
        ):
            self.task_transcript.appendPlainText("请避开私有会话与共享环境目录。")
            return
        if general and not prompt:
            self.task_transcript.appendPlainText("请先输入任务。")
            return
        if (
            general
            and source
            and not dest
            and (family := recycle_ui.cleanup_family(prompt))
        ):
            return recycle_ui.family_preview(self, source, prompt, family)
        if general and dest and not source:
            self.task_transcript.appendPlainText("选择目标目录时还需指定本机源项目。")
            return
        if not general and (not source or not dest or not prompt):
            self.task_transcript.appendPlainText(
                "请选择源项目、目标目录，再输入一条要求。"
            )
            return
        try:
            primary = self.model_for("通用任务" if general else "旧版本归集")
            review = self.model_for("失败复核") if general else primary
            invoke = mp.adapter(primary)
            reviewer = mp.adapter(review) if review != primary else None
        except ValueError as exc:
            self.task_transcript.appendPlainText(
                "请在「分析助手」配置模型：" + str(exc)
            )
            return
        allow = general or self.task_allow.isChecked()
        read_ok, index_ok = self.task_read.isChecked(), self.task_index.isChecked()
        organize_ok = general and self.task_organize.isChecked()
        quarantine_ok = general and self.task_quarantine.isChecked() and bool(source)
        scope = (source, dest, general, primary, review)
        if not self.confirm_model_send(
            "本轮请求、近期对话及授权范围内的工具结果（" + primary["model"] + "）",
            primary["url"],
        ):
            return
        if reviewer and not self.confirm_model_send(
            "若触发失败复核，目标和失败记录（" + review["model"] + "）", review["url"]
        ):
            return
        if self.task_scope != scope:
            self.task_history = []
            self.task_scope = scope
        turns = [
            item["turn"]
            for item in self.task_history
            if (read_ok or not item["read"])
            and (index_ok or organize_ok or not item["index"])
        ]
        budget = self.task_budget.value()
        combined = prompt
        if not general and self.task_pending and self.task_pending[0] == scope:
            combined = (
                self.task_pending[1][:300]
                + "\n待澄清："
                + self.task_pending[2][:100]
                + "\n用户补充："
                + prompt[:260]
            )
        self.task_pending = None
        self.task_prompt.clear()
        self.reset_task_grants()
        if general:
            self.task_version = self.storage.version
            initial_version = self.storage.version
            index_entries = (
                tuple(self.cat.items) if index_ok and self.cat and source else None
            )
            project_names = (
                [k for k in self.groups] if index_ok or organize_ok else None
            )
            organize = (
                self.organize_task
                if organize_ok
                and source
                and self.cat
                and not self.snapshot
                and not self.dirty
                else None
            )
            if not allow:
                perm_note = "本轮不移动或改名"
            elif not source:
                perm_note = "本轮仅对话或查询索引，不改动文件"
            elif not dest:
                perm_note = "本轮允许在项目内新建文稿、改名（未选目标，不能移动或打包）"
            else:
                perm_note = "本轮允许在项目内新建文稿、改名，并向选定目标同盘移动或打包"
            if source:
                if read_ok:
                    perm_note += "；完整读取的文稿可编辑"
                perm_note += (
                    "；已授权同盘隔离，可从变更记录恢复"
                    if quarantine_ok
                    else "；不允许隔离"
                )
            if organize_ok:
                perm_note += (
                    "；允许调整未锁定关系" if organize else "；索引状态不可写，关系只读"
                )
            self.task_transcript.appendPlainText(
                f"\n你：{prompt}\n项目：{source or '未选'}  ·  目标：{dest or '未选（不跨目录）'}\n"
                + perm_note
            )

            def sync_committed():
                if self.storage.version != initial_version:
                    reloaded = self.storage.load()
                    if reloaded is not None:
                        self.install(reloaded, False)
                        if source in self.node_by_key:
                            self.select(self.node_by_key[source])
                        self.show_task_chat()

            def report(r):
                lines = []
                for i, receipt in enumerate(r["receipts"], 1):
                    kind = receipt["tool"]
                    title = {
                        "list_dir": "浏览目录",
                        "tree": "目录树",
                        "stat": "属性",
                        "index_search": "索引搜索",
                        "organize": "关系调整",
                        "write": "写作",
                        "edit": "编辑",
                        "delete": "备份隔离",
                        "read": "阅读",
                        "plan": "计划",
                        "projects": "项目索引",
                        "devices": "设备索引",
                        "search": "搜索",
                        "move": "移动",
                        "rename": "改名",
                        "undo": "撤回",
                        "pack": "打包",
                        "compare": "比较",
                    }.get(kind, "请求")
                    prefix = f"{i}. {title} · "
                    if not receipt["ok"]:
                        lines.append(
                            prefix
                            + "未执行或受阻："
                            + receipt["error"]
                            + (
                                f"（第 {receipt['retried_at']} 步同一对象重试成功）"
                                if "retried_at" in receipt
                                else ""
                            )
                        )
                    elif kind == "plan":
                        lines.append(prefix + receipt["message"])
                    elif kind == "read":
                        lines.append(
                            prefix
                            + f"{receipt['path']} · 从第 {receipt['offset'] + 1} 字起读取 {len(receipt['excerpt'])} 字"
                        )
                    elif kind in ("projects", "devices"):
                        lines.append(prefix + "\n" + "\n".join(receipt["matches"]))
                    elif kind == "stat":
                        size = (
                            ""
                            if receipt["bytes"] is None
                            else f" · {receipt['bytes']} 字节"
                        )
                        lines.append(
                            prefix
                            + receipt["path"]
                            + size
                            + " · "
                            + receipt["modified"]
                        )
                    elif kind in ("search", "tree", "list_dir", "index_search"):
                        if receipt.get("next") is not None:
                            lines.append(f"下一页偏移 {receipt['next']}")
                        if receipt.get("partial"):
                            lines.append(
                                "递归搜索达到上限，仅显示已检查部分。查项目请使用一级目录搜索。"
                            )
                        lines.append(
                            prefix
                            + f"匹配 {receipt['total']} 项，保护或跳过 {receipt['skipped']} 项"
                        )
                        lines.extend(
                            f"    #{x['id']}  {'目录' if x['kind'] == 'dir' else '文件'}  {x['path']}"
                            for x in receipt["items"]
                        )
                    elif kind == "compare":
                        lines.append(
                            prefix
                            + str(receipt["ids"])
                            + (" 内容相同" if receipt["equal"] else " 内容不同")
                        )
                    elif kind == "pack":
                        lines.append(
                            prefix
                            + "已校验 ZIP："
                            + str(Path(r["batch"]) / receipt["archive"])
                        )
                    elif kind == "undo":
                        lines.append(prefix + "已回到 " + receipt["after"])
                    else:
                        lines.append(
                            prefix + receipt["before"] + " → " + receipt["after"]
                        )
                if r["batch"]:
                    lines.append("任务目录：" + r["batch"])
                state = {
                    "answer": "仅对话，未执行文件操作",
                    "ask": "待补充",
                    "blocked": "未完成",
                    "retried": "发生重名后已重试，请核对结果",
                    "partial": "有步骤受阻，请核对",
                    "finished": "执行记录已返回",
                }[r["status"]]
                successful = [x["tool"] for x in r["receipts"] if x["ok"]]
                lines.append(
                    f"工具回执 · 移动/改名 {successful.count('move') + successful.count('rename')} 次，"
                    f"撤回 {successful.count('undo')} 次，ZIP {successful.count('pack')} 个"
                )
                lines.append(
                    f"调用 {r['calls']} 次 · "
                    + ("已独立复核" if r["reviewed"] else "常规执行")
                )
                lines.append(state + "\n模型答复：" + r["message"])
                if r["status"] != "blocked":
                    self.task_history.append(
                        dict(
                            turn={
                                "user": prompt[:800],
                                "assistant": r["message"][:1200],
                            },
                            read=read_ok,
                            index=index_ok or organize_ok,
                        )
                    )
                    self.task_history = self.task_history[-4:]
                self.status.setText(state)
                self.task_transcript.appendPlainText("\n".join(lines))
                if r["status"] == "ask":
                    self.task_pending = (scope, combined, r["message"])
                    self.task_prompt.setFocus()

            self.task_chat_job(
                "通用任务",
                lambda progress: harness.execute(
                    source,
                    dest,
                    combined,
                    allow,
                    invoke,
                    progress,
                    reviewer=reviewer,
                    turns=turns,
                    readable=read_ok,
                    allow_quarantine=quarantine_ok,
                    projects=project_names,
                    index_entries=index_entries,
                    devices=self.task_devices if index_ok else None,
                    organize=organize,
                    budget=budget,
                    private=private,
                ),
                report,
                on_finish=sync_committed,
            )
            return
        self.task_transcript.appendPlainText(
            f"\n你：{prompt}\n范围：{source}\n结果目录：{dest}\n"
            + ("允许可撤回隔离" if allow else "只做 ZIP，不隔离")
        )

        def done(result):
            self.task_transcript.appendPlainText("\n助手：" + result["message"])
            if "batch" not in result:
                self.task_transcript.appendPlainText("没有执行。请补充要求后再发送。")
                self.task_pending = (scope, combined, result["message"])
                self.task_prompt.setFocus()
                return
            batch = Path(result["batch"])
            lines = [
                f"已校验 ZIP（{result['members']} 个成员）：{batch / '旧版本.zip'}",
                "任务记录：" + str(batch / "任务记录.json"),
            ]
            for field_, mark in (
                ("archived", "原件保留"),
                ("moved", "已隔离"),
                ("held", "未隔离"),
            ):
                for name in result[field_]:
                    lines.append(f"{mark} · {name}：{result['reasons'].get(name, '')}")
            if result["skipped"]:
                lines.append(
                    f"有 {result['skipped']} 个候选因保护规则、读取或检查上限跳过。"
                )
            self.task_transcript.appendPlainText("\n".join(lines))

        self.task_chat_job(
            "旧版本归集",
            lambda progress: task_chat.execute(
                source, dest, combined, allow, invoke, progress
            ),
            done,
        )

    def restore_task_chat(self):
        if self.task_mode.currentIndex() == recycle_ui.MODE:
            return recycle_ui.restore(self)
        if self.task_mode.currentIndex() == 2:
            return batch_ui.restore(self)
        source = self.task_project.currentData()
        if not source:
            self.task_transcript.appendPlainText("恢复前请选择原来的源项目。")
            return
        general = self.task_mode.currentIndex() == 0
        dest = self.task_destination.text()
        if general and not dest:
            self.task_transcript.appendPlainText("请先选择原来的目标目录。")
            return
        p, _ = QFileDialog.getOpenFileName(
            self,
            "选择原批次任务记录",
            dest,
            "移动记录 (移动记录.json)" if general else "任务记录 (任务记录.json)",
        )
        if not p:
            return

        def done(result):
            lines = ["\n批次恢复结果：" + p]
            for key, caption in (
                ("restored", "已恢复"),
                ("held", "未恢复：路径占用、内容变化或权限"),
                ("unchanged", "原处未动或已恢复"),
            ):
                lines.append(caption + "：" + ("；".join(result[key]) or "无"))
            self.task_transcript.appendPlainText("\n".join(lines))

        self.task_chat_job(
            "恢复原位置",
            lambda _: (
                task_agent.restore(source, dest, p)
                if general
                else task_chat.restore(source, p)
            ),
            done,
        )

    def show_physical(self):
        self.show_task_chat()
        self.task_tabs.setCurrentIndex(1)

    def show_devices(self):
        self.stack.setCurrentIndex(self.device_page)
        self.reload_device_scope()

    def reload_device_scope(self, *_):
        by_family = self.device_view.currentIndex() == 1
        old = self.device_tree.currentItem()
        selected = old.data(0, Qt.UserRole) if old else None
        self.device_tree.blockSignals(True)
        try:
            self.device_tree.clear()
            all_item = QTreeWidgetItem(["全部范围", ""])
            self.device_tree.addTopLevelItem(all_item)
            focus = all_item
            try:
                devices = self.configured_devices()
                snapshots = self.device_index.snapshots(devices)
            except (ValueError, OSError, sqlite3.Error):
                snapshots = []
            for name, rows in organize_snapshots(snapshots, by_family):
                parent = QTreeWidgetItem([name, ""])
                keys = [d.key for d, _, _ in rows]
                parent.setData(0, Qt.UserRole, keys)
                self.device_tree.addTopLevelItem(parent)
                if selected and len(selected) > 1 and keys == selected:
                    focus = parent
                for d, status, stamp in rows:
                    path_type = PureWindowsPath if d.os == "windows" else PurePosixPath
                    leaf = path_type(d.root).name
                    title = f"{d.ssh or '本机'} · {leaf}" if by_family else leaf
                    summary = self.summaries.get("device:" + scope_id(d))
                    child = QTreeWidgetItem([summaries.caption(title, summary), status])
                    child.setData(0, Qt.UserRole, [d.key])
                    child.setToolTip(0, (summary + "\n" if summary else "") + d.root)
                    child.setToolTip(1, status + (f" · {date(stamp)}" if stamp else ""))
                    parent.addChild(child)
                    if selected == [d.key]:
                        focus = child
            self.device_tree.expandToDepth(0)
            self.device_tree.setCurrentItem(focus)
        finally:
            self.device_tree.blockSignals(False)
        self.display_devices()

    def device_scope(self, devices):
        chosen = self.device_tree.currentItem()
        keys = chosen.data(0, Qt.UserRole) if chosen else None
        return [d for d in devices if d.key in keys] if keys else devices

    def configured_devices(self):
        return self.organization.viewed_devices()

    def confirm_organization(self, title, plan, undo=False):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        dialog.resize(790, 510)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            label("仅调整相似项目分组；不移动、不删除文件，也不更改服务器。", "hint")
        )
        lines = ["方案编号: " + plan["plan_id"], ""]
        for row_ in plan["changes"]:
            before, after = (
                (row_["after"], row_["before"])
                if undo
                else (row_["before"], row_["after"])
            )
            lines.extend(
                [f"{row_['device']} · {row_['path']}", f"{before}  →  {after}", ""]
            )
        layout.addWidget(viewer("\n".join(lines)), 1)
        okay = btn("确认撤销" if undo else "确认应用", dialog.accept, "primary")
        cancel = btn("取消", dialog.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        layout.addWidget(row(None, cancel, okay))
        return dialog.exec() == QDialog.Accepted

    def review_organization(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择已预览的组织方案", str(APP), "JSON 文件 (*.json)"
        )
        if not path:
            return
        try:
            plan = read_json_file(path)
            if not isinstance(plan, dict):
                raise ValueError("请选择机器可读的完整预览 JSON 文件")
            self.organization._check_approved_payload(plan, plan.get("plan_id"))
            checked = self.organization.preview(
                {
                    "base_revision": plan["base_revision"],
                    "scope_signature": plan["scope_signature"],
                    "changes": [
                        {"scope_id": r["scope_id"], "family": r["after"]}
                        for r in plan["changes"]
                    ],
                }
            )
            if checked != plan:
                raise ValueError("预览已变化，请重新生成")
            if not self.confirm_organization("确认应用组织方案", checked):
                return
            receipt = self.organization.apply_approved(checked, checked["plan_id"])
            self.reload_device_scope()
            self.status.setText("已应用逻辑归类 · 版本 " + str(receipt["revision"]))
        except (ValueError, OSError, sqlite3.Error, TypeError, KeyError) as exc:
            QMessageBox.warning(self, "未应用归类", str(exc)[:180])

    def undo_organization(self):
        try:
            plan = self.organization.latest_plan()
            if not plan:
                self.status.setText("没有可撤销的最新归类。")
                return
            if not self.confirm_organization("确认撤销组织归类", plan, undo=True):
                return
            receipt = self.organization.undo_approved(plan["plan_id"], plan["plan_id"])
            self.reload_device_scope()
            self.status.setText("已撤销逻辑归类 · 版本 " + str(receipt["revision"]))
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "未撤销归类", str(exc)[:180])

    def _device_filter_edited(self, *_):
        self._device_typing = True

    def _device_filter_changed(self, *_):
        if self._device_typing:
            self._device_typing = False
            self.device_delay.start()
        else:
            self.device_delay.stop()
            self.display_devices()

    def load_more_devices(self):
        self.device_limit += 300
        self.display_devices(reset_limit=False)

    def display_devices(self, *_, reset_limit=True):
        self.device_delay.stop()
        if reset_limit:
            self.device_limit = 300
        self.device_table.clearContents()
        self.device_table.setRowCount(0)
        try:
            devices = self.configured_devices()
            scope = self.device_scope(devices)
            snapshots = self.device_index.snapshots(scope)
            records = self.device_index.search(
                scope,
                self.device_filter.text(),
                limit=self.device_limit + 1,
                snapshots=snapshots,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.device_more.setVisible(False)
            self.device_hint.setText("无法读取跨设备配置或索引：" + str(exc)[:130])
            return
        if not devices:
            self.device_more.setVisible(False)
            self.device_hint.setText(
                "尚未配置设备。将 devices.example.json 复制为 devices.json 后填写要扫描的目录。"
            )
            return
        has_more = len(records) > self.device_limit
        records = records[: self.device_limit]
        self.device_more.setVisible(has_more)
        summary = (
            f"{d.name}：{status}" + (f" · {date(stamp)}" if stamp is not None else "")
            for d, status, stamp, _ in snapshots
        )
        note = (
            self.summaries.get("device:" + scope_id(scope[0]))
            if len(scope) == 1
            else ""
        )
        self.device_hint.setText(
            (note + "\n" if note else "")
            + "  |  ".join(summary)
            + (f" · 当前展示前 {len(records)} 项，可继续加载" if has_more else "")
        )
        self.device_table.setRowCount(len(records))
        for i, (device, name, amount, status, _) in enumerate(records):
            native = PureWindowsPath if device.os == "windows" else PurePosixPath
            path = str(native(device.root) / native(name))
            for j, value in enumerate((device.name, path, status, size(amount))):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.device_table.setItem(i, j, item)

    def copy_device_path(self):
        item = self.device_table.item(self.device_table.currentRow(), 1)
        if item:
            QApplication.clipboard().setText(item.text())
            self.status.setText("已复制路径 · 文件仍在原设备")

    def device_targets(self, action, scoped=False):
        try:
            devices = self.configured_devices()
        except (ValueError, OSError) as exc:
            self.device_hint.setText("无法读取 devices.json：" + str(exc)[:130])
            return []
        if scoped:
            devices = self.device_scope(devices)
        remote = sorted({d.ssh for d in devices if d.ssh})
        if remote:
            answer = QMessageBox.question(
                self,
                action,
                action
                + "会通过 SSH 临时连接以下已配置设备，只读取指定目录：\n"
                + "\n".join(remote)
                + "\n\n不会启动驻留服务或修改文件。继续吗？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return []
        return devices

    def refresh_devices(self):
        devices = self.device_targets("刷新设备索引")
        if devices:
            self.task(
                "刷新设备索引",
                lambda p: self.device_index.refresh(devices, p),
                lambda _: self.reload_device_scope(),
            )

    def verify_devices(self):
        devices = self.device_targets("校验重复文件", scoped=True)
        if not devices:
            return
        query = self.device_filter.text()

        def finish(value):
            groups, failed, capped = value
            sections = ["已验证跨设备同内容组：" + str(len(groups))]
            if failed:
                sections.append(
                    "有些文件无法验证，可能离线、已改动或权限不足：" + "、".join(failed)
                )
            if capped:
                sections.append("已达到扫描预算。缩小搜索范围后可再次核对。")
            if not groups:
                sections.append("在已核对的范围内未确认重复文件。")
            for i, group in enumerate(groups, 1):
                sections.append(f"\n组 {i}")
                for d, (name, _, _) in group:
                    sections.append(f"  {d.name}  ·  {name}")
            self.device_report.setPlainText("\n".join(sections))

        self.task(
            "校验重复文件",
            lambda p: self.device_index.duplicates(devices, query, p),
            finish,
        )

    def stop(self):
        if self.job:
            self.job.requestInterruption()
            self.status.setText("正在取消，等待当前读取或推理结束…")

    def task(self, name, fn, done, can_cancel=True):
        if self.job:
            return
        job = self.job = Job(fn)
        self.shell.setDisabled(True)
        self.bar.show()
        self.cancel.setVisible(can_cancel)
        self.status.setText(name + "…")
        job.status.connect(lambda t: self.status.setText(t[:95]))

        def finish():
            self.shell.setEnabled(True)
            self.bar.hide()
            self.cancel.hide()
            self.job = None
            self.status.setText(name + "已完成")
            if job.error or job.isInterruptionRequested():
                self.status.setText(job.error or "已取消")
            else:
                done(job.value)
            job.deleteLater()

        job.finished.connect(finish)
        job.start()

    def showtext(self, title, t):
        d = QDialog(self)
        d.setWindowTitle(title)
        d.resize(820, 540)
        layout = QVBoxLayout(d)
        layout.addWidget(viewer(t))
        layout.addWidget(btn("关闭", d.accept))
        d.exec()

    def home(self):
        self.stack.setCurrentIndex(0)
        self.history.clear()
        simple = hasattr(self, "simple") and self.simple.isChecked()
        for p in sorted(STORE.glob("*/catalog.sqlite"), reverse=True)[:100]:
            caption = (
                p.parent.name
                if simple
                else p.parent.name + "    ·    " + size(p.stat().st_size)
            )
            self.history.addItem(choice(caption, str(p)))
        if not self.history.count():
            self.history.addItem("暂无独立快照。工作索引会自动保存，无需另行导出。")
        self.history.setCurrentRow(0)
        self.history.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)

    def add_special(self, path, role, enabled=True):
        self.special_dirs[str(path)] = role
        item = QListWidgetItem(f"特殊 · {role}    {path}")
        item.setData(Qt.UserRole, role)
        item.setForeground(QColor("#087568"))
        item.setToolTip(str(path))
        item.setCheckState(Qt.Checked if enabled else Qt.Unchecked)
        self.roots.addItem(item)
        self.sources[path] = item
        return item

    def add_tool_rows(self, selected, custom=None):
        self.special_dirs = {}
        self.sources = {}
        for tool, paths in SOURCES.items():
            for path in paths:
                item = QListWidgetItem(f"工具 · {tool}    {path}")
                item.setData(Qt.UserRole, tool)
                item.setForeground(QColor("#087568"))
                item.setToolTip(str(path))
                item.setCheckState(Qt.Checked if path in selected else Qt.Unchecked)
                self.roots.addItem(item)
                self.sources[path] = item

        for raw, role in (custom or {}).items():
            self.add_special(Path(raw), role, Path(raw) in selected)

    def set_root(self, path):
        if Path(path) in getattr(self, "sources", {}):
            self.sources[Path(path)].setCheckState(Qt.Checked)
            return
        if not self.roots.findItems(path, Qt.MatchExactly):
            self.roots.insertItem(
                self.roots.count() - len(getattr(self, "sources", {})), path
            )

    def add_root(self):
        role, ok = QInputDialog.getItem(
            self,
            "添加目录",
            "选择目录类型。工具工作区按一级子目录分项目，会话记录仅作辅助线索。",
            ["普通项目目录", *["特殊目录 · " + k for k in SPECIAL_TYPES]],
            0,
            False,
        )
        if not ok:
            return
        path = QFileDialog.getExistingDirectory(
            self, "选择" + role, "", QFileDialog.DontResolveSymlinks
        )
        if not path:
            return
        p = Path(path)
        if p in self.sources:
            item = self.sources[p]
            item.setCheckState(Qt.Checked)
            self.roots.setCurrentItem(item)
            self.status.setText("已启用现有目录，保留原类型")
            return
        if not allowed(p) or len(p.parts) < 2:
            self.status.setText("请选择非隐藏、非链接的本地项目目录")
            return
        regular = {
            Path(self.roots.item(i).text())
            for i in range(self.roots.count())
            if not self.roots.item(i).data(Qt.UserRole)
        }
        if any(p.is_relative_to(q) for q in self.sources):
            self.status.setText("该路径已在工具目录内，请直接勾选对应来源")
            return
        if role == "普通项目目录":
            self.set_root(str(p))
            return
        if any(q.is_relative_to(p) for q in regular | set(self.sources)):
            self.status.setText("请先移出重复目录，特殊目录不能包含其他来源")
            return
        item = self.add_special(p, role.split(" · ")[1])
        self.roots.setCurrentItem(item)
        self.status.setText("特殊目录已添加，扫描成功后保存")

    def remove_root(self):
        item = self.roots.currentItem()
        if not item:
            return
        path = next((p for p, it in self.sources.items() if it is item), None)
        if path and str(path) not in self.special_dirs:
            item.setCheckState(Qt.Unchecked)
            return
        if path:
            if (
                self.special_dirs[str(path)] == "会话记录"
                and QMessageBox.question(
                    self,
                    "解除会话目录保护",
                    "移出后，若上级目录仍参与扫描，会话可能作为普通文件被索引。仅暂停请取消勾选。继续移出？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
            self.sources.pop(path)
            self.special_dirs.pop(str(path))
        self.roots.takeItem(self.roots.currentRow())

    def confirm(self):
        return (
            not self.dirty
            or QMessageBox.question(
                self,
                "未保存的结果",
                "继续会替换当前内存结果。仍然继续？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            == QMessageBox.Yes
        )

    def start_scan(self):
        roots = [
            self.roots.item(i).text()
            for i in range(self.roots.count())
            if not self.roots.item(i).data(Qt.UserRole)
        ]
        paths = [
            str(p)
            for p, item in self.sources.items()
            if item.checkState() == Qt.Checked
        ]
        agents = [
            k for k, locs in SOURCES.items() if any(str(p) in paths for p in locs)
        ]
        custom = self.special_dirs.copy()
        if not roots and not paths:
            self.status.setText("请添加目录或选择工具")
            return
        if not self.confirm():
            return
        old = self.storage.load() if self.snapshot else self.cat
        if old and (
            custom != old.special_dirs
            or set(roots) != set(old.roots)
            or set(agents) != set(old.agents)
            or set(paths) != set(map(str, old.selected_tools()))
        ):
            if (
                QMessageBox.question(
                    self,
                    "扫描范围变化",
                    "将按新范围更新工作索引。移出范围的项目将不再显示，原文件不受影响。继续？",
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                != QMessageBox.Yes
            ):
                return
        self.task(
            "扫描",
            lambda p: scan(roots, agents, p, old, paths, custom),
            lambda c: self.install(c, True),
        )

    def install(self, c, fresh, show_home=False):
        if fresh:
            self.snapshot = False
        self.g = ""
        self.delay.stop()
        self.cat = c
        self.recommendations.clear()
        if not fresh:
            self.budgets = {k: c.budgets.get(k, Budget()) for k in ai.SKILLS}
        self.once.clear()
        self.limit_info()
        c.budgets = self.budgets.copy()
        self.dirty = fresh
        self.checks = {}
        self.groups = c.groups()
        self.roots.clear()
        self.add_tool_rows(c.selected_tools(), c.special_dirs)
        for root in c.roots:
            self.set_root(root)
        self.filter.clear()
        self.list_projects()
        if self.node_by_key:
            first = max(
                self.node_by_key,
                key=lambda k: (self.node_by_key[k].childCount(), len(self.groups[k])),
            )
            if show_home:
                # Preserve the default task project without rendering its file grid.
                self.g = first
                self.projects.setCurrentItem(self.node_by_key[first])
                self.home()
            else:
                self.select(self.node_by_key[first])
        else:
            self.home()
        self.status.setText(
            f"{'历史快照' if self.snapshot else '工作索引'}   ·   {len(c.project_files()):,} 文件   /   跳过 {c.skipped}   /   {len(c.issues)} 条提示   ·   {date(c.when)}"
        )

        if fresh:
            self.autosave()
            if not self.dirty:
                self.status.setText(
                    f"已自动保存 · {len(c.project_files()):,} 文件 · 变更待复核 {sum(e.pending_review for e in c.project_files())} · {len(c.issues)} 条提示"
                )

    def reload_summaries(self):
        # Refresh the sidecar after a CLI import; never scan files or contact devices.
        try:
            path = APP / summaries.DB
            stamp = path.stat().st_mtime_ns if path.exists() else None
            if stamp == self.summary_stamp:
                return
            data = summaries.read(APP)
        except (OSError, sqlite3.Error):
            return  # Keep last good labels; a transaction may still be open.
        self.summaries, self.summary_stamp = data, stamp
        if self.groups:
            self.list_projects()
            if self.g in self.groups:
                self.show_summary_heading()
        if self.stack.currentIndex() == self.device_page:
            self.reload_device_scope()

    def project_caption(self, key):
        return summaries.caption(
            title(key), self.summaries.get(summaries.local_id(key))
        )

    def show_summary_heading(self):
        text = self.project_caption(self.g)
        self.heading.setText(text)
        self.heading.setToolTip(text + "\n" + self.g)

    def projects_for(self, g):
        return descendants(self.parents, g)

    def hierarchy_status(self, key):
        if key in self.hierarchy_reasons:
            return "待复核"
        return "已锁定" if self.cat and key in self.cat.parents else "自动归属"

    def refresh_hierarchy(self):
        self.parents = forest(self.groups, self.cat.parents if self.cat else {})
        self.projects.parents = self.parents
        self.hierarchy_reasons, self.hierarchy_suggestions = hierarchy.assess(
            self.parents, self.cat.parents if self.cat else {}, self.recommendations
        )
        self.pending_keys = list(self.hierarchy_reasons)
        self.update_project_counts()
        if self.g in self.parents:
            self.category_button.setText(self.hierarchy_status(self.g) + " · 调整")

    def list_projects(self):
        self.projects.clear()
        self.node_by_key = {}
        self.refresh_hierarchy()
        q = self.filter.text().strip().casefold()
        visible = set()
        for key in self.groups:
            if q in key.casefold() or q in self.project_caption(key).casefold():
                n = key
                while n and n not in visible:
                    visible.add(n)
                    n = self.parents[n]
        tree = ordered(self.parents)
        counts = {k: len(v) for k, v in self.groups.items()}
        for g, _ in reversed(tree):
            if self.parents[g]:
                counts[self.parents[g]] += counts[g]
        for g, depth in tree:
            if g not in visible:
                continue
            item = QTreeWidgetItem([self.project_caption(g), f"{counts[g]:,}"])
            item.setData(0, Qt.UserRole, g)
            item.setToolTip(
                0,
                self.project_caption(g)
                + "\n"
                + g
                + "\n"
                + self.hierarchy_status(g)
                + (
                    "\n" + self.hierarchy_reasons[g]
                    if g in self.hierarchy_reasons
                    else ""
                ),
            )
            item.setTextAlignment(1, Qt.AlignRight | Qt.AlignVCenter)
            item.setToolTip(1, "包含子项目的文件总数")
            top = self.node_by_key.get(self.parents[g])
            if top is None:
                self.projects.addTopLevelItem(item)
            else:
                top.addChild(item)
            self.node_by_key[g] = item
        self.projects.expandToDepth(2)
        if self.g in self.node_by_key:
            self.projects.setCurrentItem(self.node_by_key[self.g])

    def select(self, it, column=0):
        self.g = it.data(0, Qt.UserRole)
        self.projects.setCurrentItem(it)
        self.stack.setCurrentIndex(1)
        has_children = len(self.projects_for(self.g)) > 1
        self.include.setVisible(has_children)
        self.include.setChecked(has_children)
        self.axis.blockSignals(True)
        self.axis.setCurrentIndex(1 if self.g in self.cat.folders else 0)
        self.axis.blockSignals(False)
        self.refresh_scope()

    def refresh_scope(self):
        scope = self.projects_for(self.g) if self.include.isChecked() else [self.g]
        self.active_scope = set(scope)
        self.items = sorted((e for k in scope for e in self.groups[k]), key=rank)
        self.output_dir, self.core_files, self.output_files = partition_run_outputs(
            APP, self.g, self.items
        )
        self.output_open = False
        self.output_overview.setVisible(bool(self.output_files))
        self.output_strip.setVisible(bool(self.output_files))
        self.search.setPlaceholderText("搜索文件名、路径或摘要")
        self.category_button.setText(self.hierarchy_status(self.g) + " · 调整")
        self.show_summary_heading()
        parent = self.parents[self.g]
        self.location.setText(
            ("上级  " + title(parent) + "    /    " if parent else "顶层    /    ")
            + self.g
        )
        self.location.setToolTip(self.g)
        for w, v in zip(
            self.numbers,
            [
                f"{len(self.items):,}",
                size(sum(e.n for e in self.items)),
                sum(e.kind == "文档" for e in self.items),
                sum(e.kind == "代码与数据" for e in self.items),
            ],
        ):
            w.setText(str(v))
        self.refresh_project_overview()
        self.delay.stop()
        self.search.clear()
        # Changing the filter also triggers table(); rebuild only once per selection.
        blocked = self.kind.blockSignals(True)
        self.kind.setCurrentIndex(0)
        self.kind.blockSignals(blocked)
        self.table()
        self.report.setPlainText(
            self.cat.reports.get(self.g, "尚无体检或模型记录。点击右上角运行项目体检。")
        )
        self.set_focus(None)
        self.consent.setChecked(False)
        self.question.clear()
        self.answer.setPlainText(self.recommendations.get(self.g, ("", ""))[1])
        self.limit_info()

    def details(self):
        if not self.cat:
            self.status.setText("尚未扫描")
            return
        c = self.cat
        self.showtext(
            "扫描明细",
            f"{date(c.when)}  ·  {len(c.project_files()):,} 项\n跳过 {c.skipped} 个目录或文件。隐藏、凭据、依赖、重解析点及 Project Atlas 自身默认排除。\n内部来源记录不计入工作文件。只扫描已勾选的来源。\n"
            + "\n".join(
                x
                for x in c.roots + c.agents + c.changes + c.issues
                if not is_history_path(x)
            )
            + "\n\n"
            + c.reports.get("*", ""),
        )

    def persist(self):
        if not self.cat:
            self.status.setText("请先扫描")
            return
        if (
            QMessageBox.question(
                self,
                "保存一份新档案",
                "仅在 Project Atlas / archives 新建版本。包含本地路径、文档和会话短摘录、备注与报告，未加密。继续保存？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return

        def saved(folder):
            self.dirty = False
            self.status.setText("已保存   ·   archives / " + Path(folder).name)
            self.home()

        self.task("保存新档案", lambda _: save(self.cat), saved, False)

    def restore(self):
        p = self.history.currentItem().data(Qt.UserRole)
        if p and self.confirm():

            def opened(c):
                self.snapshot = True
                self.install(c, False)

            self.task("打开档案", lambda _: load(p), opened)

    def note(self):
        t, ok = QInputDialog.getMultiLineText(
            self,
            "项目备注",
            "工作索引自动保存，历史快照需另行导出",
            self.cat.notes.get(self.g, ""),
        )
        if ok:
            self.cat.notes[self.g] = t
            self.autosave()
            self.refresh_project_overview()

    def refresh_project_overview(self):
        text = overview(
            self.g, self.core_files if self.output_dir else self.items, self.cat
        )
        if self.output_dir:
            text += (
                f"\n\n## 运行产物（{len(self.output_files):,} 项）"
                "\n概览优先展示项目资料。运行产物默认折叠，可进入文件地图查看和搜索。"
            )
        self.over.setPlainText(text)

    def open_output_from_overview(self):
        if self.output_dir:
            self.tabs.setCurrentIndex(1)
            self.output_open = True
            self.table()

    def toggle_run_output(self):
        if self.output_dir:
            self.output_open = not self.output_open
            self.table()

    def table(self):
        if not self.g:
            return
        q = self.search.text().lower()
        k = self.kind.currentText()

        def matches(e):
            return (
                k == "全部" or k == e.kind or (k == "待复核" and e.pending_review)
            ) and (not q or q in (e.path + e.brief).lower())

        if not self.output_dir:
            self.filtered = [e for e in self.items if matches(e)]
        else:
            hits = (
                [e for e in self.output_files if matches(e)]
                if q or self.output_open
                else []
            )
            self.filtered = (
                hits
                if self.output_open
                else [e for e in self.core_files if matches(e)] + hits
            )
            self.output_toggle.setText(
                "收起运行产物" if self.output_open else "进入运行产物"
            )
            self.search.setPlaceholderText(
                "在运行产物中搜索文件名、路径或摘要"
                if self.output_open
                else "搜索项目文件（包含已折叠的运行产物）"
            )
            if self.output_open:
                detail = (
                    f"正在查看 output · {len(hits):,} / {len(self.output_files):,} 项"
                )
            elif q:
                detail = f"已折叠 · 本次搜索命中 {len(hits):,} 项，已显示在结果中"
            else:
                detail = "已折叠 · 搜索仍可命中产物"
            self.output_caption.setText(
                f"运行产物 · {len(self.output_files):,} 项   |   {detail}"
            )
            self.output_caption.setToolTip(str(self.output_dir))
        labels = None
        if self.axis.currentIndex() == 1:
            owners = {e.path: k for k in self.active_scope for e in self.groups[k]}
            keys = {owners[e.path] for e in self.filtered}
            from collections import Counter

            names = Counter(title(k) for k in keys)
            labels = {}
            for e in self.filtered:
                key = owners[e.path]
                labels[e.path] = title(key) if names[title(key)] == 1 else key
        elif self.axis.currentIndex() == 2:
            labels = {e.path: (e.ext.upper() or "无扩展名") for e in self.filtered}
        base = str(self.output_dir) if self.output_open and self.output_dir else self.g
        self.map.reset(self.filtered, base, labels)
        if not self.filtered and self.g in self.cat.folders and not self.items:
            self.map_hint.setText(
                "在其他项目的归类菜单中选择此专题，便可在这里查看分块。"
            )

    def breadcrumb(self):
        if not self.map.stack:
            return
        names = [x[2] for x in self.map.stack]
        if self.output_open:
            names[0] = f"{self.output_dir.parent.name}  /  运行产物"
        self.crumb.setText("  /  ".join(names)[-55:])
        self.crumb.setToolTip(str(self.map.stack[-1][0]))
        self.subset = False
        self.change_display()
        self.up.setEnabled(self.output_open or len(self.map.stack) > 1)
        self.map_hint.setText(
            f"{len(self.map.stack[-1][1]):,} 项   ·   {self.mode.currentText()}分配面积   ·   点击目录进入，点击文件查看列表，右键返回。"
        )

        if self.axis.currentIndex():
            self.map_hint.setText(
                f"{len(self.map.stack[-1][1]):,} 项   ·   {self.mode.currentText()}分配面积   ·   点击分块展开文件列表。"
            )

    def weigh(self):
        self.map.by_size = bool(self.mode.currentIndex())
        self.map.rebuild()

    def go_up(self):
        if self.subset:
            self.breadcrumb()
        elif self.output_open and len(self.map.stack) == 1:
            self.toggle_run_output()
        else:
            self.map.back()

    def change_display(self):
        mode = self.display.currentIndex()
        self.map.setVisible(mode != 2)
        self.grid.setVisible(mode != 1)
        self.map_hint.setVisible(mode == 1)
        self.actions.setVisible(mode != 1)
        self.selection.setVisible(mode != 1)
        if getattr(self, "subset", False) and mode != 1:
            return
        self.subset = False
        if self.map.stack:
            self.up.setEnabled(self.output_open or len(self.map.stack) > 1)
            if mode != 1:
                self.populate(self.map.stack[-1][1])

    def switch_view(self):
        self.display.setCurrentIndex(0 if self.display.currentIndex() == 2 else 2)

    def show_rows(self, rows):
        if self.display.currentIndex() == 1:
            self.display.setCurrentIndex(0)
        self.subset = True
        self.up.setEnabled(True)
        self.populate(rows)

    def populate(self, rows):
        self.filtered = rows
        self.page = 0
        self.turn(0)
        if self.rows:
            self.grid.selectRow(0)

    def turn(self, delta):
        pages = max(1, (len(self.filtered) + 149) // 150)
        self.page = max(0, min(self.page + delta, pages - 1))
        i = self.page * 150
        self.rows = self.filtered[i : i + 150]
        self.grid.clearSelection()
        self.grid.setRowCount(len(self.rows))
        for n, e in enumerate(self.rows):
            for j, s in enumerate(
                [
                    e.p.name,
                    e.kind + (" · 待核" if e.pending_review else ""),
                    size(e.n),
                    date(e.stamp / 1e9),
                ]
            ):
                v = QTableWidgetItem(s)
                v.setToolTip(e.path + "\n" + e.brief)
                self.grid.setItem(n, j, v)
        self.update_page_count()
        self.file_status()

    def current(self):
        i = self.grid.currentRow()
        return (
            self.rows[i]
            if self.grid.selectedItems() and 0 <= i < len(self.rows)
            else None
        )

    def file_status(self):
        e = self.current()
        self.selection.setToolTip(e.path if e else "")
        self.selection.setText(
            e.path[-94:] if e else "选择文件或双击预览。搜索后按 Enter。"
        )

    def preview(self):
        e = self.current()
        if not e:
            return
        prefix = e.path + "\n" + e.cwd + "\n\n"
        if (
            e.kind == "会话"
            and QMessageBox.question(
                self, "会话片段", "补读开头最多 4 MB，展示前几条用户消息？"
            )
            != QMessageBox.Yes
        ):
            return
        self.task(
            "读取",
            lambda _: read(e, 6000),
            lambda t: self.showtext(
                e.p.name, prefix + (t or "当前类型只索引元数据，或没有可提取正文。")
            ),
        )

    def reveal(self):
        e = self.current()
        if e and allowed(e.p):
            subprocess.Popen(
                [
                    str(Path(os.environ["SystemRoot"]) / "explorer.exe"),
                    "/select,",
                    e.path,
                ]
            )

    def contents(self):
        q = self.search.text()
        self.task(
            "正文检索",
            lambda p: search_text(self.items, q, p),
            lambda t: self.showtext("当前项目 · 正文检索", t),
        )

    def lookup(self):
        q = self.search.text().strip()
        excluded = [
            Path(p)
            for p, v in self.cat.special_dirs.items()
            if v == "会话记录" or Path(p) not in self.cat.selected_tools()
        ]
        roots = self.cat.roots + [
            str(r)
            for r in self.cat.selected_tools()
            if r.exists()
            and r not in self.cat.private_dirs()
            and r.name not in ("sessions", "archived_sessions", "conversations")
        ]
        self.task(
            "Everything",
            lambda _: (
                "\n".join(
                    x
                    for x in everything.lookup(q, roots).splitlines()
                    if not is_history_path(x)
                    and not any(Path(x).is_relative_to(p) for p in excluded)
                )
                or "没有匹配的工作文件"
            ),
            lambda t: self.showtext("Everything · 所有选定来源 / 文件名", t),
        )

    def link(self):
        e = self.current()
        if not e:
            return
        dest, ok = QInputDialog.getItem(
            self,
            "关联文件",
            "仅调整索引归属，原文件留在原处",
            [e.group] + [g for g in self.groups if g != e.group],
            ([e.group] + [g for g in self.groups if g != e.group]).index(
                self.cat.owner(e)
            ),
            False,
        )
        if ok and (e.pending_review or dest != self.cat.owner(e)):
            current_project = self.g
            old_owner = self.cat.owner(e)
            self.cat.links[e.path] = dest
            e.pending_review = False
            e.inferred = ""
            for affected in (current_project, old_owner, dest):
                self.recommendations.pop(affected, None)
            self.groups = self.cat.groups()
            self.autosave()
            self.checks.clear()
            self.filter.clear()
            self.list_projects()
            target_key = (
                current_project if current_project in self.node_by_key else dest
            )
            if target_key in self.node_by_key:
                self.select(self.node_by_key[target_key])
            if target_key == current_project and dest != current_project:
                self.status.setText(f"已关联至 {title(dest)}（留在当前项目）")

    def record(self, t):
        key = self.g
        self.cat.reports[key] = (
            date(time.time()) + "\n" + t + "\n\n" + self.cat.reports.get(key, "")
        )[:100000]
        self.report.setPlainText(self.cat.reports[key])
        self.autosave()

    def inspect_all(self):
        if not self.cat:
            self.status.setText("请先扫描或打开档案")
            return

        def ready(t):
            self.cat.reports["*"] = t
            self.autosave()
            self.showtext("全部已扫描来源 · 跨项目体检", t)

        self.task("跨项目体检", lambda p: health(self.cat.project_files(), p), ready)

    def inspect(self):
        def ready(t):
            self.checks[(self.g, self.include.isChecked())] = t
            self.record(t)
            self.tabs.setCurrentIndex(2)

        self.task("体检", lambda p: health(self.items, p), ready)

    def get_models(self):
        url = self.url.text()

        def fill(names):
            self.model.clear()
            self.model.addItems(names)
            self.status.setText(f"已发现 {len(names)} 个模型")

        self.task("读取模型", lambda _: ai.models(url), fill)

    def set_focus(self, e):
        self.focus_path = e.path if e else ""
        self.focus.setToolTip(self.focus_path)
        self.focus.setText(e.p.name[:18] if e else "未指定文件")

    def focus_file(self):
        if e := self.current():
            self.set_focus(e)
            self.skill.setCurrentText("文件溯源")
            self.tabs.setCurrentIndex(3)

    def folder(self):
        if not self.cat:
            self.status.setText("请先扫描或打开一个档案")
            return
        text, ok = QInputDialog.getText(
            self, "新建专题", "专题仅用于组织层级，不会创建磁盘目录。请输入名称"
        )
        if not ok:
            return
        name = "专题 · " + text.strip()
        if (
            not text.strip()
            or len(text) > 40
            or any(x in text for x in "\\/:")
            or name in self.groups
        ):
            self.status.setText("名称为空、重复、过长或含有路径符号")
            return
        self.cat.folders.append(name)
        self.cat.parents[name] = ""
        self.groups = self.cat.groups()
        self.autosave()
        self.filter.clear()
        self.list_projects()
        self.select(self.node_by_key[name])
        self.status.setText(
            "历史快照中已新建专题，导出后保存。"
            if self.snapshot
            else "已新建专题（保存失败，请检查状态提示）。"
            if self.dirty
            else "已新建并自动保存专题。选择其他项目，点击归类并将专题设为上级。"
        )

    def analyze_hierarchy(self, dialog, keys):
        if self.job or self.snapshot or self.dirty or not keys:
            return
        keys = [k for k in keys if k in self.parents and k not in self.cat.parents]
        if not keys:
            return
        try:
            profile = self.model_for("项目归类")
            invoke = mp.adapter(profile)
        except ValueError as exc:
            QMessageBox.warning(dialog, "无法批量分析", str(exc))
            return
        purpose = (
            f"分析 {len(keys)} 组，含候选上级的项目名、短摘要和层级编号"
            f"（{profile['model']}，最多 {(len(keys) + 7) // 8} 次请求）"
        )
        if not self.confirm_model_send(purpose, profile["url"]):
            return
        parents = self.parents.copy()
        captions = {k: self.project_caption(k) for k in parents}
        suggestions = self.hierarchy_suggestions.copy()

        def ready(value):
            results, errors = value
            if self.parents != parents:
                self.status.setText("项目树已变化，已丢弃本次建议。")
                return
            self.recommendations.update(results)
            self.list_projects()
            self.limit_info()
            agreed = sum(target == parents[k] for k, (target, _) in results.items())
            summary = (
                f"助手与当前归属一致 {agreed} 组，建议调整 {len(results) - agreed} 组，"
                f"未获得有效结论 {len(keys) - len(results)} 组。"
            )
            if errors:
                summary += " " + errors[0]
            self.status.setText(summary)
            self.pending(report=summary)

        dialog.accept()
        self.task(
            "批量分析项目层级",
            lambda progress: hierarchy_review.analyze(
                keys, parents, captions, suggestions, invoke, progress
            ),
            ready,
        )

    def confirm_hierarchy(self, dialog, keys, use_suggestions):
        if self.job or self.snapshot or self.dirty or not keys:
            return
        if any(k not in self.parents or k in self.cat.parents for k in keys):
            QMessageBox.warning(dialog, "无法批量确认", "项目已锁定或不在当前索引中。")
            return
        if use_suggestions and any(k not in self.hierarchy_suggestions for k in keys):
            return
        changes = {
            k: self.hierarchy_suggestions[k][0] if use_suggestions else self.parents[k]
            for k in keys
        }
        preview = []
        for key, target in changes.items():
            origin = "当前归属"
            if use_suggestions:
                origin = (
                    "助手建议"
                    if self.recommendations.get(key, (None,))[0] == target
                    else "名称匹配"
                )
            preview.append(
                f"【{origin}】{key}\n{self.parents[key] or '顶层'} → {target or '顶层'}"
            )
        d = QDialog(dialog)
        d.setWindowTitle("确认项目归属")
        d.resize(700, 455)
        layout = QVBoxLayout(d)
        layout.addWidget(label(f"锁定 {len(changes)} 组项目归属", "hero"))
        info = label(
            "后续扫描会保留这些上级，旧版回收也会跳过已锁定的项目。"
            "本次只调整项目树，不移动文件。整批可在「审核与回退」中回退。",
            "hint",
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        layout.addWidget(viewer("\n\n".join(preview)), 1)
        cancel = btn("取消", d.reject)
        cancel.setDefault(True)
        commit = btn("确认锁定", d.accept, "primary")
        commit.setAutoDefault(False)
        layout.addWidget(row(None, cancel, commit))
        if d.exec() != QDialog.Accepted:
            return
        cat, groups, parents = self.cat, self.groups, self.parents
        storage = self.storage

        def save_batch(progress):
            candidate = hierarchy.prepare_batch(cat, groups, parents, changes)
            storage.commit(candidate)
            return candidate

        def saved(candidate):
            self.cat = candidate
            self.checks.clear()
            for k in changes:
                self.recommendations.pop(k, None)
            self.list_projects()
            if self.g in self.groups and self.stack.currentIndex() == 1:
                if self.g in self.node_by_key:
                    self.select(self.node_by_key[self.g])
                else:
                    self.refresh_scope()
            message = f"已锁定 {len(changes)} 组归属，可在「审核与回退」中整批回退。"
            self.status.setText(message)
            if self.pending_keys:
                self.pending(report=message)

        dialog.accept()
        self.task("保存项目层级", save_batch, saved, can_cancel=False)

    def pending(self, focus="", report=""):
        if not self.cat or not self.groups:
            self.status.setText("扫描后可查看项目层级")
            return
        self.refresh_hierarchy()
        d = QDialog(self)
        d.setWindowTitle("审核与回退 · 复核项目层级")
        d.resize(960, 620)
        d.setMinimumSize(750, 460)
        l = QVBoxLayout(d)
        l.setContentsMargins(18, 16, 18, 13)
        l.setSpacing(9)
        states = ("待复核", "自动归属", "已锁定")
        partitions = {state: [] for state in states}
        for key in self.groups:
            partitions[self.hierarchy_status(key)].append(key)
        counts = "    ".join(f"{state} {len(partitions[state])}" for state in states)
        l.addWidget(row(label("复核项目层级", "hero"), None, label(counts, "tag")))
        l.addWidget(
            row(
                label("自动归属无需确认。", "hint"),
                label("这里只调整项目树的显示归属，不会移动磁盘文件。", "hint"),
                None,
            )
        )
        if report:
            result = label(report, "hint")
            result.setWordWrap(True)
            l.addWidget(result)
        scope = QComboBox()
        scope.setAccessibleName("层级状态")
        for state in states:
            scope.addItem(f"{state}（{len(partitions[state])}）", state)
        scope.addItem("全部项目", "")
        if focus in self.groups:
            scope.setCurrentIndex(states.index(self.hierarchy_status(focus)))
        search = field("搜索项目、摘要、路径或上级")
        search.setAccessibleName("搜索待复核项目")
        search.setClearButtonEnabled(True)
        select_all = btn("全选当前列表", lambda: items.selectAll())
        l.addWidget(row(scope, (search, 1), select_all))
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        items = QListWidget()
        items.setObjectName("hierarchyReview")
        items.setAccessibleName("复核项目层级")
        items.setSelectionMode(QAbstractItemView.ExtendedSelection)
        items.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        items.setTextElideMode(Qt.ElideRight)
        items.setAlternatingRowColors(True)
        items.setMinimumWidth(220)
        split.addWidget(items)

        panel, detail_layout = box(style="panel", pad=14, gap=8)
        selected_title = label("选择一个项目", "hero")
        selected_title.setWordWrap(True)
        selected_title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        detail_layout.addWidget(selected_title)
        meta = label("", "hint")
        meta.setWordWrap(True)
        detail_layout.addWidget(meta)
        current = label("")
        proposed = label("")
        for value in (current, proposed):
            value.setWordWrap(True)
        before, before_layout = box(style="stat", pad=9, gap=3)
        before_layout.addWidget(label("当前上级", "hint"))
        before_layout.addWidget(current)
        after, after_layout = box(style="stat", pad=9, gap=3)
        after_layout.addWidget(label("建议上级", "hint"))
        after_layout.addWidget(proposed)
        detail_layout.addWidget(row((before, 1), (after, 1)))
        explain = label("选择一行，可查看当前和建议的上级。", "hint")
        explain.setWordWrap(True)
        detail_layout.addWidget(explain)
        disclosure = QCheckBox("展开完整路径与建议说明")
        detail_layout.addWidget(disclosure)
        raw = viewer("")
        raw.setMinimumHeight(70)
        raw.setMaximumHeight(165)
        raw.hide()
        disclosure.toggled.connect(raw.setVisible)
        detail_layout.addWidget(raw)
        detail_layout.addStretch(1)
        split.addWidget(panel)
        split.setStretchFactor(0, 1)
        split.setStretchFactor(1, 2)
        split.setSizes([385, 510])
        l.addWidget(split, 1)

        def open_group(action):
            item = items.currentItem()
            if not item:
                return
            key = item.data(Qt.UserRole)
            if key not in self.node_by_key:
                self.filter.clear()
            if key not in self.node_by_key:
                return
            d.accept()
            self.filter.clear()
            self.select(self.node_by_key[key])
            if action == "view":
                self.tabs.setCurrentIndex(1)
            elif action == "manual":
                self.assign()

        view = btn("查看项目文件", lambda: open_group("view"))
        arrange = btn("调整层级…", lambda: open_group("manual"))
        detail_layout.addWidget(row(view, None, arrange))
        selection = label("", "hint")
        analyze = btn("批量分析", lambda: self.analyze_hierarchy(d, selected()))
        analyze.setToolTip(
            "使用「项目归类」模型，仅发送项目名、短摘要和编号。建议在本次会话内有效。"
        )
        keep = btn("接受当前归属", lambda: self.confirm_hierarchy(d, selected(), False))
        apply = btn(
            "接受建议",
            lambda: self.confirm_hierarchy(d, selected(True), True),
            "primary",
        )
        l.addWidget(row(selection, None, analyze, keep, apply))
        for button in (view, arrange, select_all, analyze, keep, apply):
            button.setAutoDefault(False)

        def selected(suggested=False):
            keys = [item.data(Qt.UserRole) for item in items.selectedItems()]
            return [
                k
                for k in keys
                if k not in self.cat.parents
                and (not suggested or k in self.hierarchy_suggestions)
            ]

        def sync_buttons():
            count = len(selected())
            proposals = len(selected(True))
            modifiable = not (self.job or self.snapshot or self.dirty)
            total = len(items.selectedItems())
            note = (
                f"跳过已锁定 {total - count} 组"
                if total > count
                else "Ctrl / Shift 多选"
            )
            selection.setText(f"已选 {total} 组 · {note}")
            select_all.setEnabled(bool(items.count()))
            keep.setText(f"接受当前归属（{count}）")
            apply.setText(f"接受建议（{proposals}）")
            analyze.setEnabled(modifiable and count > 0)
            keep.setEnabled(modifiable and count > 0)
            apply.setEnabled(modifiable and proposals > 0)

        def show_selection():
            item = items.currentItem()
            view.setEnabled(bool(item))
            arrange.setEnabled(
                bool(item) and not (self.job or self.snapshot or self.dirty)
            )
            if not item:
                clear = scope.currentData() == "待复核" and not self.pending_keys
                selected_title.setText(
                    "没有需要复核的项目" if clear else "没有匹配项目"
                )
                meta.setText("")
                current.setText("—")
                proposed.setText("—")
                explain.setText(
                    "目录归属清晰的项目已自动采用。可切换到「自动归属」查看。"
                    if clear
                    else "换个搜索词或切换层级状态。"
                )
                raw.clear()
                return
            g = item.data(Qt.UserRole)
            parent = self.parents[g]
            agent, agent_reason = self.recommendations.get(g, (None, ""))
            rec, reason = self.hierarchy_suggestions.get(g, (None, ""))
            status = self.hierarchy_status(g)
            text = self.hierarchy_reasons.get(g, "")
            if status == "已锁定":
                text = "后续扫描沿用该归属。批量操作会跳过此项，手动调整可解除锁定。"
            elif status == "自动归属":
                text = (
                    "沿用最近的上级项目目录。"
                    if parent
                    else "没有上级项目目录，自动在顶层展示。"
                )
                text += "无需确认，目录变化时自动更新。"
            if rec is not None:
                source = "助手建议" if rec == agent else "名称匹配"
                proposed.setText(title(rec) if rec else "顶层 · 独立项目")
                if rec == agent and reason:
                    text += " " + reason[:100]
            elif agent == parent and g not in self.cat.parents:
                source = "助手与当前归属一致"
                proposed.setText("与当前一致")
            else:
                source = "保留锁定" if g in self.cat.parents else "按目录识别"
                proposed.setText("暂无调整建议")
            selected_title.setText(self.project_caption(g))
            meta.setText(f"{status} · {source} · {len(self.groups[g])} 个直属条目")
            current.setText(title(parent) if parent else "顶层 · 无上级")
            explain.setText(text)
            raw.setPlainText(
                "项目路径\n"
                + g
                + "\n当前上级\n"
                + (parent or "顶层")
                + ("\n建议上级\n" + (rec or "顶层") if rec is not None else "")
                + "\n\n"
                + (reason or agent_reason or text)
            )

        def fill(*_):
            chosen = items.currentItem()
            old = chosen.data(Qt.UserRole) if chosen else focus
            terms = search.text().casefold().split()
            items.blockSignals(True)
            try:
                items.clear()
                index = 0
                for g in partitions.get(scope.currentData(), self.groups):
                    par = self.parents[g]
                    rec = self.hierarchy_suggestions.get(g, (None, ""))[0]
                    caption = self.project_caption(g)
                    words = " ".join((g, caption, par, rec or "")).casefold()
                    if not all(w in words for w in terms):
                        continue
                    sub = (
                        f"{self.hierarchy_status(g)} · {title(par) if par else '顶层'}"
                    )
                    if rec is not None:
                        sub += " → " + (title(rec) if rec else "顶层")
                    item = choice(f"{caption}\n{sub}", g)
                    item.setToolTip(caption + "\n" + g + "\n" + sub)
                    items.addItem(item)
                    if g == old:
                        index = items.count() - 1
                if items.count():
                    items.setCurrentRow(index)
            finally:
                items.blockSignals(False)
            show_selection()
            sync_buttons()

        scope.currentIndexChanged.connect(fill)
        search.textChanged.connect(fill)
        items.currentItemChanged.connect(lambda *_: show_selection())
        items.itemSelectionChanged.connect(sync_buttons)
        items.itemDoubleClicked.connect(lambda _: open_group("view"))
        fill()
        d.exec()

    def prepare(self):
        self.tabs.setCurrentIndex(3)
        self.skill.setCurrentText("项目归类")
        self.set_focus(None)
        self.question.clear()
        self.answer.setPlainText(
            self.recommendations.get(
                self.g,
                (
                    None,
                    "选择模型，点击启动分析。仅分析当前分组直属文件和候选上级的说明摘要。",
                ),
            )[1]
        )

    def confirm_move(self, key, parent):
        # Restore the previous selection until the user has confirmed the new parent.
        self.projects.setCurrentItem(self.node_by_key.get(self.g))
        if (
            key not in self.parents
            or parent == self.parents[key]
            or parent not in options(self.parents, key)
        ):
            return
        count = len(self.projects_for(key)) - 1
        scope = f"包含 {count} 个下级项目，一起调整。" if count else ""
        saving = (
            "历史快照需另行导出。"
            if self.snapshot
            else "确认后自动保存，后续扫描沿用。"
        )
        box = QMessageBox(self)
        box.setWindowTitle("确认调整项目层级")
        box.setTextFormat(Qt.PlainText)
        box.setText(
            f"将「{title(key)}」移到「{title(parent) if parent else '顶层'}」？"
        )
        box.setInformativeText(
            f"项目　{key}\n原上级　{self.parents[key] or '顶层'}\n新上级　{parent or '顶层'}\n\n{scope}只调整项目树，不移动磁盘文件。{saving}"
        )
        confirm = box.addButton("确认调整", QMessageBox.AcceptRole)
        cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is confirm:
            self.set_parent(key, parent)
            if key in self.node_by_key:
                self.projects.scrollToItem(self.node_by_key[key])

    def set_parent(self, key, parent):
        old_parent = self.parents.get(key, "")
        if parent is None:
            self.cat.parents.pop(key, None)
        else:
            self.cat.parents[key] = parent
        self.groups = self.cat.groups()
        self.autosave()
        self.checks.clear()
        for affected in (key, old_parent, parent or ""):
            self.recommendations.pop(affected, None)
        self.filter.clear()
        self.list_projects()
        if key not in self.node_by_key:
            key = next(
                (str(p) for p in Path(key).parents if str(p) in self.node_by_key),
                next(iter(self.node_by_key), None),
            )
        if key:
            self.select(self.node_by_key[key])
        else:
            self.home()

    def split_directory(self, dialog):
        folder = QFileDialog.getExistingDirectory(
            self, "选择要独立管理的子目录", self.g
        )
        if not folder:
            return
        sub = Path(folder)
        if Path(self.g) not in sub.parents or not any(
            e.p.is_relative_to(sub) for e in self.items
        ):
            QMessageBox.information(
                self, "拆出子目录", "请选择当前项目下含已索引文件的子目录。"
            )
            return
        key = next((g for g in self.groups if Path(g) == sub), str(sub))
        if (
            QMessageBox.question(
                self,
                "设为独立项目",
                f"{key}\n将作为顶层项目。今后扫描沿用此规则，保留单独指定的文件归属。原文件不会移动。",
            )
            != QMessageBox.Yes
        ):
            return
        dialog.accept()
        self.set_parent(key, "")

    def assign(self):
        key = self.g
        targets = options(self.parents, key)
        suggested, reason = self.recommendations.get(key, (None, ""))
        d = QDialog(self)
        d.setWindowTitle("项目归类")
        d.resize(760, 455)
        l = QVBoxLayout(d)
        l.addWidget(label(title(key), "hero"))
        l.addWidget(
            label(
                "只改变项目树，不移动文件。已确认的规则会保留，单独指定的文件归属优先。",
                "hint",
            )
        )
        combo = QComboBox()
        combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        combo.addItems([x or "顶层 · 独立分组" for x in targets])
        choice_key = (
            suggested
            if key not in self.cat.parents and suggested in targets
            else self.parents[key]
        )
        combo.setCurrentIndex(targets.index(choice_key) if choice_key in targets else 0)
        l.addWidget(label("选择要设为上级的项目", "hint"))
        l.addWidget(combo)
        before, before_l = box(style="stat", pad=10, gap=4)
        after, after_l = box(style="stat", pad=10, gap=4)
        before_l.addWidget(label("当前上级", "hint"))
        before_l.addWidget(
            label(title(self.parents[key]) if self.parents[key] else "顶层 · 无上级")
        )
        after_l.addWidget(label("将调整为", "hint"))
        target_preview = label("")
        target_preview.setWordWrap(True)
        after_l.addWidget(target_preview)

        def update_target(i):
            target_preview.setText(
                title(targets[i]) if targets[i] else "顶层 · 独立项目"
            )

        combo.currentIndexChanged.connect(update_target)
        update_target(combo.currentIndex())
        l.addWidget(row((before, 1), (after, 1)))
        if Path(key).is_absolute():
            l.addWidget(
                row(
                    btn("设为独立项目", lambda: apply(parent="")),
                    btn("拆出子目录…", lambda: self.split_directory(d)),
                    None,
                )
            )
        l.addWidget(
            viewer(
                reason
                or self.hierarchy_reasons.get(key, self.hierarchy_status(key))
                + " · "
                + (self.parents[key] or "独立项目")
                + "\n\n"
                + key
            )
        )

        def apply(reset=False, parent=None):
            d.accept()
            if not reset and parent is None:
                parent = targets[combo.currentIndex()]
            self.set_parent(key, parent)

        l.addWidget(
            row(
                btn("恢复自动归类", lambda: apply(True)),
                btn("交给助手", lambda: (d.accept(), self.prepare())),
                None,
                btn("取消", d.reject),
                btn("确认层级", apply, "primary"),
            )
        )
        d.exec()

    def limit_info(self):
        k = self.skill.currentText()
        incoming = k == "变更复核"
        self.consent.setVisible(not incoming)
        if incoming:
            self.consent.setChecked(False)
            self.focus.setText(
                f"待复核 {sum(e.pending_review for e in getattr(self, 'items', []))} 项 · 新增及修改"
            )
        else:
            path = getattr(self, "focus_path", "")
            self.focus.setText(Path(path).name[:18] if path else "未指定文件")
        b = self.once.get(k, self.budgets[k])
        self.limit_label.setText(
            f"{'本次' if k in self.once else '上限'}  {b.rounds} 轮  ·  {b.files} 份  ·  每轮 {b.batch} 份  ·  每份 {b.chars} 字"
        )
        self.limit_label.setToolTip(self.limit_label.text())
        self.accept_btn.setVisible(k == "项目归类")
        self.accept_btn.setEnabled(
            self.g in self.recommendations
            and self.g in self.hierarchy_suggestions
            and self.recommendations[self.g][0] == self.hierarchy_suggestions[self.g][0]
        )

    def settings(self, once=False):
        d = QDialog(self)
        d.setWindowTitle("项目图谱   ·   任务设置")
        l = QVBoxLayout(d)
        l.setSpacing(16)
        l.setContentsMargins(24, 22, 24, 22)
        l.addWidget(label("仅调整下一次运行" if once else "各任务的推理预算", "hero"))
        l.addWidget(
            label(
                "轮数包含最终回答。证据充足、没有新材料或达到任一总上限时，提前归纳。",
                "hint",
            )
        )
        layout = QGridLayout()
        layout.setSpacing(12)
        l.addLayout(layout)
        controls = {}
        for j, name in enumerate(
            ["任务", "总轮数", "总材料数", "每轮份数", "单份字数"]
        ):
            layout.addWidget(label(name, "hint"), 0, j)
        for i, k in enumerate([self.skill.currentText()] if once else ai.SKILLS, 1):
            layout.addWidget(label(k), i, 0)
            controls[k] = {}
            b = self.once.get(k, self.budgets[k]) if once else self.budgets[k]
            for j, (name, lo, hi) in enumerate(
                [
                    ("rounds", 2, 24),
                    ("files", 1, 40),
                    ("batch", 1, 12),
                    ("chars", 200, 4000),
                ],
                1,
            ):
                spin = QSpinBox()
                spin.setRange(lo, hi)
                spin.setValue(getattr(b, name))
                if name == "chars":
                    spin.setSingleStep(200)
                controls[k][name] = spin
                layout.addWidget(spin, i, j)
        l.addWidget(
            label("较大预算会增加耗时和上下文占用。会话授权始终按次确认。", "hint")
        )
        l.addWidget(
            label(
                "本次覆盖使用后失效。" if once else "工作索引中的设置会自动保存。",
                "hint",
            )
        )

        def apply():
            for k, fields in controls.items():
                budget = Budget(**{name: w.value() for name, w in fields.items()})
                if once:
                    self.once[k] = budget
                else:
                    self.budgets[k] = budget
                    if self.cat:
                        self.cat.budgets[k] = budget
            if not once and self.cat:
                self.autosave()
            d.accept()
            self.limit_info()

        def defaults():
            for k, fields in controls.items():
                for name, w in fields.items():
                    w.setValue(getattr(self.budgets[k] if once else Budget(), name))

        l.addWidget(
            row(
                btn("恢复默认", defaults),
                None,
                btn("取消", d.reject),
                btn("应用设置", apply, "primary"),
            )
        )
        d.exec()

    def ask(self):
        incoming = self.skill.currentText() == "变更复核"
        batch = [e for e in self.items if e.pending_review][:40] if incoming else []
        if incoming and not batch:
            self.answer.setPlainText(
                "当前范围没有待复核的变更。首次扫描仅建立基线，复核后未变化的文件不会再次提交。"
            )
            return
        try:
            primary = self.model_for(self.skill.currentText())
            invoke = mp.adapter(primary)
        except ValueError as exc:
            self.answer.setPlainText(str(exc))
            return
        if not self.confirm_model_send(
            "本次候选摘要、选中片段和问题（" + primary["model"] + "）", primary["url"]
        ):
            return
        consent = self.consent.isChecked()
        self.consent.setChecked(False)
        k = self.skill.currentText()
        budget = self.once.pop(k, self.budgets[k])
        self.limit_info()
        choices = options(self.parents, self.g)[:40]
        targets = ""
        if k == "项目归类":
            targets = "当前分组 " + self.g + "\n(0) 独立分组\n"
            for i, g in enumerate(choices[1:], 1):
                summary = next(
                    (e.brief for e in self.groups[g] if e.kind == "文档" and e.brief),
                    "",
                )
                targets += f"({i}) {g} {summary[:80]}\n"
        direct = k == "项目归类" and bool(self.groups[self.g])
        candidates = list(self.groups[self.g] if direct else self.items)
        if incoming:
            candidates = [
                e.model_copy(update={"inferred": self.cat.owner(e)}) for e in batch
            ]
            consent = False
        if consent:
            candidates.extend(
                self.cat.evidence_for({self.g} if direct else self.active_scope)
            )
        args = (
            candidates,
            self.skill.currentText(),
            self.question.toPlainText(),
            consent,
            self.focus_path,
        )
        url, model = primary["url"], primary["model"]

        def ready(t):
            self.answer.setPlainText(
                t.split("补读回执")[0] + "\n引用来源\n" + t.rsplit("候选索引\n", 1)[-1]
            )
            if k == "项目归类":
                m = re.search(r"^\s*上级\s*[=＝]\s*(\d{1,3})\b", t.partition("\n")[2])
                pick = choices[int(m[1])] if m and int(m[1]) < len(choices) else None
                self.recommendations[self.g] = (
                    pick,
                    t.split("补读回执")[0] + "\n" + targets,
                )
                self.list_projects()
                self.limit_info()
            if incoming:
                inspected = set()
                try:
                    import json as _json

                    _, tail = t.rsplit("\n\n补读回执\n", 1)
                    _, success = tail.split("\n\n成功补读回执\n", 1)
                    used_raw, src_raw = success.split("\n\n候选索引\n", 1)
                    used_ids = set(_json.loads(used_raw.strip()))
                    for line in src_raw.splitlines():
                        match = re.match(r"^\[(\d+)\]\s+(.+)$", line)
                        if match and int(match[1]) in used_ids:
                            inspected.add(match[2])
                except (ValueError, TypeError):
                    inspected = set()
                for e in batch:
                    if e.path in inspected:
                        e.pending_review = False
                self.table()
                self.limit_info()
            self.record(
                model
                + " · "
                + url
                + "\n"
                + t.split("补读回执")[0]
                + "\n候选索引\n"
                + t.rsplit("候选索引\n", 1)[-1]
            )

        self.task(
            "分析",
            lambda p: ai.run(
                *args,
                invoke,
                p,
                self.checks.get((self.g, self.include.isChecked()), ""),
                budget,
                targets,
            ),
            ready,
        )

    def closeEvent(self, event):
        if self.job:
            self.status.setText("请先取消任务或等待当前任务结束")
            event.ignore()
        elif (
            self.dirty
            and QMessageBox.question(
                self,
                "退出 项目图谱",
                "尚有未保存的内存结果。直接退出？",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            event.ignore()


def app():
    a = QApplication(sys.argv)
    a.setStyle("Fusion")
    a.setStyleSheet((APP / "ui.qss").read_text(encoding="utf8"))
    return a


if __name__ == "__main__":
    a = app()
    w = Window()

    def problem(t, value, tb):
        QMessageBox.warning(w, "操作未完成", t.__name__ + " · 请检查输入或刷新索引")

    sys.excepthook = problem
    w.show()
    sys.exit(a.exec())
