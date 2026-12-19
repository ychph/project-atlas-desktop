"""Manual cross-device indexing; isolated from the original Project Atlas workspace."""

import hashlib
import json
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

import device_worker as worker

STALE_SECONDS = 24 * 3600
ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
HHEX = re.compile(r"[0-9a-f]{64}")
MAX_SELECTION = 160
MAX_FULL_BYTES = 512 * 1024**2


@dataclass(frozen=True)
class Device:
    name: str
    os: str
    root: str
    ssh: str = ""
    root_dirs: tuple = ()
    family: str = ""

    @property
    def physical_device(self):
        return self.ssh.casefold() or "@local"

    @property
    def key(self):
        values = (self.name, self.os, self.root, self.ssh)
        return hashlib.sha256(
            repr(values + (self.root_dirs,) if self.root_dirs else values).encode()
        ).hexdigest()


def load_devices(path):
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, list) or len(data) > 20:
        raise ValueError("devices.json 应为设备列表，最多 20 台")
    result = []
    for item in data:
        if not isinstance(item, dict) or set(item) - {
            "name",
            "os",
            "root",
            "ssh",
            "root_dirs",
            "family",
        }:
            raise ValueError(
                "设备配置只接受 name / os / root / ssh / root_dirs / family"
            )
        name, system, root, ssh = (
            item.get(k, "") for k in ("name", "os", "root", "ssh")
        )
        if not all(isinstance(v, str) for v in (name, system, root, ssh)):
            raise ValueError("设备配置的各字段都应为文本")
        if not name.strip() or len(name) > 120 or system not in {"windows", "linux"}:
            raise ValueError("填写设备名，系统填写 windows 或 linux")
        native = PureWindowsPath if system == "windows" else PurePosixPath
        parsed = native(root)
        if not parsed.is_absolute() or parsed.parent == parsed or ".." in parsed.parts:
            raise ValueError("设备范围必须是明确的绝对项目目录，不接受磁盘或系统根目录")
        if system == "windows" and parsed.drive.startswith("\\\\"):
            raise ValueError("Windows 范围请使用本机盘符，不接收 UNC 目录")
        if ssh and not ALIAS.fullmatch(ssh):
            raise ValueError("SSH 仅接受已配置的主机别名")
        if any(d.name == name for d in result):
            raise ValueError("设备名称不可重复")
        dirs = item.get("root_dirs", [])
        if not isinstance(dirs, list) or any(
            not isinstance(n, str)
            or not n
            or n.startswith(".")
            or "/" in n
            or "\\" in n
            for n in dirs
        ):
            raise ValueError("root_dirs 只接受一级子目录名称")
        family = item.get("family", "")
        if not isinstance(family, str) or len(family.strip()) > 48:
            raise ValueError("family 应为不超过 48 字的项目分组名称")
        result.append(
            Device(name, system, root, ssh, tuple(sorted(set(dirs))), family.strip())
        )
    if len(
        {
            (d.physical_device, d.root.casefold() if d.os == "windows" else d.root)
            for d in result
        }
    ) != len(result):
        raise ValueError("同一设备与目录不应重复配置")
    return result


def project_family(device):
    if device.family:
        return device.family
    return "未分类"


def organize_snapshots(snapshots, by_family=False):
    groups = {}
    for device, status, stamp, _ in snapshots:
        key = project_family(device) if by_family else (device.ssh.casefold() or "本机")
        groups.setdefault(key, []).append((device, status, stamp))
    return [
        (key, sorted(rows, key=lambda r: (r[0].ssh.casefold(), r[0].root.casefold())))
        for key, rows in sorted(
            groups.items(), key=lambda r: (r[0] == "未分类", r[0].casefold())
        )
    ]


def transport(device, mode, records=()):
    request = {
        "os": device.os,
        "root": device.root,
        "mode": mode,
        "records": records,
        "prune_data": bool(device.ssh),
        "root_dirs": device.root_dirs,
    }
    if not device.ssh:
        return worker.handle(request)
    if not ALIAS.fullmatch(device.ssh):
        raise ValueError("无效的 SSH 别名")
    source = Path(worker.__file__).read_text(encoding="utf-8")
    script = (
        "_REQUEST = " + repr(json.dumps(request, ensure_ascii=True)) + "\n" + source
    ).encode()
    command = "python -I -B -" if device.os == "windows" else "python3 -I -B -"
    cp = subprocess.run(
        [
            "ssh",
            "-T",
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "ConnectTimeout=5",
            device.ssh,
            command,
        ],
        input=script,
        capture_output=True,
        timeout=40,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if len(cp.stdout) > 24 * 1024**2:
        raise ValueError("扫描结果超出大小限制")
    return json.loads(cp.stdout)


def _diagnose_error(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return "连接或扫描超时"
    if isinstance(exc, ValueError):
        message = str(exc)
        if "超出" in message:
            return "超出扫描数量或大小限制"
        if "SSH 别名" in message:
            return "SSH 别名无效"
        if "无效" in message:
            return "扫描返回数据无效"
        return "扫描配置或结果无效"
    if isinstance(exc, subprocess.CalledProcessError):
        raw = exc.stderr or b""
        text = (
            raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        ).casefold()
        if (
            "host key verification failed" in text
            or "remote host identification has changed" in text
        ):
            return "SSH 主机密钥校验失败"
        if "permission denied" in text:
            return "SSH 认证或目录权限不足"
        if "could not resolve hostname" in text:
            return "无法解析 SSH 主机"
        if "connection refused" in text:
            return "SSH 连接被拒绝"
        if "python" in text and (
            "not found" in text or "is not recognized" in text or "no such file" in text
        ):
            return "远端缺少 Python 运行环境"
        if "no such file or directory" in text:
            return "目标目录不存在"
        if "network is unreachable" in text or "connection timed out" in text:
            return "网络不可达或连接超时"
        return "无法连接或扫描失败"
    if isinstance(exc, FileNotFoundError):
        return "找不到目标目录或 SSH 程序"
    if isinstance(exc, PermissionError):
        return "目录权限不足"
    return "无法连接或扫描失败"


class DeviceIndex:
    def __init__(self, path, now=time.time):
        self.path = Path(path)
        self.now = now
        self._cache_stamp = None
        self._cache_rows = {}

    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute(
            """CREATE TABLE IF NOT EXISTS device_snapshots(
                 key TEXT PRIMARY KEY, scanned REAL, entries TEXT,
                 failed REAL, reason TEXT)"""
        )
        return db

    def refresh(self, devices, progress, run=transport):
        from contextlib import closing

        for d in devices:
            progress(f"读取 {d.name}…")
            try:
                rows = run(d, "scan")
                if not isinstance(rows, list) or len(rows) > worker.LIMIT:
                    raise ValueError("文件条数超出限制")
                for entry in rows:
                    name, size, stamp = entry
                    if (
                        not isinstance(name, str)
                        or len(name) > 1024
                        or not all(type(v) is int and v >= 0 for v in (size, stamp))
                    ):
                        raise ValueError("扫描返回的数据无效")
                    parsed = PurePosixPath(name)
                    if parsed.is_absolute() or not parsed.parts or ".." in parsed.parts:
                        raise ValueError("扫描返回了无效的相对路径")
                progress(f"保存 {d.name} 的完整索引…")
                with closing(self.connect()) as db, db:
                    db.execute(
                        "INSERT OR REPLACE INTO device_snapshots VALUES (?, ?, ?, NULL, NULL)",
                        (d.key, self.now(), json.dumps(rows, ensure_ascii=True)),
                    )
                self._cache_stamp = None
                self._cache_rows.clear()
            except (OSError, subprocess.SubprocessError, TypeError, ValueError) as exc:
                reason = _diagnose_error(exc)
                with closing(self.connect()) as db, db:
                    db.execute(
                        """INSERT INTO device_snapshots VALUES (?, NULL, '[]', ?, ?)
                               ON CONFLICT(key) DO UPDATE SET failed=excluded.failed, reason=excluded.reason""",
                        (d.key, self.now(), reason),
                    )
                self._cache_stamp = None
                self._cache_rows.clear()

    def snapshots(self, devices):
        from contextlib import closing

        try:
            info = self.path.stat()
        except OSError:
            self._cache_stamp = None
            self._cache_rows.clear()
            return [(d, "未扫描", None, []) for d in devices]
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp != self._cache_stamp:
            self._cache_stamp = stamp
            self._cache_rows.clear()
        missing = [d for d in devices if d.key not in self._cache_rows]
        if missing:
            with closing(self.connect()) as db:
                for d in missing:
                    row = db.execute(
                        "SELECT scanned, entries, reason FROM device_snapshots WHERE key=?",
                        (d.key,),
                    ).fetchone()
                    if row is None:
                        self._cache_rows[d.key] = None
                    else:
                        scanned, entries, reason = row
                        self._cache_rows[d.key] = (scanned, reason, json.loads(entries))
        result = []
        now = self.now()
        for d in devices:
            cached = self._cache_rows.get(d.key)
            if cached is None:
                result.append((d, "未扫描", None, []))
                continue
            scanned, reason, entries = cached
            status = reason or (
                "索引较旧" if now - scanned > STALE_SECONDS else "已索引"
            )
            result.append((d, status, scanned, entries))
        return result

    def search(self, devices, query, limit=300, *, snapshots=None):
        words = query.casefold().split()
        found = []
        cached = self.snapshots(devices) if snapshots is None else snapshots
        for d, status, stamp, rows in cached:
            for n, size, _ in rows:
                if all(w in n.casefold() for w in words):
                    found.append((d, n, size, status, stamp))
                    if len(found) >= limit:
                        return found
        return found

    def duplicates(self, devices, query, progress, run=transport):
        from collections import defaultdict

        budget = MAX_SELECTION
        grouped = defaultdict(list)
        words = query.casefold().split()
        for d, _, _, rows in self.snapshots(devices):
            for n, size, stamp in rows:
                if 0 < size <= worker.MAX_BYTES and all(
                    w in n.casefold() for w in words
                ):
                    grouped[size].append((d, (n, size, stamp)))
        candidates = [
            item
            for size, group in sorted(grouped.items(), reverse=True)
            if len({d.physical_device for d, _ in group}) > 1
            for item in group
        ]
        capped = len(candidates) > budget
        failures = set()

        def hashes(items, mode):
            by_device = defaultdict(list)
            for d, entry in items:
                by_device[d].append(entry)
            out = defaultdict(list)
            for d, entries in by_device.items():
                progress(
                    f"{d.name} · {'读取采样' if mode == 'sample' else '比对全文指纹'}…"
                )
                try:
                    pairs = dict(run(d, mode, entries))
                except (OSError, subprocess.SubprocessError, TypeError, ValueError):
                    failures.add(d.name)
                    continue
                for e in entries:
                    signature = pairs.get(e[0])
                    if isinstance(signature, str) and HHEX.fullmatch(signature):
                        out[(e[1], signature)].append((d, e))
                    else:
                        failures.add(d.name)
            return [
                group
                for group in out.values()
                if len({d.physical_device for d, _ in group}) > 1
            ]

        sample = hashes(candidates[:budget], "sample")
        pending = []
        total = 0
        for group in sample:
            cost = sum(e[1] for _, e in group)
            if total + cost > MAX_FULL_BYTES:
                capped = True
                continue
            pending.extend(group)
            total += cost
        verified = hashes(pending, "full")
        return verified, sorted(failures), capped
