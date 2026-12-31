import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ggpatcher import kitbuild, pipeline
from ggpatcher.options import Options


class KitBuildTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        hao = self.work / "hao-patcher"
        for folder in kitbuild.LOCK_FOLDERS:
            (hao / folder).mkdir(parents=True)
        (hao / "release/inputs/golden/26B131/ipsw_27_0").write_text(
            "# comment\nabc123 store/inputs/ipsw/x.ipsw\n")
        (hao / "release/inputs/common/fl").write_text(
            "# hash: without build.json\n"
            "def456 store/artifacts/fl-old/fl\n")
        with mock.patch.object(kitbuild, "python314",
                               return_value="/usr/bin/python3.14"):
            self.kb = kitbuild.KitBuild(self.work)

    def tearDown(self):
        self.tmp.cleanup()

    def test_row_path_and_sha(self):
        self.assertEqual(
            self.kb.row_path("ipsw_27_0"),
            self.work / "hao-patcher/store/inputs/ipsw/x.ipsw")
        self.assertEqual(self.kb.row_sha("ipsw_27_0"), "abc123")

    def test_repin_rewrites_data_line_and_seals(self):
        dest = self.work / "store/artifacts/fl-local-20261231/fl"
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"fl")
        with mock.patch.object(kitbuild, "run") as run, \
                mock.patch.object(self.kb, "lock_check",
                                  return_value=True):
            self.kb.repin("fl", dest)
        text = (self.work / "hao-patcher/release/inputs/common/fl") \
            .read_text()
        self.assertIn("# hash: without build.json", text)
        self.assertIn(
            "- store/artifacts/fl-local-20261231/fl", text)
        seal = run.call_args[0][0]
        self.assertIn("seal", seal)

    def test_made_on_mac_release_json(self):
        # Downloads in place: both must be reclaimed after the
        # phase that reads them, or a small Tahoe container
        # fills mid-donor (2026-12-31 ripatch ENOSPC).
        hao = self.work / "hao-patcher"
        (hao / "release/inputs/25G342/installer").write_text(
            "abc123 store/installers/25G342/InstallAssistant.pkg\n")
        placed = [self.kb.row_path("ipsw_27_0"),
                  self.kb.row_path("installer")]
        originals = [self.work / "inputs" /
                     "UniversalMac_27.2.1_26B131_Restore.ipsw",
                     self.work / "inputs" /
                     "InstallAssistant-25G342.pkg"]
        for path in placed + originals:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        usage = mock.Mock(free=64 << 30)
        with mock.patch.object(kitbuild, "run") as run, \
                mock.patch.object(kitbuild.shutil, "disk_usage",
                                  return_value=usage):
            self.kb.made_on_mac()
        release = json.loads(
            (self.work / "work/RELEASE.json").read_text())
        self.assertEqual(release["assembly"], "generic-26B131")
        self.assertEqual(
            [r["row"] for r in release["made_on_mac"]],
            kitbuild.MADE_ON_MAC_ROWS)
        self.assertEqual(run.call_count, 2)
        only = [[c[0][0][i + 1] for i, a in enumerate(c[0][0])
                 if a == "--only"] for c in run.call_args_list]
        self.assertEqual(
            only, [rows for rows, _ in
                   kitbuild.KitBuild.MADE_ON_MAC_PHASES])
        for cmd in (c[0][0] for c in run.call_args_list):
            self.assertIn("release/make-on-mac", cmd)
            self.assertNotIn("--inputs", cmd)
            self.assertNotIn("--store", cmd)
        for path in placed + originals:
            self.assertFalse(path.exists(), path)

    def test_made_on_mac_refuses_when_donor_would_fill_disk(self):
        usage = mock.Mock(free=1 << 30)
        with mock.patch.object(kitbuild, "run") as run, \
                mock.patch.object(kitbuild.shutil, "disk_usage",
                                  return_value=usage):
            with self.assertRaises(kitbuild.KitBuildError):
                self.kb.made_on_mac()
        # IPSW phase ran and reclaimed; donor phase refused
        # before starting instead of dying inside ripatch.
        self.assertEqual(run.call_count, 1)

    def test_patch_runtime_sdk_compat_o_clofork(self):
        # Tahoe SDK headers lack O_CLOFORK; payload compile died
        # in spawn_pref.c (2026-12-31). Fallback define is added
        # once, idempotently.
        src = self.work / "hao-runtime/src/spawn_pref.c"
        src.parent.mkdir(parents=True)
        src.write_text("#include <fcntl.h>\n"
                       "#define SAFE_OPEN (O_CLOEXEC | O_CLOFORK)\n")
        runtime_c = self.work / "hao-runtime/src/runtime.c"
        runtime_c.write_text(
            "#include <mach-o/dyld.h>\n"
            "void f(void *h) { _dyld_get_dlopen_image_header(h); }\n")
        self.kb.patch_runtime_sdk_compat()
        text = src.read_text()
        self.assertIn("#ifndef O_CLOFORK\n"
                      "#define O_CLOFORK 0x08000000\n"
                      "#endif\n", text)
        self.assertIn(
            "const struct mach_header *"
            "_dyld_get_dlopen_image_header(void *handle);\n",
            runtime_c.read_text())
        self.kb.patch_runtime_sdk_compat()
        self.assertEqual(src.read_text(), text)
        src.write_text("#define SAFE_OPEN (O_CLOEXEC | O_CLOFORK)\n")
        with self.assertRaises(kitbuild.KitBuildError):
            self.kb.patch_runtime_sdk_compat()

    def test_pipeline_kitbuild_stages(self):
        opts = Options(container="disk1", esp_device="disk0s2",
                       work=str(self.work))
        stages = pipeline.stage_plan(opts, self.work)
        names = [s.name for s in stages]
        for step in kitbuild.STEPS:
            self.assertIn(step, names)
            stage = next(s for s in stages if s.name == step)
            self.assertIn("kitbuild", stage.commands[0])
            self.assertIn(step, stage.commands[0])
        flat = " ".join(c for s in stages for cmd in s.commands
                        for c in cmd)
        self.assertNotIn("payload.sh", flat)
        self.assertNotIn("sudo-kc.sh", flat)
        self.assertNotIn("--inputs", flat)


if __name__ == "__main__":
    unittest.main()
