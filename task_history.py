"""Append-only signed task journal. Originals never get unlinked."""

import hashlib
import os
import time
import uuid
from pathlib import Path

import archive
import task_agent as agent
from catalog import allowed, is_history_path
from physical import MoveHold, exists, fingerprint, safe_root


def journal():
    root = archive.STORE / "physical-history"
    archive.STORE.mkdir(exist_ok=True)
    safe_root(archive.STORE)
    root.mkdir(exist_ok=True)
    return safe_root(root)


def records():
    root = archive.STORE / "physical-history"
    if not exists(root):
        return []
    return sorted(safe_root(root).glob("*.intent"), reverse=True)


def mark(p):
    safe_root(p.parent)
    if not exists(p):
        return ""
    before = fingerprint(p)
    with p.open("rb") as f:
        value = hashlib.file_digest(f, "sha256").hexdigest()
    if fingerprint(p) != before:
        raise MoveHold("文件版本变化")
    return value


def vault(parent):
    safe_root(parent)
    folder = parent / ".atlas-recovery"
    folder.mkdir(exist_ok=True)
    return safe_root(folder) / (uuid.uuid4().hex + ".bak")


def text_format(path):
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
        try:
            text = raw.decode(encoding)
        except UnicodeDecodeError as exc:
            raise MoveHold("无法识别文稿编码") from exc
    else:
        try:
            encoding, text = "utf-8", raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                encoding, text = "gb18030", raw.decode("gb18030")
            except UnicodeDecodeError as exc:
                raise MoveHold("无法识别文稿编码") from exc
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        newline = "\r\n"
    elif "\r" in text and "\n" not in text:
        newline = "\r"
    else:
        newline = "\n"
    return encoding, newline


def encode_edit(path, content):
    encoding, newline = text_format(path)
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    if newline != "\n":
        text = text.replace("\n", newline)
    try:
        return text.encode(encoding)
    except UnicodeEncodeError:
        return text.encode("utf-8")


def latest():
    for p in records():
        if exists(p.with_suffix(".accepted")):
            break
        if not exists(p.with_suffix(".undone")) and not exists(
            p.with_suffix(".aborted")
        ):
            return p
    return None


def resolve(path, accept=False):
    if path != latest() or not path:
        raise MoveHold("只能处理最近未确认变更")
    op = agent.read(path)
    old, new = Path(op["old"]), Path(op["new"])
    safe_root(old.parent)
    safe_root(new.parent)
    if not accept and not exists(path.with_suffix(".done")):
        if op["kind"] == "edit" and not exists(old) and mark(new) == op["before"]:
            new.rename(old)
            agent.save(
                path.with_suffix(".undone"), {"record": path.name, "time": time.time()}
            )
            return
        if (
            op["kind"] in ("move", "rename", "delete", "edit")
            and mark(old) == op["before"]
            and not exists(new)
        ):
            agent.save(
                path.with_suffix(".undone"), {"record": path.name, "time": time.time()}
            )
            return
        if op["kind"] in ("write", "pack") and not exists(new):
            agent.save(
                path.with_suffix(".undone"), {"record": path.name, "time": time.time()}
            )
            return
    if not accept:
        if op["kind"] in ("write", "pack"):
            if mark(new) != agent.read(path.with_suffix(".done"))["after"]:
                raise MoveHold("成品已变化，保留现场")
            new.rename(vault(new.parent))
        elif op["kind"] == "edit":
            if mark(old) != op["after"] or mark(new) != op["before"]:
                raise MoveHold("文件已变化，保留现场")
            backup = vault(old.parent)
            old.rename(backup)
            try:
                new.rename(old)
            except OSError:
                if not exists(old):
                    backup.rename(old)
                raise
        else:
            if exists(old) or mark(new) != op["before"]:
                raise MoveHold("原位占用或版本变化")
            new.rename(old)
    agent.save(
        path.with_suffix(".accepted" if accept else ".undone"),
        {"record": path.name, "time": time.time()},
    )


def apply(files, a):
    files.check()
    kind = a["tool"]
    if kind == "undo":
        path = latest()
        if not path or path not in getattr(files, "changes", []):
            raise MoveHold("本轮没有可撤回操作")
        resolve(path)
        return dict(after="已回退 " + path.stem)
    if kind == "write":
        agent.check_name(a.get("name"))
        old = files.source / a["name"]
        if exists(old):
            raise MoveHold("已存在，请选择编辑")
    elif kind == "pack":
        old = files.source
    else:
        old = files.get(a.get("id"))
        if (
            not old.is_relative_to(files.source)
            or not old.is_file()
            or not allowed(old)
            or is_history_path(str(old))
        ):
            raise MoveHold("只处理选定项目内普通文件")
        files.select([a["id"]])
    new = old
    if kind in ("move", "rename"):
        agent.check_name(a.get("name"))
        parent = files.dest if kind == "move" else old.parent
        if not parent:
            raise MoveHold("缺少目标目录")
        new = parent / a["name"]
        if old.suffix.lower() != new.suffix.lower():
            raise MoveHold("改名或移动须保留扩展名")
        if exists(new):
            raise MoveHold("目标已占用，不覆盖")
        if old.stat().st_dev != parent.stat().st_dev:
            raise MoveHold("只支持同卷移动")
    if kind in ("delete", "edit"):
        new = vault(old.parent)
    data = b""
    if kind in ("write", "edit"):
        content = a.get("content")
        if (
            old.suffix.lower() not in {".md", ".txt", ".csv", ".tex", ".rst"}
            or not isinstance(content, str)
            or not content.strip()
        ):
            raise MoveHold("仅支持非空文本文稿")
        data = encode_edit(old, content) if kind == "edit" else content.encode("utf8")
    root = journal()
    path = root / f"{time.time_ns()}-{uuid.uuid4().hex}.intent"
    created_batch = None
    if kind == "pack":
        fresh_batch = not files.batch
        new = files.out() / f"pack-{files.step:02}" / "归集.zip"
        if fresh_batch:
            created_batch = files.batch
    before = mark(old) if kind != "pack" else ""
    op = dict(
        kind=kind,
        old=str(old),
        new=str(new),
        before=before,
        after=hashlib.sha256(data).hexdigest() if data else "",
    )
    agent.save(path, op)
    changed = False
    restored = True
    tmp = None
    try:
        if kind == "pack":
            result = files.run(a)
            changed = True
        else:
            files.check()
            if kind != "write" and (files.get(a["id"]) != old or mark(old) != before):
                raise MoveHold("执行前版本变化")
            if data:
                tmp = vault(old.parent)
                with tmp.open("xb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                if mark(tmp) != op["after"]:
                    raise MoveHold("写入校验失败")
            if kind != "write":
                old.rename(new)
                changed = True
            if data:
                try:
                    tmp.rename(old)
                except OSError:
                    if kind == "edit" and not exists(old):
                        try:
                            new.rename(old)
                        except OSError:
                            restored = False
                        else:
                            restored = True
                            changed = False
                    elif kind == "write" and not exists(old):
                        restored = True
                        changed = False
                    else:
                        restored = False
                    raise
                changed = True
            if kind in ("move", "rename", "edit"):
                target = old if kind == "edit" else new
                files.refs[a["id"]] = (target, agent.checked(target))
                files.digests.pop(a["id"], None)
            result = dict(
                before=files.label(old) if kind != "write" else "新建",
                after="已备份隔离"
                if kind == "delete"
                else files.label(old if data else new),
            )
        agent.save(
            path.with_suffix(".done"),
            dict(after=mark(new) if kind == "pack" else op["after"]),
        )
    except Exception as exc:
        if not changed and restored:
            try:
                agent.save(
                    path.with_suffix(".aborted"),
                    {"reason": type(exc).__name__, "time": time.time()},
                )
            except Exception:
                pass
            if tmp is not None and exists(tmp):
                try:
                    tmp.unlink()
                except OSError:
                    pass
            if created_batch is not None and exists(created_batch):
                try:
                    created_batch.rmdir()
                except OSError:
                    pass
                else:
                    if files.batch == created_batch:
                        files.batch = None
                        files.batch_id = None
        raise
    if not hasattr(files, "changes"):
        files.changes = []
    files.changes.append(path)
    return result
