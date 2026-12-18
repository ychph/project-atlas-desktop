"""Project summaries are independent of the file index and hierarchy."""

import argparse
import sqlite3
import sys
import unicodedata
from contextlib import closing
from pathlib import Path

from archive import title
from hierarchy import forest, ordered
from organization import Organization, canonical, digest, read_json_file
from workspace import Workspace

ROOT = Path(__file__).resolve().parent
DB = "project-summaries.sqlite"


def local_id(key):
    return "local:" + digest(str(Path(key)).casefold())


def caption(name, summary):
    return f"{name} | {summary}" if summary else name


def values(db):
    return dict(
        db.execute(
            "SELECT id,summary FROM revisions WHERE seq IN "
            "(SELECT max(seq) FROM revisions GROUP BY id)"
        )
    )


def read(base):
    path = Path(base) / DB
    if not path.exists():
        return {}
    with closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)
    ) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return values(db)


def inventory(base=ROOT, saved=None):
    if saved is None:
        saved = read(base)
    rows = []
    cat = Workspace().load()
    if cat is not None:
        groups = cat.groups()
        parents = forest(groups, cat.parents)
        for key, depth in ordered(parents):
            rows.append(
                dict(
                    id=local_id(key),
                    scope="local",
                    name=title(key),
                    path=key,
                    parent=parents[key],
                    depth=depth,
                    count=len(groups[key]),
                )
            )
    for scope in Organization(base).state()["scopes"]:
        rows.append(
            dict(
                id="device:" + scope["scope_id"],
                scope="device",
                device=scope["device"],
                family=scope["family"],
                name=scope["name"],
                path=scope["path"],
                count=scope["indexed_count"],
            )
        )
    if len(set(row["id"] for row in rows)) != len(rows):
        raise ValueError("项目标识冲突，请检查项目路径")
    for row in rows:
        row["summary"] = saved.get(row["id"], "")
    return {"revision": digest(rows), "projects": rows}


def validate(data, current):
    if not isinstance(data, dict) or set(data) != {"revision", "projects"}:
        raise ValueError("仅接受 revision 与 projects")
    if data["revision"] != current["revision"]:
        raise ValueError("项目清单或摘要已更新，请重新读取 list")
    rows = data["projects"]
    if not isinstance(rows, list) or not rows:
        raise ValueError("projects 应为非空列表")
    known = {row["id"]: row["summary"] for row in current["projects"]}
    seen, changes = set(), []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "summary"}:
            raise ValueError("条目仅接受 id 与 summary")
        key, text = row["id"], row["summary"]
        if not isinstance(key, str) or key not in known or key in seen:
            raise ValueError("项目 ID 未知或重复")
        seen.add(key)
        if (
            not isinstance(text, str)
            or not text.strip()
            or len(text) > 80
            or any(
                c in "|<>"
                or unicodedata.category(c)[0] == "C"
                or unicodedata.category(c) in {"Zl", "Zp"}
                for c in text
            )
        ):
            raise ValueError("摘要应为 1–80 个字的单行纯文本，不含 |、尖括号或控制字符")
        if text.strip() != known[key]:
            changes.append((key, text.strip()))
    return changes


def update(data, apply=False, base=ROOT):
    changes = validate(data, inventory(base))
    if apply and changes:
        with closing(sqlite3.connect(Path(base) / DB, timeout=3)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS revisions(
                        seq INTEGER PRIMARY KEY, id TEXT NOT NULL, summary TEXT NOT NULL,
                        created TEXT DEFAULT CURRENT_TIMESTAMP)""")
            changes = validate(data, inventory(base, values(db)))
            db.executemany("INSERT INTO revisions(id,summary) VALUES (?,?)", changes)
    return dict(applied=apply, changed=len(changes), ids=[key for key, _ in changes])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出本机项目、子项目、设备范围及当前摘要")
    imp = sub.add_parser("import", help="校验摘要更新，默认只预演")
    imp.add_argument("file")
    imp.add_argument("--apply", action="store_true", help="只写入独立摘要记录")
    args = parser.parse_args()
    try:
        if args.command == "list":
            result = inventory()
        else:
            result = update(read_json_file(args.file, 2 * 1024**2), args.apply)
        print(canonical(result))
        return 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(canonical({"error": str(exc)[:220]}))
        return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
