"""Layout/privilege unification + fresh purge robustness."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ggpatcher import pipeline, privilege
from ggpatcher.options import Options
from ggpatcher.paths import Layout


class LayoutTests(unittest.TestCase):
    def test_one_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            layout = Layout.of(td)
            self.assertEqual(layout.root, Path(td).resolve())
            self.assertEqual(layout.kit,
                             layout.root / "work" / "kit-out")
            self.assertEqual(layout.resolve_kit(""), layout.kit)
            self.assertEqual(
                layout.resolve_kit(str(layout.root)), layout.kit
                if (layout.kit / "kit.json").exists()
                else layout.root)

    def test_kit_parent_descends_only_when_real(self):
        with tempfile.TemporaryDirectory() as td:
            layout = Layout.of(td)
            layout.kit.mkdir(parents=True)
            (layout.kit / "kit.json").write_text("{}")
            self.assertEqual(
                layout.resolve_kit(str(layout.root)), layout.kit)
            self.assertEqual(
                layout.resolve_kit(str(layout.build)), layout.kit)
            other = Path(td) / "elsewhere"
            self.assertEqual(layout.resolve_kit(str(other)), other)


class PrivilegeTests(unittest.TestCase):
    def test_unknown_user_fail_closed(self):
        self.assertEqual(privilege.sudo_env_for(""), {})
        self.assertEqual(
            privilege.sudo_env_for("no-such-user-xyz"), {})

    def test_elevation_carries_identity(self):
        cmd = privilege.elevation_command(["echo", "hi"], "")
        self.assertEqual(cmd[:2], ["osascript", "-e"])
        self.assertIn("GG_ORIGINAL_USER=", cmd[2])


class FreshPurgeTests(unittest.TestCase):
    def _work(self, td):
        work = Path(td) / "gg-build"
        (work / "work" / "kit-out").mkdir(parents=True)
        (work / "work" / "kit-out" / "kit.json").write_text("{}")
        (work / "pipeline-state.json").write_text("{}")
        (work / "inputs").mkdir()
        (work / "backup").mkdir()
        (work / "backup" / "esp-backup.tar").write_text("x")
        return work

    def test_purge_keeps_backup(self):
        with tempfile.TemporaryDirectory() as td:
            work = self._work(td)
            removed = pipeline.fresh_purge(work)
            self.assertTrue(
                (work / "backup" / "esp-backup.tar").exists())
            self.assertFalse((work / "work").exists())
            self.assertFalse((work / "inputs").exists())
            self.assertFalse(
                (work / "pipeline-state.json").exists())
            self.assertEqual(
                list(work.glob("*.purge-*")), [])
            self.assertTrue(removed)

    def test_purge_survives_reappearing_entry(self):
        # Finder dropping .DS_Store back mid-delete caused
        # ENOTEMPTY on ~/gg-build/work (2026-12-30).
        with tempfile.TemporaryDirectory() as td:
            work = self._work(td)
            real_rmtree = pipeline.shutil.rmtree
            state = {"done": False}

            def flaky(path, *a, **kw):
                if not state["done"] and Path(path).name.startswith(
                        "work.purge-"):
                    state["done"] = True
                    # Simulate: children deleted, then a new
                    # entry appears before the top rmdir.
                    for child in list(Path(path).iterdir()):
                        real_rmtree(child) if child.is_dir() \
                            else child.unlink()
                    (Path(path) / ".DS_Store").write_text("x")
                    raise OSError(66, "Directory not empty")
                return real_rmtree(path, *a, **kw)

            with mock.patch.object(pipeline.shutil, "rmtree",
                                   flaky):
                pipeline.fresh_purge(work)
            self.assertFalse((work / "work").exists())
            self.assertEqual(list(work.glob("*.purge-*")), [])


class RegistryTests(unittest.TestCase):
    def test_reset_stages_from_registry(self):
        with tempfile.TemporaryDirectory() as td:
            names = [s.name for s in pipeline.reset_stages(
                Options(), Path(td))]
            self.assertEqual(
                names,
                ["gg-config", "assemble", "picker",
                 "boot-profile", "assistant-app"])


if __name__ == "__main__":
    unittest.main()
