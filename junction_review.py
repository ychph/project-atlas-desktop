"""Explicit review of versioned directories with one shared environment junction."""

import os
import hashlib
import re
import stat
from pathlib import Path
import recycle_safety as safety
import task_chat as old
import task_agent as journal
from physical import MoveHold, safe_root, safe_stat, fingerprint, exists


def binding(root):
    safe_root(root)
    link = root / ".venv"
    if not link.is_junction():
        raise MoveHold(".venv 不是目录联接，停止处理")
    raw = os.readlink(link)
    target = Path(raw.removeprefix("\\\\?\\"))
    if (
        not target.is_absolute()
        or target.name.casefold() != ".venv"
        or target.is_relative_to(root)
    ):
        raise MoveHold("不能确认共享环境目标")
    safe_root(target)
    st = safe_stat(target)
    if not st.st_ino:
        raise MoveHold("共享环境身份不可用")
    return [str(target), st.st_dev, st.st_ino]


def successor(p):
    family = safety.version(p.name)
    if not family or not family[0]:
        raise MoveHold("缺少可验证的版本号")
    matches = []
    for i, q in enumerate(p.parent.iterdir()):
        if i >= safety.MAX_SIBLINGS:
            raise MoveHold("同级目录过多")
        v = safety.version(q.name)
        if (
            v
            and v[0] == family[0]
            and v[1] > family[1]
            and not safety.LEGACY_PREFIX.match(q.name)
            and q.is_dir()
        ):
            matches.append((v[1], q))
    if not matches:
        raise MoveHold("未找到同族更高版本")
    latest = max(v for v, q in matches)
    selected = [q for v, q in matches if v == latest]
    if len(selected) != 1 or binding(selected[0]) != binding(p):
        raise MoveHold("新版不唯一或未共用同一环境")
    return selected[0]


def scan(root, expected):
    """Only the recorded root junction can be omitted. Never recurse into links."""
    safe_root(root)
    snap = {}
    total = 0
    todo = [root]
    while todo:
        p = todo.pop()
        rel = p.relative_to(root)
        name = rel.as_posix() if p != root else ""
        if len(snap) >= old.MAX_FILES or len(rel.parts) > 14:
            raise MoveHold("项目条目过多或层级过深")
        if name == ".venv" and expected:
            if binding(root) != expected:
                raise MoveHold("联接目标已变化")
            continue
        if name:
            packaged = len(rel.parts) == 1 and (
                p.name
                in (
                    ".gitignore",
                    "Project Atlas.exe",
                    "项目图谱.exe",
                    "Everything64.dll",
                )
                or re.fullmatch(r"\.gitignore\.before-[a-z0-9-]+\.bak", p.name)
            )
            if not packaged and name != "archives/task-record.key":
                try:
                    journal.check_name(p.name)
                except MoveHold as exc:
                    raise MoveHold(f"{name} · {exc}") from exc
        info = safe_stat(p)
        if info.st_file_attributes & 0x4006:
            raise MoveHold("包含隐藏、系统或加密对象")
        if stat.S_ISDIR(info.st_mode):
            snap[name] = ["dir", info.st_dev, info.st_ino]
            with os.scandir(p) as rows:
                for row in rows:
                    if len(todo) + len(snap) > old.MAX_FILES:
                        raise MoveHold("目录超过检查上限")
                    todo.append(Path(row.path))
        else:
            snap[name] = fingerprint(p)
            total += snap[name][2]
            if total > old.MAX_BYTES:
                raise MoveHold("目录超过大小上限")
    if expected and binding(root) != expected:
        raise MoveHold("共享环境发生变化")
    return snap


def hashes(root, snap, expected):
    out = {}
    for name, info in snap.items():
        if info[0] == "dir":
            continue
        path = root / name
        safe_root(path.parent)
        if fingerprint(path) != info:
            raise MoveHold("文件身份变化")
        with path.open("rb") as handle:
            out[name] = hashlib.file_digest(handle, "sha256").hexdigest()
        if fingerprint(path) != info:
            raise MoveHold("文件发生变化")
    if scan(root, expected) != snap:
        raise MoveHold("目录发生变化")
    return out


def inspect_candidate(s, m, p):
    if p == m or p in m.parents or p == s or not p.is_relative_to(s):
        raise MoveHold("不允许回收主项目或范围外目录")
    if safety.repo_marker(p) or any(
        exists(q / k) for q in p.parents for k in safety.REPOSITORY
    ):
        raise MoveHold("不能处理版本管理工作树")
    if safety.volume(s) != safety.volume(p):
        raise MoveHold("候选目录卷变化")
    b = binding(p)
    newer = successor(p)
    snap = scan(p, b)
    safety.not_in_use(p, snap)
    return dict(snapshot=snap, hashes=hashes(p, snap, b), junction=b, newer=str(newer))


def validate(s, m, p, row):
    found = inspect_candidate(s, m, p)
    if any(row.get(k) != v for k, v in found.items()):
        raise MoveHold("内容、新版或联接目标已变化，请重新检查")
    return found["snapshot"]
