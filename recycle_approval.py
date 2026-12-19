"""Signed recycle proposals; only an explicit approval can invoke the native mover."""

from datetime import datetime, timezone
from pathlib import Path

import archive
import recycle_batch as native

LIMIT = 12
MAX_ENTRIES = 80
CAP = 8 * 1024**2
exists = native.exists
safe_root = native.safe_root
journal = native.journal
MoveHold = native.MoveHold


def root(create=False):
    p = archive.STORE / "recycle-pending"
    if create:
        safe_root(archive.STORE)
        p.mkdir(exist_ok=True)
    return safe_root(p) if exists(p) else None


def identifier(uid):
    if not isinstance(uid, str) or not native.IDENT.fullmatch(uid):
        raise MoveHold("无效的回收方案编号")
    return uid


def read_plan(where):
    a = journal.read(where / "proposal.json", CAP)
    p = a["plan"]
    if p["batch"] != where.name:
        raise MoveHold("方案编号与签名记录不一致")
    return a


def native_log(uid):
    area = native.logs()
    return (area / uid) if area and exists(area / uid) else None


def validate(plan, ws, cat):
    if cat is None or plan["version"] != ws.version:
        raise MoveHold("索引已更新，需重新预览")
    s, m, v, _ = native.bound(plan)
    if str(m) not in cat.groups():
        raise MoveHold("主项目已不在当前索引中")
    ready = [r for r in plan["items"] if r["status"] == "ready"]
    if not ready or len(ready) > 8 or len({r["id"] for r in ready}) != len(ready):
        raise MoveHold("没有可审批的有效目录")
    retained = []
    dirs = []
    for r in ready:
        if r.get("action") != "recycle":
            raise MoveHold("只能批准回收站旧目录方案")
        p = native.batch.scoped_path(Path(r["source"]), s)
        t = native.destination(v, plan["batch"], p)
        if str(t) != r["target"] or p == m or p in m.parents:
            raise MoveHold("源目录或批准目标不匹配")
        if any(native.batch.overlap(p, q) or t == u for q, u in retained):
            raise MoveHold("同一方案内目录或目标重叠")
        if exists(t.parent):
            safe_root(t.parent)
        if exists(t):
            raise MoveHold("回收站目标位置已占用")
        native.verify_row(ws, cat, s, m, p, t, r)
        retained.append((p, t))
        dirs.append(
            dict(uid=plan["batch"], source=str(p), target=str(t), newer=r["newer"])
        )
    return dirs


def stage(payload, *, replace=None, detail=""):
    uid = identifier(payload["batch"])
    ws = native.Workspace()
    cat = ws.load()
    if any(r["status"] == "ready" for r in payload["items"]):
        validate(payload, ws, cat)
    elif not payload["items"] or any(
        r["status"] != "skipped" for r in payload["items"]
    ):
        raise MoveHold("无有效建议")
    if len(native.json.dumps(payload).encode()) > CAP - 2048:
        raise MoveHold("方案超过账本容量，请缩小范围")
    folder = root(create=True)
    with native.batch.lock(folder):
        if ws.peek() != ws.version:
            raise MoveHold("生成待批准记录时索引已更新")
        if replace:
            prior = safe_root(folder / identifier(replace))
            require_active(prior, ws.version)
        loc = folder / uid
        if exists(loc):
            if read_plan(safe_root(loc))["plan"] == payload:
                return uid
            raise MoveHold("同编号已有其他方案")
        if native_log(uid):
            raise MoveHold("已有相同批次的回收记录")
        loc.mkdir()
        native.tx.sign(
            loc / "proposal.json",
            dict(
                plan=payload,
                when=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            ),
        )
        if replace:
            native.tx.sign(
                prior / "replaced.json", dict(batch=replace, next=uid, detail=detail)
            )
    return uid


def status(loc, saved, version):
    p = saved["plan"]
    native_dir = native_log(loc.name)
    if exists(loc / "claim.json"):
        claim = journal.read(loc / "claim.json", CAP)
        if claim["batch"] != loc.name:
            raise MoveHold("批准记录与批次不符")
        if exists(loc / "approval-result.json"):
            receipt = journal.read(loc / "approval-result.json", CAP)
            if receipt["batch"] != loc.name:
                raise MoveHold("批准结果与批次不符")
            return receipt["status"], receipt["detail"]
        return (
            "批准待核对",
            "已经批准并留有签名。未见完整回执；请查原回收账本，不自动重试。",
        )
    if exists(loc / "replaced.json"):
        change = journal.read(loc / "replaced.json")
        if change["batch"] != loc.name:
            raise MoveHold("核对记录与方案不符")
        return "已更新", change["detail"]
    if exists(loc / "dismiss.json"):
        if journal.read(loc / "dismiss.json")["batch"] != loc.name:
            raise MoveHold("忽略记录不匹配")
        return "已忽略", "本次建议已忽略，未移动文件。"
    if native_dir:
        return "需核对", "已有同编号回收账本，不再批准。"
    if p["version"] != version:
        return "已过期", "工作索引已变化；请重新生成预览。"
    if not any(r["status"] == "ready" for r in p["items"]):
        return "需核对", "未通过执行检查，未移动。处理原因后重新生成。"
    return "待批准", "已完成预览，尚未移动文件。"


def entries():
    folder = root()
    if folder is None:
        return []
    version = native.Workspace().peek()
    result = []
    seen = 0
    for loc in folder.iterdir():
        if not native.IDENT.fullmatch(loc.name):
            continue
        seen += 1
        if seen > 500:
            raise MoveHold("待批准记录过多，需检查原账本")
        try:
            safe_root(loc)
            a = read_plan(loc)
            state, detail = status(loc, a, version)
            result.append(
                dict(
                    uid=loc.name,
                    plan=a["plan"],
                    state=state,
                    detail=detail,
                    when=a["when"],
                )
            )
        except native.ERRORS:
            result.append(
                dict(
                    uid=loc.name,
                    plan={},
                    state="需核对",
                    detail="签名或记录无法验证，禁止批准。",
                    when="",
                )
            )
    result.sort(
        key=lambda d: (d["state"] == "待批准", d["when"], d["uid"]), reverse=True
    )
    return result[:MAX_ENTRIES]


def dismiss(uid):
    folder = root()
    with native.batch.lock(folder):
        loc = safe_root(folder / identifier(uid))
        saved = read_plan(loc)
        if status(loc, saved, native.Workspace().peek())[0] not in (
            "待批准",
            "需核对",
            "已过期",
        ) or native_log(uid):
            raise MoveHold("状态已变化，请刷新")
        native.tx.sign(loc / "dismiss.json", dict(batch=uid))


def preflight(ids):
    result = dict(
        ok=False,
        errors=[],
        plans=[],
        directories=[],
        proposal_count=0,
        directory_count=0,
        version=None,
    )
    choices = ids if isinstance(ids, dict) else None
    ids = list(ids) if choices is not None else ids
    folder = root()
    if not isinstance(ids, (tuple, list)) or not 1 <= len(ids) <= LIMIT:
        result["errors"].append(f"请勾选 1 至 {LIMIT} 份待批准回收方案")
        return result
    try:
        ids = [identifier(u) for u in ids]
        if len(set(ids)) != len(ids) or folder is None:
            raise MoveHold("方案重复或待批准账本不存在")
        ws = native.Workspace()
        cat = ws.load()
        result["version"] = ws.version
        across = []
        for uid in sorted(ids):
            try:
                loc = safe_root(folder / uid)
                saved = read_plan(loc)
                state, detail = status(loc, saved, ws.version)
                if state != "待批准":
                    raise MoveHold(detail)
                plan = saved["plan"]
                if choices is not None:
                    selected = set(choices[uid])
                    ready = {r["id"] for r in plan["items"] if r["status"] == "ready"}
                    if not selected or not selected <= ready:
                        raise MoveHold("所选目录不属于原方案的可批准项")
                    plan = dict(
                        plan,
                        items=[r for r in plan["items"] if r["id"] in selected],
                        omitted=sorted(ready - selected),
                    )
                checked = validate(plan, ws, cat)
                for r in checked:
                    p, t, newer = (Path(r[k]) for k in ("source", "target", "newer"))
                    if any(
                        native.batch.overlap(p, q)
                        or native.batch.overlap(t, u)
                        or native.batch.overlap(p, prior_newer)
                        or native.batch.overlap(q, newer)
                        for q, u, prior_newer in across
                    ):
                        raise MoveHold("所选方案的源、目标或新版依赖重叠；不能一起批准")
                across.extend(
                    tuple(Path(r[k]) for k in ("source", "target", "newer"))
                    for r in checked
                )
                result["plans"].append(plan)
                result["directories"].extend(checked)
            except native.ERRORS as e:
                result["errors"].append(f"{uid}: {str(e)[:170]}")
        if ws.peek() != ws.version:
            result["errors"].append("核对期间工作索引发生变化")
        result["ok"] = not result["errors"] and len(result["plans"]) == len(ids)
        result["proposal_count"] = len(result["plans"])
        result["directory_count"] = len(result["directories"])
    except native.ERRORS as e:
        result["errors"].append(str(e)[:170])
    return result


def approve(ids, progress=lambda _: None):
    folder = root()
    if folder is None:
        raise MoveHold("没有待批准方案")
    with native.batch.lock(folder):
        pre = preflight(ids)
        if not pre["ok"]:
            raise MoveHold("未批准任何方案：" + "；".join(pre["errors"]))
        wanted = pre["version"]
        outputs = []
        stopped = False
        for plan in pre["plans"]:
            uid = plan["batch"]
            if stopped or native.Workspace().peek() != wanted:
                stopped = True
                outputs.append(
                    dict(
                        batch=uid,
                        status="未批准",
                        results=[],
                        detail="前一批中断或工作索引变化，本方案未开始",
                    )
                )
                continue
            loc = safe_root(folder / uid)
            authorized = dict(plan, version=wanted)
            native.tx.sign(
                loc / "claim.json",
                dict(
                    batch=uid,
                    version=wanted,
                    approved=[r["id"] for r in plan["items"] if r["status"] == "ready"],
                ),
            )
            try:
                result = native.apply(authorized, progress)
                rows = result["results"]
                n = sum(row["status"] == "completed" for row in rows)
                status_ = (
                    "已执行"
                    if n and n == sum(r["status"] == "ready" for r in plan["items"])
                    else "部分完成"
                    if n
                    else "执行需核对"
                )
                verified = result.get("index_version")
                stopped = not verified or native.Workspace().peek() != verified
                detail = f"已完成 {n} 个目录。"
                if plan.get("omitted"):
                    detail += f"未勾选的 {len(plan['omitted'])} 个目录保留原位，需要时可重新生成方案。"
                if stopped:
                    detail += "存在待同步或外部变化，后续方案未开始。"
                else:
                    wanted = verified
                receipt = dict(batch=uid, status=status_, results=rows, detail=detail)
            except native.ERRORS as e:
                stopped = True
                receipt = dict(
                    batch=uid, status="批准待核对", results=[], detail=str(e)[:180]
                )
            native.tx.sign(loc / "approval-result.json", receipt)
            outputs.append(receipt)
        return outputs


def require_active(loc, version):
    saved = read_plan(loc)
    state, _ = status(loc, saved, version)
    if state not in ("待批准", "需核对", "已过期") or native_log(loc.name):
        raise MoveHold("方案状态已变化，请刷新")
    return saved["plan"], state


def revise(uid, mode, ids):
    folder = root()
    loc = safe_root(folder / identifier(uid))
    plan, state = require_active(loc, native.Workspace().peek())
    rows = plan["items"]
    selected = {r["id"] for r in rows if r["id"] in ids}
    if mode not in ("keep", "check", "manual") or (
        mode != "check" and (not selected or selected != set(ids))
    ):
        raise MoveHold("请先选择要核对的目录")
    if state == "已过期" and mode == "manual":
        raise MoveHold("方案已过期，请先重新检查")
    previous = {Path(r["source"]): r for r in rows}
    kept = [r["source"] for r in rows if mode == "keep" and r["id"] in selected]
    paths = [p for p in previous if str(p) not in kept]
    if not paths:
        dismiss(uid)
        return None, "已保留所有目录，未移动文件。"
    confirmed = {
        p
        for p, r in previous.items()
        if mode == "manual" and r["id"] in selected and r["status"] == "skipped"
    }
    if mode in ("manual", "keep") and state != "已过期":
        confirmed.update(p for p in paths if previous[p].get("junction"))
    fresh = native.plan(
        plan["scope"],
        plan["main"],
        "核对原方案",
        None,
        review_paths=paths,
        confirmed=confirmed,
    )
    if not fresh["items"]:
        raise MoveHold("未生成新记录，原方案已保留")
    for row in fresh["items"]:
        prev = previous[Path(row["source"])]
        if (
            prev.get("junction")
            and row.get("junction")
            and any(
                prev[k] != row[k] for k in ("junction", "newer", "hashes", "snapshot")
            )
        ):
            raise MoveHold("先前已核对目录发生变化，请点击重新检查")
    fresh["retained"] = plan.get("retained", [])
    fresh["kept"] = plan.get("kept", []) + kept
    for r in fresh["items"]:
        r["reason"] = previous[Path(r["source"])]["reason"]
    detail = "已生成新方案，原记录关闭。" + (
        "保留原位：" + "、".join(kept) if kept else ""
    )
    new = stage(fresh, replace=uid, detail=detail)
    return new, fresh["message"] + " 未移动文件。"
