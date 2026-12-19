"""Exact local Project Atlas recycle-root designation; not a global name heuristic."""

from pathlib import Path

DEFAULT_VAULT = Path.home() / "Atlas回收站"


def reserved(path):
    p = Path(path)
    return p == DEFAULT_VAULT or DEFAULT_VAULT in p.parents
