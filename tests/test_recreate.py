"""Recreate flow: identification, dry-run, gated execution."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from ggpatcher import pipeline, recreate
from ggpatcher.options import Options


def container(ref, store, names, size=86_000_000_000):
    return {"ContainerReference": ref,
            "CapacityCeiling": size,
            "CapacityFree": size // 2,
            "PhysicalStores": [{"DeviceIdentifier": store,
                                "Size": size}],
            "Volumes": [{"Name": n, "Roles": []} for n in names]}


TAHOE = container("disk2", "disk0s3",
                  ["macOS", "macOS - Data", "Preboot", "Recovery", "VM"],
                  156_000_000_000)
GG = container("disk1", "disk0s5",
               ["macOS", "Golden Gate - Data", "Preboot", "Recovery",
                "VM"])


def apfs(*containers):
    return {"Containers": list(containers)}


class Identify(unittest.TestCase):
    def test_golden_gate_data_name(self):
        target = recreate.identify_recreate_target(
            apfs(TAHOE, GG), "disk2")
        self.assertTrue(target.ok, target.refusals)
        self.assertEqual((target.container, target.store,
                          target.whole_disk),
                         ("disk1", "disk0s5", "disk0"))

    def test_placeholder_only(self):
        gg = container("disk1", "disk0s5", ["Golden Gate"])
        target = recreate.identify_recreate_target(
            apfs(TAHOE, gg), "disk2")
        self.assertTrue(target.ok, target.refusals)

    def test_running_container_never_target(self):
        # Even if Tahoe's Data were named Golden Gate, the running
        # container is excluded.
        tahoe = container("disk2", "disk0s3", ["Golden Gate - Data"])
        target = recreate.identify_recreate_target(
            apfs(tahoe), "disk2")
        self.assertFalse(target.ok)

    def test_ambiguous_refused(self):
        other = container("disk3", "disk0s6", ["Golden Gate - Data"])
        target = recreate.identify_recreate_target(
            apfs(TAHOE, GG, other), "disk2")
        self.assertFalse(target.ok)
        self.assertIn("複数", target.refusals[0])

    def test_unrenamed_completed_assembly_by_size(self):
        gg = container("disk1", "disk0s5",
                       ["macOS", "macOS - Data", "Preboot",
                        "Recovery", "VM"])
        for volume, role in zip(gg["Volumes"],
                                ["System", "Data", "Preboot",
                                 "Recovery", "VM"]):
            volume["Roles"] = [role]
        target = recreate.identify_recreate_target(
            apfs(TAHOE, gg), "disk2", size_gib=86)
        self.assertTrue(target.ok, target.refusals)
        # Same shape at a different size is not recognised.
        target = recreate.identify_recreate_target(
            apfs(TAHOE, gg), "disk2", size_gib=120)
        self.assertFalse(target.ok)

    def test_unrelated_os_container_refused(self):
        other = container("disk3", "disk0s6",
                          ["macOS", "macOS - Data"])
        target = recreate.identify_recreate_target(
            apfs(TAHOE, other), "disk2")
        self.assertFalse(target.ok)

    def test_unknown_running_refused(self):
        target = recreate.identify_recreate_target(apfs(GG), "")
        self.assertFalse(target.ok)


class RunRecreate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.opts = Options(size_gib=86, esp_device="disk0s2",
                            container="disk1")
        self.calls = []
        self.listings = [apfs(TAHOE, GG)]

    def tearDown(self):
        self.tmp.cleanup()

    def plist_reader(self, args):
        if args[:2] == ["apfs", "list"]:
            return self.listings.pop(0) if len(self.listings) > 1 \
                else self.listings[0]
        return {"APFSContainerReference": "disk2"}

    def runner(self, cmd, as_user=""):
        self.calls.append(cmd)
        return 0

    def invoke(self, **kw):
        kw.setdefault("runner", self.runner)
        kw.setdefault("plist_reader", self.plist_reader)
        kw.setdefault("esp_backuper", lambda o, w, s: "")
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("stamp", "20261230160000")
        return recreate.run_recreate(self.opts, self.work, **kw)

    def test_dry_run_writes_nothing(self):
        self.assertEqual(self.invoke(execute=False), 0)
        self.assertEqual(self.calls, [])

    def test_confirm_mismatch_refused(self):
        rc = self.invoke(execute=True, confirm_container="disk2",
                      is_root=True)
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])

    def test_not_root_refused(self):
        rc = self.invoke(execute=True, confirm_container="disk1",
                      is_root=False)
        self.assertEqual(rc, 3)
        self.assertEqual(self.calls, [])

    def test_esp_backup_failure_stops_before_delete(self):
        rc = self.invoke(execute=True, confirm_container="disk1",
                      is_root=True,
                      esp_backuper=lambda o, w, s: "ESP確認不可")
        self.assertEqual(rc, 3)
        self.assertEqual(self.calls, [])

    def test_execute_sequence_and_pipeline_handoff(self):
        # After delete/recreate the placeholder container is disk4.
        fresh = container("disk4", "disk0s5", ["Golden Gate"])
        self.listings = [apfs(TAHOE, GG), apfs(TAHOE, fresh)]
        local = self.work / "work" / "assemble-local"
        local.mkdir(parents=True)
        (local / "build.json").write_text("{}")
        state = pipeline.State(self.work)
        for name in ("assemble", "picker", "fetch-inputs"):
            state.set(name, "done")
        handed = {}

        def fake_pipeline(opts, work, execute, confirm_container,
                          original_user=""):
            handed.update(container=opts.container,
                          confirm=confirm_container,
                          execute=execute)
            return 0

        rc = self.invoke(execute=True, confirm_container="disk1",
                      is_root=True, pipeline_runner=fake_pipeline)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [
            ["diskutil", "apfs", "deleteContainer", "disk1"],
            ["diskutil", "addPartition", "disk0", "APFS",
             "Golden Gate", "86GB"],
        ])
        self.assertEqual(handed, {"container": "disk4",
                                  "confirm": "disk4",
                                  "execute": True})
        # Old assembly state kept aside, stages reset for re-run.
        self.assertTrue((self.work / "work"
                         / "assemble-local.previous-20261230160000"
                         / "build.json").exists())
        state = pipeline.State(self.work)
        for stage in pipeline.reset_stages(Options(), self.work):
            self.assertEqual(state.get(stage.name)["status"],
                             "pending")
        self.assertEqual(state.get("fetch-inputs")["status"], "done")


if __name__ == "__main__":
    unittest.main()
