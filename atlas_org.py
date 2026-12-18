"""Machine-readable read/preview CLI. Never applies or undoes plans."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from organization import Organization, PlanConflict, canonical, read_json_file

ROOT = Path(__file__).resolve().parent


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="跨设备组织状态及锁定状态")
    sub.add_parser("local", help="本机项目树只读摘要，不返回摘录")
    q = sub.add_parser("search", help="搜索已缓存路径，不执行扫描")
    q.add_argument("query")
    q.add_argument("--scope")
    q.add_argument("--offset", type=int, default=0)
    q.add_argument("--limit", type=int, default=100)
    r = sub.add_parser("preview", help="校验提案；不写任何项目或组织数据")
    r.add_argument("proposal", help="JSON 文件，或 - 表示标准输入")
    return p


def main(argv=None, root=None):
    args = parser().parse_args(argv)
    org = Organization(ROOT if root is None else root)
    try:
        if args.cmd == "list":
            output = org.state()
        elif args.cmd == "search":
            output = org.candidates(args.query, args.scope, args.offset, args.limit)
        elif args.cmd == "local":
            from atlas_cli import latest
            from hierarchy import forest, ordered

            cat = latest()
            groups = cat.groups()
            parents = forest(groups, cat.parents)
            output = {
                "readonly": True,
                "persistence": "local_catalog",
                "projects": [
                    {
                        "project": g,
                        "parent": parents[g],
                        "depth": depth,
                        "count": len(groups[g]),
                        "pinned": g in cat.parents,
                    }
                    for g, depth in ordered(parents)
                ][:300],
                "truncated": len(groups) > 300,
            }
        else:
            if args.proposal == "-":
                data = sys.stdin.buffer.read(65537)
                if len(data) > 65536:
                    raise PlanConflict("JSON 超过输入上限")

                def reject_duplicates(pairs):
                    d = {}
                    for k, v in pairs:
                        if k in d:
                            raise PlanConflict("JSON 含重复字段")
                        d[k] = v
                    return d

                proposal = json.loads(
                    data.decode("utf-8-sig"), object_pairs_hook=reject_duplicates
                )
            else:
                proposal = read_json_file(args.proposal)
            output = org.preview(proposal)
        print(canonical(output))
    except (PlanConflict, ValueError, OSError, sqlite3.Error) as exc:
        print(canonical({"error": str(exc)[:220], "kind": "rejected"}))
        return 2
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
