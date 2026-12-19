"""Agent proposal interface. Never approves, moves, or restores."""

import argparse
import json
from pathlib import Path
import sys
import recycle_approval as approval
import recycle_batch as engine


def propose(scope, main, requests):
    def choose(_, payload):
        candidates = json.loads(payload)["candidates"]
        by_path = {}
        for row in candidates:
            by_path.setdefault(row["path"], []).append(row["id"])
        items = []
        for request in requests:
            name = request["path"]
            matches = by_path.get(name, [])
            if len(matches) != 1:
                raise ValueError("路径不唯一、受保护或超出已列出的候选范围")
            items.append(
                dict(id=matches[0], action="recycle", reason=request["reason"])
            )
        return json.dumps(
            dict(status="ready", message="Agent 提交整理建议", items=items)
        )

    plan = engine.plan(scope, main, "提交旧项目整理建议", choose)
    uid = approval.stage(plan) if plan["items"] else None
    return dict(
        batch=uid,
        message=plan["message"],
        items=[
            {k: row[k] for k in ("source", "status", "detail", "reason")}
            for row in plan["items"]
        ],
    )


def candidates(scope, main):
    s, m = engine.journal.directory(scope), engine.journal.directory(main)
    if not m.is_relative_to(s) or engine.batch.overlap(s, engine.DEFAULT_VAULT):
        raise ValueError("范围不合法")
    cat = engine.Workspace().load()
    if not cat or str(m) not in cat.groups():
        raise ValueError("主项目不在索引")
    rows, _ = engine.discover(s, m, cat, cat.groups())
    return [
        dict(
            path=engine.redact(r["path"].relative_to(s).as_posix()),
            hint=r["actions"]["recycle"],
            files=r["files"],
            bytes=r["bytes"],
        )
        for r in rows.values()
    ]


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["list", "propose"])
    parser.add_argument("scope", type=Path)
    parser.add_argument("main", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "list":
            result = candidates(args.scope, args.main)
        else:
            requests = json.loads(sys.stdin.buffer.read(65537).decode("utf-8-sig"))
            if not isinstance(requests, list) or not 1 <= len(requests) <= 24:
                raise ValueError("请提交 1 到 24 项建议")
            result = propose(args.scope, args.main, requests)
        print(json.dumps(result, ensure_ascii=False))
    except (
        ValueError,
        RuntimeError,
        OSError,
        KeyError,
        TypeError,
        engine.sqlite3.Error,
    ) as exc:
        sys.exit(str(exc)[:300])
