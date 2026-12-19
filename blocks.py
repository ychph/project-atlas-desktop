"""Weighted subdivision of directory buckets with drill-down and list fallback."""

import os
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from catalog import size

PALETTE = [
    ("#11695f", "#edfffa"),
    ("#acdace", "#114e48"),
    ("#c6d9f9", "#254570"),
    ("#ffdfad", "#704818"),
    ("#d9d2f7", "#493985"),
    ("#cde4ef", "#1a5367"),
    ("#f9cbb9", "#863e30"),
]


def _prefix(base):
    return str(base).rstrip(os.sep) + os.sep


def _branch(entry, base, prefix):
    """First segment and whether it has children, without rebuilding Path per row."""
    path = entry.path
    if path.startswith(prefix) and not (os.altsep and os.altsep in path):
        rest = path[len(prefix) :]
        name, sep, tail = rest.partition(os.sep)
        if name and name != "." and (not sep or (tail and not tail.startswith(os.sep))):
            return name, bool(sep)
    # Other roots, mixed separators or Windows path casing.
    try:
        parts = entry.p.relative_to(base).parts
        if parts:
            return parts[0], len(parts) > 1
    except ValueError:
        pass
    return None


def buckets(entries, base, by_size, labels=None):
    parts = defaultdict(list)
    prefix = _prefix(base)
    for e in entries:
        if labels:
            parts[(labels[e.path], True)].append(e)
            continue
        key = _branch(e, base, prefix) or ("其他位置", True)
        parts[key].append(e)

    def weight(v):
        return sum(x.n for x in v) if by_size else len(v)

    items = [(k[0], k[1], v, weight(v)) for k, v in parts.items()]
    if not any(x[3] for x in items):
        items = [(a, b, c, len(c)) for a, b, c, d in items]
    items.sort(key=lambda r: -r[3])
    total = sum(x[3] for x in items)
    cut = next(
        (i for i, t in enumerate(items) if i >= 15 or t[3] < total * 0.018), len(items)
    )
    if cut == 0:
        cut = min(12, len(items))
    if cut < len(items):
        rest = items[cut:]
        items = items[:cut] + [
            ("其余条目", None, [e for x in rest for e in x[2]], sum(x[3] for x in rest))
        ]
    return items


def divide(items, rect):
    if not items:
        return
    if len(items) == 1:
        yield rect, items[0]
        return
    total = sum(t[3] for t in items)
    idx = min(
        range(1, len(items)),
        key=lambda i: abs(sum(x[3] for x in items[:i]) - total / 2),
    )
    ratio = sum(t[3] for t in items[:idx]) / max(1, total)
    left, right = QRectF(rect), QRectF(rect)
    if rect.width() >= rect.height():
        left.setWidth(rect.width() * ratio)
        right.setLeft(left.right())
    else:
        left.setHeight(rect.height() * ratio)
        right.setTop(left.bottom())
    yield from divide(items[:idx], left)
    yield from divide(items[idx:], right)


def common(entries):
    try:
        return Path(os.path.commonpath([str(e.p.parent) for e in entries]))
    except ValueError:
        return Path("__outside__")


class Blocks(QWidget):
    changed = Signal()
    listing = Signal(object)

    def __init__(self):
        super().__init__()
        self.setMouseTracking(True)
        self.setMinimumHeight(160)
        self.stack = []
        self.nodes = []
        self.hover = -1
        self.by_size = False
        self.rects = []

    def reset(self, entries, group, labels=None):
        self.labels = labels
        base = Path(group) if Path(group).is_absolute() else common(entries)
        self.stack = [(base, entries, Path(group).name)]
        self.rebuild()

    def rebuild(self):
        if not self.stack:
            return
        base, entries, _ = self.stack[-1]
        self.nodes = buckets(
            entries, base, self.by_size, self.labels if len(self.stack) == 1 else None
        )
        self.subs = []
        for name, folder, rows, _ in self.nodes:
            preview = defaultdict(int)
            if folder:
                folder_base = base / name
                prefix = _prefix(folder_base)
                for e in rows:
                    branch = _branch(e, folder_base, prefix)
                    child = branch[0] if branch else e.p.parent.name
                    preview[child] += e.n if self.by_size else 1
            self.subs.append(sorted(preview.items(), key=lambda z: -z[1])[:3])
        self.hover = -1
        self.rects = []
        self.update()
        self.changed.emit()

    def back(self):
        if len(self.stack) > 1:
            self.stack.pop()
            self.rebuild()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        if not self.nodes:
            p.drawText(self.rect(), Qt.AlignCenter, "无匹配文件，请更改筛选条件。")
        self.rects = []
        total = sum(x[3] for x in self.nodes)
        for i, (area, node) in enumerate(divide(self.nodes, QRectF(self.rect()))):
            name, folder, rows, weight = node
            rect = area.adjusted(3, 3, -3, -3)
            self.rects.append(rect)
            if rect.width() < 2 or rect.height() < 2:
                continue
            bg, fg = PALETTE[i % len(PALETTE)]
            p.setBrush(QColor(bg).darker(108 if i == self.hover else 100))
            p.setPen(QPen(QColor("#163e52"), 2) if i == self.hover else Qt.NoPen)
            p.drawRoundedRect(rect, 9, 9)
            p.save()
            p.setClipRect(rect)
            margin = 13 if rect.width() > 125 else 7
            x, y = int(rect.x()) + margin, int(rect.y())
            width = int(rect.width() - margin * 2)

            def text(t, top, n, bold=False):
                f = QFont("Microsoft YaHei UI")
                f.setPixelSize(n)
                f.setBold(bold)
                p.setFont(f)
                p.setPen(QColor(fg))
                p.drawText(
                    x,
                    y + top,
                    p.fontMetrics().elidedText(t, Qt.ElideMiddle, max(1, width)),
                )

            if width > 18 and rect.height() > 18:
                large = rect.height() > 105 and width > 145
                text(
                    name + ("  ›" if folder else ""),
                    30 if large else min(22, int(rect.height() / 2 + 5)),
                    18 if large else 13,
                    True,
                )
                if rect.height() > 51:
                    text(
                        f"{len(rows):,} 项   ·   {size(sum(e.n for e in rows))}"
                        if width > 117
                        else f"{len(rows):,} 项",
                        54 if large else 43,
                        12,
                    )
                if large and width >= 178 and rect.height() >= 181:
                    for j, (child, value) in enumerate(
                        self.subs[i][: min(3, int((rect.height() - 130) / 36))]
                    ):
                        offset = 84 + 36 * j
                        text(child, offset, 12)
                        p.setPen(Qt.NoPen)
                        col = QColor(fg)
                        col.setAlpha(44)
                        p.setBrush(col)
                        p.drawRoundedRect(QRectF(x, y + offset + 6, width, 4), 2, 2)
                        col.setAlpha(182)
                        p.setBrush(col)
                        p.drawRoundedRect(
                            QRectF(
                                x, y + offset + 6, width * value / max(weight, 1), 4
                            ),
                            2,
                            2,
                        )
                if large:
                    text(
                        f"{weight / max(1, total):.1%}",
                        int(rect.height()) - 14,
                        22,
                        True,
                    )
            p.restore()
        p.end()

    def hit(self, pt):
        return next((i for i, r in enumerate(self.rects) if r.contains(pt)), -1)

    def mouseMoveEvent(self, e):
        i = self.hit(e.position())
        if i == self.hover:
            return
        self.hover = i
        self.update()
        self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
        if i >= 0:
            name, folder, rows, w = self.nodes[i]
            QToolTip.showText(
                e.globalPosition().toPoint(),
                f"{name}   ·   {len(rows)} 项   ·   {size(sum(x.n for x in rows))}\n"
                + (
                    "点击进入目录"
                    if folder and not (self.labels and len(self.stack) == 1)
                    else "点击查看列表"
                ),
                self,
            )
        else:
            QToolTip.hideText()

    def leaveEvent(self, e):
        self.hover = -1
        self.update()

    def mousePressEvent(self, e):
        if e.button() == Qt.RightButton:
            self.back()
            return
        i = self.hit(e.position())
        if i < 0:
            return
        name, folder, rows, _ = self.nodes[i]
        base = self.stack[-1][0]
        if self.labels and len(self.stack) == 1 and folder:
            self.listing.emit(rows)
            return
        if folder:
            candidate = base / name
            prefix = _prefix(candidate)
            destination = (
                candidate
                if all(
                    x.path.startswith(prefix) or candidate in x.p.parents for x in rows
                )
                else common(rows)
            )
            if destination != base and destination.is_absolute():
                self.stack.append((destination, rows, name))
                self.rebuild()
                return
        self.listing.emit(rows)
