"""One transactional working index, separate from immutable manual exports."""

import json
import sqlite3
import uuid
import zlib
from contextlib import closing

import archive
from catalog import Catalog, Entry, safe


class Workspace:
    def __init__(self):
        self.path = archive.STORE / "current.sqlite"
        self.version = None
        self.previous = {}

    def connect(self, mode):
        if not safe(self.path.parent) or (self.path.exists() and not safe(self.path)):
            raise ValueError("索引目录不可用")
        db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=2)
        db.execute("PRAGMA trusted_schema=OFF")
        return db

    def load(self):
        if not self.path.exists():
            return None
        with closing(self.connect("ro")) as db:
            db.execute("BEGIN")
            version, blob = db.execute(
                "SELECT version,data FROM state WHERE id=1"
            ).fetchone()
            meta = zlib.decompressobj()
            data = meta.decompress(blob, 96 * 1024**2)
            if not meta.eof:
                raise ValueError("索引损坏")
            cat = Catalog.model_validate_json(data)
            rows = dict(db.execute("SELECT path,entry FROM files"))
            cat.items = [Entry.model_validate_json(v) for v in rows.values()]
            self.previous, self.version = rows, version
            return cat

    def commit(self, cat, rollback=None, *, operation=None, record_history=True):
        event_key = event = None
        if operation is not None:
            event_key, event = operation
            if (
                not isinstance(event_key, str)
                or len(event_key) > 80
                or not isinstance(event, dict)
            ):
                raise ValueError("无效的事务记录")
        rows = {e.path: e.model_dump_json() for e in cat.items}
        meta = cat.model_dump_json(exclude={"items"}).encode()
        if len(meta) + sum(len(v.encode()) for v in rows.values()) > 96 * 1024**2:
            raise ValueError("索引超出 96 MB 数据预算")
        archive.STORE.mkdir(exist_ok=True)
        version = uuid.uuid4().hex
        with closing(self.connect("rwc" if self.version is None else "rw")) as db, db:
            db.execute("PRAGMA max_page_count=49152")
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY,version TEXT,data BLOB)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY,entry TEXT)"
            )
            if db.execute("SELECT version FROM state WHERE id=1").fetchone() != (
                (self.version,) if self.version else None
            ):
                raise ValueError("另一窗口已更新索引，请重开软件")
            db.execute(
                "CREATE TABLE IF NOT EXISTS logical_history(id INTEGER PRIMARY KEY,stamp DEFAULT CURRENT_TIMESTAMP, prior BLOB, current BLOB, state TEXT)"
            )
            history_id = None
            if self.version and (record_history or rollback is not None):
                prior = Catalog.model_validate_json(
                    zlib.decompress(
                        db.execute("SELECT data FROM state WHERE id=1").fetchone()[0]
                    )
                )

                def snapshot(c):
                    return zlib.compress(
                        json.dumps(
                            {
                                k: getattr(c, k)
                                for k in ("parents", "folders", "links", "relations")
                            },
                            sort_keys=True,
                        ).encode()
                    )

                before, after = snapshot(prior), snapshot(cat)
                if rollback:
                    if (
                        db.execute(
                            "UPDATE logical_history SET state='undone' WHERE id=? AND state='pending' AND current=?",
                            (rollback, before),
                        ).rowcount
                        != 1
                    ):
                        raise ValueError("逻辑版本已变化")
                elif before != after:
                    history_id = db.execute(
                        "INSERT INTO logical_history(prior,current,state) VALUES(?,?,'pending')",
                        (before, after),
                    ).lastrowid
            db.executemany(
                "DELETE FROM files WHERE path=?",
                ((k,) for k in self.previous.keys() - rows.keys()),
            )
            db.executemany(
                "INSERT OR REPLACE INTO files VALUES(?,?)",
                ((k, v) for k, v in rows.items() if self.previous.get(k) != v),
            )
            db.execute(
                "INSERT OR REPLACE INTO state VALUES(1,?,?)",
                (version, zlib.compress(meta, 3)),
            )
            if event_key is not None:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS batch_events("
                    "key TEXT PRIMARY KEY, version TEXT NOT NULL, history_id INTEGER, data BLOB NOT NULL)"
                )
                db.execute(
                    "INSERT INTO batch_events VALUES(?,?,?,?)",
                    (
                        event_key,
                        version,
                        history_id,
                        zlib.compress(json.dumps(event).encode(), 3),
                    ),
                )
        self.previous, self.version = rows, version
        return history_id

    def peek(self):
        if not self.path.exists():
            return None
        with closing(self.connect("ro")) as db:
            return db.execute("SELECT version FROM state WHERE id=1").fetchone()[0]

    def event(self, key):
        if not self.path.exists():
            return None
        with closing(self.connect("ro")) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='batch_events'"
            ).fetchone():
                return None
            row = db.execute(
                "SELECT version,history_id,data FROM batch_events WHERE key=?", (key,)
            ).fetchone()
            return (
                (row[0], row[1], json.loads(zlib.decompress(row[2]))) if row else None
            )

    def history(self):
        if not self.version:
            return []
        with closing(self.connect("ro")) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='logical_history'"
            ).fetchone():
                return []
            rows = db.execute(
                "SELECT id,stamp,prior,current,state FROM logical_history WHERE id IN (SELECT id FROM logical_history ORDER BY id DESC LIMIT 80) OR id=(SELECT max(id) FROM logical_history WHERE state='pending') ORDER BY id DESC"
            )
            return [
                (
                    i,
                    t,
                    json.loads(zlib.decompress(a)),
                    json.loads(zlib.decompress(b)),
                    status,
                )
                for i, t, a, b, status in rows
            ]

    def pending_relations(self):
        """Only references from undoable logical decisions, never content or notes."""
        if not self.version:
            return []
        with closing(self.connect("ro")) as db:
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='logical_history'"
            ).fetchone():
                return []
            rs = db.execute(
                "SELECT prior,current FROM logical_history WHERE state='pending' ORDER BY id LIMIT 2001"
            ).fetchall()
        if len(rs) > 2000:
            raise ValueError("待复核索引记录过多，请确认基线后重试")
        out = []
        for row in rs:
            for raw in row:
                v = json.loads(zlib.decompress(raw))
                out.append(
                    [
                        *v["folders"],
                        *v["parents"],
                        *v["parents"].values(),
                        *v["links"],
                        *v["links"].values(),
                        *v["relations"],
                        *(x for refs in v["relations"].values() for x in refs),
                    ]
                )
        return out

    def resolve(self, cat, idx, accept, *, operation=None):
        row = next((r for r in self.history() if r[-1] == "pending"), None)
        if not row or row[0] != idx:
            raise ValueError("当前没有匹配的回退点")
        if accept:
            with closing(self.connect("rw")) as db, db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT version FROM state").fetchone() != (
                    self.version,
                ):
                    raise ValueError("工作索引已变化")
                db.execute(
                    "UPDATE logical_history SET state='accepted' WHERE id<=? AND state='pending'",
                    (idx,),
                )
            return cat
        restored = cat.model_copy(update=row[2])
        self.commit(restored, rollback=idx, operation=operation)
        return restored
