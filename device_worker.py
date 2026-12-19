"""Read-only scanner used locally and streamed to configured hosts over SSH."""

import hashlib
import json
import os
import stat
import time
from pathlib import Path

LIMIT = 25000
SKIP = {".git", ".ssh", "node_modules", "__pycache__"}
CACHES = {
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    "__pycache__",
}
DATA_DIRS = {
    "data",
    "dataset",
    "datasets",
    "checkpoints",
    "weights",
    "wandb",
    "tensorboard",
    "runs",
}
SENSITIVE = {".pem", ".key", ".pfx", ".p12", ".kdbx", ".env"}
CHUNK = 65536
MAX_BYTES = 64 * 1024**2


def traversable(st):
    # Skip Windows junctions, OneDrive placeholders and POSIX symlinks.
    attrs = getattr(st, "st_file_attributes", 0)
    return not stat.S_ISLNK(st.st_mode) and not attrs & (
        0x400 | 0x1000 | 0x40000 | 0x400000
    )


def permitted(name):
    return (
        not name.startswith(".")
        and name.casefold() not in SKIP
        and Path(name).suffix.casefold() not in SENSITIVE
    )


def in_recycle_bin(path):
    # This source can run standalone on configured Windows hosts.
    if os.name != "nt":
        return False
    reserved = Path.home() / "Atlas回收站"
    return path == reserved or reserved in path.parents


def root_path(value):
    root = Path(value)
    if not root.is_absolute() or root.parent == root or in_recycle_bin(root):
        raise ValueError("explicit non-volume root required")
    for part in (root, *root.parents):
        if not traversable(part.lstat()):
            raise ValueError("linked or offline root")
    return root.resolve(strict=True)


def bucket(stats, kind):
    stats[kind] = stats.get(kind, 0) + 1


def installed_python(folder, dirs, files):
    lower = {os.fsdecode(n).casefold() for n in files}
    if "pyvenv.cfg" in lower:
        return True
    if "conda-meta" in {os.fsdecode(n).casefold() for n in dirs}:
        meta = folder / "conda-meta"
        try:
            if traversable(meta.lstat()) and stat.S_ISREG(
                (meta / "history").lstat().st_mode
            ):
                return True
        except FileNotFoundError:
            pass
    if folder.name.casefold() in {"site-packages", "dist-packages"}:
        parents = {folder.parent.name.casefold(), folder.parent.parent.name.casefold()}
        return "lib" in parents or any(
            n.casefold().endswith((".dist-info", ".egg-info")) for n in dirs
        )
    return False


def walk_allowed(name, stats, prune_data):
    low = name.casefold()
    if low in CACHES:
        bucket(stats, "cache")
        return False
    if prune_data and low in DATA_DIRS:
        bucket(stats, "data")
        return False
    return permitted(name)


def scan_windows(root, stats, prune_data, root_dirs):
    stack = [root]
    records = []
    while stack:
        folder = stack.pop()
        with os.scandir(folder) as it:
            entries = list(it)
        if installed_python(
            folder,
            [e.name for e in entries if e.is_dir(follow_symlinks=False)],
            [e.name for e in entries if not e.is_dir(follow_symlinks=False)],
        ):
            bucket(stats, "python_environment")
            continue
        for e in entries:
            if not walk_allowed(
                e.name, stats, prune_data and e.is_dir(follow_symlinks=False)
            ):
                continue
            s = e.stat(follow_symlinks=False)
            if not traversable(s):
                continue
            p = Path(e.path)
            if in_recycle_bin(p):
                bucket(stats, "scope_excluded")
                continue
            if stat.S_ISDIR(s.st_mode):
                if folder == root and root_dirs and e.name not in root_dirs:
                    bucket(stats, "scope_excluded")
                else:
                    stack.append(p)
            elif stat.S_ISREG(s.st_mode):
                records.append(
                    [p.relative_to(root).as_posix(), s.st_size, s.st_mtime_ns]
                )
                if len(records) > LIMIT:
                    raise ValueError("file count exceeds the device scan budget")
    return records


def scan_linux(root, stats, prune_data, root_dirs):
    records = []
    device = root.stat().st_dev

    def incomplete(error):
        raise error

    for folder, dirs, files, dir_fd in os.fwalk(
        root, topdown=True, onerror=incomplete, follow_symlinks=False
    ):
        if installed_python(Path(folder), dirs, files):
            bucket(stats, "python_environment")
            dirs[:] = []
            continue
        selected = []
        for name in dirs:
            if Path(folder) == root and root_dirs and name not in root_dirs:
                bucket(stats, "scope_excluded")
                continue
            if not walk_allowed(name, stats, prune_data):
                continue
            s = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if s.st_dev == device and stat.S_ISDIR(s.st_mode):
                selected.append(name)
        dirs[:] = selected
        for name in files:
            if not permitted(name):
                continue
            s = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if s.st_dev == device and stat.S_ISREG(s.st_mode):
                p = Path(folder) / name
                records.append(
                    [p.relative_to(root).as_posix(), s.st_size, s.st_mtime_ns]
                )
                if len(records) > LIMIT:
                    raise ValueError("file count exceeds the device scan budget")
    return records


def scan(root, stats=None, prune_data=False, root_dirs=()):
    stats = {} if stats is None else stats
    fn = scan_windows if os.name == "nt" else scan_linux
    return fn(root, stats, prune_data, root_dirs)


def hash_records(root, records, full):
    result = []
    dev = root.stat().st_dev
    for name, size, mtime in records:
        try:
            rel = Path(name)
            if (
                not rel.parts
                or rel.is_absolute()
                or any(not permitted(p) or p == ".." for p in rel.parts)
            ):
                continue
            p = root / rel
            if in_recycle_bin(p):
                continue
            if any(
                not traversable(n.lstat()) or n.lstat().st_dev != dev
                for n in (p, *list(p.parents)[: len(rel.parts) - 1])
            ):
                continue
            with p.open("rb") as f:
                s = os.fstat(f.fileno())
                if (
                    not stat.S_ISREG(s.st_mode)
                    or not 0 < size <= MAX_BYTES
                    or (s.st_size, s.st_mtime_ns) != (size, mtime)
                ):
                    continue
                h = hashlib.sha256()
                if full:
                    for chunk in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(chunk)
                else:
                    for offset in (
                        0,
                        max(0, (size - CHUNK) // 2),
                        max(0, size - CHUNK),
                    ):
                        f.seek(offset)
                        h.update(f.read(CHUNK))
                after = os.fstat(f.fileno())
                ending = p.lstat()
                if (after.st_size, after.st_mtime_ns, after.st_ino, after.st_dev) != (
                    size,
                    mtime,
                    s.st_ino,
                    s.st_dev,
                ):
                    continue
                if not traversable(ending) or (
                    ending.st_size,
                    ending.st_mtime_ns,
                    ending.st_ino,
                    ending.st_dev,
                ) != (size, mtime, s.st_ino, s.st_dev):
                    continue
                result.append([name, h.hexdigest()])
        except (OSError, ValueError):
            continue
    return result


def handle(request):
    if request["os"] != ("windows" if os.name == "nt" else "linux"):
        raise ValueError("configured OS does not match scanner")
    root = root_path(request["root"])
    mode = request["mode"]
    if mode == "scan":
        return scan(
            root,
            prune_data=request.get("prune_data", False),
            root_dirs=request.get("root_dirs", ()),
        )
    if mode == "scan_report":
        stats = {}
        start = time.monotonic()
        rows = scan(
            root, stats, request.get("prune_data", False), request.get("root_dirs", ())
        )
        return {
            "rows": rows,
            "skipped": stats,
            "seconds": round(time.monotonic() - start, 3),
        }
    if mode in {"sample", "full"}:
        return hash_records(root, request["records"], mode == "full")
    raise ValueError("unknown mode")


if __name__ == "__main__":
    # device_index.transport prepends the serialized request for SSH execution.
    print(json.dumps(handle(json.loads(_REQUEST)), ensure_ascii=True))  # noqa: F821
