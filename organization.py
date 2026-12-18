"""Versioned logical organization only. No source paths or indexes are modified."""

import hashlib
import hmac
import json
import sqlite3
import time
import unicodedata
from contextlib import closing
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from re import fullmatch

from device_index import load_devices, project_family

SCHEMA = 1
MAX_CHANGES = 20


class PlanConflict(ValueError):
    pass


def canonical(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def digest(obj):
    return hashlib.sha256(canonical(obj).encode("utf-8")).hexdigest()


def scope_id(d):
    kind = PureWindowsPath if d.os == "windows" else PurePosixPath
    r = str(kind(d.root))
    if d.os == "windows":
        r = r.casefold()
    return digest([d.os, d.physical_device, r])


def nice_label(value):
    if not isinstance(value, str):
        raise PlanConflict("family 必须为文本")
    v = unicodedata.normalize("NFKC", value).strip()
    if not v or len(v) > 48 or any(unicodedata.category(c).startswith("C") for c in v):
        raise PlanConflict("family 必须为 1–48 个字符且不含控制字符")
    if v in {".", "..", "全部范围", "未分类"}:
        raise PlanConflict("保留分组名不可作为新分组")
    return v


def read_json_file(path, max_bytes=65536):
    with Path(path).open("rb") as f:
        data = f.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise PlanConflict("JSON 超过输入上限")

    def pairs(entries):
        out = {}
        for k, v in entries:
            if k in out:
                raise PlanConflict("JSON 含重复字段")
            out[k] = v
        return out

    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs)


class Organization:
    def __init__(self, base):
        self.base = Path(base).absolute()
        self.path = self.base / "organization.sqlite"

    def devices(self):
        return {scope_id(d): d for d in load_devices(self.base / "devices.json")}

    def _open(self, write=False):
        mode = "rwc" if write else "ro"
        db = sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=3)
        db.execute("PRAGMA trusted_schema=OFF")
        if write:
            db.execute("BEGIN IMMEDIATE")
            for stmt in (
                "CREATE TABLE IF NOT EXISTS organization (scope TEXT PRIMARY KEY, family TEXT NOT NULL)",
                "CREATE TABLE IF NOT EXISTS generation (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL)",
                """CREATE TABLE IF NOT EXISTS journal(
                  revision INTEGER PRIMARY KEY, plan_id TEXT NOT NULL, kind TEXT NOT NULL,
                  payload TEXT NOT NULL, timestamp REAL NOT NULL, UNIQUE(plan_id,kind))""",
                "INSERT OR IGNORE INTO generation VALUES(1,0)",
            ):
                db.execute(stmt)
        return db

    def _state(self, db=None):
        if db is None:
            if not self.path.exists():
                return 0, {}
            with closing(self._open()) as reader:
                reader.execute("BEGIN")
                return self._state(reader)
        r = db.execute("SELECT revision FROM generation WHERE id=1").fetchone()[0]
        return r, dict(db.execute("SELECT scope, family FROM organization"))

    def _signature(self, devices):
        return digest(
            {
                sid: [d.root, d.os, d.physical_device, d.root_dirs, d.family]
                for sid, d in devices.items()
            }
        )

    def viewed_devices(self):
        _, overlay = self._state()
        return [
            d if d.family else replace(d, family=overlay.get(sid, ""))
            for sid, d in self.devices().items()
        ]

    def state(self):
        devices = self.devices()
        rev, overlays = self._state()
        remote = self.base / "devices.sqlite"
        indexed = {}
        if remote.exists():
            with closing(
                sqlite3.connect(remote.as_uri() + "?mode=ro", uri=True, timeout=2)
            ) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                indexed = {
                    k: (stamp, why, json.loads(entries))
                    for k, stamp, why, entries in db.execute(
                        "SELECT key,scanned,reason,entries FROM device_snapshots"
                    )
                }
        scopes = []
        for sid, d in devices.items():
            stamp, why, entries = indexed.get(d.key, (None, None, []))
            status = why or (
                "unscanned"
                if stamp is None
                else ("stale" if time.time() - stamp > 86400 else "indexed")
            )
            pin = (
                "manual_config"
                if d.family
                else "owner_approved"
                if sid in overlays
                else None
            )
            scopes.append(
                dict(
                    scope_id=sid,
                    device=d.ssh or "本机",
                    os=d.os,
                    path=d.root,
                    name=d.name,
                    family=d.family or overlays.get(sid) or project_family(d),
                    pinned=pin,
                    status=status,
                    index_timestamp=stamp,
                    indexed_count=len(entries),
                )
            )
        return dict(
            schema=SCHEMA,
            revision=rev,
            scope_signature=self._signature(devices),
            scopes=sorted(scopes, key=lambda row: row["scope_id"]),
        )

    def candidates(self, query, scope=None, offset=0, limit=100):
        if (
            not isinstance(query, str)
            or len(query) > 300
            or type(offset) is not int
            or offset < 0
            or type(limit) is not int
            or not 1 <= limit <= 300
        ):
            raise PlanConflict("查询最多 300 字，limit 为 1–300，offset 不小于 0")
        devices = self.devices()
        if scope is not None and scope not in devices:
            raise PlanConflict("未知范围")
        snapshots = self.base / "devices.sqlite"
        if not snapshots.exists():
            return dict(records=[], next_offset=None)
        words = query.casefold().split()
        found = []
        count = 0
        with closing(
            sqlite3.connect(snapshots.as_uri() + "?mode=ro", uri=True, timeout=2)
        ) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN")
            for sid, d in sorted(devices.items()):
                if scope is not None and scope != sid:
                    continue
                row = db.execute(
                    "SELECT scanned,reason,entries FROM device_snapshots WHERE key=?",
                    (d.key,),
                ).fetchone()
                if not row:
                    continue
                stamp, why, entries = row
                status = why or (
                    "unscanned"
                    if stamp is None
                    else ("stale" if time.time() - stamp > 86400 else "indexed")
                )
                for name, size, mtime in sorted(
                    json.loads(entries), key=lambda r: r[0].casefold()
                ):
                    if not all(w in name.casefold() for w in words):
                        continue
                    if count >= offset:
                        if len(found) >= limit:
                            return dict(records=found, next_offset=offset + len(found))
                        found.append(
                            dict(
                                scope_id=sid,
                                device=d.ssh or "本机",
                                relative_path=name,
                                bytes=size,
                                mtime_ns=mtime,
                                index_timestamp=stamp,
                                status=status,
                            )
                        )
                    count += 1
        return dict(records=found, next_offset=None)

    def _preview(self, proposal, devices, rev, overlay):
        if not isinstance(proposal, dict) or set(proposal) != {
            "base_revision",
            "scope_signature",
            "changes",
        }:
            raise PlanConflict("方案必须只含 base_revision、scope_signature、changes")
        signature = self._signature(devices)
        if (
            type(proposal["base_revision"]) is not int
            or proposal["base_revision"] != rev
            or proposal["scope_signature"] != signature
        ):
            raise PlanConflict("索引组织版本或范围已变化，请重新读取并预览")
        changes = proposal["changes"]
        if not isinstance(changes, list) or not 1 <= len(changes) <= MAX_CHANGES:
            raise PlanConflict("每个方案允许 1–20 项单层项目族归类")
        receipts = []
        seen = set()
        for change in changes:
            if (
                not isinstance(change, dict)
                or set(change) != {"scope_id", "family"}
                or not isinstance(change["scope_id"], str)
            ):
                raise PlanConflict("只允许为范围设置项目族；不接受路径、层级或文件操作")
            sid = change["scope_id"]
            if sid in seen or sid not in devices:
                raise PlanConflict("范围重复或不在配置中")
            seen.add(sid)
            d = devices[sid]
            if d.family or sid in overlay:
                raise PlanConflict("不能覆盖手工或所有者已确认的归类")
            family = nice_label(change["family"])
            old = project_family(d)
            if family != old:
                receipts.append(
                    dict(
                        scope_id=sid,
                        device=d.ssh or "本机",
                        path=d.root,
                        before=old,
                        after=family,
                    )
                )
        if not receipts:
            raise PlanConflict("没有实际组织变化")
        result = dict(
            schema=SCHEMA,
            base_revision=rev,
            scope_signature=signature,
            changes=sorted(receipts, key=lambda r: r["scope_id"]),
        )
        return dict(**result, plan_id=digest(result))

    def preview(self, proposal):
        rev, overlay = self._state()
        return self._preview(proposal, self.devices(), rev, overlay)

    def _check_approved_payload(self, plan, approved_id):
        required = {"schema", "base_revision", "scope_signature", "changes", "plan_id"}
        if (
            not isinstance(plan, dict)
            or set(plan) != required
            or plan["schema"] != SCHEMA
            or not isinstance(plan["plan_id"], str)
        ):
            raise PlanConflict("无法识别完整预览")
        body = {k: v for k, v in plan.items() if k != "plan_id"}
        expected = digest(body)
        if (
            not isinstance(approved_id, str)
            or not fullmatch(r"[0-9a-f]{64}", approved_id)
            or not hmac.compare_digest(expected, plan["plan_id"])
            or not hmac.compare_digest(expected, approved_id)
        ):
            raise PlanConflict("批准编号不匹配；预览已更改或没有获得本次批准")
        return expected

    def apply_approved(self, plan, approved_id):
        """Only call after owner confirmation in the GUI or trusted host. Not an agent tool."""
        plan_id = self._check_approved_payload(plan, approved_id)
        if not isinstance(plan["changes"], list) or any(
            not isinstance(c, dict)
            or set(c) != {"scope_id", "device", "path", "before", "after"}
            for c in plan["changes"]
        ):
            raise PlanConflict("预览条目无效")
        proposal = dict(
            base_revision=plan["base_revision"],
            scope_signature=plan["scope_signature"],
            changes=[
                dict(scope_id=c["scope_id"], family=c["after"]) for c in plan["changes"]
            ],
        )
        # Validate before even creating the ledger file; repeat under the write transaction.
        if not self.path.exists() and self.preview(proposal) != plan:
            raise PlanConflict("预览与当前状态不一致")
        with closing(self._open(True)) as db, db:
            revision, overlay = self._state(db)
            prior = db.execute(
                "SELECT revision,payload FROM journal WHERE plan_id=? AND kind='apply'",
                (plan_id,),
            ).fetchone()
            if prior:
                if json.loads(prior[1]) != plan:
                    raise PlanConflict("历史批准内容不匹配")
                undone = db.execute(
                    "SELECT 1 FROM journal WHERE plan_id=? AND kind='undo'", (plan_id,)
                ).fetchone()
                return dict(
                    status="already_undone" if undone else "already_applied",
                    plan_id=plan_id,
                    revision=revision,
                )
            if self._preview(proposal, self.devices(), revision, overlay) != plan:
                raise PlanConflict("预览与当前状态不一致")
            revision += 1
            db.executemany(
                "INSERT INTO organization VALUES(?,?)",
                [(c["scope_id"], c["after"]) for c in plan["changes"]],
            )
            db.execute("UPDATE generation SET revision=? WHERE id=1", (revision,))
            db.execute(
                "INSERT INTO journal VALUES(?,?,?,?,?)",
                (revision, plan_id, "apply", canonical(plan), time.time()),
            )
            return dict(status="applied", plan_id=plan_id, revision=revision)

    def latest_plan(self):
        if not self.path.exists():
            return None
        with closing(self._open()) as db:
            row = db.execute(
                "SELECT kind,payload FROM journal ORDER BY revision DESC LIMIT 1"
            ).fetchone()
        return json.loads(row[1]) if row and row[0] == "apply" else None

    def undo_approved(self, plan_id, approved_id):
        """Tail-only undo; independent later changes also block this conservative rollback."""
        if (
            not isinstance(plan_id, str)
            or not fullmatch(r"[0-9a-f]{64}", plan_id)
            or plan_id != approved_id
            or not self.path.exists()
        ):
            raise PlanConflict("撤销编号未确认或没有组织历史")
        with closing(self._open(True)) as db, db:
            revision, overlay = self._state(db)
            if db.execute(
                "SELECT 1 FROM journal WHERE plan_id=? AND kind='undo'", (plan_id,)
            ).fetchone():
                return dict(status="already_undone", plan_id=plan_id, revision=revision)
            row = db.execute(
                "SELECT revision,payload FROM journal WHERE plan_id=? AND kind='apply'",
                (plan_id,),
            ).fetchone()
            if not row or row[0] != revision:
                raise PlanConflict("只能撤销最后一次仍生效的归类，拒绝覆盖较新的决定")
            plan = json.loads(row[1])
            outcome = self._check_approved_payload(plan, approved_id)
            devices = self.devices()
            if plan["scope_signature"] != self._signature(devices) or any(
                c["scope_id"] not in devices
                or devices[c["scope_id"]].family
                or overlay.get(c["scope_id"]) != c["after"]
                for c in plan["changes"]
            ):
                raise PlanConflict("范围、手工决定或当前归类已变化，拒绝撤销")
            db.executemany(
                "DELETE FROM organization WHERE scope=?",
                [(c["scope_id"],) for c in plan["changes"]],
            )
            revision += 1
            db.execute("UPDATE generation SET revision=? WHERE id=1", (revision,))
            db.execute(
                "INSERT INTO journal VALUES(?,?,?,?,?)",
                (revision, outcome, "undo", canonical(plan), time.time()),
            )
            return dict(status="undone", plan_id=plan_id, revision=revision)
