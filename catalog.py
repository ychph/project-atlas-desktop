"""Read-only local evidence gathering. No task here writes to the scanned tree."""

import codecs
import shared_env
import hashlib
import json
import os
import re
import stat
import time
import zipfile
from collections import defaultdict
from pathlib import Path
from recycle_paths import reserved as recycle_reserved
from xml.etree import ElementTree

import zstandard
from pydantic import BaseModel, Field

APP = Path(__file__).resolve().parent
HOME = Path.home()
SOURCES = {
    "Codex": [
        HOME / ".codex" / n
        for n in (
            "sessions",
            "archived_sessions",
            "generated_images",
            "worktrees",
            "visualizations",
        )
    ],
    "DeepSeek Harness": [HOME / ".dsh" / n for n in ("sessions", "attachments")],
    "Antigravity": [
        HOME / ".gemini/antigravity" / n for n in ("brain", "scratch", "conversations")
    ],
}
SPECIAL_TYPES = {
    "工具产物": "artifacts",
    "工具工作区": "worktrees",
    "会话记录": "sessions",
}

SKIP = set(
    [
        "node_modules",
        ".git",
        ".svn",
        "__pycache__",
        ".venv",
        "venv",
        ".env",
        "env",
        ".idea",
        ".vscode",
        "site-packages",
        ".cache",
        "caches",
        "cache",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".next",
        ".gradle",
        ".ssh",
        ".aws",
        ".gnupg",
        ".azure",
        ".kube",
        ".config",
        ".data",
        "appdata",
        "windows",
        "programdata",
        "$recycle.bin",
        "system32",
        "system",
        "volume",
        "information",
    ]
)
BLOCK = re.compile(
    r"(^\.|credential|cookie|password|secret|access.token|api.key|^auth[._-]|^id_(rsa|ed25519)|\.env($|\.)|\.(pem|pfx|key|p12|kdbx|jks)$)",
    re.IGNORECASE,
)
TEXT = set(
    [
        "md",
        "mdx",
        "rst",
        "txt",
        "tex",
        "bib",
        "py",
        "js",
        "ts",
        "tsx",
        "jsx",
        "cpp",
        "h",
        "rs",
        "java",
        "c",
        "cs",
        "toml",
        "yaml",
        "yml",
        "html",
        "css",
        "csv",
        "json",
        "ipynb",
        "log",
        "sql",
    ]
)
DOC = set(["md", "mdx", "rst", "txt", "tex", "pdf", "docx", "pptx"])


def redact(s):
    s = re.sub(
        r"(?im)^.*(?:api[_ -]?key|authorization:|password|secret|bearer |token\s*[:=]|密钥|秘钥|-----BEGIN ).*$",
        "[已隐藏]",
        s,
    )
    return re.sub(
        r"(?i)(?:sk-[A-Za-z0-9_-]{12,}|[a-f0-9]{32}\.[a-zA-Z0-9]{10,}|[a-zA-Z0-9_.-]{65,})",
        "[已隐藏]",
        s,
    ).replace("\x00", "")


def size(n):
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or u == "TB":
            return f"{n:.0f} B" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def safe(p: Path):
    if (
        ".." in p.parts
        or not p.is_absolute()
        or str(p).startswith("\\\\")
        or ":" in str(p)[2:]
    ):
        return False
    try:
        for a in (p, *p.parents):
            s = a.lstat()
            if getattr(s, "st_file_attributes", 0) & (
                stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE
            ):
                return False
        return True
    except OSError:
        return False


def allowed(p: Path):
    if recycle_reserved(p) or not safe(p) or p == APP or APP in p.parents:
        return False
    for paths in SOURCES.values():
        for root in paths:
            if p == root or root in p.parents:
                return not any(
                    v.lower() in SKIP
                    or (
                        BLOCK.search(v)
                        and v not in (".system_generated", ".user_uploaded")
                    )
                    for v in p.relative_to(root).parts
                )
    return not any(BLOCK.search(v) or v.lower() in SKIP for v in p.parts[1:])


class Entry(BaseModel):
    path: str
    n: int
    stamp: int
    kind: str
    group: str
    brief: str = ""
    cwd: str = ""
    pending_review: bool = False
    change: str = ""
    inferred: str = ""

    @property
    def p(self):
        return Path(self.path)

    @property
    def ext(self):
        return self.p.suffix[1:].lower()


def is_history_path(path: str):
    normalized = path.replace("/", "\\").lower()
    return any(
        marker in normalized
        for marker in (
            "\\.codex\\sessions\\",
            "\\.codex\\archived_sessions\\",
            "\\.dsh\\sessions\\",
            "\\.gemini\\antigravity\\conversations\\",
        )
    ) or (
        "\\.gemini\\antigravity\\brain\\" in normalized
        and "\\.system_generated\\" in normalized
        and normalized.endswith((".json", ".jsonl", ".log", ".txt"))
    )


def is_history(e):
    return e.kind == "会话" or is_history_path(e.path)


class Budget(BaseModel):
    rounds: int = Field(default=5, ge=2, le=24)
    files: int = Field(default=12, ge=1, le=40)
    batch: int = Field(default=4, ge=1, le=12)
    chars: int = Field(default=1200, ge=200, le=4000)


class Catalog(BaseModel):
    folders: list[str] = Field(default_factory=list)
    parents: dict[str, str] = Field(default_factory=dict)
    budgets: dict[str, Budget] = Field(default_factory=dict)
    roots: list[str]
    agents: list[str]
    tool_paths: list[str] | None = None
    special_dirs: dict[str, str] = Field(default_factory=dict)

    environments: dict[str, dict] = Field(default_factory=dict)
    environment_suggestions: dict[str, str] = Field(default_factory=dict)
    environment_exceptions: list[str] = Field(default_factory=list)

    def environment_paths(self):
        return tuple(Path(k) for k in self.environments)

    def private_dirs(self):
        return [Path(k) for k, v in self.special_dirs.items() if v == "会话记录"]

    def selected_tools(self):
        return [
            p
            for k in self.agents
            for p in SOURCES.get(k, ())
            if self.tool_paths is None or str(p) in self.tool_paths
        ] + [
            Path(k)
            for k in self.special_dirs
            if self.tool_paths is None or k in self.tool_paths
        ]

    items: list[Entry] = Field(default_factory=list)
    issues: list[str] = Field(default_factory=list)
    changes: list[str] = Field(default_factory=list)
    skipped: int = 0
    when: int = Field(default_factory=lambda: int(time.time()))
    notes: dict[str, str] = Field(default_factory=dict)
    reports: dict[str, str] = Field(default_factory=dict)
    relations: dict[str, list[str]] = Field(default_factory=dict)
    links: dict[str, str] = Field(default_factory=dict)

    def project_files(self):
        excluded = self.environment_paths()
        if not excluded:
            return [e for e in self.items if not is_history(e)]
        prefixes = tuple(str(p).casefold() + os.sep for p in excluded)
        return [
            e
            for e in self.items
            if not is_history(e)
            and not os.path.normpath(e.path).casefold().startswith(prefixes)
        ]

    def evidence_for(self, scope):
        rules, cache = self.directory_rules(), {}
        return [
            e
            for e in self.items
            if e.kind == "会话"
            and self.owner(e, self.boundary(e, rules, cache)) in scope
        ]

    def directory_rules(self):
        return {Path(k): k for k in self.parents if Path(k).is_absolute()}

    def boundary(self, e, rules, cache):
        if not rules:
            return ""
        folder = Path(e.cwd.removeprefix("\\\\?\\")) if e.cwd else e.p.parent
        if folder not in cache:
            cache[folder] = next(
                (rules[d] for d in (folder, *folder.parents) if d in rules), ""
            )
        return cache[folder]

    def owner(self, e, boundary=None):
        if e.path in self.links:
            return self.links[e.path]
        if boundary is None:
            boundary = self.boundary(e, self.directory_rules(), {})
        if not boundary:
            return e.inferred or e.group
        # Keep nested projects, but never let a sibling vote escape a manual boundary.
        natural = Path(e.group)
        if natural == Path(boundary):
            return boundary
        return e.group if natural.is_relative_to(boundary) else boundary

    def groups(self):
        g = defaultdict(list)
        for name in self.folders:
            g[name] = []
        rules, cache = self.directory_rules(), {}
        for e in self.project_files():
            boundary = self.boundary(e, rules, cache)
            if boundary and boundary not in g:
                g.setdefault(boundary, [])
                for ancestor in Path(boundary).parents:
                    if ancestor in rules:
                        g.setdefault(rules[ancestor], [])
            g[self.owner(e, boundary)].append(e)
        hidden = self.environment_paths()
        return {
            k: v
            for k, v in g.items()
            if not any(Path(k).is_relative_to(d) for d in hidden)
        }


def check(e):
    if not allowed(e.p):
        raise ValueError("越界或文件不可用")
    s = e.p.stat()
    if (s.st_mtime_ns, s.st_size) != (e.stamp, e.n):
        raise ValueError("文件已变化，请重新扫描")


def lines(p, limit):
    with p.open("rb") as f:
        stream = (
            zstandard.ZstdDecompressor(max_window_size=128 * 1024**2).stream_reader(f)
            if p.suffix in (".zst", ".zstd")
            else f
        )
        buf = stream.read(limit)
    for line in buf.splitlines()[:3000]:
        if len(line) > 262144:
            continue
        try:
            row = json.loads(line)
            if isinstance(row, dict):
                yield row
        except (ValueError, RecursionError):
            continue


def user_text(row):
    d = row.get("payload") or row.get("data") or {}
    if not isinstance(d, dict):
        return ""
    if row.get("type") == "event_msg" and d.get("type") == "user_message":
        return str(d.get("message", ""))
    if row.get("type") == "response_item" and d.get("role") == "user":
        parts = [
            i.get("text", "").strip()
            for i in d.get("content", [])
            if isinstance(i, dict)
        ]
        return " ".join(
            t
            for t in parts
            if t
            and not t.startswith(
                ("<", "# AGENTS.md", "# Files mentioned", "# Context from my IDE")
            )
        )
    if row.get("type") == "user/message":
        c = d.get("content", "")
        return (
            " ".join(str(i.get("text", "")) for i in c if isinstance(i, dict))
            if isinstance(c, list)
            else str(c)
        )
    return ""


def session(e, deep=False):
    result = []
    for i, row in enumerate(lines(e.p, 4194304 if deep else 196608)):
        d = row.get("payload", row)
        if not i and isinstance(d, dict):
            e.cwd = str(d.get("cwd", ""))[:600]
        if row.get("type") == "session/title" and not deep:
            return redact(str(row.get("data", {}).get("title", "")))[:120]
        t = user_text(row)
        if t and redact(t)[:500] not in result:
            result.append(redact(t)[: 500 if deep else 120])
            if not deep or len(result) >= 6:
                break
    return "\n".join(result)


def read(e, limit=3200):
    check(e)
    if e.kind == "会话":
        return session(e.model_copy(), True)[:limit]
    if e.ext in TEXT:
        with e.p.open("rb") as f:
            b = f.read(min(131072, limit * 4))
        if b"\x00" in b:
            return ""
        try:
            s = codecs.getincrementaldecoder("utf-8-sig")().decode(b, final=False)
        except UnicodeError:
            s = b.decode("gb18030", "replace")
    elif e.ext == "pdf" and e.n <= 20 * 1024**2:
        from pypdf import PdfReader

        with e.p.open("rb") as f:
            r = PdfReader(f)
            s = "\n".join(
                (r.pages[i].extract_text() or "")[:limit]
                for i in range(min(2, len(r.pages)))
            )
    elif e.ext in ("docx", "pptx") and e.n < 24 * 1024**2:
        with zipfile.ZipFile(e.path) as z:
            names = (
                ["word/document.xml"]
                if e.ext == "docx"
                else sorted(
                    n for n in z.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)
                )[:4]
            )
            parts = []
            for n in names:
                if z.getinfo(n).file_size > 3000000:
                    continue
                b = z.read(n)
                if b"<!DOCTYPE" not in b:
                    parts.extend(
                        el.text or ""
                        for el in ElementTree.fromstring(b).iter()
                        if el.tag.endswith("}t")
                    )
            s = " ".join(parts)
    else:
        return ""
    return redact(s[:limit])


def scan(roots, agents, progress, old=None, tool_paths=None, special_dirs=None):
    if special_dirs is None and old:
        special_dirs = old.special_dirs
        if tool_paths is None:
            tool_paths = old.tool_paths
    cat = Catalog(
        roots=roots,
        agents=agents,
        tool_paths=tool_paths,
        special_dirs=special_dirs or {},
    )
    custom = {Path(k): v for k, v in cat.special_dirs.items()}
    reserved = {p for paths in SOURCES.values() for p in paths}
    if any(
        v not in SPECIAL_TYPES or p in reserved or not p.is_absolute()
        for p, v in custom.items()
    ):
        raise ValueError("特殊目录类型或路径无效")
    if any(r == p or p in r.parents for r in map(Path, roots) for p in custom):
        raise ValueError("普通目录不能重复覆盖特殊目录，请移除重复项")
    if any(p != q and q in p.parents for p in custom for q in custom):
        raise ValueError("特殊目录不能相互嵌套")
    selected = set(cat.selected_tools())
    prior = {e.path: e for e in old.items} if old else {}
    if old:
        cat.parents = old.parents.copy()
        cat.relations = old.relations.copy()
        cat.notes = old.notes.copy()
        cat.links = old.links.copy()
        cat.budgets = old.budgets.copy()
        cat.folders = old.folders.copy()
        cat.reports = old.reports.copy()
        from copy import deepcopy

        cat.environments = deepcopy(old.environments)
        cat.environment_suggestions = dict(old.environment_suggestions)
        cat.environment_exceptions = list(old.environment_exceptions)
        for data in cat.environments.values():
            data["refs"] = []
    manual = tuple(
        Path(k) for k, v in cat.environments.items() if v["source"] != "自动识别"
    )
    cat.environments = {
        k: v for k, v in cat.environments.items() if v["source"] != "自动识别"
    }
    # Only learn from explicit assignments, never from our own guesses.
    votes = defaultdict(set)
    for path, dest in cat.links.items():
        if path in prior:
            votes[prior[path].p.parent].add(dest)
    seen = set()

    def visit(base, agent="", mode=""):
        if any(base.is_relative_to(q) for q in manual):
            cat.skipped += 1
            return
        if base.name.casefold() in shared_env.NAMES:
            shared_env.probe(cat, base)
            cat.skipped += 1
            return
        if len(base.parts) < 2 or not allowed(base) or not base.is_dir():
            cat.issues.append("不可用或已排除 · " + str(base))
            return
        stack = [(base, base)]
        while stack:
            d, group = stack.pop()
            if any(d.is_relative_to(q) for q in manual):
                cat.skipped += 1
                continue
            if d in seen:
                continue
            seen.add(d)
            try:
                with os.scandir(d) as it:
                    entries = list(it)
            except OSError:
                cat.issues.append("无法列举 · " + str(d))
                continue
            names = {x.name.lower() for x in entries}
            if (
                not agent
                and names.intersection({"pyvenv.cfg", "conda-meta"})
                and str(d) not in cat.environment_exceptions
            ):
                kind = shared_env.detected(d)
                if kind:
                    shared_env.record(cat, d, kind)
                    cat.skipped += 1
                    continue
            if (
                not agent
                and (d == base or d.parent == base or ".git" in names)
                and names.intersection(
                    {".git", "pyproject.toml", "cargo.toml", "package.json", "go.mod"}
                )
            ):
                group = d
            for x in entries:
                if len(cat.items) >= 100000:
                    raise ValueError("达到 10 万项上限，请缩小扫描范围")
                if len(cat.items) % 250 == 0:
                    progress(f"读取目录 · {len(cat.items):,} 个文件")
                p = Path(x.path)
                if not agent and x.name.casefold() in shared_env.NAMES:
                    shared_env.probe(cat, p)
                if (
                    (
                        BLOCK.search(x.name)
                        and not (
                            mode == "brain"
                            and x.name in (".system_generated", ".user_uploaded")
                        )
                    )
                    or x.name.lower() in SKIP
                    or p == APP
                    or p in custom
                    or recycle_reserved(p)
                ):
                    cat.skipped += 1
                    continue
                try:
                    s = x.stat(follow_symlinks=False)
                    if s.st_file_attributes & (
                        stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE
                    ):
                        cat.skipped += 1
                        continue
                    if x.is_dir(follow_symlinks=False):
                        split = d == base and mode in ("scratch", "worktrees")
                        stack.append((p, p if split else group))
                        continue
                    if not x.is_file(follow_symlinks=False):
                        continue
                    is_session = mode in (
                        "sessions",
                        "archived_sessions",
                    ) and p.suffix in (".zst", ".zstd", ".jsonl")
                    if base in custom and mode == "sessions" and not is_session:
                        cat.skipped += 1
                        continue
                    if not is_session and is_history_path(str(p)):
                        cat.skipped += 1
                        continue
                    ext = p.suffix[1:].lower()
                    kind = (
                        "会话"
                        if is_session
                        else "文档"
                        if ext in DOC
                        else "代码与数据"
                        if ext in TEXT
                        else "其他"
                    )
                    g = (
                        f"{agent} · {mode}"
                        if agent and mode not in ("scratch", "worktrees")
                        else str(group)
                    )
                    e = Entry(
                        path=str(p),
                        n=s.st_size,
                        stamp=s.st_mtime_ns,
                        group=g,
                        kind=kind,
                    )
                    prev = prior.get(e.path)
                    if prev and prev.kind != kind:
                        prev = None
                    if prev:
                        e.change = prev.change
                        e.pending_review = prev.pending_review
                        if not is_session and (prev.stamp, prev.n) != (e.stamp, e.n):
                            e.pending_review = True
                            e.change = "修改"
                        e.inferred = prev.inferred
                    elif old and not is_session:
                        e.change = "新增"
                        e.pending_review = True
                        choices = votes.get(p.parent, set())
                        if len(choices) == 1:
                            e.inferred = next(iter(choices))
                    if prev and (prev.stamp, prev.n) == (e.stamp, e.n):
                        e.brief, e.cwd = prev.brief, prev.cwd
                    elif is_session or ext in ("md", "rst", "tex", "mdx"):
                        try:
                            if is_session:
                                e.brief = session(e)
                                if not e.cwd:
                                    cat.issues.append("未提取工作目录 · " + str(p))
                            else:
                                e.brief = " ".join(read(e, 600).split())[:220]
                        except Exception:
                            cat.issues.append("概览不可读 · " + str(p))
                    cat.items.append(e)
                except OSError:
                    cat.issues.append("无法访问 · " + str(p))

    for root in sorted(set(map(Path, roots)), key=lambda p: -len(p.parts)):
        visit(root)
    for base, role in custom.items():
        if base in selected:
            visit(base, str(base) if role == "会话记录" else "", SPECIAL_TYPES[role])
    for agent in agents:
        for base in SOURCES[agent]:
            if base in selected and base.exists():
                visit(base, agent, base.name)
    shared_env.application_reference(cat)
    for key in cat.environments:
        cat.environment_suggestions.pop(key, None)
    groups = sorted(
        {Path(e.group) for e in cat.items if Path(e.group).is_absolute()},
        key=lambda p: -len(p.parts),
    )
    for e in cat.items:
        if e.cwd:
            p = Path(e.cwd.removeprefix("\\\\?\\"))
            e.group = next(
                (str(g) for g in groups if p == g or g in p.parents),
                "待归类 · " + e.group.split(" · ")[0],
            )
    excluded_envs = cat.environment_paths()

    def environment_entry(path):
        return any(Path(path).is_relative_to(q) for q in excluded_envs)

    if old and (
        any(
            x.startswith(("不可用或已排除", "无法列举", "无法访问")) for x in cat.issues
        )
        or any(
            base.exists() is False and any(e.p.is_relative_to(base) for e in old.items)
            for base in selected
        )
    ):
        raise ValueError("部分来源不可访问，已保留上次索引，请检查目录后重试")
    if (
        old
        and set(old.roots) == set(roots)
        and set(old.agents) == set(agents)
        and old.special_dirs == cat.special_dirs
        and set(old.selected_tools()) == selected
    ):
        current = {e.path: e for e in cat.project_files()}
        hidden = cat.environment_paths()
        prior = {
            e.path: e
            for e in old.project_files()
            if not any(e.p.is_relative_to(q) for q in hidden)
        }
        changed = {
            key
            for key in prior.keys() & current.keys()
            if (prior[key].n, prior[key].stamp) != (current[key].n, current[key].stamp)
        }
        for name, paths in [
            ("新增", current.keys() - prior.keys()),
            ("大小或修改时间变化", changed),
            ("本次未列出（含无法访问）", prior.keys() - current.keys()),
        ]:
            cat.changes.append(f"{name} · {len(paths)} 项，最多列 80 项")
            cat.changes.extend(sorted(paths)[:80])
    elif old:
        cat.changes.append("扫描范围已变，不比较增减。")
        current_paths = {e.path for e in cat.items}
        cat.links = {
            k: v
            for k, v in cat.links.items()
            if k in current_paths or environment_entry(k)
        }
        current_groups = cat.groups()
        cat.notes = {
            k: v
            for k, v in cat.notes.items()
            if k in current_groups or environment_entry(k)
        }
    if old:
        active_paths = {e.path for e in cat.items}
        cat.links = {
            k: v
            for k, v in cat.links.items()
            if k in active_paths or environment_entry(k)
        }
    cat.changes.insert(
        0,
        f"变更待复核 · {sum(e.pending_review for e in cat.project_files())} 项（首次扫描仅建立基线）",
    )
    return cat


def search_text(items, q, progress):
    q = q.strip().casefold()
    if not q:
        raise ValueError("先输入要查找的正文关键词")
    used = 0
    count = 0
    failed = 0
    hits = []
    for e in items:
        if e.ext not in TEXT or e.kind == "会话":
            continue
        if used >= 96 * 1024**2 or len(hits) >= 150:
            break
        progress(f"查找正文 · {count} 份")
        try:
            t = read(e, 32768)
        except Exception:
            failed += 1
            continue
        count += 1
        used += min(e.n, 131072)
        i = t.casefold().find(q)
        if i >= 0:
            hits.append(e.path + "\n" + " ".join(t[max(0, i - 40) : i + 110].split()))
    return (
        f"抽查 {count} 个文本文件，命中 {len(hits)}，不可读 {failed}。每份前 32K 字符，总读取预算 96 MB，最多显示 150 项。排除 PDF、Office 和会话。\n\n"
        + "\n\n".join(hits)
    )


def health(items, progress):
    bysize = defaultdict(list)
    byname = defaultdict(list)
    for e in items:
        if is_history(e):
            continue
        if e.n:
            bysize[e.n].append(e)
        byname[e.p.name.lower()].append(e)
    used = 0
    skipped = 0
    groups = defaultdict(list)
    seen = set()
    for n, coll in sorted(bysize.items(), reverse=True):
        if len(coll) < 2:
            continue
        progress("核对重复候选 · " + size(used))
        for e in coll:
            if used + n > 512 * 1024**2 or n > 64 * 1024**2:
                skipped += 1
                continue
            try:
                check(e)
                s = e.p.stat()
                fid = (s.st_dev, s.st_ino)
                if fid in seen:
                    skipped += 1
                    continue
                seen.add(fid)
                h = hashlib.sha256()
                with e.p.open("rb") as f:
                    while b := f.read(1024 * 1024):
                        used += len(b)
                        h.update(b)
                        if len(b) == 1024 * 1024:
                            progress("计算 SHA-256 · " + size(used))
                check(e)
                groups[h.hexdigest()].append(e.path)
            except (OSError, ValueError):
                skipped += 1
    dup = [v for v in groups.values() if len(v) > 1]
    versions = [v for v in byname.values() if len({e.n for e in v}) > 1]
    out = [
        f"同大小且 SHA-256 相同 · {len(dup)} 组    /    同名不同大小 · {len(versions)} 组",
        f"读取 {size(used)}，跳过 {skipped} 个候选（预算、硬链接或不可读）。空文件忽略。仅列前 50 组，每组前 8 项。",
        "相同内容可能承担备份或依赖作用。不同大小也不能推断新旧。",
    ]
    for title, rows in [("相同内容", dup), ("同名差异", versions)]:
        for row in rows[:50]:
            out.append(
                "\n"
                + title
                + "\n"
                + "\n".join(str(x if isinstance(x, str) else x.path) for x in row[:8])
            )
    return "\n".join(out)
