"""Read only saved, user-created snapshots. verify checks only indexed local metadata."""

import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from pydantic import BaseModel, ConfigDict, Field

import atlas_summary
from archive import STORE, load, overview, title
from catalog import APP, is_history_path, redact
from hierarchy import descendants, forest, ordered


class Query(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    q: str = Field(
        default="",
        max_length=600,
        description="项目名、完整路径、文件名或空格分隔的关键词",
    )
    project: str = Field(
        default="",
        max_length=600,
        description="search 限定项目，用 projects 返回的完整项目键",
    )
    children: bool = False
    limit: int = Field(default=12, ge=1, le=40)
    offset: int = Field(default=0, ge=0, le=100000)


def latest():
    from workspace import Workspace

    current = Workspace().load()
    if current is not None:
        return current
    p = max(STORE.glob("*/catalog.sqlite"), default=None)
    if not p:
        raise ValueError("未保存档案")
    return load(p)


def stamp(t):
    return (
        datetime.fromtimestamp(t).astimezone().isoformat(timespec="seconds")
        if t
        else None
    )


def run(tool, args, cat, cache=None):
    query = Query.model_validate(args)
    q = query.q.strip().casefold()
    words = q.split()
    if not q and tool != "projects" and not (tool == "search" and query.project):
        raise ValueError("需要关键词")

    def page(rows, total=None):
        if total is None:
            total = len(rows)
            part = rows[query.offset : query.offset + query.limit]
        else:
            part = rows
        end = query.offset + len(part)
        return json.dumps(
            dict(
                scanned=stamp(cat.when),
                total=total,
                next=end if end < total else None,
                results=part,
            ),
            ensure_ascii=False,
        )

    def score(name, path, extra=""):
        name, path, extra = name.casefold(), path.casefold(), extra.casefold()
        if not q:
            return 5
        if q in (name, path):
            return 0
        if name.startswith(q):
            return 1
        if q in name:
            return 2
        if q in path:
            return 3
        if all(w in path + " " + extra for w in words):
            return 4
        return 99

    # A stdio session replaces its catalog object on every revision change.
    if cache is None:
        cache = {}
    if cache.get("catalog") is not cat:
        cache.clear()
        groups = cat.groups()
        cache.update(
            catalog=cat,
            groups=groups,
            parents=forest(groups, cat.parents),
            paths={
                e.path.casefold(): (k, e)
                for k, entries in groups.items()
                for e in entries
            },
        )
    groups, parents = cache["groups"], cache["parents"]
    if tool == "projects":
        summaries = atlas_summary.read(APP)
        rows = []
        for k, depth in ordered(parents):
            summary = summaries.get(atlas_summary.local_id(k), "")
            rank = score(title(k), k, summary)
            if rank < 99:
                rows.append(
                    (
                        rank,
                        dict(
                            project=k,
                            parent=parents[k],
                            depth=depth,
                            files=len(groups[k]),
                            summary=redact(summary),
                        ),
                    )
                )
        return page([r for _, r in sorted(rows, key=lambda row: row[0])])

    def resolve(key):
        exact = [k for k in groups if k.casefold() == key.casefold()]
        if exact:
            return exact[0]
        hits = [k for k in groups if title(k).casefold() == key.casefold()] or [
            k for k in groups if key.casefold() in k.casefold()
        ]
        if len(hits) != 1:
            raise ValueError("请用 projects 消除歧义")
        return hits[0]

    if tool == "overview":
        g = resolve(q)
        return (
            "扫描 "
            + stamp(cat.when)
            + "\n"
            + redact(overview(g, groups[g], cat))[:6500]
        )
    if tool == "search":
        keys = groups
        if query.project:
            k = resolve(query.project)
            keys = descendants(parents, k) if query.children else [k]
        rows = []
        for k in keys:
            for e in groups[k]:
                rank = score(e.path.rsplit(chr(92), 1)[-1], e.path, e.brief)
                if rank < 99:
                    rows.append((rank, -e.stamp, e.path, k, e))
        return page(
            [
                dict(
                    path=path,
                    project=k,
                    bytes=e.n,
                    modified=stamp(e.stamp / 1e9),
                    matched="摘要" if rank == 4 else "路径",
                )
                for rank, _, path, k, e in sorted(rows, key=lambda r: r[:3])[
                    query.offset : query.offset + query.limit
                ]
            ],
            total=len(rows),
        )
    if tool == "verify":
        from catalog import allowed

        hit = cache["paths"].get(q)
        if hit:
            k, e = hit
            if not allowed(e.p) or not e.p.is_file():
                return page([dict(path=e.path, status="缺失或不可访问")])
            st = e.p.stat()
            return page(
                [
                    dict(
                        path=e.path,
                        project=k,
                        status="存在",
                        bytes=st.st_size,
                        modified=stamp(st.st_mtime),
                        same_metadata=(st.st_size, st.st_mtime_ns) == (e.n, e.stamp),
                    )
                ]
            )
        return page([])
    if tool == "relations":
        paths = {e.path: k for k in groups for e in groups[k]}
        return page(
            [
                dict(source=a, target=b)
                for a, bs in cat.relations.items()
                if a in paths
                for b in bs
                if b in paths and q in (a + " " + b).casefold()
            ]
        )
    if tool == "search_devices":
        from organization import Organization

        db_path = APP / "devices.sqlite"
        rows = []
        if db_path.exists() and (APP / "devices.json").exists():
            with closing(
                sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)
            ) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                for d in Organization(APP).viewed_devices():
                    snap = db.execute(
                        "SELECT scanned,entries,reason FROM device_snapshots WHERE key=?",
                        (d.key,),
                    ).fetchone()
                    if not snap or not snap[1]:
                        continue
                    for n, size, _ in json.loads(snap[1]):
                        path = str(
                            (PureWindowsPath if d.os == "windows" else PurePosixPath)(
                                d.root
                            )
                            / n
                        )
                        if is_history_path(path) or any(
                            Path(path).is_relative_to(p) for p in cat.private_dirs()
                        ):
                            continue
                        rank = score(n.split("/")[-1], path, d.name + " " + d.family)
                        if rank < 99:
                            rows.append(
                                (
                                    rank,
                                    dict(
                                        device=d.name,
                                        path=path,
                                        bytes=size,
                                        cached=stamp(snap[0]),
                                        last_refresh_failed=bool(snap[2]),
                                    ),
                                )
                            )
        return page([r for _, r in sorted(rows, key=lambda row: row[0])])
    raise ValueError("未知工具")


def rpc(msg, cat, cache=None):
    if not isinstance(msg, dict) or "id" not in msg:
        return None
    res = {"jsonrpc": "2.0", "id": msg["id"]}
    m = msg.get("method")
    p = msg.get("params", {})
    if not isinstance(p, dict):
        return dict(res, error={"code": -32602, "message": "Invalid params"})
    if m == "initialize":
        versions = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
        v = p.get("protocolVersion")
        result = {
            "protocolVersion": v if v in versions else versions[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "atlas", "version": "0.9.0"},
        }
    elif m == "ping":
        result = {}
    elif m == "tools/list":
        result = {
            "tools": [
                {
                    "name": name,
                    "description": desc,
                    "inputSchema": Query.model_json_schema(),
                    "annotations": {"readOnlyHint": True},
                }
                for name, desc in [
                    (
                        "projects",
                        "定位本地项目及副本，按名称、路径、人工摘要检索，返回项目键和上级",
                    ),
                    (
                        "verify",
                        "q 为 search 返回的完整本机文件路径，仅检查已索引工作文件当前存在性、大小和修改时间，不读正文",
                    ),
                    ("relations", "按路径关键词查文件间的手动关联"),
                    ("search_devices", "搜索跨设备缓存，结果未实时验证，不连接服务器"),
                    ("overview", "按 q 查询唯一项目概览"),
                    (
                        "search",
                        "查找已索引工作文件，支持 project 限定、children 包含下级、offset 翻页。仅返回元数据",
                    ),
                ]
            ]
        }
    elif m == "tools/call":
        try:
            t = (
                run(p.get("name"), p.get("arguments", {}), cat, cache)
                if cat
                else "尚未保存档案，请保存后重新连接"
            )
            result = {"content": [{"type": "text", "text": t}]}
        except (ValueError, OSError, sqlite3.Error):
            result = {
                "isError": True,
                "content": [{"type": "text", "text": "请检查工具名和关键词 q"}],
            }
    else:
        return dict(res, error={"code": -32601, "message": "Method not found"})
    return dict(res, result=result)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if sys.argv[1:2] == ["mcp"]:
        cache = {}
        c = revision = None
        for line in sys.stdin.buffer:
            try:
                msg = json.loads(line)
                if msg.get("method") == "tools/call":
                    try:
                        from workspace import Workspace

                        ws = Workspace()
                        with closing(ws.connect("ro")) as db:
                            version = db.execute(
                                "SELECT version FROM state WHERE id=1"
                            ).fetchone()[0]
                        if revision != version:
                            c = ws.load()
                            revision = ws.version
                    except Exception:
                        c = (
                            load(max(STORE.glob("*/catalog.sqlite")))
                            if not (STORE / "current.sqlite").exists()
                            and list(STORE.glob("*/catalog.sqlite"))
                            else None
                        )
                        revision = None
                r = rpc(msg, c, cache)
            except Exception:
                r = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            if r:
                print(json.dumps(r, ensure_ascii=False), flush=True)
    else:
        try:
            print(run(sys.argv[1], {"q": " ".join(sys.argv[2:])}, latest()))
        except Exception:
            print(
                "先在 Project Atlas 保存档案，再用 atlas-query.cmd projects | overview 关键词 | search 关键词"
            )
            sys.exit(1)
