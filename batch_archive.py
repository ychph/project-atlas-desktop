"""Idempotent, verified local ZIP output for Project Atlas's batch organizer.

Call with the batch lock held. An archive is not a disposition of its originals.
"""

import hashlib
import json
from pathlib import Path
import re
import stat
import uuid
import zlib
from zipfile import BadZipFile, ZipFile

from physical import MoveHold, components, exists, fingerprint, safe_root
import task_agent as ledger
import task_chat as zip_task

NAME = "已校验旧版本.zip"
INDEX_LIMIT = 8 * 1024**2
EMPTY = hashlib.sha256(b"").hexdigest()
HEX = re.compile(r"[0-9a-f]{64}")
BATCH = re.compile(r"batch-[0-9a-f]{32}")


def _atomic(path, value):
    # Use the existing signed ledger envelope, fsync its contents, then publish
    # the immutable record using Windows no-replace rename.
    tmp = path.with_name(path.name + ".tmp-" + uuid.uuid4().hex)
    ledger.save(tmp, value)
    tmp.rename(path)


def _manifest(s, approved):
    result = {}
    names = set()
    total = 0
    for row, p in approved:
        p = Path(p)
        if p == s or not p.is_relative_to(s):
            raise MoveHold("归档来源越权")
        root = p.relative_to(s).as_posix()
        snapshot = row["snapshot"]
        hashes = row["hashes"]
        if set(hashes) != {rel for rel, ident in snapshot.items() if ident[0] != "dir"}:
            raise MoveHold("归档预览缺少完整内容摘要")
        for rel, ident in snapshot.items():
            name = root + ("/" + rel if rel else "")
            components(name)
            is_dir = ident[0] == "dir"
            folded = name.casefold()
            if folded in names or len(result) >= zip_task.MAX_FILES:
                raise MoveHold("归档成员重复或超出数量上限")
            names.add(folded)
            if is_dir:
                result[name + "/"] = [EMPTY, 0]
            else:
                h, size = hashes[rel], ident[2]
                if (
                    not isinstance(h, str)
                    or not HEX.fullmatch(h)
                    or type(size) is not int
                    or size < 0
                ):
                    raise MoveHold("归档预览内容摘要无效")
                result[name] = [h, size]
                total += size
                if total > zip_task.MAX_BYTES:
                    raise MoveHold("归档成员超出大小上限")
    if not result:
        raise MoveHold("没有可归档成员")
    return result


def _intent(s, v, members):
    # Key is stable across equivalent approvals, but does not merge different
    # locations or physical vault instances, even if names happen to match.
    body = dict(schema=1, scope=ledger.scope(s, v), members=members)
    key = hashlib.sha256(
        json.dumps(
            body, sort_keys=True, ensure_ascii=True, separators=(",", ":")
        ).encode("ascii")
    ).hexdigest()
    return dict(body, key=key)


def _verify_zip(path, expected):
    safe_root(path.parent)
    ident = fingerprint(path)
    if ident[2] > zip_task.MAX_BYTES + 16 * 1024**2:
        raise MoveHold("归档文件超过验证预算")
    try:
        with ZipFile(path) as z:
            infos = z.infolist()
            # Validate exact names and sizes before opening untrusted entries.
            # Reading each member to EOF performs the ZIP CRC check too.
            if (
                len(infos) != len(expected)
                or {i.filename for i in infos} != set(expected)
                or len({i.filename for i in infos}) != len(infos)
            ):
                raise MoveHold("归档成员与批准预览不符")
            for info in infos:
                name = info.filename
                digest, size = expected[name]
                if (
                    info.file_size != size
                    or info.flag_bits & 1
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    raise MoveHold("归档成员大小、链接或加密状态异常")
                h = hashlib.sha256()
                count = 0
                with z.open(info) as f:
                    for chunk in iter(lambda: f.read(262144), b""):
                        count += len(chunk)
                        if count > size:
                            raise MoveHold("归档成员超出批准大小")
                        h.update(chunk)
                if count != size or h.hexdigest() != digest:
                    raise MoveHold("归档成员内容摘要不符")
    except (
        BadZipFile,
        NotImplementedError,
        RuntimeError,
        EOFError,
        ValueError,
        zlib.error,
    ) as exc:
        if isinstance(exc, MoveHold):
            raise
        raise MoveHold("归档文件损坏或格式不可验证") from exc
    if fingerprint(path) != ident:
        raise MoveHold("验证期间归档文件已变化")
    return path


def _load_intent(log, s, v):
    intent = ledger.read(log / "archive-intent.json", INDEX_LIMIT)
    members = intent.get("members")
    if (
        not isinstance(members, dict)
        or not members
        or len(members) > zip_task.MAX_FILES
    ):
        raise MoveHold("归档意图无效")
    total = 0
    for k, value in members.items():
        components(k.rstrip("/"))
        if not isinstance(value, list) or len(value) != 2:
            raise MoveHold("归档意图摘要无效")
        h, size = value
        if (
            not isinstance(h, str)
            or not HEX.fullmatch(h)
            or type(size) is not int
            or size < 0
        ):
            raise MoveHold("归档意图摘要无效")
        total += size
    if total > zip_task.MAX_BYTES or intent != _intent(s, v, members):
        raise MoveHold("归档意图或选定位置已变化")
    return intent


def _log_root(log):
    if not BATCH.fullmatch(log.name):
        raise MoveHold("归档批次名称无效")
    return safe_root(log)


def verify_receipt(log, s, v, approved=None):
    """Verify a previously published archive; do not recover, create, or trust stale success."""
    log = _log_root(log)
    receipt = ledger.read(log / "zip.json")
    if exists(log / "archive-intent.json"):
        intent = _load_intent(log, s, v)
        expected = intent["members"]
        if approved is not None and _manifest(s, approved) != expected:
            raise MoveHold("归档回执与本次预览不一致")
        path = v / ("Atlas-archive-" + intent["key"]) / NAME
        if receipt != dict(path=str(path), members=len(expected), key=intent["key"]):
            raise MoveHold("归档回执与意图不一致")
    else:
        if approved is None:
            raise MoveHold("旧版归档缺少核对成员所需的原预览")
        expected = _manifest(s, approved)
        path = v / ("Atlas-" + log.name) / NAME
        if receipt != dict(path=str(path), members=len(expected)):
            raise MoveHold("旧版归档回执与原预览不一致")
    if not exists(path):
        raise MoveHold("已登记的归档文件已缺失，不重复生成")
    return _verify_zip(path, expected)


def archive_batch(log, s, v, approved):
    """Publish exact bytes once, safely resume valid intermediate stages, preserve originals."""
    log = _log_root(log)
    s, v = zip_task.roots(s, v)
    if exists(log / "zip.json"):
        return verify_receipt(log, s, v, approved)
    expected = _manifest(s, approved)
    intent = _intent(s, v, expected)
    journal = log / "archive-intent.json"
    if exists(journal):
        if _load_intent(log, s, v) != intent:
            raise MoveHold("归档正在使用不同预览；不创建另一个包")
    else:
        _atomic(journal, intent)
    key = intent["key"]
    pack = v / ("Atlas-archive-" + key)
    owner = pack / "archive-owner.json"
    if not exists(pack):
        # A signed per-batch pointer already exists. An occupied pack is never
        # commandeered, even if it is an empty directory.
        pack.mkdir()
        safe_root(pack)
        _atomic(owner, dict(key=key))
    elif not exists(owner):
        raise MoveHold("归档位置已占用或创建中断，未覆盖")
    safe_root(pack)
    if ledger.read(owner) != {"key": key}:
        raise MoveHold("归档位置的所有权记录不匹配")
    final = pack / NAME
    staged = pack / "旧版本.zip"
    partial = pack / "archive.partial"
    published = pack / "publish.json"
    if exists(published) and ledger.read(published) != {"key": key}:
        raise MoveHold("归档发布记录不匹配")
    if exists(final):
        if not exists(published) or exists(staged) or exists(partial):
            raise MoveHold("归档状态有冲突，未覆盖")
        _verify_zip(final, expected)
    else:
        if exists(staged) and exists(partial):
            raise MoveHold("有多个中断的归档文件，未覆盖")
        stage = staged if exists(staged) else partial if exists(partial) else None
        if exists(published) and stage is None:
            raise MoveHold("既有归档文件已缺失，未重复生成")
        if stage is not None:
            # A process can die either side of zip_files' intermediate rename.
            # Recover only an exact complete archive; hold malformed partials.
            _verify_zip(stage, expected)
        else:
            items = [
                (p.relative_to(s).as_posix(), row["snapshot"], p) for row, p in approved
            ]
            got = zip_task.zip_files(pack, s, items)
            if {n: list(v) for n, v in got.items()} != expected:
                raise MoveHold("ZIP 与批准预览的内容不一致")
            stage = staged
        last = fingerprint(stage)
        if not exists(published):
            _atomic(published, dict(key=key))
        if fingerprint(stage) != last or ledger.scope(s, v) != intent["scope"]:
            raise MoveHold("发布前归档或选定位置已变化")
        safe_root(pack)
        stage.rename(final)
        if fingerprint(final) != last:
            raise MoveHold("发布后归档身份异常；未记作成功")
    _atomic(log / "zip.json", dict(path=str(final), members=len(expected), key=key))
    return final


def recover_publication(log, s, v, candidates):
    """Repair only an already-published ZIP, and map members to exact actions."""
    if not exists(log / "archive-intent.json"):
        return None, []
    intent = _load_intent(log, s, v)
    if not exists(v / ("Atlas-archive-" + intent["key"]) / NAME):
        raise MoveHold("没有已发布的 ZIP；不自动重做归档")
    members = intent["members"]
    accepted = []
    for r, p in candidates:
        manifest = _manifest(s, [(r, p)])
        if all(members.get(k) == val for k, val in manifest.items()):
            accepted.append((r, p))
    if not accepted or _manifest(s, accepted) != members:
        raise MoveHold("已发布的 ZIP 与原签名候选不一致")
    return archive_batch(log, s, v, accepted), [r["id"] for r, _ in accepted]
