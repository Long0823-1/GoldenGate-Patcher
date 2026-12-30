import contextlib
import io
import json
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from ggpatcher import cli, upstream  # noqa: E402
from ggpatcher.options import Options  # noqa: E402

ROOT = Path(__file__).parent.parent
PINS = upstream.load_pins(ROOT / "upstream-pins.json")


def run_cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = cli.main(argv)
    return rc, out.getvalue(), err.getvalue()


class CliTest(unittest.TestCase):
    def test_plan_ok_and_refused(self):
        rc, out, _ = run_cli(["plan", "--size-gib", "80",
                              "--container-gib", "240", "--free-gib", "120"])
        self.assertEqual(rc, 0)
        self.assertIn("resizeContainer", out)
        rc, out, _ = run_cli(["plan", "--size-gib", "80",
                              "--container-gib", "100", "--free-gib", "10"])
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED", out)

    def test_preflight_renders(self):
        rc, out, _ = run_cli(["preflight"])
        self.assertIn(rc, (0, 1))
        self.assertIn("arch", out)

    def test_install_dry_run_shows_plan_and_gate(self):
        rc, out, _ = run_cli(
            ["install", "--container", "disk5", "--esp-device", "disk0s1",
             "--tahoe-container-gib", "240", "--tahoe-free-gib", "120"])
        self.assertEqual(rc, 0)
        self.assertIn("Partition plan:", out)
        self.assertIn("addPartition", out)
        self.assertIn("GATE: --execute would stop", out)
        self.assertIn("Nothing was written", out)

    def test_install_execute_gate_stops_before_write(self):
        rc, _, err = run_cli(
            ["install", "--container", "disk5", "--esp-device", "disk0s1",
             "--execute", "--confirm-container", "disk5"])
        self.assertEqual(rc, 3)
        self.assertIn("Stopping before any write", err)

    def test_install_execute_requires_confirm_and_container(self):
        rc, _, _ = run_cli(["install", "--container", "disk5",
                            "--esp-device", "disk0s1", "--execute"])
        self.assertEqual(rc, 2)
        rc, _, _ = run_cli(["install", "--execute",
                            "--confirm-container", "disk5"])
        self.assertEqual(rc, 2)

    def test_usb_dry_and_gate(self):
        rc, out, _ = run_cli(["usb", "--usb-device", "disk4"])
        self.assertEqual(rc, 0)
        self.assertIn("disk4", out)
        rc, _, err = run_cli(["usb", "--usb-device", "disk4", "--execute",
                              "--confirm-device", "disk4"])
        self.assertEqual(rc, 3)
        rc, _, _ = run_cli(["usb", "--execute"])
        self.assertEqual(rc, 2)  # device never guessed

    def test_options_json_gui_schema(self):
        # Keys exactly as the SwiftUI app encodes them.
        data = {"mode": "partition", "size_gib": 80, "gpu_family": "auto",
                "kit": "", "esp_device": "disk0s1", "container": "disk5",
                "partition_name": "Golden Gate", "usb_device": "",
                "esp_dir": "", "basesystem": "", "work": "",
                "config_mode": "separate", "whole_disk": "disk0",
                "tahoe_container": "disk0s2", "tahoe_container_gib": 240,
                "tahoe_free_gib": 120}
        opts = Options.from_dict(data)
        self.assertEqual(opts.validate(), [])


class UpstreamTest(unittest.TestCase):
    def test_pins_file_shape(self):
        for name in upstream.PIN_NAMES:
            self.assertEqual(len(PINS[name]["commit"]), 40)
            self.assertIn("github.com", PINS[name]["url"])

    def test_kit_without_recorded_commit_is_a_problem(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "kit.json").write_text(json.dumps(
                {"capabilities": {"partition_target": True}}))
            problems = upstream.kit_commit_problems(Path(d), PINS)
            self.assertTrue(any("hao_runtime_commit" in p
                                for p in problems))

    def test_kit_matching_pins_is_clean(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "kit.json").write_text(json.dumps({
                "hao_runtime_commit": PINS["hao-runtime"]["commit"],
                "hao_patcher_commit": PINS["hao-patcher"]["commit"][:12],
            }))
            self.assertEqual(upstream.kit_commit_problems(Path(d), PINS), [])

    def test_kit_stale_commit_is_a_problem(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "kit.json").write_text(json.dumps(
                {"hao_runtime_commit": "0" * 40}))
            problems = upstream.kit_commit_problems(Path(d), PINS)
            self.assertTrue(any("rebuild the kit" in p for p in problems))

    def test_check_current_update_unknown(self):
        heads = {PINS[n]["url"]: PINS[n]["commit"]
                 for n in upstream.PIN_NAMES}
        statuses = upstream.check_upstream(
            PINS, head_fn=lambda url: heads[url],
            compare_fn=lambda *a: [])
        self.assertEqual(upstream.check_exit_code(statuses), 0)

        statuses = upstream.check_upstream(
            PINS, head_fn=lambda url: "f" * 40,
            compare_fn=lambda repo, base, head: ["abc123 subject"])
        self.assertEqual(upstream.check_exit_code(statuses), 1)
        self.assertIn("要対応", statuses[0].render())
        self.assertIn("abc123 subject", statuses[0].render())

        def boom(url):
            raise OSError("network unreachable")
        statuses = upstream.check_upstream(PINS, head_fn=boom)
        self.assertEqual(upstream.check_exit_code(statuses), 2)
        self.assertIn("UNKNOWN", statuses[0].render())


class BundleTest(unittest.TestCase):
    def test_info_plist(self):
        with open(ROOT / "app/Info.plist", "rb") as f:
            plist = plistlib.load(f)
        self.assertEqual(plist["CFBundleExecutable"], "GoldenGatePatcher")
        self.assertEqual(plist["CFBundlePackageType"], "APPL")

    def test_build_script_bundles_core(self):
        script = (ROOT / "scripts/build-app.sh").read_text()
        for needle in ("swift build -c release", "Contents/Resources",
                       "src/ggpatcher", "upstream-pins.json", "codesign"):
            self.assertIn(needle, script)


if __name__ == "__main__":
    unittest.main()


class MeasuredIdeaPadTest(unittest.TestCase):
    """IdeaPad 320 measured 2026-12-29: Tahoe 26.7.5, UHD 620 0x5916,
    SIP filesystem protections disabled, boot-args without AMFI flag,
    ESP 97MiB/35MiB free, Tahoe container 254.4GB/219.1GB free."""

    def test_uhd620_5916_classified(self):
        from ggpatcher import gpu
        g = gpu.classify(0x8086, 0x5916)
        self.assertEqual(g.family, "intel-kbl")
        self.assertEqual(g.name, "Intel UHD Graphics 620")
        pack = json.loads((ROOT / "packs/gpu/intel-kbl.json").read_text())
        self.assertIn("8086:5916", pack["device_ids"])

    def test_amfi_missing_detected(self):
        from ggpatcher import preflight
        args = preflight.parse_boot_args(
            "boot-args\t-btleadv darkwake=0 unfairgva=4")
        self.assertNotEqual(args.get("amfi_get_out_of_my_way"), "1")
        self.assertTrue(preflight.parse_csrutil(
            "Filesystem Protections: disabled"))
        self.assertTrue(preflight.is_tahoe(
            preflight.parse_sw_vers("ProductVersion:\t26.7.5")))

    def test_plan_fits_measured_container(self):
        rc, out, _ = run_cli(["plan", "--size-gib", "80", "--disk", "disk0",
                              "--container", "disk1s1",
                              "--container-gib", "254",
                              "--free-gib", "219"])
        self.assertEqual(rc, 0)
        self.assertIn("addPartition", out)

    def _fake_efi(self, root):
        import plistlib
        efi = Path(root) / "EFI"
        oc = efi / "OC"
        (oc / "Drivers").mkdir(parents=True)
        (oc / "Kexts" / "VirtualSMC.kext" / "Contents" / "MacOS").mkdir(
            parents=True)
        (oc / "Kexts" / "AppleIntelCPUPowerManagement.kext").mkdir(
            parents=True)
        (oc / "Resources").mkdir()
        (oc / "Tools").mkdir()
        (oc / "OpenCore.efi").write_bytes(b"x" * 1000)
        (oc / "Drivers" / "OpenRuntime.efi").write_bytes(b"x" * 1000)
        (oc / "Drivers" / "Unused.efi").write_bytes(b"x" * 500000)
        (oc / "Resources" / "big.bin").write_bytes(b"x" * 500000)
        (oc / "Tools" / "OpenShell.efi").write_bytes(b"x" * 500000)
        config = {
            "Kernel": {"Add": [
                {"BundlePath": "VirtualSMC.kext", "Enabled": True},
                {"BundlePath": "AppleIntelCPUPowerManagement.kext",
                 "Enabled": True}],
                "Quirks": {}},
            "UEFI": {"Drivers": [
                {"Path": "OpenRuntime.efi", "Enabled": True}]},
            "ACPI": {"Add": []},
            "Misc": {"Entries": [], "Tools": [
                {"Path": "OpenShell.efi", "Enabled": True}]},
            "PlatformInfo": {"Generic": {"SystemSerialNumber": "X"}},
        }
        (oc / "config.plist").write_bytes(plistlib.dumps(config))
        return efi

    def test_slim_separate_tree_and_esp_assessment(self):
        from ggpatcher import esp
        with tempfile.TemporaryDirectory() as d:
            efi = self._fake_efi(d)
            # 35MiB free like the measured ESP: slim fits, full doesn't
            # matter -- recommendation stays separate only if slim fits.
            a = esp.assess_esp(efi, 35 * 1024 * 1024)
            self.assertTrue(a.separate_fits)
            self.assertLess(a.slim_bytes, a.full_bytes // 10)
            tight = esp.assess_esp(efi, 1024)
            self.assertFalse(tight.separate_fits)
            self.assertEqual(tight.recommendation, "merge")
            report = esp.install_separate_config(efi, "intel-kbl", 0x5916,
                                                 backup=False)
            gg = efi / "OC-GoldenGate"
            self.assertTrue((gg / "OpenCore.efi").is_file())
            self.assertTrue((gg / "Drivers" / "OpenRuntime.efi").is_file())
            self.assertFalse((gg / "Resources").exists())
            self.assertFalse((gg / "Tools").exists())
            self.assertFalse(
                (gg / "Kexts" / "AppleIntelCPUPowerManagement.kext").exists())
            self.assertFalse(report.chainload_removed)
            self.assertIsNone(report.refind)
