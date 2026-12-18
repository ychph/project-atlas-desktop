"""Short-lived SDK query, bounded by the parent process. No service or HTTP."""

import ctypes as c
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from catalog import APP, allowed


def find(name, roots):
    roots = [r for r in roots if allowed(Path(r))]
    if not roots:
        return []
    exe = APP / "Everything64.dll"
    if (
        hashlib.sha256(exe.read_bytes()).hexdigest()
        != "81b5be18126acd2c2b913f8f4a821e476b18393cdd3debd03387c50afd8db88f"
    ):
        raise RuntimeError()
    sdk = c.WinDLL(str(exe))
    scope = "|".join('"' + r.rstrip("\\") + '\\"' for r in roots)
    sdk.Everything_SetSearchW(f'file: <{scope}> "{name}"')
    sdk.Everything_SetMax(300)
    if not sdk.Everything_QueryW(1):
        raise RuntimeError()
    result = []
    for i in range(sdk.Everything_GetNumResults()):
        buf = c.create_unicode_buffer(32768)
        sdk.Everything_GetResultFullPathNameW(i, buf, len(buf))
        p = Path(buf.value)
        if (
            name.casefold() in p.name.casefold()
            and any(Path(r) in p.parents for r in roots)
            and allowed(p)
        ):
            result.append(str(p))
    return result


def lookup(name, roots):
    if not name.strip() or '"' in name:
        raise ValueError("请输入文件名片段，不包含双引号")
    try:
        p = subprocess.run(
            [sys.executable, "-B", __file__],
            input=json.dumps((name, roots)).encode(),
            capture_output=True,
            timeout=10,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
        return (
            "\n".join(json.loads(p.stdout))
            or "没有匹配项。仅检索所选项目目录，最多 300 个候选。"
        )
    except Exception as ex:
        raise ValueError("Everything 未响应，请使用文件地图内的本地筛选") from ex


if __name__ == "__main__":
    sys.stdout.buffer.write(json.dumps(find(*json.load(sys.stdin.buffer))).encode())
