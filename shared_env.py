"""Shared runtime metadata. Directory links are inspected, never traversed."""

import os
import stat
from pathlib import Path
from physical import safe_root, fingerprint

NAMES = {".venv", "venv", "env", ".conda"}


def detected(root):
    try:
        for name, kind in (("pyvenv.cfg", "Python venv"), ("conda-meta", "Conda")):
            try:
                st = (root / name).lstat()
            except FileNotFoundError:
                continue
            if getattr(st, "st_file_attributes", 0) & 0x400:
                continue
            check = stat.S_ISREG if name == "pyvenv.cfg" else stat.S_ISDIR
            if check(st.st_mode):
                return kind
    except OSError:
        pass
    return ""


def record(cat, path, kind, ref=None):
    if (
        not path.is_absolute()
        or path.parent == path
        or str(path) in cat.environment_exceptions
    ):
        return
    key = next((k for k in cat.environments if Path(k) == path), str(path))
    if any(Path(k) == path for k in cat.environment_exceptions):
        return
    cat.environment_suggestions.pop(key, None)
    data = cat.environments.setdefault(key, dict(source="自动识别", kind=kind, refs=[]))
    if ref and str(ref) not in data["refs"]:
        data["refs"].append(str(ref))
        data["refs"].sort()


def probe(cat, p):
    try:
        if p.is_junction() or p.is_symlink():
            raw = os.readlink(p).removeprefix("\\\\?\\")
            target = Path(os.path.abspath(p.parent / raw))
            if (
                not target.drive
                or target.drive.startswith("\\")
                or p.is_relative_to(target)
            ):
                return
            # Store the textual destination without opening the linked tree.
            if target.name.casefold() in NAMES:
                record(cat, target, "共享环境联接", p)
            return
        if p.is_dir():
            kind = detected(p)
            if kind:
                record(cat, p, kind, p)
    except (OSError, ValueError):
        pass


def application_reference(cat):
    # Only parse the launcher's own single-line shared.pth. Never execute .pth contents.
    here = Path(__file__).resolve().parent
    pointer = here / ".venv" / "Lib" / "site-packages" / "shared.pth"
    try:
        safe_root(pointer.parent)
        if fingerprint(pointer)[2] > 2048:
            return
        raw = pointer.read_text("utf-8-sig").strip()
        path = Path(raw)
        if (
            "\n" in raw
            or ".." in path.parts
            or not path.is_absolute()
            or path.drive.startswith("\\\\")
            or len(path.parts) < 5
            or path.name.casefold() != "site-packages"
            or path.parent.name.casefold() != "lib"
        ):
            return
        root = path.parent.parent
        if root.name.casefold() in NAMES and str(root) in cat.environments:
            record(cat, root, "共享运行环境", pointer)
    except (OSError, ValueError, UnicodeError):
        pass


def refresh(cat):
    """Quick discovery from known project locations, no file-tree traversal."""
    roots = {Path(k) for k in cat.roots}
    for data in cat.environments.values():
        data["refs"] = []
    paths = roots | {
        Path(e.group)
        for e in cat.items
        if Path(e.group).is_absolute() and e.kind != "会话"
    }
    for p in sorted(paths):
        if len(p.parts) < 2 or not any(p.is_relative_to(root) for root in roots):
            continue
        try:
            safe_root(p)
        except (OSError, ValueError):
            continue
        kind = detected(p)
        if kind:
            record(cat, p, kind)
            continue
        for name in NAMES:
            probe(cat, p / name)
    application_reference(cat)


def mark(cat, path, reason="", suggest=False):
    path = safe_root(path)
    if (
        len(path.parts) < 2
        or path == Path.home()
        or any(
            path.is_relative_to(d) or d.is_relative_to(path) for d in cat.private_dirs()
        )
    ):
        raise ValueError("请选择具体环境目录，避开用户主目录和会话目录")
    key = str(path)
    if suggest:
        if key in cat.environments or key in cat.environment_exceptions:
            raise ValueError("已有环境标记或人工排除记录")
        cat.environment_suggestions[key] = reason
        return
    cat.environment_suggestions.pop(key, None)
    cat.environment_exceptions = [
        k for k in cat.environment_exceptions if Path(k) != path
    ]
    data = cat.environments.setdefault(
        key, dict(refs=[], kind=detected(path) or "自定义环境")
    )
    data["source"] = "Agent 建议已确认" if reason else "手动标记"


def unmark(cat, key):
    cat.environments.pop(key, None)
    cat.environment_suggestions.pop(key, None)
    if key not in cat.environment_exceptions:
        cat.environment_exceptions.append(key)


def manage(w):
    from PySide6.QtWidgets import (
        QDialog,
        QVBoxLayout,
        QHBoxLayout,
        QListWidget,
        QListWidgetItem,
        QPushButton,
        QLabel,
        QPlainTextEdit,
        QFileDialog,
        QMessageBox,
    )

    if w.job or w.snapshot or w.dirty or not w.cat:
        w.status.setText("请先返回已保存的工作索引")
        return
    cat = w.cat.model_copy(deep=False)
    from copy import deepcopy

    for field in ("environments", "environment_suggestions", "environment_exceptions"):
        setattr(cat, field, deepcopy(getattr(cat, field)))
    d = QDialog(w)
    d.setWindowTitle("共享环境")
    d.resize(800, 510)
    layout = QVBoxLayout(d)
    label = QLabel("环境目录不显示在项目树中。标记不会移动文件，引用环境的项目仍保留。")
    label.setWordWrap(True)
    layout.addWidget(label)
    box = QListWidget()
    layout.addWidget(box, 2)
    info = QPlainTextEdit()
    info.setReadOnly(True)
    layout.addWidget(info, 1)
    bar = QHBoxLayout()
    layout.addLayout(bar)

    def button(text, fn):
        b = QPushButton(text)
        b.clicked.connect(fn)
        bar.addWidget(b)
        return b

    keys = []

    def details(i):
        key = keys[i] if 0 <= i < len(keys) else ""
        data = cat.environments.get(key, {})
        suggestion = cat.environment_suggestions.get(key, "")
        refs = data.get("refs", [])
        accept.setEnabled(bool(suggestion) or key in cat.environment_exceptions)
        accept.setText("恢复标记" if key in cat.environment_exceptions else "确认建议")
        remove.setEnabled(bool(data or suggestion))
        remove.setText("忽略建议" if suggestion else "取消标记")
        info.setPlainText(
            (
                key
                + "\n"
                + (suggestion or data.get("kind", "已手动排除自动识别"))
                + ("\n引用路径\n" + "\n".join(refs) if refs else "")
            )
            if key
            else "暂无环境记录。可运行自动识别或手动标记。"
        )

    def draw():
        box.clear()
        keys[:] = sorted(
            set(cat.environments)
            | set(cat.environment_suggestions)
            | set(cat.environment_exceptions)
        )
        for key in keys:
            data = cat.environments.get(key, {})
            state = data.get(
                "source",
                "Agent 待确认" if key in cat.environment_suggestions else "已取消",
            )
            row = QListWidgetItem(f"{state}  ·  {key}", box)
            row.setToolTip(key)
        box.setCurrentRow(0)
        details(box.currentRow())

    def add(path=None):
        if not path:
            path = QFileDialog.getExistingDirectory(d, "选择环境本体目录")
        if path:
            try:
                mark(cat, path, cat.environment_suggestions.get(path, ""))
                draw()
            except (ValueError, OSError) as exc:
                QMessageBox.warning(d, "无法标记", str(exc))

    def scan():
        refresh(cat)
        draw()

    button("自动识别", scan)
    button("手动标记", lambda: add())
    accept = button("确认建议", lambda: add(keys[box.currentRow()]))
    remove = button("取消标记", lambda: (unmark(cat, keys[box.currentRow()]), draw()))
    bar.addStretch()
    button("取消", d.reject)
    button("保存", d.accept)
    box.currentRowChanged.connect(details)
    if not cat.environments:
        refresh(cat)
    draw()
    if d.exec() != QDialog.Accepted:
        return
    if all(
        getattr(cat, k) == getattr(w.cat, k)
        for k in ("environments", "environment_suggestions", "environment_exceptions")
    ):
        return
    try:
        w.storage.commit(cat)
    except Exception as exc:
        QMessageBox.warning(w, "保存失败", str(exc))
        return
    w.install(cat, False, show_home=True)
    w.status.setText("已保存共享环境标记。取消标记后若文件未收录，请重新扫描。")
