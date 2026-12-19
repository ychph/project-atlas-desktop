"""Read-only review sources. Never call action, reconcile or journal creation helpers here."""

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PureWindowsPath
import heapq
import re
import sqlite3

import archive
import task_agent
from physical import exists, safe_root

CATEGORIES = (
    "项目层级",
    "索引记录",
    "任务文件",
    "实体整理",
    "批量整理",
    "回收站",
    "跨设备",
)
FILENAMES = re.compile(r"\d{10,21}-[0-9a-f]{32}\.intent")
BATCHES = {
    "批量整理": ("batch-organize", "batch", "batch"),
    "回收站": ("recycle-bin", "recycle", "recycle"),
}
SAFE_ERRORS = (
    ValueError,
    OSError,
    sqlite3.Error,
    RuntimeError,
    KeyError,
    TypeError,
    OverflowError,
)
MAX = 80


@dataclass(frozen=True)
class ReviewRecord:
    category: str
    project: str
    title: str
    state: str
    when: str
    before: str
    after: str
    detail: str
    route: str
    ref: str = ""
    scope: str = ""
    can_request_batch_restore: bool = False
    can_approve: bool = False


def bounded(root, pattern, key=lambda p: p.name):
    if not exists(root):
        return []
    safe_root(root)
    return heapq.nlargest(
        MAX, (p for p in root.iterdir() if pattern.fullmatch(p.name)), key=key
    )


def stamp(value):
    return (
        datetime.fromtimestamp(float(value), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        if value
        else ""
    )


def short(value, n=180):
    t = str(value or "")
    return t if len(t) <= n else t[: n - 1] + "…"


def names(p):
    return PureWindowsPath(p).name or str(p or "")


def area(w, path):
    p = PureWindowsPath(path)
    groups = getattr(w, "groups", {})
    return str(next((d for d in (p, *p.parents) if str(d) in groups), p.parent))


def hierarchy(w, emit):
    for k in list(getattr(w, "pending_keys", []))[:MAX]:
        parent = getattr(w, "parents", {}).get(k)
        choices = getattr(w, "hierarchy_suggestions", getattr(w, "recommendations", {}))
        target, reason = choices.get(k, (None, ""))
        proposal = target is not None
        title = "查看归类建议" if proposal else "核对推断层级"
        suggestion = (
            ("顶层（建议）" if target == "" else short(target, 500)) if proposal else ""
        )
        emit(
            ReviewRecord(
                "项目层级",
                k,
                title,
                "建议待确认" if proposal else "待复核",
                "",
                str(parent or "顶层"),
                suggestion,
                getattr(w, "hierarchy_reasons", {}).get(k, "请核对项目树的显示归属。")
                + ("\n" + short(reason, 500) if reason else ""),
                "hierarchy",
                k,
            )
        )


def history(w, emit):
    from workspace import Workspace

    ws = Workspace()
    ws.version = ws.peek()
    latest = True
    labels = {
        "parents": "项目上级",
        "folders": "专题",
        "links": "文件归属",
        "relations": "文件关联",
    }
    for i, when, before, after, state in ws.history()[:MAX]:
        projects, old, new = [], [], []
        for change in before.keys() | after.keys():
            a, b = before.get(change), after.get(change)
            if a == b:
                continue
            caption = labels.get(change, change)
            if isinstance(a, dict) and isinstance(b, dict):
                for k in sorted(a.keys() | b.keys()):
                    if a.get(k) == b.get(k) and (k in a) == (k in b):
                        continue
                    if len(projects) < 12:
                        projects.append(
                            area(w, k) if change in ("links", "relations") else k
                        )
                    if len(old) < 12:
                        old.append(
                            short(caption + " · " + str(k), 140)
                            + ": "
                            + (short(a.get(k)) or ("顶层" if k in a else "未设置"))
                        )
                        new.append(
                            short(caption + " · " + str(k), 140)
                            + ": "
                            + (short(b.get(k)) or ("顶层" if k in b else "未设置"))
                        )
            elif len(old) < 12:
                old.append(caption + ": " + short(a))
                new.append(caption + ": " + short(b))
        current = state == "pending" and latest
        detail = (
            "只改变工作索引，不移动实体。此项处在最近未确认位置，可前往原审核核对。"
            if current
            else "只改变工作索引，不移动实体。原审核只处理最近未确认的记录。"
            if state == "pending"
            else "只改变工作索引，不移动实体。"
        )
        emit(
            ReviewRecord(
                "索引记录",
                "；".join(dict.fromkeys(projects)),
                f"工作索引变更 #{i}",
                {"accepted": "已确认", "undone": "已回退", "pending": "待复核"}.get(
                    state, "需核对"
                ),
                str(when),
                "\n".join(old),
                "\n".join(new),
                detail,
                "history",
                f"logical:{i}",
            )
        )
        if state == "pending":
            latest = False


def marker(path):
    if exists(path):
        task_agent.read(path)
        return True
    return False


def task_files(w, emit):
    locked, latest = False, True
    titles = {
        "pack": "归集 ZIP",
        "move": "移动",
        "rename": "改名",
        "edit": "编辑",
        "write": "写作",
        "delete": "可恢复隔离",
    }
    for p in bounded(archive.STORE / "physical-history", FILENAMES):
        when = stamp(int(p.stem.split("-", 1)[0]) / 1e9)
        try:
            op = task_agent.read(p)
            locked = marker(p.with_suffix(".accepted")) or locked
            if marker(p.with_suffix(".undone")):
                status = "已回退"
            elif marker(p.with_suffix(".aborted")):
                status = "已跳过"
            elif not marker(p.with_suffix(".done")):
                status = "中断待同步"
            elif locked:
                status = "已确认"
            else:
                status = "已执行"
            actionable = latest and not locked and status in ("中断待同步", "已执行")
            latest = latest and not actionable and not locked
            emit(
                ReviewRecord(
                    "任务文件",
                    area(w, op["old"] or op["new"]),
                    titles.get(op["kind"], "文件操作"),
                    status,
                    when,
                    op["old"],
                    op["new"],
                    "普通任务文件账本；原审核会重新校验。"
                    if actionable
                    else "普通任务文件账本；历史记录仅供查看，不保证能单独撤销。",
                    "history",
                    "file:" + p.name,
                )
            )
        except SAFE_ERRORS:
            latest = False
            emit(
                ReviewRecord(
                    "任务文件",
                    "",
                    "签名记录无法核对",
                    "需核对",
                    when,
                    "",
                    "",
                    "记录未验证，不用它判断恢复方向。",
                    "history",
                    "file:" + p.name,
                )
            )


def physical(w, emit):
    from physical import MoveStore

    store = getattr(getattr(w, "physical", None), "store", None) or MoveStore(
        archive.APP / "physical-moves.sqlite"
    )
    states = {
        "accepted": "已确认",
        "arranged_accepted": "已确认",
        "rolled_back": "已回退",
        "not_moved": "已跳过",
        "conflict": "冲突",
        "intent": "中断待同步",
        "moved": "已执行",
        "arranged_pending": "待复核",
    }
    labels = {
        "move": "移动",
        "rollback": "回退",
        "evacuate": "保全占位文件",
        "arrange": "安排收件箱文件",
    }
    candidates = []
    for scope in store.scopes()[:MAX]:
        _, entries = store.listing(scope)
        for r in heapq.nlargest(MAX, entries, key=lambda r: (r["created"], r["id"])):
            candidates.append(r)
    for r in heapq.nlargest(MAX, candidates, key=lambda r: (r["created"], r["id"])):
        root = PureWindowsPath(r["scope"])
        emit(
            ReviewRecord(
                "实体整理",
                r["project"] or r["scope"],
                labels.get(r["kind"], "实体动作") + f" #{r['id']}",
                states.get(r["status"], "需核对"),
                stamp(r["created"]),
                str(root / r["source"]),
                str(root / r["destination"]),
                "手动实体账本 · 范围 "
                + r["scope"]
                + "\n"
                + short(r["note"], 250)
                + ("\n安排草案：" + short(r["proposed"]) if r.get("proposed") else "")
                + "\n原工作台会复核路径和容许的动作。",
                "physical",
                str(r["id"]),
                r["scope"],
            )
        )


def batch_records(w, emit, category):
    folder, prefix, route = BATCHES[category]
    pattern = re.compile(prefix + r"-[0-9a-f]{32}")
    local_history = None
    for log in bounded(archive.STORE / folder, pattern, lambda p: p.lstat().st_ctime):
        when = stamp(log.lstat().st_ctime)
        try:
            safe_root(log)
            plan = task_agent.read(log / "plan.json", 8 * 1024**2)
            after_file = log / "result.json"
            results = (
                task_agent.read(after_file, 8 * 1024**2)["results"]
                if exists(after_file)
                else []
            )
            rows = {x["id"]: x for x in results}
            states = []
            moves = []
            details = []
            candidates_to_restore = False
            logic = (
                task_agent.read(log / "logical.json")
                if exists(log / "logical.json")
                else None
            )
            logical_undone = marker(log / "logical-undone.json")
            zip_verified = marker(log / "zip.json")
            if logic and local_history is None:
                wstore = getattr(w, "storage", None)
                local_history = (
                    {x[0]: x[-1] for x in wstore.history()} if wstore else {}
                )
            logged_logic = (local_history or {}).get(logic["index"]) if logic else None
            undo_suffix = "restored" if route == "recycle" else "undo-index"
            for item in plan["items"][:24]:
                n = item["id"]
                row = rows.get(n, {})
                action = item.get("action", "")
                old = item.get("source", "")
                new = item.get("target", "")
                if not isinstance(n, int) or n < 0:
                    raise ValueError("invalid item")
                if marker(log / f"{undo_suffix}-{n:02}.json") or (
                    action == "detach" and (logical_undone or logged_logic == "undone")
                ):
                    state = "已回退"
                elif action == "detach" and logged_logic == "accepted":
                    state = "已确认"
                elif (
                    marker(log / f"move-{n:02}.json")
                    and not marker(log / f"done-{n:02}.json")
                ) or (
                    action == "detach"
                    and not logic
                    and marker(log / "logical-intent.json")
                ):
                    state = "中断待同步"
                elif row.get("status") == "conflict":
                    state = "冲突"
                elif (
                    action == "archive"
                    and row.get("status") == "completed"
                    and zip_verified
                ):
                    state = "已归档"
                elif action == "archive" and row.get("status") == "completed":
                    state = "需核对"
                elif (
                    row.get("status") == "completed"
                    or marker(log / f"done-{n:02}.json")
                    or (action == "detach" and logic)
                ):
                    state = "已执行"
                elif row.get("status") == "skipped" or item.get("status") == "skipped":
                    state = "已跳过"
                else:
                    state = "需核对"
                candidates_to_restore = candidates_to_restore or (
                    (
                        action == "detach"
                        and bool(logic)
                        and not logical_undone
                        and logged_logic == "pending"
                    )
                    or (
                        action in ("experiment", "recycle")
                        and marker(log / f"move-{n:02}.json")
                        and not marker(log / f"{undo_suffix}-{n:02}.json")
                        and not marker(log / f"closed-{n:02}.json")
                    )
                )
                states.append(state)
                moves.append((old, new))
                details.append(
                    f"{state} · {names(old)}：{short(row.get('detail') or item.get('detail'), 175)}"
                )
            order = (
                "冲突",
                "中断待同步",
                "需核对",
                "已执行",
                "已确认",
                "已归档",
                "已回退",
                "已跳过",
            )
            overall = next((v for v in order if v in states), "需核对")
            # A grouped receipt is not itself an approval to undo all contained actions.
            emit(
                ReviewRecord(
                    category,
                    plan.get("main", ""),
                    f"{category}批次 · {len(moves)} 项",
                    overall,
                    when,
                    "\n".join(x[0] for x in moves[:12]),
                    "\n".join(x[1] for x in moves[:12]),
                    "按批摘要。状态来自已校验的历史账本；未检查磁盘现况。\n"
                    + "\n".join(details[:12])
                    + (
                        f"\n另有 {len(details) - 12} 项，请前往原流程查看。"
                        if len(details) > 12
                        else ""
                    ),
                    route,
                    log.name,
                    plan.get("scope", ""),
                    candidates_to_restore,
                )
            )
        except SAFE_ERRORS:
            emit(
                ReviewRecord(
                    category,
                    "",
                    "批次账本无法核对",
                    "需核对",
                    when,
                    "",
                    "",
                    "账本不完整或签名校验失败，不从这里执行操作。",
                    route,
                    log.name,
                )
            )


def recycle_proposals(w, emit):
    import recycle_approval

    for e in recycle_approval.entries()[:MAX]:
        p = e["plan"]
        state = e["state"]
        if state in ("已执行", "已批准", "已回退", "已完成"):
            continue  # The original execution ledger has the actual result.
        items = [r for r in p.get("items", []) if r.get("status") == "ready"]
        detail = e.get("detail", "")
        if state == "待批准":
            detail += "\n只保存了验证通过的提案，未移动目录。批准时可按目录选择。"
        detail += "\n" + p.get("message", "")
        if p.get("retained"):
            detail += "\n范围内保留最高版本：" + "、".join(p["retained"])
        for r in p.get("items", []):
            detail += (
                "\n\n"
                + ("可批准" if r["status"] == "ready" else "需核对")
                + " · "
                + r["source"]
                + "\n"
                + r.get("reason", "")
                + "\n"
                + r.get("detail", "")
            )
        detail += "".join("\n保护 · " + x for x in p.get("excluded", []))
        detail += "".join("\n未建议 · " + x for x in p.get("unselected", []))
        emit(
            ReviewRecord(
                "回收站",
                p.get("main", ""),
                f"回收方案 · {len(items)} 可批准 / {len(p.get('items', [])) - len(items)} 需核对",
                state,
                e.get("when", ""),
                "\n".join(r["source"] for r in items),
                "\n".join(r["target"] for r in items),
                detail,
                "recycle_proposal",
                e["uid"],
                p.get("scope", ""),
                False,
                state == "待批准",
            )
        )


def devices(w, emit):
    org = getattr(w, "organization", None)
    if not org:
        return
    state = org.state()
    for s in state.get("scopes", [])[:MAX]:
        pin = s.get("pinned")
        check = {"manual_config": "配置固定", "owner_approved": "已确认"}.get(pin, "")
        cache = {"indexed": "已索引", "stale": "缓存较旧", "unscanned": "未扫描"}.get(
            s["status"], "缓存需核对"
        )
        emit(
            ReviewRecord(
                "跨设备",
                s["name"],
                "跨设备逻辑分组",
                check or ("已索引" if cache == "已索引" else "需核对"),
                stamp(s.get("index_timestamp")),
                s["path"],
                s.get("family", ""),
                f"{s.get('device', '')} · {cache} ({s.get('indexed_count', 0):,} 项)。这里只读取缓存与分类，"
                "前往跨设备审核查看或导入方案；不操作远端文件。",
                "device",
                s["scope_id"],
            )
        )


def collect(window):
    """Return bounded affordances/readbacks and independent source errors, never writes."""
    rows, errors = [], []
    providers = (
        hierarchy,
        history,
        task_files,
        physical,
        lambda w, e: batch_records(w, e, "批量整理"),
        lambda w, e: batch_records(w, e, "回收站"),
        devices,
    )
    for name, fn in zip(CATEGORIES, providers):
        try:
            fn(window, rows.append)
        except SAFE_ERRORS:
            errors.append(name + "：部分记录暂时无法读取；请到原入口核对。")
    try:
        recycle_proposals(window, rows.append)
    except SAFE_ERRORS:
        errors.append("回收站待批准方案暂时无法读取，请到原任务核对。")
    rows.sort(
        key=lambda r: (r.can_approve, r.when, r.category, r.project, r.ref),
        reverse=True,
    )
    counts = {}
    visible = []
    for r in rows:
        count = counts.get(r.category, 0)
        if count < MAX:
            visible.append(r)
            counts[r.category] = count + 1
    return visible, errors
