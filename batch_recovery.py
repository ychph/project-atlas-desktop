"""Recovery reconciles already executed disk renames with SQLite, never starts a move."""

from pathlib import Path
import uuid
import sqlite3

import batch_index as index
from physical import MoveHold, exists, safe_root
import task_agent as ledger
from workspace import Workspace


def sign(path, data):
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    ledger.save(tmp, data)
    tmp.rename(path)


def key(log, phase, step=None):
    return f"{log.name}:{phase}" + (f":{step}" if step is not None else "")


def move_record(log, step, scope, vault, row, main):
    op = ledger.read(log / f"move-{step:02}.json")
    p, t = Path(op["old"]), Path(op["new"])
    if (
        op["batch"] != log.name
        or op["step"] != step
        or op["scope"] != ledger.scope(scope, vault)
        or p != Path(row["source"])
        or not p.is_relative_to(scope)
        or p == scope
        or t != main / "experiments" / p.name
    ):
        raise MoveHold("移动意图与批准范围不符")
    return op, p, t


def identify(op, path, other):
    if exists(other) or not exists(path):
        raise MoveHold("原位或目标出现冲突，无法恢复已签名事务")
    safe_root(path.parent)
    safe_root(other.parent)
    if ledger.digest(path, ledger.inspect(path)) != op["digest"]:
        raise MoveHold("已移动对象内容不同，保留现场")


def forward(log, row, op, main, *, workspace=None, cat=None):
    n = row["id"]
    path = Path(op["old"])
    target = Path(op["new"])
    done = log / f"done-{n:02}.json"
    identify(op, target, path)
    ws = workspace or Workspace()
    if cat is None:
        cat = ws.load()
    if cat is None:
        raise MoveHold("不能读取索引")
    token = key(log, "move", n)
    event = ws.event(token)
    if event is None:
        if ws.version != op["version"]:
            raise MoveHold("移动意图后的索引已由其他操作更新；请人工复核")
        projection = index.plan_projection(ws, cat, path, target, main, row["snapshot"])
        index.write_projection(ws, cat, path, target, projection, token)
    elif index.projected(cat, path, target) != event[2]["after"]:
        raise MoveHold("实验索引已由其他操作改动，保留现场")
    if not exists(done):
        sign(done, dict(step=n, index=token))


def reverse(log, op, reverse_intent):
    n = op["step"]
    p = Path(op["old"])
    t = Path(op["new"])
    identify(op, p, t)
    ws = Workspace()
    cat = ws.load()
    if cat is None:
        raise MoveHold("不能读取索引")
    token = key(log, "restore", n)
    event = ws.event(token)
    if event is None:
        if ws.version != reverse_intent["version"]:
            raise MoveHold("回退意图后的索引已由其他操作更新；请人工复核")
        origin = ws.event(key(log, "move", n))
        if origin is None:
            raise MoveHold("没有与回退匹配的前向索引事务")
        index.protected(ws, cat, p, t)
        index.write_projection(ws, cat, p, t, origin[2], token, reverse=True)
    elif index.projected(cat, p, t) != event[2]["before"]:
        raise MoveHold("回退后索引已有其他更新，保留现场")
    closed = log / f"closed-{n:02}.json"
    if not exists(closed):
        sign(closed, {"closed": ledger.seal(op)})
    final = log / f"undo-index-{n:02}.json"
    if not exists(final):
        sign(final, {"step": n, "index": token})


def logical(log):
    p = log / "logical.json"
    if exists(p):
        return ledger.read(p, 8 * 1024**2)
    intent = ledger.read(log / "logical-intent.json", 8 * 1024**2)
    event = Workspace().event(key(log, "detach"))
    if event is None:
        return None  # no commit; never repeat a mutating logical action during repair
    if not event[1] or event[2]["after"] != intent["after"]:
        raise MoveHold("逻辑索引事务不匹配")
    receipt = dict(index=event[1], after=event[2]["after"])
    sign(p, receipt)
    return receipt


def pending(log, payload, scope, main, vault):
    """Repair missing receipts and reconcile that disk phase already happened."""
    out = []
    for r in payload["items"]:
        if r["action"] != "experiment" or r["status"] != "ready":
            continue
        step = r["id"]
        reverse_path = log / f"undo-intent-{step:02}.json"
        move = log / f"move-{step:02}.json"
        if not exists(move) or exists(log / f"undo-index-{step:02}.json"):
            continue
        if exists(log / f"done-{step:02}.json") and not exists(reverse_path):
            continue
        try:
            op, p, t = move_record(log, step, scope, vault, r, main)
            if "version" not in op:
                continue
            if exists(reverse_path):
                if exists(t) and not exists(p):
                    continue  # reverse rename has not happened
                reverse(log, op, ledger.read(reverse_path))
                out.append(("restored", str(p)))
            elif exists(p) and not exists(t):
                continue  # forward rename has not happened
            else:
                forward(log, r, op, main)
                out.append(("restored", str(t)))
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
            out.append(("conflict", str(r["source"]) + "：" + str(exc)[:180]))
    if exists(log / "logical-intent.json") and not exists(log / "logical.json"):
        try:
            if logical(log) is not None:
                out.append(("restored", "已补全确认后的逻辑回执"))
        except (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
            out.append(("conflict", "逻辑回执：" + str(exc)[:180]))
    return out
