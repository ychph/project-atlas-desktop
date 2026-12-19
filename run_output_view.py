"""Display-only presentation for known project run-output directories."""

import os
from pathlib import Path


def partition(app, project, entries):
    """Fold only the output directory of an explicitly selected project."""
    root = Path(project)
    selected = os.getenv("ATLAS_OUTPUT_PROJECT", "")
    if not root.is_absolute() or not selected or root != Path(selected):
        return None, entries, []
    output = root / "output"
    prefix = str(output) + os.sep
    normalized = os.path.normcase(prefix)
    primary, runs = [], []
    for e in entries:
        # The scanner emits canonical paths. Normalize only for legacy spellings.
        if e.path.startswith(prefix) and ".." not in e.path:
            runs.append(e)
        elif os.path.normcase(os.path.normpath(e.path)).startswith(normalized):
            runs.append(e)
        else:
            primary.append(e)
    return (output, primary, runs) if runs else (None, entries, [])
