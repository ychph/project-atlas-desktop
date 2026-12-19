"""Typed Task Chat recycle receipts. Signed same-volume moves and verified cross-volume transfers."""

from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

import archive
import batch_index as index
import batch_organize as batch
import batch_recovery as tx
from catalog import redact
from physical import MoveHold, exists, safe_root, safe_stat
from recycle_paths import DEFAULT_VAULT
import recycle_safety as safety
import junction_review as jr
import task_agent as journal
import task_chat as old
from workspace import Workspace


IDENT = re.compile(r"recycle-[0-9a-f]{32}")
ERRORS = (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError)
PROMPT = """你在 Project Atlas 的回收站模式拟定计划。只能从用户已选范围的编号中选择旧目录，
不要判断名称相似就能回收，也不选择可能在用、归属不明或者仍需引用的目录。不会永久删除；
每项由程序复核，不能自行改名、选路径、运行命令或通过模型直接移动。
只输出 JSON：{"status":"ready","message":"简短说明","items":[{"id":1,"action":"recycle","reason":"理由"}]}。
动作枚举中 recycle 代表建议送回收站，未授权不执行。不确定用 status=ask 和空 items。"""


def check_scopes(scope, main, vault, expect=None):
    s = journal.directory(scope)
    m = journal.directory(main)
    v = Path(vault)
    if v != DEFAULT_VAULT or not m.is_relative_to(s):
        raise MoveHold("请选择整理范围内已索引的本机主项目")
    if batch.overlap(s, v):
        raise MoveHold("范围不能包含回收站")
    loc = safety.volume(s)
    dest = safety.volume(v.parent)
    if safety.volume(m) != loc or (
        s.drive.casefold() == v.drive.casefold() and dest != loc
    ):
        raise MoveHold("主项目或卷映射异常")
    r = safe_stat(v.parent)
    root = [r.st_dev, r.st_ino]
    ids = [journal.identity(s), journal.identity(m), root, loc, dest]
    if expect is not None and len(expect) == 4 and loc == dest:
        expect = [*expect, dest]
    if expect is not None and ids != expect:
        raise MoveHold("选定路径或卷已更换")
    if exists(v):
        safe_root(v)
        if safety.volume(v) != dest:
            raise MoveHold("回收站不是预期的固定卷")
    return s, m, v, ids


def projection(ws, cat, source, target, snap, *, manual=False):
    batch.protect(cat, source, target)
    index.protected(ws, cat, source, target)
    before = index.projected(cat, source, target)
    by_path = {str(source / k).casefold(): v for k, v in snap.items() if v[0] != "dir"}
    if not before and not manual:
        raise MoveHold("只回收已经索引的旧目录")
    if len({k.casefold() for k in before}) != len(before):
        raise MoveHold("索引有同名别名，需先人工核对")
    for k, row in before.items():
        actual = by_path.get(k.casefold())
        if (
            not actual
            or row.get("kind") == "会话"
            or row["stamp"] != actual[3]
            or row["n"] != actual[2]
        ):
            raise MoveHold("目录含会话、索引目标冲突，或文件已变化；请先重扫")
    return dict(before=before, after={})


def signed_scope(source, vault):
    safe_root(vault)
    raw = safe_stat(vault)
    if not raw.st_ino:
        raise MoveHold("回收站目录身份不可用")
    return dict(
        source=str(source),
        destination=str(vault),
        roots=[journal.identity(source), [raw.st_dev, raw.st_ino]],
    )


def destination(vault, uid, source):
    return vault / ("Atlas-" + uid) / source.name


def discover(scope, main, cat, groups):
    private = tuple(cat.private_dirs())
    if any(batch.overlap(main, q) for q in private):
        raise MoveHold("主项目与会话记录来源重叠")
    indexed = {
        Path(k)
        for k in groups
        if Path(k).is_absolute() and Path(k).is_relative_to(scope)
    }
    paths = set(indexed)
    environments = cat.environment_paths()
    with os.scandir(scope) as entries:
        for n, entry in enumerate(entries):
            if n >= 1000:
                raise MoveHold("一级目录过大，请缩小整理范围")
            if entry.is_dir(follow_symlinks=False):
                paths.add(Path(entry.path))
    stats = {p: [0, 0] for p in paths}
    for e in cat.items:
        f = Path(e.path)
        if f.is_relative_to(scope):
            for parent in f.parents:
                if parent in stats:
                    stats[parent][0] += 1
                    stats[parent][1] += e.n
                if parent == scope:
                    break
    held = []
    result = []
    protected_families = {
        (q.parent, v[0])
        for q in paths
        if str(q) in cat.parents and (v := safety.version(q.name)) and v[0]
    }
    for p in sorted(paths, key=lambda x: str(x).casefold()):
        if (
            p in (scope, main)
            or p in main.parents
            or any(batch.overlap(p, q) for q in (*private, *environments))
        ):
            continue
        try:
            batch.scoped_path(p, scope)
            journal.directory(p)
            if str(p) in cat.parents:
                raise MoveHold("已有手动归属")
        except ERRORS as exc:
            held.append(f"{p} · {exc}")
            continue
        version = safety.version(p.name)
        newer = [
            q
            for q in paths
            if q.parent == p.parent
            and version
            and version[0]
            and (w := safety.version(q.name))
            and w[0] == version[0]
            and w[1] > version[1]
            and not any(batch.overlap(q, h) for h in private)
        ]
        if version and not newer and (p.parent, version[0]) in protected_families:
            held.append(f"{p} · 已有手动归属的同族项目，保留最新版")
            continue
        hint = (
            "同族新版：" + max(newer, key=lambda q: safety.version(q.name)[1]).name
            if newer
            else ""
        )
        if not hint and re.search(
            r"(?i)(?:^|[-_. ])(?:old|legacy|backup|copy)(?:$|[-_. ])|副本|备份|旧版",
            p.name,
        ):
            hint = "名称提示副本或备份，需核对"
        if not hint and p not in indexed:
            continue

        result.append(
            dict(
                path=p,
                actions={"recycle": hint or "索引项目，未确认替代关系"},
                files=stats[p][0],
                bytes=stats[p][1],
                suggest=bool(hint),
            )
        )
    if len(result) > 300:
        raise MoveHold("超过 300 个项目，请缩小整理范围")
    result.sort(key=lambda r: not r["suggest"])
    return dict(enumerate(result, 1)), held


def plan(
    scope,
    main,
    question,
    invoke,
    progress=lambda _: None,
    *,
    family=None,
    review_paths=None,
    confirmed=(),
):
    if not question.strip() or len(question.strip()) > 1000:
        raise MoveHold("需要 1–1000 字的具体回收目标")
    s, m, v = journal.directory(scope), journal.directory(main), DEFAULT_VAULT
    if not m.is_relative_to(s) or batch.overlap(s, v):
        raise MoveHold("主项目须在范围内，范围不可包含回收站")
    hold = ""
    try:
        s, m, v, ids = check_scopes(s, m, v)
    except ERRORS as exc:
        if "卷映射异常" in str(exc):
            raise
        hold = str(exc)
        ids = []
    ws = Workspace()
    cat = ws.load()
    groups = cat.groups() if cat is not None else {}
    if str(m) not in groups:
        raise MoveHold("先扫描并选择一个主项目")
    if family:
        groups = {
            k: v for k, v in groups.items() if Path(k).parent == s or Path(k) == s
        }
    candidates, held = discover(s, m, cat, groups)
    retained = []
    if family:
        candidates = {
            i: r
            for i, r in candidates.items()
            if r["path"].parent == s
            and (ver := safety.version(r["path"].name))
            and ver[0] == family
        }
        held = []
        if candidates:
            latest = max(safety.version(r["path"].name)[1] for r in candidates.values())
            retained = [
                r["path"].name
                for r in candidates.values()
                if safety.version(r["path"].name)[1] == latest
            ]
            candidates = {
                i: r
                for i, r in candidates.items()
                if r["path"].name not in retained and r["suggest"]
            }
    uid = "recycle-" + uuid.uuid4().hex
    base = dict(
        batch=uid,
        scope=str(s),
        main=str(m),
        vault=str(v),
        ids=ids,
        version=ws.version,
        excluded=held,
        retained=retained,
    )
    if review_paths is not None:
        by_path = {r["path"]: r for r in candidates.values()}
        candidates = {
            i: by_path[path]
            for i, path in enumerate(review_paths, 1)
            if path in by_path
        }
        missing = [path for path in review_paths if path not in by_path]
        if missing:
            raise MoveHold("目录已消失或受保护，原方案保留。请核对：" + str(missing[0]))
    if not candidates:
        return dict(
            base,
            message="未发现符合条件的旧目录，请核对范围、主项目和扫描记录。",
            items=[],
        )
    if invoke is None:
        model = dict(
            message="本地检查完成",
            items=[
                dict(id=i, action="recycle", reason=r["actions"]["recycle"])
                for i, r in candidates.items()
                if review_paths is not None or r["suggest"]
            ],
        )
    else:
        names = [
            dict(
                id=i,
                path=redact(r["path"].relative_to(s).as_posix()),
                actions=r["actions"],
                files=r["files"],
                bytes=r["bytes"],
            )
            for i, r in candidates.items()
        ]
        progress("向模型提供候选相对名称和索引统计，不发送正文")
        model = batch.parse(
            invoke(
                PROMPT,
                json.dumps(
                    dict(question=question, candidates=names), ensure_ascii=False
                ),
            ),
            candidates,
        )
    allowed = candidates
    chosen = {r["id"] for r in model["items"]}
    base["unselected"] = [
        str(r["path"])
        for i, r in candidates.items()
        if i not in chosen and r["suggest"]
    ]
    out = []
    seen = []
    entries = total = 0
    for r in model["items"]:
        p = allowed[r["id"]]["path"]
        t = destination(v, uid, p)
        row = dict(r, source=str(p), target=str(t), status="ready", detail="")
        try:
            batch.scoped_path(p, s)
            if len(seen) >= 8 or any(
                batch.overlap(p, q) or t.name.casefold() == q.name.casefold()
                for q in seen
            ):
                raise MoveHold("最多 8 个不重叠且无同名冲突目录")
            if p in confirmed and (p / ".venv").is_junction():
                if hold:
                    raise MoveHold(hold)
                found = jr.inspect_candidate(s, m, p)
                snap = found["snapshot"]
                size = sum(i[2] for i in snap.values() if i[0] != "dir")
                if entries + len(snap) > old.MAX_FILES or total + size > old.MAX_BYTES:
                    raise MoveHold("本批超过条目或大小上限")
                projection(ws, cat, p, t, snap, manual=True)
                row.update(
                    found,
                    detail="已人工核对。批准后只移除 .venv 联接，保留共享环境。还原时重建联接。",
                )
                entries += len(snap)
                total += size
                seen.append(p)
                out.append(row)
                continue
            if (p / ".venv").is_junction():
                raise MoveHold("含共享环境联接 .venv，未跟随联接；需单独核对")
            if safety.repo_marker(p):
                raise MoveHold("含版本管理信息，需核对工作树与未提交修改")
            if not allowed[r["id"]]["files"]:
                raise MoveHold("未找到索引文件，请扫描并保存此项目")
            if not safety.version(p.name) and re.search(
                r"副本|备份|backup|copy", p.name, re.I
            ):
                if not safety.copy_origin(p):
                    raise MoveHold("副本没有明确的原版目录，需比对内容")
            if hold:
                raise MoveHold(hold)
            snap = journal.inspect(p)
            size = sum(i[2] for i in snap.values() if i[0] != "dir")
            if entries + len(snap) > old.MAX_FILES or total + size > old.MAX_BYTES:
                raise MoveHold("本批超过条目或大小上限")
            newer = safety.check_candidate(s, m, p, snap)
            projection(ws, cat, p, t, snap)
            hashes = old.hashes(p, snap)
            row.update(
                snapshot=snap,
                hashes=hashes,
                newer=str(newer),
                detail=("跨盘校验复制" if ids[3] != ids[4] else "同卷移动")
                + "；记录原路径，可按批还原",
            )
            entries += len(snap)
            total += size
            seen.append(p)
        except ERRORS as exc:
            row.update(status="skipped", detail=str(exc)[:200])
        out.append(row)
    count = sum(r["status"] == "ready" for r in out)
    summary = f"分析 {len(candidates)} 个目录，建议 {len(out)} 个，可批准 {count} 个，需核对 {len(out) - count} 个，保护 {len(held)} 个。"
    return dict(base, message=summary + model["message"], items=out)


def logs(create=False):
    root = archive.STORE / "recycle-bin"
    if create:
        safe_root(archive.STORE)
        root.mkdir(exist_ok=True)
    return safe_root(root) if exists(root) else None


def paths(log):
    items = []
    if log:
        for e in log.iterdir():
            if IDENT.fullmatch(e.name):
                items.append(safe_root(e))
                if len(items) > 500:
                    raise MoveHold("回收批次太多，请处理最近批次")
    return items


def bound(payload):
    return check_scopes(
        payload["scope"], payload["main"], payload["vault"], payload["ids"]
    )


def row_result(row, status, message):
    return dict(
        id=row["id"],
        source=row["source"],
        target=row["target"],
        status=status,
        detail=message,
    )


def validated(log, payload, r):
    s, m, v, _ = bound(payload)
    p = batch.scoped_path(Path(r["source"]), s)
    t = destination(v, log.name, p)
    if str(t) != r["target"] or p == m or p in m.parents:
        raise MoveHold("目标路径与预览不符")
    return s, m, v, p, t


def intent(log, payload, r):
    s, m, v, p, t = validated(log, payload, r)
    n = r["id"]
    op = journal.read(log / f"move-{n:02}.json")
    if (
        op["batch"] != log.name
        or op["step"] != n
        or op["scope"] != signed_scope(s, v)
        or op["old"] != str(p)
        or op["new"] != str(t)
    ):
        raise MoveHold("回收意图不匹配")
    return op, p, t


from recycle_transfer import identify, transfer, portable


def complete(log, payload, r, reverse=False):
    op, p, t = intent(log, payload, r)
    n = r["id"]
    identify(op, p if reverse else t, t if reverse else p)
    ws = Workspace()
    cat = ws.load()
    if cat is None:
        raise MoveHold("工作索引不可用")
    name = tx.key(log, "undo" if reverse else "trash", n)
    record = ws.event(name)
    if record is None:
        if reverse:
            undo = journal.read(log / f"undo-intent-{n:02}.json")
            original = ws.event(tx.key(log, "trash", n))
            if original is None or ws.version != undo["version"]:
                raise MoveHold("索引在中断后变化，保留现场")
            index.protected(ws, cat, p, t)
            state = original[2]
        else:
            if ws.version != op["version"]:
                raise MoveHold("索引在中断后变化，保留现场")
            state = projection(
                ws, cat, p, t, r["snapshot"], manual=bool(r.get("junction"))
            )
        index.write_projection(ws, cat, p, t, state, name, reverse=reverse)
    elif index.projected(cat, p, t) != record[2]["before" if reverse else "after"]:
        raise MoveHold("索引在事务后发生外部变化")
    mark = log / (f"restored-{n:02}.json" if reverse else f"done-{n:02}.json")
    if not exists(mark):
        tx.sign(mark, dict(step=n, index=name))


def pending(log, payload):
    out = []
    for r in payload["items"]:
        n = r["id"]
        f = log / f"move-{n:02}.json"
        u = log / f"undo-intent-{n:02}.json"
        if not exists(f) or exists(log / f"restored-{n:02}.json"):
            continue
        if exists(log / f"done-{n:02}.json") and not exists(u):
            continue
        try:
            op, p, t = intent(log, payload, r)
            if exists(u) and (exists(p) or not exists(t)):
                complete(log, payload, r, reverse=True)
                out.append(("restored", str(p)))
            elif not exists(u) and (exists(t) or not exists(p)):
                complete(log, payload, r)
                out.append(("restored", "已同步回收索引：" + str(p)))
        except ERRORS as exc:
            out.append(("conflict", r["source"] + "：" + str(exc)[:180]))
    return out


def replay(log, payload):
    errors = pending(log, payload)
    rows = []
    saved = {}
    if exists(log / "result.json"):
        old_results = journal.read(log / "result.json", 8 * 1024**2)
        saved = {r["id"]: r for r in old_results["results"]}
    for r in payload["items"]:
        n = r["id"]
        issue = next(
            (x for k, x in errors if k == "conflict" and x.startswith(r["source"])),
            None,
        )
        if issue:
            rows.append(row_result(r, "conflict", issue))
        elif exists(log / f"restored-{n:02}.json"):
            rows.append(row_result(r, "skipped", "已还原；不会重复回收"))
        elif exists(log / f"done-{n:02}.json"):
            rows.append(row_result(r, "completed", "已有回收与索引回执"))
        elif n in saved:
            rows.append(saved[n])
        else:
            rows.append(row_result(r, "skipped", "未启动；要继续请重新预览并授权"))
    return dict(batch=log.name, results=rows, replayed=True)


def verify_row(ws, cat, s, m, p, t, r):
    if r.get("junction"):
        snap = jr.validate(s, m, p, r)
    else:
        snap = journal.inspect(p)
        if snap != r["snapshot"] or old.hashes(p, snap) != r["hashes"]:
            raise MoveHold("目录内容与预览不一致")
        if str(safety.check_candidate(s, m, p, snap)) != r["newer"]:
            raise MoveHold("新版或依赖已变化，需重新预览")
    projection(ws, cat, p, t, snap, manual=bool(r.get("junction")))
    return snap


def apply(payload, progress=lambda _: None):
    uid = payload["batch"]
    if not IDENT.fullmatch(uid) or not any(
        r["status"] == "ready" for r in payload["items"]
    ):
        raise MoveHold("没有可执行的回收授权")
    root = logs(create=True)
    with batch.lock(root):
        s, m, v, ids = bound(payload)
        log = root / uid
        if exists(log):
            safe_root(log)
            if journal.read(log / "plan.json", 8 * 1024**2) != payload:
                raise MoveHold("授权号与签名记录不一致")
            return replay(log, payload)
        ws = Workspace()
        cat = ws.load()
        if ws.version != payload["version"]:
            raise MoveHold("索引在预览后发生变化")
        log.mkdir()
        safe_root(log)
        tx.sign(log / "plan.json", payload)
        out = []
        blocked = False
        expected_version = ws.version
        for r in payload["items"]:
            if r["status"] != "ready" or blocked:
                out.append(
                    row_result(
                        r,
                        "skipped",
                        r["detail"] if not blocked else "前一项待恢复，未执行",
                    )
                )
                continue
            moved = False
            try:
                s, m, v, p, t = validated(log, payload, r)
                progress("复核旧目录与依赖：" + p.name)
                snap = verify_row(ws, cat, s, m, p, t, r)
                if not exists(v):
                    v.mkdir()
                bound(payload)
                if not exists(t.parent):
                    t.parent.mkdir()
                safe_root(t.parent)
                if safety.volume(t.parent) != ids[4] or exists(t):
                    raise MoveHold("目标已占用或目标卷变化")
                op = dict(
                    batch=uid,
                    step=r["id"],
                    scope=signed_scope(s, v),
                    old=str(p),
                    new=str(t),
                    version=ws.version,
                    digest=None if r.get("junction") else journal.digest(p, snap),
                )
                if r.get("junction"):
                    op["junction"] = r["junction"]
                if ids[3] != ids[4] or r.get("junction"):
                    op["portable"] = portable(snap, r["hashes"])
                tx.sign(log / f"move-{r['id']:02}.json", op)
                if (
                    ws.peek() != ws.version
                    or exists(t)
                    or (not r.get("junction") and old.hashes(p, snap) != r["hashes"])
                ):
                    raise MoveHold("提交前目录或索引变化")
                batch.not_in_use(p, snap)
                if (
                    signed_scope(s, v) != op["scope"]
                    or safety.volume(t.parent) != ids[4]
                ):
                    raise MoveHold("回收站或目标卷已被替换")
                safe_root(p.parent)
                transfer(
                    p,
                    t,
                    op,
                    lambda: ws.peek() == ws.version and bound(payload)[3] == ids,
                )
                moved = True
                complete(log, payload, r)
                follow = Workspace()
                signed_event = follow.event(tx.key(log, "trash", r["id"]))
                cat = follow.load()
                if not signed_event or follow.version != signed_event[0]:
                    raise MoveHold("回收后索引发生外部变化；后续动作未开始")
                expected_version = signed_event[0]
                ws = follow
                out.append(
                    row_result(
                        r,
                        "completed",
                        "已移入回收站，原路径已从工作索引隐藏；可按批次还原",
                    )
                )
            except ERRORS as exc:
                blocked = moved or exists(Path(r["target"]))
                prefix = "回收后待同步；用「同步中断记录」检查：" if moved else ""
                out.append(row_result(r, "conflict", prefix + str(exc)[:180]))
        verified = (
            expected_version if not blocked and ws.peek() == expected_version else None
        )
        result = dict(batch=uid, results=out, index_version=verified)
        tx.sign(log / "result.json", result)
        return result


def batches():
    result = []
    for log in sorted(paths(logs()), key=lambda p: p.stat().st_mtime_ns, reverse=True)[
        :40
    ]:
        if exists(log / "plan.json"):
            p = journal.read(log / "plan.json", 8 * 1024**2)
            result.append(
                (
                    log.name,
                    datetime.fromtimestamp(log.stat().st_ctime).strftime("%m-%d %H:%M"),
                    Path(p["main"]).name,
                )
            )
    return result


def recover(progress=lambda _: None):
    root = logs()
    if not root:
        return []
    out = []
    with batch.lock(root):
        for log in paths(root):
            if not exists(log / "plan.json"):
                continue
            try:
                p = journal.read(log / "plan.json", 8 * 1024**2)
                out.extend(pending(log, p))
            except ERRORS as exc:
                out.append(("conflict", log.name + "：" + str(exc)[:180]))
    return out


def restore(uid, progress=lambda _: None):
    if not IDENT.fullmatch(uid) or not logs():
        raise MoveHold("无效回收批次")
    root = logs()
    out = []
    with batch.lock(root):
        log = safe_root(root / uid)
        payload = journal.read(log / "plan.json", 8 * 1024**2)
        out.extend(pending(log, payload))
        for r in reversed(payload["items"]):
            n = r["id"]
            if not exists(log / f"move-{n:02}.json"):
                continue
            if exists(log / f"restored-{n:02}.json"):
                out.append(("unchanged", r["source"]))
                continue
            try:
                op, p, t = intent(log, payload, r)
                if (
                    exists(p)
                    and not exists(t)
                    and not exists(log / f"done-{n:02}.json")
                ):
                    identify(op, p, t)
                    out.append(("unchanged", str(p)))
                    continue
                progress("检查原位置并还原：" + p.name)
                identify(op, t, p)
                batch.not_in_use(
                    t, jr.scan(t, None) if op.get("junction") else journal.inspect(t)
                )
                ws = Workspace()
                cat = ws.load()
                forward = ws.event(tx.key(log, "trash", n))
                if forward is None or index.projected(cat, p, t) != forward[2]["after"]:
                    raise MoveHold("原址或索引存在冲突，未覆盖")
                index.protected(ws, cat, p, t)
                file = log / f"undo-intent-{n:02}.json"
                if not exists(file):
                    tx.sign(file, dict(version=ws.version))
                if (
                    journal.read(file)["version"] != ws.version
                    or ws.peek() != ws.version
                    or exists(p)
                ):
                    raise MoveHold("回退意图后的索引已变化")
                safe_root(p.parent)
                safe_root(t.parent)
                transfer(t, p, op, lambda: ws.peek() == ws.version and bound(payload))
                complete(log, payload, r, reverse=True)
                out.append(("restored", str(p)))
            except ERRORS as exc:
                out.append(("conflict", r["source"] + "：" + str(exc)[:180]))
    return out
