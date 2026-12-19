"""Fail-closed Windows validation for Project Atlas's bounded legacy-directory recycle flow."""

import ctypes as ct
from ctypes import wintypes as wt
import os
from pathlib import Path
import re
import stat

from batch_organize import RELATIVE_DANGER, not_in_use, version as original_version
from physical import MoveHold, exists, fingerprint, safe_root, safe_stat
from task_agent import check_name, directory, inspect

# Directory archives may be read for direct references only when their formats are
# statically inspectable. Do not silently follow config indirections or paths.
TEXT = {
    ".md",
    ".txt",
    ".rst",
    ".adoc",
    ".json",
    ".toml",
    ".ini",
    ".cfg",
    ".csv",
    ".tsv",
    ".yaml",
    ".yml",
    ".py",
    ".tex",
    ".bib",
    ".xml",
    ".html",
    ".css",
    ".js",
    ".ts",
    ".c",
    ".cpp",
    ".h",
    ".hpp",
    ".java",
    ".ps1",
    ".sh",
    ".cmd",
    ".bat",
    ".sql",
    ".log",
}
ASSET = {".png", ".jpeg", ".jpg", ".gif", ".webp", ".bmp"}
TEXT_NAMES = {
    "readme",
    "license",
    "copying",
    "notice",
    "authors",
    "changes",
    "changelog",
}
REPOSITORY = {".git", ".gitmodules", ".hg", ".svn", ".bzr", ".jj"}
MAYBE_DYNAMIC = re.compile(r"\$\{|\$env:|%[^%\s]+%|\.\.[\\/]", re.I)
LEGACY_PREFIX = re.compile(r"(?i)(?:old|backup|legacy|draft|prototype|旧版)[-_. ]+")
MAX_TREE_ENTRIES = 2000
MAX_SIBLINGS = 500
MAX_TEXT_BYTES = 4 * 1024 * 1024
MAX_ONE_TEXT = 256 * 1024


def volume(path):
    """Identify an existing Windows directory's actual fixed local volume."""
    p = Path(path)
    if (
        os.name != "nt"
        or not p.is_absolute()
        or not re.fullmatch(r"[a-zA-Z]:\\", p.anchor)
    ):
        raise MoveHold("回收站只支持 Windows 本机盘符")
    if p == Path(p.anchor):
        if not stat.S_ISDIR(safe_stat(p).st_mode):
            raise MoveHold("本机固定卷根不可用")
    else:
        p = safe_root(p)
    try:
        kernel = ct.WinDLL("kernel32", use_last_error=True, winmode=0x800)
        drive_type = kernel.GetDriveTypeW
        drive_type.argtypes = (wt.LPCWSTR,)
        drive_type.restype = wt.UINT
        mount = kernel.GetVolumePathNameW
        mount.argtypes = (wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        mount.restype = wt.BOOL
        volume_name = kernel.GetVolumeNameForVolumeMountPointW
        volume_name.argtypes = (wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        volume_name.restype = wt.BOOL
        dos_device = kernel.QueryDosDeviceW
        dos_device.argtypes = (wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        dos_device.restype = wt.DWORD
        device_path = ct.create_unicode_buffer(32768)
        if not dos_device(
            p.drive, device_path, len(device_path)
        ) or not device_path.value.casefold().startswith(chr(92) + "device" + chr(92)):
            raise MoveHold("不允许替代盘符或不能验证的磁盘设备路径")
        if drive_type(p.anchor) != 3:
            raise MoveHold("回收站不支持网络、可移动或未知磁盘")
        mounted = ct.create_unicode_buffer(32768)
        if (
            not mount(str(p), mounted, len(mounted))
            or mounted.value.casefold() != p.anchor.casefold()
        ):
            raise MoveHold("不能验证路径与本机盘符的同一卷；不允许卷挂载点")
        unique = ct.create_unicode_buffer(128)
        if not volume_name(mounted.value, unique, len(unique)):
            raise MoveHold("无法读取 Windows 卷标识")
    except (OSError, AttributeError) as exc:
        raise MoveHold("Windows 卷身份检查不可用") from exc
    guid = unique.value.casefold()
    if not re.fullmatch(r"\\\\\?\\volume\{[0-9a-f-]{36}\}\\", guid):
        raise MoveHold("Windows 卷身份无法验证")
    return guid


def read_text(path, budget, expected=None):
    before = fingerprint(path)
    if expected is not None and before != expected:
        raise MoveHold("待验证文件已变化")
    if before[2] > MAX_ONE_TEXT or before[2] > budget[0]:
        raise MoveHold("依赖检查超过预算；不能确认可回收")
    try:
        with path.open("rb") as fh:
            data = fh.read(before[2] + 1)
        if len(data) != before[2] or fingerprint(path) != before:
            raise MoveHold("读取期间文件已变化；不能确认可回收")
        budget[0] -= len(data)
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = data.decode("utf-16")
        else:
            text = data.decode("utf-8-sig")
        if "\0" in text:
            raise MoveHold("含无法确认的二进制输入；不能自动回收")
        return text
    except (OSError, UnicodeError) as exc:
        raise MoveHold("依赖文件不可可靠读取；不能确认可回收") from exc


def text_kind(path):
    return path.suffix.casefold() in TEXT or path.name.casefold() in TEXT_NAMES


def repo_marker(path):
    with os.scandir(path) as entries:
        for i, item in enumerate(entries, 1):
            if i > MAX_TREE_ENTRIES:
                raise MoveHold("项目根目录过大；无法排除 Git/共享依赖")
            if item.name.casefold() in REPOSITORY:
                return True
    return False


def version(name):
    match = re.fullmatch(r"(.+?)[ _-]([0-9]+(?:[.][0-9]+){1,5})", name)
    return original_version(match[1] + "-v" + match[2] if match else name)


def copy_origin(source):
    name = re.sub(
        r"(?i)(?:[ _.-]+(?:副本|备份|backup|copy)(?:\s*\(\d+\))?)$", "", source.name
    )
    if name and name != source.name and name not in (".", ".."):
        candidate = source.with_name(name)
        if candidate.is_dir():
            return directory(candidate)
    return None


def successor_for(source, own):
    origin = copy_origin(source)
    if origin:
        from task_chat import hashes

        other = inspect(origin)
        if {k: v[0] == "dir" for k, v in own.items()} != {
            k: v[0] == "dir" for k, v in other.items()
        } or hashes(source, own) != hashes(origin, other):
            raise MoveHold("副本与原版内容不同，可能含独立成果")
        return origin
    old_version = version(source.name)
    if not old_version or not old_version[0]:
        raise MoveHold("没有明确项目家族和旧版号")
    choices = []
    with os.scandir(source.parent) as entries:
        for i, item in enumerate(entries, 1):
            if i > MAX_SIBLINGS:
                raise MoveHold("同级候选过多，不能确认新版")
            v = version(item.name)
            if (
                v
                and v[0] == old_version[0]
                and v[1] > old_version[1]
                and not LEGACY_PREFIX.match(item.name)
                and item.is_dir(follow_symlinks=False)
            ):
                choices.append((v[1], Path(item.path)))
    if not choices:
        raise MoveHold("没有明确的更高版号同家族目录")
    # Do not fall back to a lower version if the highest candidate is ambiguous.
    latest = max(v for v, _ in choices)
    matched = [path for v, path in choices if v == latest]
    if len(matched) != 1:
        raise MoveHold("同一家族有多个同号新版，需人工核对")
    successor = directory(matched[0])
    tree = inspect(successor)
    if any(
        rel not in tree or (tree[rel][0] == "dir") != (row[0] == "dir")
        for rel, row in own.items()
    ):
        raise MoveHold("新版缺少旧版的对应文件结构；可能仍是独立分支")
    return successor


def check_references(scope, source, snap):
    # Check a basename as a token, not foo-v1 as a substring of foo-v10.
    # On ambiguous mentions hold rather than attempting static program execution.
    reference = re.compile(
        r"(?<![\w.-])" + re.escape(source.name) + r"(?![\w.-])", re.I
    )
    budget = [MAX_TEXT_BYTES]
    count = 0
    todo = [scope]
    while todo:
        parent = todo.pop()
        if parent == source:
            continue
        safe_root(parent)
        with os.scandir(parent) as entries:
            for item in entries:
                count += 1
                if count > MAX_TREE_ENTRIES:
                    raise MoveHold("选定范围超过依赖检查预算；请单独选择较小范围")
                p = Path(item.path)
                if p == source:
                    continue
                if item.name.casefold() in REPOSITORY:
                    raise MoveHold(
                        "选定范围含 Git/工作树等版本管理信息，不能排除共享依赖"
                    )
                check_name(item.name)  # Hidden/protected content is not read.
                info = safe_stat(p)
                if stat.S_ISDIR(info.st_mode):
                    todo.append(p)
                elif stat.S_ISREG(info.st_mode):
                    if text_kind(p):
                        if reference.search(read_text(p, budget)):
                            raise MoveHold("范围内的项目文件仍提及旧目录；保留原位置")
                    elif p.suffix.casefold() in ASSET:
                        fingerprint(
                            p
                        )  # passive raster, still check it is not a hardlink
                    else:
                        raise MoveHold("范围内含无法验证的文件格式；不能排除外部依赖")
                else:
                    raise MoveHold("存在非普通文件；不能排除外部依赖")
    for relative, ident in snap.items():
        if ident[0] == "dir":
            continue
        p = source / relative
        if text_kind(p):
            content = read_text(p, budget, ident)
            if (
                reference.search(content)
                or RELATIVE_DANGER.search(content)
                or MAYBE_DYNAMIC.search(content)
            ):
                raise MoveHold("旧目录含自身绝对地址、外部路径或运行环境引用")
        elif p.suffix.casefold() not in ASSET:
            raise MoveHold("旧目录含不能确认可搬动的文件")


def _check_candidate(scope, main, source, snapshot):
    """Return the verified successor path; perform no writes or network access."""
    scope, main, source = map(directory, (scope, main, source))
    if (
        source == scope
        or source == main
        or not source.is_relative_to(scope)
        or not main.is_relative_to(scope)
        or main.is_relative_to(source)
    ):
        raise MoveHold("不允许回收已选根或主项目，也不能越出批准范围")
    own = inspect(source)
    if own.get("", [""])[0] != "dir" or own != snapshot:
        raise MoveHold("候选不是目录，或其内容在校验后变化")
    if repo_marker(source) or any(
        exists(p / marker) for p in source.parents for marker in REPOSITORY
    ):
        raise MoveHold("候选属于 Git/工作树或版本管理项目，不能自动回收")
    volume_id = volume(scope)
    if any(volume(p) != volume_id for p in (main, source)):
        raise MoveHold("不能跨卷回收目录")
    successor = successor_for(source, own)
    check_references(scope, source, own)
    not_in_use(source, own)
    if inspect(source) != own or successor_for(source, own) != successor:
        raise MoveHold("回收候选或替代版本变化，重新生成预览")
    return successor


def check_candidate(scope, main, source, snapshot):
    """Expose environmental scan failures as holds; never claim eligibility."""
    try:
        return _check_candidate(scope, main, source, snapshot)
    except OSError as exc:
        raise MoveHold("不能可靠访问候选或依赖；保留原目录") from exc
