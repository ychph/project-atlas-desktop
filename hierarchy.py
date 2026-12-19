"""Logical project boundaries are independent of physical placement."""

import re
from collections import defaultdict
from pathlib import Path


def forest(groups, confirmed):
    paths = {Path(k): k for k in groups if Path(k).is_absolute()}
    parents = {}
    for g in groups:
        guess = next((paths[p] for p in Path(g).parents if p in paths), "")
        parent = confirmed.get(g, guess)
        parents[g] = parent if parent in groups and parent != g else ""
    # If an old decision and a new physical ancestor conflict, cut the inferred edge.
    for key in parents:
        chain = []
        n = key
        while n:
            if n in chain:
                cycle = chain[chain.index(n) :]
                parents[next((x for x in cycle if x not in confirmed), n)] = ""
                break
            chain.append(n)
            n = parents[n]
    return parents


def descendants(parents, g):
    by = defaultdict(list)
    for k, p in parents.items():
        by[p].append(k)
    result = [g]
    for node in result:
        result.extend(by[node])
    return result


def options(parents, g):
    blocked = set(descendants(parents, g))
    return [""] + sorted(
        k
        for k in parents
        if k not in blocked and (Path(k).is_absolute() or k.startswith("专题 · "))
    )


# Only explicit version, copy and archive suffixes can nominate a sibling.
# An ordinary shared prefix, or just having several ancestors, is insufficient.
_SUFFIX = re.compile(
    r"[\s_.-]+(?:v\d+(?:\.\d+)*|\d+(?:\.\d+)+|(?:副本|copy)(?:\s*\(\d+\))?|"
    r"(?:archive|backup|归档|备份)(?:[-_ ]\d{4}[-_]?\d{2}[-_]?\d{2})?)$",
    re.IGNORECASE,
)


def valid_parent(parents, key, target):
    if key not in parents or not isinstance(target, str):
        return False
    if not target:
        return True
    if target not in parents or not (
        Path(target).is_absolute() or target.startswith("专题 · ")
    ):
        return False
    while target:
        if target == key:
            return False
        target = parents[target]
    return True


def assess(parents, confirmed, recommendations):
    """Return exceptions and available alternatives without creating directory rules."""
    physical = forest(parents, {})
    paths = {Path(g): g for g in parents if Path(g).is_absolute()}
    reasons, alternatives = {}, {}
    for key, current in parents.items():
        if key in confirmed:
            if current != confirmed[key]:
                reasons[key] = (
                    "锁定的上级已不在项目树中或会造成循环，请手动调整或恢复自动归类。"
                )
            continue
        cut = physical[key] != current
        if cut:
            reasons[key] = "按目录归属会和已有锁定形成循环，暂时在顶层展示。"
        target, detail = recommendations.get(key, (None, ""))
        if valid_parent(parents, key, target):
            if target != current:
                reasons[key] = "助手建议的上级与当前归属不同。"
                alternatives[key] = (target, detail)
            # Agreement resolves a name hint, but cannot dismiss a broken tree edge.
            continue
        path = Path(key)
        match = _SUFFIX.search(path.name) if path.is_absolute() else None
        if (
            not match
            or not match.start()
            or cut
            or path.name[: match.start()] in (".", "..")
        ):
            continue
        other = paths.get(path.with_name(path.name[: match.start()]))
        if other != current and valid_parent(parents, key, other):
            reasons[key] = (
                f"同级目录中有「{Path(other).name}」。名称像它的版本、副本或归档，也可以保留当前归属。"
            )
            alternatives[key] = (other, "本地名称匹配，未修改归属。")
    return reasons, alternatives


def prepare_batch(cat, groups, parents, changes):
    """Validate the combined forest and file membership before one workspace commit."""
    if not changes or parents != forest(groups, cat.parents):
        raise ValueError("项目树已变化，请刷新后重试。")
    for key, target in changes.items():
        if key in cat.parents or not valid_parent(parents, key, target):
            raise ValueError("选择中含已锁定、已失效或会形成循环的归属。请重新核对。")
    pins = {**cat.parents, **changes}
    if forest(groups, pins) != {**parents, **changes}:
        raise ValueError("这些建议一起应用会产生循环或改变其他上级，请分开核对。")
    candidate = cat.model_copy(update={"parents": pins})
    updated = candidate.groups()
    if updated.keys() != groups.keys() or any(
        len(rows) != len(updated[k])
        or any(a is not b for a, b in zip(rows, updated[k]))
        for k, rows in groups.items()
    ):
        raise ValueError("锁定会改变项目边界或文件归属，请用「调整层级」单独核对。")
    return candidate


def ordered(parents):
    children = defaultdict(list)
    for k, v in parents.items():
        children[v].append(k)

    def walk(k, depth):
        for n in sorted(
            children[k], key=lambda a: (not Path(a).is_absolute(), a.lower())
        ):
            yield n, depth
            yield from walk(n, depth + 1)

    return list(walk("", 0))
