"""Tahoe-donor GPU driver selection by CPU + GPU generation."""
import json
import tempfile
import unittest
from pathlib import Path

from ggpatcher import boot_profile as bp
from ggpatcher import gpu_donor as gd

IDEAPAD_CPU = "Intel(R) Core(TM) i5-8250U CPU @ 1.60GHz"


class CpuGenerationTest(unittest.TestCase):
    def test_ideapad_8th_gen_kaby_lake_r(self):
        cpu = gd.cpu_generation(IDEAPAD_CPU)
        self.assertEqual(cpu.generation, 8)
        self.assertEqual(cpu.igpu_family, "intel-kbl")

    def test_generations(self):
        cases = {
            "Intel(R) Core(TM) i7-3770 CPU": (3, "intel-ivb"),
            "Intel(R) Core(TM) i5-6300U CPU": (6, "intel-skl"),
            "Intel(R) Core(TM) i7-7700HQ CPU": (7, "intel-kbl"),
            "Intel(R) Core(TM) i7-8700K CPU": (8, "intel-kbl"),
            "Intel(R) Core(TM) i5-10400 CPU": (10, "intel-icl"),
        }
        for brand, want in cases.items():
            cpu = gd.cpu_generation(brand)
            self.assertEqual(
                (cpu.generation, cpu.igpu_family), want, brand)

    def test_unknown_brand_not_guessed(self):
        cpu = gd.cpu_generation("Some CPU")
        self.assertIsNone(cpu.generation)


class SelectDonorSetTest(unittest.TestCase):
    def test_ideapad_selects_kbl(self):
        plan = gd.select_donor_set(IDEAPAD_CPU, 0x8086, 0x5916)
        self.assertEqual(plan.family, "intel-kbl")
        self.assertEqual(plan.problems, [])
        self.assertTrue(any("KBLGraphicsMTLDriver" in f
                            for f in plan.files))

    def test_cpu_gpu_mismatch_refused(self):
        plan = gd.select_donor_set(
            "Intel(R) Core(TM) i5-6300U CPU", 0x8086, 0x5916)
        self.assertIsNone(plan.family)
        self.assertTrue(plan.problems)

    def test_unknown_gpu_refused(self):
        plan = gd.select_donor_set(IDEAPAD_CPU, 0x8086, 0x9999)
        self.assertIsNone(plan.family)

    def test_incomplete_donor_reported(self):
        with tempfile.TemporaryDirectory() as td:
            plan = gd.select_donor_set(
                IDEAPAD_CPU, 0x8086, 0x5916, Path(td))
            self.assertFalse(plan.complete)
            self.assertTrue(plan.missing)
            self.assertTrue(plan.missing_binaries)

    def test_stage_and_verify_complete_set(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "tahoe"
            for rel in gd.DONOR_SETS["intel-kbl"]:
                d = root / rel / "Contents" / "MacOS"
                d.mkdir(parents=True)
                (d / Path(rel).stem).write_bytes(b"bin")
            for rel in gd.REQUIRED_BINARIES["intel-kbl"]:
                p = root / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(b"bin")
            plan = gd.select_donor_set(
                IDEAPAD_CPU, 0x8086, 0x5916, root)
            self.assertTrue(plan.complete, plan.lines())
            dest = Path(td) / "staged"
            manifest = gd.stage_donor_set(plan, root, dest)
            self.assertEqual(manifest["family"], "intel-kbl")
            self.assertEqual(gd.verify_staged(dest), [])

    def test_stage_refuses_incomplete(self):
        with tempfile.TemporaryDirectory() as td:
            plan = gd.select_donor_set(
                IDEAPAD_CPU, 0x8086, 0x5916, Path(td))
            with self.assertRaises(ValueError):
                gd.stage_donor_set(plan, Path(td),
                                   Path(td) / "out")


def _config(boot_args=""):
    return {
        "Kernel": {"Add": [
            {"BundlePath": "Lilu.kext", "Enabled": True,
             "MaxKernel": "25.99.99"},
            {"BundlePath": "WhateverGreen.kext",
             "Enabled": True, "MaxKernel": "25.99.99"},
        ]},
        "NVRAM": {"Add": {bp.BOOT_ARGS_GUID: {
            "boot-args": boot_args}}},
    }


class BootProfileDonorTest(unittest.TestCase):
    def _args(self, config):
        return config["NVRAM"]["Add"][bp.BOOT_ARGS_GUID][
            "boot-args"].split()

    def test_incomplete_donor_keeps_igfxvesa_and_wegbeta(self):
        new, _ = bp.apply_boot_profile(_config())
        args = self._args(new)
        self.assertIn("-igfxvesa", args)
        self.assertIn("-wegbeta", args)
        for entry in new["Kernel"]["Add"]:
            self.assertEqual(entry["MaxKernel"], "27.99.99")

    def test_complete_donor_removes_igfxvesa(self):
        # Acceleration is opt-in after a confirmed desktop
        # (measured first-boot kernel panic 2026-12-30).
        new, _ = bp.apply_boot_profile(
            _config("-igfxvesa"), gpu_donor_complete=True)
        self.assertIn("-igfxvesa", self._args(new))
        new, _ = bp.apply_boot_profile(
            _config("-igfxvesa"), gpu_donor_complete=True,
            gpu_accelerate=True)
        self.assertNotIn("-igfxvesa", self._args(new))

    def test_idempotent(self):
        new, _ = bp.apply_boot_profile(_config())
        again, report = bp.apply_boot_profile(new)
        self.assertEqual(report.changes, [])


if __name__ == "__main__":
    unittest.main()


class VpxFixupExcludedTest(unittest.TestCase):
    def test_boot_profile_disables_vpxfixup_by_default(self):
        cfg = _config()
        cfg["Kernel"]["Add"].append(
            {"BundlePath": "VPXFixup.kext", "Enabled": True})
        new, _ = bp.apply_boot_profile(cfg)
        en = {e["BundlePath"]: e["Enabled"]
              for e in new["Kernel"]["Add"]}
        self.assertFalse(en["VPXFixup.kext"])

    def test_gg_config_and_slim_exclude_vpxfixup(self):
        from ggpatcher import esp
        tahoe = {"Kernel": {"Add": [
            {"BundlePath": "VPXFixup.kext", "Enabled": True},
            {"BundlePath": "Lilu.kext", "Enabled": True}]}}
        config, report = esp.make_golden_gate_config(tahoe)
        en = {e["BundlePath"]: e["Enabled"]
              for e in config["Kernel"]["Add"]}
        self.assertFalse(en["VPXFixup.kext"])
        self.assertIn("VPXFixup.kext", report.disabled_kexts)
        with tempfile.TemporaryDirectory() as td:
            oc = Path(td)
            for bundle in ("VPXFixup.kext", "Lilu.kext"):
                (oc / "Kexts" / bundle).mkdir(parents=True)
                (oc / "Kexts" / bundle / "x").write_bytes(b"x")
            (oc / "OpenCore.efi").write_bytes(b"x")
            files = [str(f) for f in
                     esp.slim_oc_files(oc, tahoe)]
            self.assertNotIn("Kexts/VPXFixup.kext", files)
            self.assertIn("Kexts/Lilu.kext", files)


class PipelinePythonpathTest(unittest.TestCase):
    def test_runner_carries_pythonpath_across_sudo(self):
        import os
        from unittest import mock
        from ggpatcher import pipeline
        seen = {}

        class Proc:
            returncode = 0

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            return Proc()

        with mock.patch.dict(os.environ,
                             {"PYTHONPATH": "/app/Resources"}), \
                mock.patch.object(pipeline.subprocess, "run",
                                  fake_run):
            pipeline.default_runner(["python3", "-m", "ggpatcher"],
                                    as_user="someone")
        self.assertIn("PYTHONPATH=/app/Resources", seen["cmd"])

    def test_elevation_carries_pythonpath(self):
        import os
        from unittest import mock
        from ggpatcher import pipeline
        with mock.patch.dict(os.environ,
                             {"PYTHONPATH": "/app/Resources"}):
            cmd = pipeline.elevation_command(
                ["python3", "-m", "ggpatcher"], "someone")
        self.assertIn("PYTHONPATH=/app/Resources", cmd[-1])


class AssessEspExistingGgTest(unittest.TestCase):
    def test_existing_gg_tree_counts_as_paid_space(self):
        import plistlib
        from ggpatcher import esp
        with tempfile.TemporaryDirectory() as td:
            efi = Path(td) / "EFI"
            oc = efi / "OC-Tahoe"
            (oc / "Kexts" / "Lilu.kext").mkdir(parents=True)
            (oc / "Kexts" / "Lilu.kext" / "x").write_bytes(
                b"x" * 4096)
            (oc / "OpenCore.efi").write_bytes(b"x" * 4096)
            (oc / "config.plist").write_bytes(plistlib.dumps(
                {"Kernel": {"Add": [
                    {"BundlePath": "Lilu.kext",
                     "Enabled": True}]}}))
            gg = efi / esp.GG_OC_DIR
            gg.mkdir(parents=True)
            (gg / "OpenCore.efi").write_bytes(b"x" * 2 * 1024 * 1024)
            assessment = esp.assess_esp(efi, 8 * 1024 * 1024)
            self.assertTrue(assessment.separate_fits,
                            assessment.render())


class CloneOrFetchTest(unittest.TestCase):
    def test_existing_checkout_is_fetched_not_cloned(self):
        from ggpatcher import pipeline
        cmd = pipeline._clone_or_fetch("https://example.invalid/r",
                                       "/tmp/r")
        self.assertIn("fetch", cmd[-1])
        self.assertIn("clone", cmd[-1])
        self.assertIn("/tmp/r/.git", cmd[-1])


class StageDoneArtifactTest(unittest.TestCase):
    def test_marker_proves_done_but_pending_reruns(self):
        from ggpatcher import pipeline
        with tempfile.TemporaryDirectory() as td:
            work = Path(td)
            (work / "inputs").mkdir()
            stage = pipeline.Stage("fetch-inputs", "x",
                                   marker="inputs")
            state = pipeline.State(work)
            self.assertTrue(pipeline.stage_done(stage, work,
                                                state))
            state.set("fetch-inputs", "pending")
            self.assertFalse(pipeline.stage_done(stage, work,
                                                 state))


class ExtractInstallTest(unittest.TestCase):
    def _fake_tahoe(self, root):
        for rel in gd.DONOR_SETS["intel-kbl"]:
            bundle = root / rel
            (bundle / "Contents/MacOS").mkdir(parents=True)
            (bundle / "Contents/Info.plist").write_text("x")
            (bundle / "Contents/MacOS/libigdmd.dylib") \
                .write_text("x")
        cache = root / ("System/Cryptexes/OS/System/Library/"
                        "dyld/dyld_shared_cache_x86_64h")
        cache.parent.mkdir(parents=True)
        cache.write_bytes(b"cache")
        tool = root / "ipsw"
        tool.write_text(
            "#!/bin/sh\n"
            "out=''; prev=''\n"
            "for a in \"$@\"; do "
            "if [ \"$prev\" = '-o' ]; then out=\"$a\"; fi; "
            "prev=\"$a\"; done\n"
            "for a in \"$@\"; do case \"$a\" in "
            "*/AppleIntelKBLGraphics*) "
            "mkdir -p \"$out\"; "
            "printf 'BIN' > \"$out/$(basename \"$a\")\";; "
            "esac; done\n")
        tool.chmod(0o755)
        return tool

    def test_stage_complete_and_install(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tahoe = root / "tahoe"
            tool = self._fake_tahoe(tahoe)
            plan = gd.select_donor_set(
                IDEAPAD_CPU, 0x8086, 0x5916, tahoe)
            self.assertFalse(plan.complete)
            staged = root / "staged"
            manifest = gd.stage_complete_donor_set(
                plan, tahoe, staged, str(tool))
            self.assertEqual(len(manifest["cache_extracted"]), 2)
            self.assertEqual(gd.verify_staged(staged), [])
            gg = root / "gg"
            version = gg / ("System/Library/CoreServices/"
                            "SystemVersion.plist")
            version.parent.mkdir(parents=True)
            import plistlib
            version.write_bytes(plistlib.dumps(
                {"ProductVersion": "27.2.1"}))
            lines = gd.install_donor_set(staged, gg)
            self.assertEqual(len(lines), 2)
            mtl = gg / gd.CACHE_BINARIES["intel-kbl"][0]
            self.assertEqual(mtl.read_text(), "BIN")

    def test_install_refuses_non_gg(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tahoe = root / "tahoe"
            tool = self._fake_tahoe(tahoe)
            plan = gd.select_donor_set(
                IDEAPAD_CPU, 0x8086, 0x5916, tahoe)
            staged = root / "staged"
            gd.stage_complete_donor_set(
                plan, tahoe, staged, str(tool))
            with self.assertRaises(ValueError):
                gd.install_donor_set(staged, root / "nope")


class SealedGuardOverlayTest(unittest.TestCase):
    def _staged(self, root):
        tahoe = root / "tahoe"
        tool = ExtractInstallTest()._fake_tahoe(tahoe)
        plan = gd.select_donor_set(IDEAPAD_CPU, 0x8086, 0x5916,
                                   tahoe)
        staged = root / "staged"
        gd.stage_complete_donor_set(plan, tahoe, staged, str(tool))
        return staged

    def test_install_refuses_sealed_system(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = self._staged(root)
            gg = root / "gg"
            version = gg / ("System/Library/CoreServices/"
                            "SystemVersion.plist")
            version.parent.mkdir(parents=True)
            import plistlib
            version.write_bytes(plistlib.dumps(
                {"ProductVersion": "27.2.1"}))
            (gg / ".fseventsd").mkdir()
            with self.assertRaises(ValueError):
                gd.install_donor_set(staged, gg)

    def test_overlay_writes_patch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            staged = self._staged(root)
            lines = gd.write_donor_overlay(staged, root / "patches")
            self.assertEqual(len(lines), 1)
            patch = json.loads((root / "patches" /
                "golden-gate-gpu-donor-intel-kbl" /
                "patch.json").read_text())
            self.assertEqual(patch["stage"], "oclp-hook")
            self.assertEqual(len(patch["files"]), 2)


class SnapshotRollbackTest(unittest.TestCase):
    TEXT = """Snapshots for disk1s2 (2 found)
|
+-- 88BB6A93-0720-4284-AA94-BCFFD2E89875
|   Name:        com.apple.bless.E5D1
|   XID:         191
|   Purgeable:   Yes
|
+-- 1C8B7AAA-95CB-4BA2-9A5B-E6F7EEA8B052
    Name:        com.apple.bless.0A35
    XID:         366 (Will root to (boot from) this snapshot)
    Purgeable:   Yes
"""

    def test_parse_and_rollback_target(self):
        from ggpatcher import gpu_donor
        snaps = gpu_donor.parse_snapshots(self.TEXT)
        self.assertEqual(len(snaps), 2)
        self.assertTrue(snaps[1]["boot"])
        target = gpu_donor.rollback_target(snaps)
        self.assertEqual(
            target["uuid"],
            "88BB6A93-0720-4284-AA94-BCFFD2E89875")

    def test_rollback_refuses_boot_snapshot(self):
        from ggpatcher import gpu_donor
        snaps = gpu_donor.parse_snapshots(self.TEXT)
        with self.assertRaises(ValueError):
            gpu_donor.rollback_target(
                snaps, "1C8B7AAA-95CB-4BA2-9A5B-E6F7EEA8B052")
