import statistics
import tempfile
import time
from pathlib import Path

import archive
import atlas_cli
import catalog
from catalog import Catalog, Entry
from workspace import Workspace


def bench(label, f, n=5):
    times = []
    for _ in range(n):
        t = time.perf_counter()
        f()
        times.append(time.perf_counter() - t)
    print(label, round(statistics.median(times) * 1000, 1))


with tempfile.TemporaryDirectory(dir=catalog.APP.parent) as td:
    root = Path(td) / "data"
    root.mkdir()
    archive.STORE = Path(td) / "index"
    for i in range(800):
        (root / f"file{i}.md").write_text("example")
    c = catalog.scan([str(root)], [], lambda _: None)
    bench("rescan800", lambda: catalog.scan(c.roots, [], lambda _: None, c), 3)
    c = Catalog(
        roots=[],
        agents=[],
        items=[
            Entry(
                path=str(root / f"demo{i % 20}" / f"file{i}.py"),
                stamp=1700000000000000000,
                n=10,
                kind="other",
                group=str(root / f"demo{i % 20}"),
            )
            for i in range(20000)
        ],
    )
    w = Workspace()
    w.commit(c)
    bench("commit20k", lambda: w.commit(c), 3)
    cache = {}

    def run(tool, **args):
        return atlas_cli.run(tool, args, c, cache=cache)

    run("projects")
    bench("projects20k", lambda: run("projects", q="demo1"))
    bench("broad20k", lambda: run("search", q="file"))
    bench("verify20k", lambda: run("verify", q=c.items[-1].path))
