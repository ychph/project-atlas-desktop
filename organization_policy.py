"""Shared logical-write policy for agents; deliberate owner UI remains separate."""

from hierarchy import forest, options
from physical import MoveHold


def agent_parent(cat, source, target, groups=None):
    """Set an agent-selected parent only if no explicit project pin would change."""
    groups = cat.groups() if groups is None else groups
    if (
        not isinstance(source, str)
        or not isinstance(target, str)
        or source not in groups
    ):
        raise MoveHold("无效项目归属")
    if source in cat.parents:
        if cat.parents[source] == target:
            return False
        raise MoveHold("项目归属已有明确决定；只有用户可以手动改变")
    parents = forest(groups, cat.parents)
    if target not in options(parents, source):
        raise MoveHold("无效或会形成循环的项目归属")
    cat.parents[source] = target
    return True


def agent_link(cat, path, target, groups=None):
    """Never replace an explicit file owner; linking an unassigned file is allowed."""
    groups = cat.groups() if groups is None else groups
    if not isinstance(target, str) or target not in groups:
        raise MoveHold("无效文件归属")
    if path in cat.links:
        if cat.links[path] == target:
            return False
        raise MoveHold("文件归属已有明确决定；只有用户可以手动改变")
    cat.links[path] = target
    return True
