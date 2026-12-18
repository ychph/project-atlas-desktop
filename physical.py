"""Opt-in, Windows-only physical UI moves. No permanent removal, remote I/O, or file contents."""

import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path, PureWindowsPath

RECOVERY = ".atlas-recovery"
LIBRARIES = {".dll", ".so", ".dylib", ".pyd", ".sys", ".exe"}
PROTECTED = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "site-packages",
    "dist-packages",
    "conda-meta",
    RECOVERY,
}
HELD = ("intent", "conflict")
BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
COARSE = "文件或目录存在变更、冲突或权限不足；请核对两端。"


class MoveHold(ValueError):
    pass


def safe_stat(p):
    try:
        info = Path(p).lstat()
    except OSError as exc:
        raise MoveHold("无法读取选定路径") from exc
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & (
        0x400 | 0x1000 | 0x40000 | 0x400000
    ):
        raise MoveHold("不处理符号链接、重解析点或缺少本地内容的文件")
    return info


def fingerprint(p):
    info = safe_stat(p)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise MoveHold("只处理能验证身份、且只有一个硬链接的普通文件")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def exists(p):
    try:
        Path(p).lstat()
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise MoveHold("无法判定路径是否已占用") from exc


def components(text, internal=False):
    if not isinstance(text, str) or not text or len(text) > 700:
        raise MoveHold("路径须为工作区内相对路径")
    raw = text.replace("\\", "/").split("/")
    if any(
        not c
        or c in {".", ".."}
        or c.endswith((" ", "."))
        or BAD.search(c)
        or PureWindowsPath(c).is_reserved()
        for c in raw
    ):
        raise MoveHold("路径不能越界或使用 Windows 保留名称")
    if PureWindowsPath(raw[-1]).suffix.casefold() in LIBRARIES:
        raise MoveHold("试行不搬动可执行文件、动态库或驱动")
    if any(c.casefold() in PROTECTED for c in raw) and not (
        internal
        and len(raw) == 2
        and raw[0] == RECOVERY
        and re.fullmatch(r"[a-f0-9]{32}\.[A-Za-z0-9]{1,8}|[a-f0-9]{32}", raw[1])
    ):
        raise MoveHold("受保护的目录不可用作普通整理目标")
    return raw


def canonical(text):
    return "/".join(components(text))


def safe_root(p):
    p = Path(p).absolute()
    if p.parent == p or str(p).startswith("\\\\") or os.name != "nt":
        raise MoveHold("第一版仅支持 Windows 本机盘、非盘根目录")
    for position in reversed((p, *p.parents)):
        if not stat.S_ISDIR(safe_stat(position).st_mode):
            raise MoveHold("工作区不能是链接或普通文件")
    if p.resolve(strict=True) != p:
        raise MoveHold("工作区必须是实际目录")
    return p


def target(root, text, internal=False):
    parts = components(text, internal)
    parent = root
    volume = safe_stat(root).st_dev
    for part in parts[:-1]:
        parent = parent / part
        s = safe_stat(parent)
        if not stat.S_ISDIR(s.st_mode) or s.st_dev != volume:
            raise MoveHold("目标父目录必须已存在并位于同一卷")
    return parent / parts[-1]


def label(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > 80
        or any(ord(x) < 32 for x in value)
    ):
        raise MoveHold("项目与批次名称须为 1–80 个可显示字符")
    return value.strip()


class MoveStore:
    def __init__(self, path):
        self.path = Path(path).absolute()

    @contextmanager
    def _tx(self, write=False):
        db = sqlite3.connect(
            self.path.as_uri() + ("?mode=rwc" if write else "?mode=ro"),
            uri=True,
            timeout=3,
        )
        with closing(db):
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                if write:
                    for sql in (
                        """CREATE TABLE IF NOT EXISTS workspaces(
                           scope TEXT PRIMARY KEY, drive TEXT NOT NULL, root_inode TEXT NOT NULL,
                           created REAL NOT NULL, checkpoint INTEGER NOT NULL DEFAULT 0)""",
                        """CREATE TABLE IF NOT EXISTS actions(
                           id INTEGER PRIMARY KEY, scope TEXT NOT NULL, project TEXT NOT NULL, batch TEXT NOT NULL,
                           source TEXT NOT NULL, destination TEXT NOT NULL, file_id TEXT NOT NULL, evidence TEXT NOT NULL,
                           kind TEXT NOT NULL, parent INTEGER, relates INTEGER, status TEXT NOT NULL,
                           created REAL NOT NULL, note TEXT NOT NULL DEFAULT '')""",
                        """CREATE TABLE IF NOT EXISTS bases(
                           scope TEXT NOT NULL, file_id TEXT NOT NULL, initial_path TEXT NOT NULL,
                           accepted_path TEXT NOT NULL, checkpoint INTEGER NOT NULL, PRIMARY KEY(scope,file_id))""",
                        """CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, action INTEGER NOT NULL, status TEXT NOT NULL,
                           timestamp REAL NOT NULL, note TEXT NOT NULL)""",
                        """CREATE TABLE IF NOT EXISTS drafts(action INTEGER PRIMARY KEY, proposed TEXT NOT NULL)""",
                        "CREATE INDEX IF NOT EXISTS action_scope ON actions(scope,id)",
                    ):
                        db.execute(sql)
                yield db

    def enable(self, scope):
        root = safe_root(scope)
        s = safe_stat(root)
        if not s.st_ino:
            raise MoveHold("无法验证工作区身份")
        with self._tx(True) as db:
            seen = db.execute(
                "SELECT scope,drive,root_inode FROM workspaces"
            ).fetchall()
            for known in seen:
                prior = Path(known["scope"])
                if (known["drive"], known["root_inode"]) == (
                    str(s.st_dev),
                    str(s.st_ino),
                ):
                    return known["scope"]
                if prior != root and (
                    prior.is_relative_to(root) or root.is_relative_to(prior)
                ):
                    raise MoveHold(
                        "工作区与已有整理范围重叠；请用原范围，避免两份账本管理同一文件"
                    )
            row = db.execute(
                "SELECT * FROM workspaces WHERE scope=?", (str(root),)
            ).fetchone()
            if row and (row["drive"], row["root_inode"]) != (
                str(s.st_dev),
                str(s.st_ino),
            ):
                raise MoveHold("此路径已换成另一目录，不能沿用旧账本")
            db.execute(
                "INSERT OR IGNORE INTO workspaces(scope,drive,root_inode,created) VALUES(?,?,?,?)",
                (str(root), str(s.st_dev), str(s.st_ino), time.time()),
            )
        return str(root)

    def _verified(self, db, scope):
        root = safe_root(scope)
        row = db.execute(
            "SELECT * FROM workspaces WHERE scope=?", (str(root),)
        ).fetchone()
        s = safe_stat(root)
        if not row or (row["drive"], row["root_inode"]) != (
            str(s.st_dev),
            str(s.st_ino),
        ):
            raise MoveHold("需先启用并验证同一个工作区")
        return root, row

    def _change(self, db, id, status, note=""):
        db.execute("UPDATE actions SET status=?,note=? WHERE id=?", (status, note, id))
        db.execute(
            "INSERT INTO events(action,status,timestamp,note) VALUES(?,?,?,?)",
            (id, status, time.time(), note),
        )

    def _idle(self, db, scope):
        if db.execute(
            "SELECT 1 FROM actions WHERE scope=? AND status='intent' LIMIT 1", (scope,)
        ).fetchone():
            raise MoveHold("存在未完成的操作，请先核对中断记录")

    def _enter(
        self,
        db,
        scope,
        project,
        batch,
        src,
        dst,
        evidence,
        kind,
        parent=None,
        relates=None,
    ):
        file_id = json.dumps(evidence[:2], separators=(",", ":"))
        c = db.execute(
            """INSERT INTO actions(scope,project,batch,source,destination,file_id,evidence,kind,parent,relates,status,created)
                        VALUES(?,?,?,?,?,?,?,?,?,?, 'intent',?)""",
            (
                scope,
                project,
                batch,
                src,
                dst,
                file_id,
                json.dumps(evidence),
                kind,
                parent,
                relates,
                time.time(),
            ),
        )
        self._change(db, c.lastrowid, "intent")
        return c.lastrowid

    def _checkpoint_taken(self, db, scope, dst, file_id):
        records = db.execute(
            "SELECT file_id,accepted_path FROM bases WHERE scope=?", (scope,)
        )
        return any(
            row["file_id"] != file_id
            and row["accepted_path"].casefold() == dst.casefold()
            for row in records
        )

    def _regular_pair(
        self, root, src, dst, allow_internal_source=False, allow_internal_dest=False
    ):
        a = target(root, src, allow_internal_source)
        b = target(root, dst, allow_internal_dest)
        if str(a).casefold() == str(b).casefold() or exists(b):
            raise MoveHold("目标已存在或与来源相同，不会覆盖")
        identity = fingerprint(a)
        if identity[0] != safe_stat(root).st_dev:
            raise MoveHold("来源不在同一卷")
        return a, b, identity

    def queue_move(self, scope, project, batch, source, destination):
        src, dst = canonical(source), canonical(destination)
        project, batch = label(project), label(batch)
        with self._tx(True) as db:
            root, _ = self._verified(db, scope)
            self._idle(db, scope)
            _, _, ev = self._regular_pair(root, src, dst)
            ident = json.dumps(ev[:2], separators=(",", ":"))
            if db.execute(
                "SELECT 1 FROM actions WHERE scope=? AND file_id=? AND status='conflict'",
                (scope, ident),
            ).fetchone():
                raise MoveHold("该文件存在未解决的冲突")
            old = db.execute(
                """SELECT * FROM actions WHERE scope=? AND file_id=?
                              AND kind IN ('move','arrange') AND status IN ('moved','accepted')
                              ORDER BY id DESC LIMIT 1""",
                (scope, ident),
            ).fetchone()
            if old and old["status"] == "accepted":
                raise MoveHold("该文件已进入检查点，当前版本不再次搬动已确认文件")
            if old and (
                old["destination"].casefold() != src.casefold()
                or json.loads(old["evidence"]) != ev
            ):
                raise MoveHold("该文件已离开已确认的路径或内容元数据变化，请人工核对")
            if self._checkpoint_taken(db, scope, dst, ident):
                raise MoveHold("目标是另一文件的检查点路径")
            db.execute(
                """INSERT OR IGNORE INTO bases(scope,file_id,initial_path,accepted_path,checkpoint)
                          VALUES(?,?,?,?,0)""",
                (scope, ident, src, src),
            )
            return self._enter(
                db,
                scope,
                project,
                batch,
                src,
                dst,
                ev,
                "move",
                old["id"] if old else None,
            )

    def _physical(self, db, row):
        root, _ = self._verified(db, row["scope"])
        a, b, identity = self._regular_pair(
            root,
            row["source"],
            row["destination"],
            row["kind"] == "arrange",
            row["kind"] == "evacuate"
            or (
                row["kind"] == "rollback"
                and row["destination"].startswith(RECOVERY + "/")
            ),
        )
        if identity != json.loads(row["evidence"]):
            raise MoveHold("文件在预写后已变化")
        # On Windows os.rename is same-volume and atomically fails if the destination exists.
        os.rename(a, b)
        if exists(a) or fingerprint(b) != identity:
            raise MoveHold("移动后未能确认文件身份；不要重试，先核对两端")
        self._after(db, row)

    def _after(self, db, row):
        kind = row["kind"]
        self._change(db, row["id"], "moved")
        if kind == "rollback":
            original = db.execute(
                "SELECT kind,relates FROM actions WHERE id=?", (row["relates"],)
            ).fetchone()
            self._change(db, row["relates"], "rolled_back")
            if original and original["kind"] == "arrange":
                self._change(db, original["relates"], "moved", "收件箱安排已回退")
        elif kind == "arrange":
            occupied = db.execute(
                "SELECT status FROM actions WHERE id=?", (row["relates"],)
            ).fetchone()
            if occupied and occupied[0] == "moved":
                self._change(db, row["relates"], "arranged_pending")

    def execute(self, id):
        with self._tx(True) as db:
            row = db.execute("SELECT * FROM actions WHERE id=?", (id,)).fetchone()
            if not row or row["status"] != "intent":
                raise MoveHold("操作未处于待执行状态")
            try:
                self._physical(db, row)
            except (OSError, MoveHold) as exc:
                # Keep uncertain operations reconcilable; never retry automatically.
                self._change(
                    db,
                    id,
                    "intent",
                    "执行未完全核实，须先核对："
                    + (str(exc)[:120] if isinstance(exc, MoveHold) else COARSE),
                )
                return "intent"
            return "moved"

    def reconcile(self, id):
        with self._tx(True) as db:
            row = db.execute("SELECT * FROM actions WHERE id=?", (id,)).fetchone()
            if not row or row["status"] != "intent":
                raise MoveHold("只核对尚未完成的预写记录")
            try:
                root, _ = self._verified(db, row["scope"])
                a = target(root, row["source"], row["kind"] == "arrange")
                b = target(
                    root,
                    row["destination"],
                    row["kind"] == "evacuate"
                    or (
                        row["kind"] == "rollback"
                        and row["destination"].startswith(RECOVERY + "/")
                    ),
                )
                expected = json.loads(row["evidence"])
                here, there = exists(a), exists(b)
                if here and not there and fingerprint(a) == expected:
                    self._change(db, id, "not_moved", "来源未变且目标为空")
                    return "not_moved"
                if there and not here and fingerprint(b) == expected:
                    self._after(db, row)
                    return "moved"
            except (OSError, MoveHold):
                pass
            self._change(
                db, id, "conflict", "两端文件身份无法完整核实；无自动重试或清理"
            )
            return "conflict"

    def accept(self, id):
        with self._tx(True) as db:
            row = db.execute("SELECT * FROM actions WHERE id=?", (id,)).fetchone()
            if (
                not row
                or row["kind"] not in ("move", "arrange")
                or row["status"] != "moved"
            ):
                raise MoveHold("只能确认已经核实的普通移动或收件箱安排")
            scope = row["scope"]
            root, work = self._verified(db, scope)
            self._idle(db, scope)
            at = target(root, row["destination"])
            if fingerprint(at) != json.loads(row["evidence"]):
                raise MoveHold("当前文件不在所选结果位置；应确认该文件最新的移动结果")
            chain = [row["id"]]
            up = row["parent"]
            while up:
                prev = db.execute("SELECT * FROM actions WHERE id=?", (up,)).fetchone()
                if (
                    not prev
                    or prev["scope"] != scope
                    or prev["file_id"] != row["file_id"]
                ):
                    raise MoveHold("前序身份不一致")
                if prev["status"] == "accepted":
                    break
                if prev["status"] != "moved":
                    raise MoveHold("前序操作未核实")
                chain.append(prev["id"])
                up = prev["parent"]
            generation = work["checkpoint"] + 1
            for action in chain:
                self._change(db, action, "accepted", f"检查点 {generation}")
            if row["kind"] == "arrange":
                self._change(db, row["relates"], "arranged_accepted")
            db.execute(
                "UPDATE bases SET accepted_path=?,checkpoint=? WHERE scope=? AND file_id=?",
                (row["destination"], generation, scope, row["file_id"]),
            )
            db.execute(
                "UPDATE workspaces SET checkpoint=? WHERE scope=?", (generation, scope)
            )
            return chain, generation

    def _rollback_row(self, db, id):
        row = db.execute("SELECT * FROM actions WHERE id=?", (id,)).fetchone()
        if (
            not row
            or row["kind"] not in ("move", "arrange")
            or row["status"] != "moved"
        ):
            raise MoveHold("只可回退未经确认的已移动操作")
        if db.execute(
            """SELECT 1 FROM actions WHERE parent=? AND status IN ('moved','accepted','intent','conflict')""",
            (id,),
        ).fetchone():
            raise MoveHold("先处理该文件后续的真实操作")
        root, _ = self._verified(db, row["scope"])
        self._idle(db, row["scope"])
        b = target(root, row["destination"])
        if fingerprint(b) != json.loads(row["evidence"]):
            raise MoveHold("已移动文件在目标处找不到或已变化，须人工核对")
        return row, root

    def inspect_rollback(self, id):
        with self._tx(False) as db:
            row, root = self._rollback_row(db, id)
            a = target(root, row["source"], row["kind"] == "arrange")
            return str(a), fingerprint(a) if exists(a) else None

    def queue_rollback(self, id):
        with self._tx(True) as db:
            row, root = self._rollback_row(db, id)
            self._regular_pair(
                root, row["destination"], row["source"], False, row["kind"] == "arrange"
            )
            return self._enter(
                db,
                row["scope"],
                row["project"],
                row["batch"],
                row["destination"],
                row["source"],
                json.loads(row["evidence"]),
                "rollback",
                relates=id,
            )

    def queue_evacuate(self, id, reviewed_identity):
        """After separate approval, preserve a rollback-blocking extra under the inbox."""
        with self._tx(True) as db:
            row, root = self._rollback_row(db, id)
            if row["kind"] != "move":
                raise MoveHold("收件箱回退冲突需人工处理")
            old = target(root, row["source"])
            evidence = fingerprint(old)
            if evidence != reviewed_identity or evidence == json.loads(row["evidence"]):
                raise MoveHold("占位文件已变化；必须重新确认")
            fid = json.dumps(evidence[:2], separators=(",", ":"))
            if db.execute(
                "SELECT 1 FROM bases WHERE scope=? AND file_id=?", (row["scope"], fid)
            ).fetchone():
                raise MoveHold("占位也是已管理文件，禁止自动移出")
            inbox = root / RECOVERY
            if not exists(inbox):
                inbox.mkdir()
            info = safe_stat(inbox)
            if not stat.S_ISDIR(info.st_mode) or info.st_dev != safe_stat(root).st_dev:
                raise MoveHold("收件箱不可验证")
            suffix = (
                old.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", old.suffix) else ""
            )
            dst = RECOVERY + "/" + uuid.uuid4().hex + suffix
            return self._enter(
                db,
                row["scope"],
                row["project"],
                row["batch"],
                row["source"],
                dst,
                evidence,
                "evacuate",
                relates=id,
            )

    def draft(self, id, proposed):
        p = canonical(proposed)
        with self._tx(True) as db:
            row = db.execute(
                "SELECT * FROM actions WHERE id=? AND kind='evacuate' AND status='moved'",
                (id,),
            ).fetchone()
            if not row:
                raise MoveHold("只能为仍在收件箱中的文件保存草案")
            db.execute(
                "INSERT OR REPLACE INTO drafts(action,proposed) VALUES(?,?)", (id, p)
            )
        return p

    def queue_arrange(self, id, approved_destination):
        dst = canonical(approved_destination)
        with self._tx(True) as db:
            row = db.execute(
                """SELECT a.*,d.proposed FROM actions a JOIN drafts d ON a.id=d.action
                              WHERE a.id=? AND a.kind='evacuate' AND a.status='moved'""",
                (id,),
            ).fetchone()
            if not row or row["proposed"] != dst:
                raise MoveHold("草案已变化，须重新确认")
            root, _ = self._verified(db, row["scope"])
            self._idle(db, row["scope"])
            _, _, evidence = self._regular_pair(root, row["destination"], dst, True)
            if evidence != json.loads(row["evidence"]):
                raise MoveHold("收件箱文件已变化")
            if self._checkpoint_taken(db, row["scope"], dst, row["file_id"]):
                raise MoveHold("目标是另一文件的检查点路径")
            db.execute(
                "INSERT OR IGNORE INTO bases VALUES(?,?,?,?,0)",
                (row["scope"], row["file_id"], row["destination"], row["destination"]),
            )
            return self._enter(
                db,
                row["scope"],
                row["project"],
                row["batch"],
                row["destination"],
                dst,
                evidence,
                "arrange",
                relates=id,
            )

    def scopes(self):
        if not self.path.exists():
            return []
        with self._tx(False) as db:
            return [
                r[0] for r in db.execute("SELECT scope FROM workspaces ORDER BY scope")
            ]

    def listing(self, scope):
        if not scope or not self.path.exists():
            return 0, []
        with self._tx(False) as db:
            head = db.execute(
                "SELECT checkpoint FROM workspaces WHERE scope=?", (scope,)
            ).fetchone()
            if not head:
                return 0, []
            rows = db.execute(
                """SELECT a.*,d.proposed FROM actions a LEFT JOIN drafts d ON a.id=d.action
                               WHERE scope=? ORDER BY project,batch,id""",
                (scope,),
            ).fetchall()
            return head[0], [dict(r) for r in rows]
