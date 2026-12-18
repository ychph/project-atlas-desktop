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
        self.last_meta = None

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
            self.last_meta = data
            self.previous, self.version = rows, version
            return cat

    def commit(self, cat, rollback=None):
        rows = {e.path: e.model_dump_json() for e in cat.items}
        meta = cat.model_dump_json(exclude={"items"}).encode()
        if len(meta) + sum(len(v.encode()) for v in rows.values()) > 96 * 1024**2:
            raise ValueError("索引超出 96 MB 数据预算")
        archive.STORE.mkdir(exist_ok=True)
        version = uuid.uuid4().hex
        with closing(self.connect("rwc" if self.version is None else "rw")) as db, db:
            db.execute("PRAGMA max_page_count=49152")
            if (
                self.version
                and meta == self.last_meta
                and not rollback
                and rows == self.previous
            ):
                if db.execute("SELECT version FROM state WHERE id=1").fetchone() != (
                    self.version,
                ):
                    raise ValueError("另一窗口已更新索引，请重开软件")
                return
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
            if self.version:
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
                    db.execute(
                        "INSERT INTO logical_history(prior,current,state) VALUES(?,?,'pending')",
                        (before, after),
                    )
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
        self.previous, self.version = rows, version
        self.last_meta = meta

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

    def resolve(self, cat, idx, accept):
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
        self.commit(restored, rollback=idx)
        return restored
