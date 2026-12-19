"""Explicit append-only snapshots. Only Project Atlas's own archive directory is writable."""

import os
import sqlite3
import time
import uuid
import zlib
from pathlib import Path

from catalog import APP, Catalog, safe, size
from hierarchy import assess, forest, ordered

STORE = APP / "archives"


def title(g):
    return Path(g).name or g


def rank(e):
    return (
        0
        if os.path.basename(e.path).lower()
        in ("readme.md", "status.md", "overview.md", "agents.md")
        else 1
        if e.brief and e.kind == "文档"
        else 2
        if e.kind == "文档"
        else 3,
        -e.stamp,
    )


def overview(g, items, cat):
    ordered = sorted(items, key=rank)
    out = [
        f"# {title(g)}",
        g,
        "",
        f"{len(items):,} 个文件   ·   {size(sum(e.n for e in items))}   ·   {sum(e.kind == '文档' for e in items)} 份文档",
        f"最近修改    {time.strftime('%Y-%m-%d %H:%M', time.localtime(ordered and max(e.stamp for e in items) / 1e9))}"
        if items
        else "",
    ]
    if cat.notes.get(g):
        out += ["", "## 我的备注", cat.notes[g]]
    out += ["", "## 文档摘录（前 5 份）"]
    for e in [x for x in ordered if x.brief and x.kind == "文档"][:5]:
        out.extend([e.p.name + "    ·    " + e.brief, e.path, ""])
    out += ["## 近期文件"] + [e.path for e in sorted(items, key=lambda x: -x.stamp)[:6]]
    return "\n".join(out)


def save(cat: Catalog):
    if not safe(APP):
        raise ValueError("工作区不可用")
    STORE.mkdir(exist_ok=True)
    if not safe(STORE):
        raise ValueError("档案目录不安全")
    groups = cat.groups()
    doc = ["# 项目图谱 · 项目目录", time.strftime("%Y-%m-%d %H:%M:%S"), ""]
    if "*" in cat.reports:
        doc.append("\n## 跨项目体检\n" + cat.reports["*"])
    data = cat.model_dump_json().encode()
    if len(data) > 96 * 1024**2:
        raise ValueError("档案过大，请缩小范围")
    blob = zlib.compress(data, 3)
    texts = {}
    parents = forest(groups, cat.parents)
    pending, _ = assess(parents, cat.parents, {})
    for i, (g, depth) in enumerate(ordered(parents), 1):
        items = groups[g]
        key = f"P{i:03d}"
        state = (
            "待复核" if g in pending else "已锁定" if g in cat.parents else "自动归属"
        )
        doc.append(
            "  " * depth
            + f"- [{title(g)}](./{key}/OVERVIEW.md) · {len(items)} 项 · {g} · {state}"
        )
        texts[key] = {
            "OVERVIEW.md": overview(g, items, cat),
            "FILE_MAP.md": "# 文件地图（按路径列出前 500 项，完整清单见 SQLite）\n\n"
            + "\n".join(
                f"- {e.kind} · {e.path}"
                for e in sorted(items, key=lambda x: x.path)[:500]
            ),
            "REPORT.md": cat.reports.get(g, "尚未生成分析记录"),
        }
    cost = (
        len(blob)
        + sum(len(t.encode()) for docs in texts.values() for t in docs.values())
        + len("\n".join(doc).encode())
        + 65536
        + len(groups) * 16384
    )
    if cost > 48 * 1024**2:
        raise ValueError("单份档案预算 48 MB，请减少目录")
    if (
        cost + sum(p.stat().st_size + 4096 for p in STORE.rglob("*") if p.is_file())
        > 256 * 1024**2
    ):
        raise ValueError("本地档案达到 256 MB 预算，请自行整理 archives 后重试")
    folder = STORE / (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
    folder.mkdir()
    for k, docs in texts.items():
        base = folder / k
        base.mkdir()
        for name, t in docs.items():
            (base / name).write_text(t, encoding="utf8")
    (folder / "INDEX.md").write_text("\n".join(doc), encoding="utf8")
    db = sqlite3.connect(folder / "catalog.sqlite")
    try:
        with db:
            db.execute("CREATE TABLE snapshots(version INTEGER, data BLOB)")
            db.execute("INSERT INTO snapshots VALUES(1,?)", (blob,))
    finally:
        db.close()
    return str(folder)


def load(file):
    p = Path(file).absolute()
    if p.name != "catalog.sqlite" or p.parent.parent != STORE or not safe(p):
        raise ValueError("仅打开 Project Atlas 本地档案")
    db = sqlite3.connect(p.as_uri() + "?mode=ro&immutable=1", uri=True)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        row = db.execute(
            "SELECT data FROM snapshots WHERE version=1 AND length(data)<50000000"
        ).fetchone()
        if not row:
            raise ValueError("不支持的档案")
        d = zlib.decompressobj()
        body = d.decompress(row[0], 96 * 1024**2 + 1)
        if not d.eof:
            raise ValueError("档案不完整")
        return Catalog.model_validate_json(body)
    finally:
        db.close()
