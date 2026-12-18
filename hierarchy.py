"""Logical project boundaries are independent of physical placement."""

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
