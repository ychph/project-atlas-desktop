"""Portable manifest and reversible Windows volume transfer."""

import os
import shutil
import uuid
import ctypes
import junction_review as jr
from pathlib import Path
import task_agent as journal
import task_chat as old
import batch_recovery as tx
from physical import safe_root, exists, MoveHold, fingerprint, safe_stat


def portable(snapshot, hashes):
    return {
        name: (None if info[0] == "dir" else [info[2], info[3], hashes[name]])
        for name, info in snapshot.items()
    }


def verify(path, manifest, op=None, linked=False):
    safe_root(path)
    if op and op.get("junction"):
        expected = op["junction"] if linked else None
        snap = jr.scan(path, expected)
        hashes = jr.hashes(path, snap, expected)
    else:
        snap = journal.inspect(path)
        hashes = old.hashes(path, snap)
    if portable(snap, hashes) != manifest:
        raise MoveHold("跨盘文件清单、修改时间或内容不一致，保留现场")
    return snap


def identify(op, path, other):
    if "portable" not in op:
        return tx.identify(op, path, other)
    safe_root(other.parent)
    if exists(other):
        raise MoveHold("原位或目标出现冲突，保留现场")
    verify(path, op["portable"], op, path == Path(op["old"]))


def transfer(src, dst, op, current):
    if not current():
        raise MoveHold("工作索引发生变化")
    if "portable" not in op:
        src.rename(dst)
        return
    manifest = op["portable"]
    binding = op.get("junction")
    restoring = bool(binding and dst == Path(op["old"]))

    def original(path):
        return verify(path, manifest, op, not restoring)

    def copied(path):
        return verify(path, manifest, op, restoring)

    snap = original(src)
    safe_root(dst.parent)
    if exists(dst) or shutil.disk_usage(dst.parent).free < sum(
        v[0] for v in manifest.values() if v
    ):
        raise MoveHold("目标已占用或可用空间不足")
    stage = dst.with_name("Atlas-copy-" + uuid.uuid4().hex)
    hold = src.with_name("Atlas-hold-" + uuid.uuid4().hex)
    stage.mkdir()
    try:
        copy = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileW
        copy.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
        copy.restype = ctypes.c_int
        for name, info in snap.items():
            if not name:
                continue
            a, b = src / name, stage / name
            safe_root(a.parent)
            safe_root(b.parent)
            if info[0] == "dir":
                b.mkdir()
            else:
                if fingerprint(a) != info or safe_stat(a).st_file_attributes & 0x4001:
                    raise MoveHold("文件已变化、只读或加密")
                if not copy(str(a), str(b), 1):
                    raise ctypes.WinError(ctypes.get_last_error())
                with b.open("r+b") as f:
                    os.fsync(f.fileno())
        if restoring:
            import _winapi

            target = safe_root(binding[0])
            info = safe_stat(target)
            if [info.st_dev, info.st_ino] != binding[1:]:
                raise MoveHold("原共享环境已更换，未还原")
            _winapi.CreateJunction(str(target), str(stage / ".venv"))
        copied(stage)
        if original(src) != snap or exists(dst):
            raise MoveHold("复制期间源或目标变化")
        stage.rename(dst)
        copied(dst)
        if not current() or original(src) != snap:
            raise MoveHold("移交前索引或源文件变化，保留两份")
        src.rename(hold)
        try:
            if original(hold) != snap:
                raise MoveHold("原件在移交时变化")
            copied(dst)
        except Exception:
            if not exists(src):
                hold.rename(src)
            raise
        if binding and not restoring:
            if jr.binding(hold) != binding:
                raise MoveHold("联接已变化，停止清理")
            # Windows RemoveDirectory on a junction removes the link, never its target.
            (hold / ".venv").rmdir()
        # Remove only individually verified originals. Never recursively purge a path.
        for name, info in sorted(
            snap.items(), key=lambda item: len(item[0]), reverse=True
        ):
            p = hold / name
            safe_root(p.parent)
            if info[0] == "dir":
                safe_root(p).rmdir()
            elif fingerprint(p) == info:
                p.unlink()
            else:
                raise MoveHold("源文件发生变化")
    except (OSError, ValueError, RuntimeError) as exc:
        extra = next((str(p) for p in (hold, stage, dst) if exists(p)), "")
        raise MoveHold(f"跨盘中断，检查 {extra}。{exc}") from exc
