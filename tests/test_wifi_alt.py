import hashlib
import io
import plistlib
import zipfile
from pathlib import Path

import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).parent.parent / 'src'))
from ggpatcher import boot_profile as bp  # noqa: E402
from ggpatcher import wifi_alt as wa  # noqa: E402


def tahoe(bundle="ForbiddenItlwm.kext", enabled=True):
    return {"Kernel": {"Add": [
        {"BundlePath": bundle, "Enabled": enabled}]}}


class WifiAltTest(unittest.TestCase):
    def test_infer_from_tahoe(self):
        assert wa.infer_wifi_alt(tahoe()) == "minhnhan"
        assert wa.infer_wifi_alt(tahoe("AirportBrcmFixup.kext")) \
            == "none"
        assert wa.infer_wifi_alt(tahoe(enabled=False)) == "none"
        assert wa.infer_wifi_alt({}) == "none"
        assert wa.resolve_wifi_alt("none", tahoe()) == "none"
        assert wa.resolve_wifi_alt("minhnhan", {}) == "minhnhan"
        with self.assertRaises(ValueError):
            wa.resolve_wifi_alt("eric", tahoe())


def make_zip(bundle, version):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{bundle}/Contents/Info.plist",
                    plistlib.dumps({
                        "CFBundleShortVersionString": version,
                        "CFBundleExecutable":
                            bundle.removesuffix(".kext")}))
        zf.writestr(
            f"{bundle}/Contents/MacOS/"
            f"{bundle.removesuffix('.kext')}", b"mach-o")
        zf.writestr("../evil", b"x")
    return buf.getvalue()


class WifiAltTest(unittest.TestCase):
    def test_fetch_pin_verifies_sha256(self, tmp_path):
        tmp_path = Path(tempfile.mkdtemp())
        data = make_zip("AirportItlwm.kext", "2.7.115")
        pin = wa.KextPin(
            repo="x/y", tag="t", asset="a.zip",
            sha256=hashlib.sha256(data).hexdigest(),
            bundle="AirportItlwm.kext", version="2.7.115",
            min_kernel="27.0.0", max_kernel="27.99.99")
        bundle = wa.fetch_pin(
            pin, tmp_path,
            opener=lambda url: io.BytesIO(data))
        assert (bundle / "Contents" / "Info.plist").is_file()
        assert not (tmp_path / "evil").exists()
        # Cached zip is reused without network.
        again = wa.fetch_pin(
            pin, tmp_path,
            opener=lambda url: (_ for _ in ()).throw(
                AssertionError("network used")))
        assert again == bundle


    def test_fetch_pin_refuses_digest_mismatch(self):
        tmp_path = Path(tempfile.mkdtemp())
        pin = wa.KextPin(
            repo="x/y", tag="t", asset="a.zip", sha256="0" * 64,
            bundle="AirportItlwm.kext", version="2.7.115",
            min_kernel="27.0.0", max_kernel="27.99.99")
        with self.assertRaises(ValueError):
            wa.fetch_pin(pin, tmp_path,
                         opener=lambda url: io.BytesIO(b"nope"))


def gg_config():
    return {"Kernel": {"Add": [
        {"BundlePath": "ForbiddenItlwm.kext", "Enabled": True,
         "MinKernel": "25.0.0", "MaxKernel": ""},
        {"BundlePath": "BlueToolFixup.kext", "Enabled": True,
         "Comment": "V2.7.3"},
    ]}, "NVRAM": {"Add": {bp.BOOT_ARGS_GUID:
                          {"boot-args": "-v"}}}}


class WifiAltTest(unittest.TestCase):
    def test_boot_profile_wifi_alt_adds_entry(self):
        new, report = bp.apply_boot_profile(
            gg_config(), tahoe(), wifi_alt="minhnhan",
            eric_bt=True)
        entries = {e["BundlePath"]: e
                   for e in new["Kernel"]["Add"]}
        alt = entries["AirportItlwm.kext"]
        assert alt["Enabled"] is True
        assert alt["MinKernel"] == "27.0.0"
        assert alt["MaxKernel"] == "27.99.99"
        assert entries["ForbiddenItlwm.kext"]["Enabled"] is False
        assert entries["ForbiddenItlwm.kext"]["MaxKernel"] \
            == "25.99.99"
        assert entries["BlueToolFixup.kext"]["Comment"] \
            == "Eric-BlueToolFixup 2.8.1"
        # Idempotent.
        again, report2 = bp.apply_boot_profile(
            new, tahoe(), wifi_alt="minhnhan", eric_bt=True)
        assert again == new
        assert not [c for c in report2.changes
                    if "AirportItlwm" in c or "BlueToolFixup" in c]


    def test_boot_profile_wifi_alt_none_keeps_entry_absent(self):
        new, _ = bp.apply_boot_profile(gg_config(), tahoe())
        assert not any(e["BundlePath"] == "AirportItlwm.kext"
                       for e in new["Kernel"]["Add"])


    def test_install_plan_and_install(self):
        tmp_path = Path(tempfile.mkdtemp())
        efi = tmp_path / "EFI"
        (efi / "OC-GoldenGate" / "Kexts").mkdir(parents=True)
        plan = wa.install_plan(efi, "minhnhan", True)
        assert [p.bundle for p, _ in plan] == [
            "AirportItlwm.kext", "BlueToolFixup.kext"]
        assert not any(done for _p, done in plan)
        src = tmp_path / "src" / "AirportItlwm.kext"
        (src / "Contents").mkdir(parents=True)
        (src / "Contents" / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleShortVersionString":
                            wa.WIFI_PIN.version}))
        line = wa.install_kext(efi, wa.WIFI_PIN, src)
        assert "SHA256" in line
        assert wa.installed_version(efi, "AirportItlwm.kext") \
            == wa.WIFI_PIN.version
        plan = wa.install_plan(efi, "minhnhan", False)
        assert plan[0][1] is True
