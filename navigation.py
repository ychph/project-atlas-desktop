"""Read-only navigation within the selected project, using per-turn identifiers."""

from datetime import datetime
from pathlib import Path
from physical import MoveHold, exists
from catalog import redact, is_history_path


def directory_id(files, number):
    if type(number) is not int or number < 0:
        raise MoveHold("目录编号无效")
    if not number:
        return files.source
    path = files.get(number)
    if not path.is_relative_to(files.source) or not path.is_dir():
        raise MoveHold("请使用源项目内的目录编号")
    return path


def describe(files, number):
    p = (
        directory_id(files, 0)
        if type(number) is int and number == 0
        else files.get(number)
    )
    if not p.is_relative_to(files.source):
        raise MoveHold("不能查询范围外的对象")
    st = p.stat()
    return dict(
        id=number,
        path=redact(p.relative_to(files.source).as_posix()),
        kind="dir" if p.is_dir() else "file",
        bytes=None if p.is_dir() else st.st_size,
        modified=datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
    )


def lookup(files, base, query, depth, offset):
    from task_agent import PAGE, checked, check_name

    if getattr(files, "index_entries", None) is None:
        raise MoveHold("本轮未授权查询文件索引")
    if not hasattr(files, "index_snapshot"):
        files.index_snapshot = []
        for entry in files.index_entries:
            if entry.kind == "会话":
                continue
            p = Path(entry.path)
            if not p.is_relative_to(files.source) or p == files.source:
                continue
            if any(
                p.is_relative_to(q) for q in getattr(files, "private", ())
            ) or is_history_path(str(p)):
                continue
            rel = p.relative_to(files.source)
            if len(rel.parts) > 15 or len(rel.as_posix()) > 240 or ".." in rel.parts:
                continue
            files.index_snapshot.append((p, entry.n, entry.stamp))
        files.index_snapshot.sort(key=lambda x: (len(x[0].parts), str(x[0]).casefold()))
    rows = []
    for p, size, stamp in files.index_snapshot:
        if p.is_relative_to(base):
            rel = p.relative_to(base)
            if (
                len(rel.parts) <= depth
                and query.casefold() in rel.as_posix().casefold()
            ):
                rows.append((p, size, stamp))
    items = []
    skipped = 0
    for p, size, stamp in rows[offset : offset + PAGE]:
        try:
            for part in p.relative_to(files.source).parts:
                check_name(part)
            for parent in p.parents:
                if parent == files.source:
                    break
                if checked(parent)[0] != "dir" or any(
                    exists(parent / s) for s in ("pyvenv.cfg", "conda-meta")
                ):
                    raise MoveHold("受保护的上级目录")
            info = checked(p)
            if info[0] != "file" or info[3:] != [size, stamp]:
                raise MoveHold("索引已变化")
            items.append(files.reference(p, info))
        except (ValueError, OSError):
            skipped += 1
    return dict(
        items=items,
        total=len(rows),
        skipped=skipped,
        partial=False,
        next=offset + PAGE if len(rows) > offset + PAGE else None,
        indexed=True,
    )


def navigate(files, action):
    name = action["tool"]
    fields = set(action) - {"tool"}
    if name == "stat" and fields == {"id"}:
        return describe(files, action["id"])
    allowed = {"id", "offset"}
    if name in ("search", "index_search", "tree"):
        allowed.add("depth")
    if name in ("search", "index_search"):
        allowed.add("query")
    if name == "search":
        allowed.add("top")
    if fields - allowed or (
        name in ("search", "index_search") and "query" not in fields
    ):
        raise MoveHold("查询参数无效")
    base = directory_id(files, action.get("id", 0))
    depth = action.get("depth", {"list_dir": 1, "tree": 2}.get(name, 15))
    query = action.get("query", "")
    offset = action.get("offset", 0)
    if (
        type(depth) is not int
        or not 1 <= depth <= 15
        or type(offset) is not int
        or offset < 0
        or not isinstance(query, str)
        or len(query) > 160
    ):
        raise MoveHold("深度范围 1–15，偏移须为非负整数，关键词最多 160 字")
    if name == "index_search":
        return lookup(files, base, query, depth, offset)
    return files.search(query, offset, action.get("top", False), base=base, depth=depth)
