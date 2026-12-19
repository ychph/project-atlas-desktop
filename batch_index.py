"""Index projection and transaction receipts for same-volume batch moves."""

from pathlib import Path

import atlas_summary
from catalog import DOC, TEXT, Entry, is_history
from physical import MoveHold


def under(value, root):
    if not isinstance(value, str) or not value:
        return False
    v = value.replace("/", chr(92)).casefold()
    r = str(root).replace("/", chr(92)).casefold()
    return v == r or v.startswith(r + chr(92))


def both(value, source, target):
    return under(value, source) or under(value, target)


def protected(ws, cat, source, target):
    # Preserve existing project metadata rather than silently dropping it from a path-based ID.
    refs = [
        *cat.folders,
        *cat.notes,
        *cat.reports,
        *cat.parents,
        *cat.parents.values(),
        *cat.links,
        *cat.links.values(),
        *cat.relations,
        *(v for vs in cat.relations.values() for v in vs),
    ]
    if any(both(x, source, target) for x in refs):
        raise MoveHold("含已确认关系、备注或项目报告，不自动搬动")
    stats = atlas_summary.read(atlas_summary.ROOT)
    if stats:
        reachable = {
            x
            for e in cat.items
            if both(e.path, source, target)
            for x in (e.group, e.inferred)
            if both(x, source, target)
        }
        reachable.update((str(source), str(target)))
        if any(atlas_summary.local_id(k) in stats for k in reachable):
            raise MoveHold("实验已有按项目保存的摘要，不自动变更项目地址")
    for row in ws.pending_relations():
        if any(both(x, source, target) for x in row):
            raise MoveHold("与未确认的逻辑回退点重叠")


def projected(cat, source, target):
    return {
        e.path: e.model_dump(mode="json")
        for e in cat.items
        if both(e.path, source, target)
    }


def plan_projection(ws, cat, source, target, main, snap):
    protected(ws, cat, source, target)
    before = projected(cat, source, target)
    actual = {
        str(source / rel): (rel, state)
        for rel, state in snap.items()
        if state[0] != "dir"
    }
    keyed = {k.casefold(): (k, v) for k, v in actual.items()}
    old_by_key = {k.casefold(): row for k, row in before.items()}
    if len(old_by_key) != len(before):
        raise MoveHold("索引存在同名别名，先人工核对")
    for k, row in before.items():
        original = keyed.get(k.casefold())
        if not original or is_history(Entry.model_validate(row)):
            raise MoveHold("索引含目标冲突、会话或已失效地址，先重新扫描")
        state = original[1][1]
        if row["n"] != state[2] or row["stamp"] != state[3]:
            raise MoveHold("实验文件与当前索引大小或时间不一致，先重新扫描")
    after = {}
    for key, (rel, st) in actual.items():
        new = str(target / rel)
        old = old_by_key.get(key.casefold())
        if old is None:
            # A safe but unindexed input is discoverable immediately at its new location.
            suffix = Path(rel).suffix.lstrip(".").casefold()
            kind = (
                "文档" if suffix in DOC else "代码与数据" if suffix in TEXT else "其他"
            )
            record = Entry(path=new, n=st[2], stamp=st[3], kind=kind, group=str(main))
        else:

            def remap(value, fallback):
                return (
                    str(target / Path(value).relative_to(source))
                    if under(value, source)
                    else fallback
                )

            record = Entry.model_validate(
                {
                    **old,
                    "path": new,
                    "group": remap(old["group"], str(main)),
                    "inferred": remap(old["inferred"], ""),
                    "cwd": remap(old["cwd"], old["cwd"]),
                }
            )
        after[new] = record.model_dump(mode="json")
    return dict(before=before, after=after)


def write_projection(ws, cat, source, target, projection, key, reverse=False):
    before, after = (
        (projection["after"], projection["before"])
        if reverse
        else (projection["before"], projection["after"])
    )
    if projected(cat, source, target) != before:
        raise MoveHold("已索引条目在事务期间发生变化；保留现场")
    remaining = [e for e in cat.items if e.path not in before]
    items = remaining + [Entry.model_validate(r) for r in after.values()]
    ws.commit(
        cat.model_copy(update={"items": items}),
        operation=(key, projection),
        record_history=False,
    )
