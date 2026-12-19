import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import archive
import catalog
import shared_env as env
from workspace import Workspace


class EnvironmentTest(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory(dir=catalog.APP.parent)
        self.addCleanup(area.cleanup)
        self.root = Path(area.name) / "workspace"
        self.project = self.root / "client"
        self.runtime = self.root / "shared-runtime"
        for folder in [self.project, self.runtime]:
            folder.mkdir(parents=True)
            (folder / "pyproject.toml").write_text("[project]")
            (folder / "main.py").write_text("pass")
        store = patch.object(archive, "STORE", Path(area.name) / "store")
        store.start()
        self.addCleanup(store.stop)

    def scan(self, old=None):
        return catalog.scan([str(self.root)], [], lambda _: None, old=old)

    def test_automatic_and_exception(self):
        (self.runtime / "pyvenv.cfg").write_text("home=python")
        cat = self.scan()
        self.assertIn(str(self.runtime), cat.environments)
        self.assertNotIn(str(self.runtime), cat.groups())
        self.assertIn(str(self.project), cat.groups())
        env.unmark(cat, str(self.runtime))
        self.assertIn(str(self.runtime), self.scan(cat).groups())

    def test_manual_agent_and_storage(self):
        cat = self.scan()
        k = str(self.runtime)
        env.mark(cat, k, "Agent", suggest=True)
        self.assertIn(k, cat.groups())
        env.mark(cat, k, "Agent")
        self.assertNotIn(k, cat.groups())
        self.assertNotIn(k, cat.environment_suggestions)
        self.assertTrue((self.runtime / "main.py").exists())
        Workspace().commit(cat)
        saved = Workspace().load()
        self.assertNotIn(k, saved.groups())
        new = self.scan(saved)
        self.assertFalse(any(e.p.is_relative_to(self.runtime) for e in new.items))
        env.unmark(new, k)
        self.assertIn(k, self.scan(new).groups())

    def test_shared_links(self):
        target = self.runtime / ".venv"
        target.mkdir()
        (target / "pyvenv.cfg").write_text("home=python")
        link = self.project / ".venv"
        link.mkdir()
        with (
            patch.object(Path, "is_junction", lambda p: p == link),
            patch.object(env.os, "readlink", return_value=str(target)),
        ):
            cat = self.scan()
        self.assertIn(str(link), cat.environments[str(target)]["refs"])
        self.assertIn(str(self.project), cat.groups())
        self.assertIn(str(self.runtime), cat.groups())
        self.assertNotIn(str(target), cat.groups())
