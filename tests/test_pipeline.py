import json
import tempfile
import unittest
from pathlib import Path

from ggpatcher import pipeline
from ggpatcher.options import Options


def opts():
    return Options(container="disk1", esp_device="disk0s2",
                   work="/tmp/gg-test")


class StagePlanTest(unittest.TestCase):
    def test_stage_order_and_privilege(self):
        stages = pipeline.stage_plan(opts(), Path("/tmp/gg-test"))
        self.assertEqual(
            [s.name for s in stages],
            ["preflight", "fetch-inputs", "made-on-mac", "payload",
             "kc-link", "stage-kit", "esp-backup", "build-assemble",
             "assemble"])
        self.assertEqual([s.name for s in stages if s.privileged],
                         ["kc-link", "assemble"])

    def test_assemble_names_target_and_never_erases(self):
        stages = pipeline.stage_plan(opts(), Path("/tmp/gg-test"))
        assemble = stages[-1].commands[0]
        self.assertIn("-container", assemble)
        self.assertIn("disk1", assemble)
        self.assertIn("-confirm-container", assemble)
        flat = " ".join(c for s in stages for cmd in s.commands
                        for c in cmd)
        self.assertNotIn("partitionDisk", flat)
        self.assertNotIn("eraseDisk", flat)


class RunTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, cmd, as_user=""):
        self.calls.append((cmd, as_user))
        return 0

    def test_dry_run_writes_nothing(self):
        rc = pipeline.run_pipeline(opts(), self.work, execute=False,
                                   runner=self.runner)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [])
        self.assertFalse((self.work / pipeline.STATE_NAME).exists())

    def test_execute_requires_confirm(self):
        rc = pipeline.run_pipeline(opts(), self.work, execute=True,
                                   confirm_container="disk9",
                                   runner=self.runner, is_root=True)
        self.assertEqual(rc, 2)
        self.assertEqual(self.calls, [])

    def test_privileged_pending_without_root_refused(self):
        rc = pipeline.run_pipeline(opts(), self.work, execute=True,
                                   confirm_container="disk1",
                                   runner=self.runner, is_root=False)
        self.assertEqual(rc, 3)
        self.assertEqual(self.calls, [])

    def test_full_run_drops_privilege_for_ordinary_stages(self):
        # Pre-create markers/artifacts the gates look for.
        kit = self.work / "work" / "kit"
        kit.mkdir(parents=True)
        (kit / "kit.json").write_text(json.dumps(
            {"capabilities": {"partition_target": True}}))
        (self.work / "backup").mkdir()
        (self.work / "backup" / "esp-backup.tar").write_bytes(b"x")
        rc = pipeline.run_pipeline(
            opts(), self.work, execute=True,
            confirm_container="disk1", runner=self.runner,
            is_root=True, original_user="alice")
        # Assemble gate also checks upstream pins; the staged kit has
        # no recorded commits, so it must stop there (fail-closed).
        self.assertEqual(rc, 3)
        users = [u for _, u in self.calls]
        self.assertIn("alice", users)       # ordinary stages dropped
        self.assertIn("", users)            # kc-link stayed root
        state = pipeline.State(self.work)
        self.assertEqual(state.get("kc-link")["status"], "done")
        self.assertEqual(state.get("assemble")["status"], "failed")

    def test_resume_skips_done_stages(self):
        state = pipeline.State(self.work)
        for stage in pipeline.stage_plan(opts(), self.work):
            state.set(stage.name, "done")
            if stage.marker:
                marker = self.work / stage.marker
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_bytes(b"x")
        rc = pipeline.run_pipeline(opts(), self.work, execute=True,
                                   confirm_container="disk1",
                                   runner=self.runner, is_root=False)
        self.assertEqual(rc, 0)
        self.assertEqual(self.calls, [])

    def test_failed_stage_stops_and_records(self):
        def failing(cmd, as_user=""):
            self.calls.append((cmd, as_user))
            return 7
        rc = pipeline.run_pipeline(opts(), self.work, execute=True,
                                   confirm_container="disk1",
                                   runner=failing, is_root=True,
                                   original_user="alice")
        self.assertEqual(rc, 7)
        state = pipeline.State(self.work)
        self.assertEqual(state.get("preflight")["status"], "failed")
        self.assertEqual(state.get("fetch-inputs"), {})


def apfs_fixture(target="disk1", running="disk2", free_gib=79):
    gib = 1024 ** 3
    return {"Containers": [
        {"ContainerReference": running,
         "CapacityCeiling": 156 * gib, "CapacityFree": 100 * gib,
         "PhysicalStores": [{"DeviceIdentifier": "disk0s4"}],
         "Volumes": [{"Name": "macOS", "Roles": ["System"]},
                     {"Name": "macOS - Data", "Roles": ["Data"]}]},
        {"ContainerReference": target,
         "CapacityCeiling": 80 * gib, "CapacityFree": free_gib * gib,
         "PhysicalStores": [{"DeviceIdentifier": "disk0s5"}],
         "Volumes": [{"Name": "Golden Gate", "Roles": []}]},
    ]}


class AssemblePreflightTest(unittest.TestCase):
    def test_reidentify_by_placeholder_and_size(self):
        container, error = pipeline.identify_assemble_target(
            apfs_fixture(), "disk2", "Golden Gate", 80)
        self.assertEqual((container, error), ("disk1", ""))

    def test_running_container_never_candidate(self):
        fixture = apfs_fixture()
        fixture["Containers"][1]["Volumes"] = [
            {"Name": "Golden Gate", "Roles": ["System"]}]
        container, error = pipeline.identify_assemble_target(
            fixture, "disk2", "Golden Gate", 80)
        self.assertEqual(container, "")
        self.assertIn("再特定できません", error)

    def test_free_space_guard(self):
        container, error = pipeline.identify_assemble_target(
            apfs_fixture(free_gib=10), "disk2", "Golden Gate", 80)
        self.assertEqual(container, "")
        self.assertIn("空き", error)

    def test_esp_must_be_efi(self):
        self.assertEqual(pipeline.validate_esp_info(
            {"Content": "EFI", "FilesystemType": "msdos",
             "VolumeName": "EFI"}, "disk0s2"), "")
        self.assertIn("EFIパーティションに見えません",
                      pipeline.validate_esp_info(
                          {"Content": "Apple_APFS",
                           "FilesystemType": "apfs",
                           "VolumeName": "macOS"}, "disk0s2"))

    def test_preflight_full(self):
        def reader(args):
            if args[:2] == ["apfs", "list"]:
                return apfs_fixture()
            if args[-1] == "/":
                return {"APFSContainerReference": "disk2"}
            return {"Content": "EFI", "FilesystemType": "msdos",
                    "VolumeName": "EFI"}
        container, error = pipeline.assemble_preflight(
            opts(), plist_reader=reader)
        self.assertEqual((container, error), ("disk1", ""))


class EspBorrowTest(unittest.TestCase):
    """ESP borrow rule: mounted -> use as-is, never unmount;
    unmounted -> mount ourselves, unmount ourselves. Automatic."""

    def _runner(self, mount_points):
        import plistlib
        from types import SimpleNamespace
        calls = []
        state = {"mount": mount_points[0]}

        def runner(cmd):
            calls.append(cmd)
            if cmd[:2] == ["diskutil", "info"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=plistlib.dumps(
                        {"MountPoint": state["mount"]}))
            if cmd[:2] == ["diskutil", "mount"]:
                state["mount"] = mount_points[1]
                return SimpleNamespace(returncode=0, stdout=b"")
            return SimpleNamespace(returncode=0, stdout=b"")
        return runner, calls

    def test_already_mounted_is_borrowed_not_unmounted(self):
        from ggpatcher import esp
        runner, calls = self._runner(["/Volumes/EFI", "/Volumes/EFI"])
        with esp.borrow_esp_mount("disk0s2", runner=runner) as mount:
            self.assertEqual(mount, "/Volumes/EFI")
        self.assertNotIn(["diskutil", "mount", "disk0s2"], calls)
        self.assertNotIn(["diskutil", "unmount", "disk0s2"], calls)

    def test_unmounted_is_mounted_and_cleaned_up(self):
        from ggpatcher import esp
        runner, calls = self._runner(["", "/Volumes/EFI"])
        with esp.borrow_esp_mount("disk0s2", runner=runner) as mount:
            self.assertEqual(mount, "/Volumes/EFI")
            self.assertNotIn(["diskutil", "unmount", "disk0s2"],
                             calls)
        self.assertIn(["diskutil", "mount", "disk0s2"], calls)
        self.assertIn(["diskutil", "unmount", "disk0s2"], calls)

    def test_unmountable_yields_empty(self):
        from types import SimpleNamespace
        from ggpatcher import esp

        def runner(cmd):
            return SimpleNamespace(returncode=1, stdout=b"")
        with esp.borrow_esp_mount("disk0s2", runner=runner) as mount:
            self.assertEqual(mount, "")


def resume_fixture(target="disk1", running="disk2"):
    gib = 1024 ** 3
    roles = ["System", "Data", "Preboot", "Recovery", "VM"]
    return {"Containers": [
        {"ContainerReference": running,
         "CapacityCeiling": 156 * gib, "CapacityFree": 100 * gib,
         "PhysicalStores": [{"DeviceIdentifier": "disk0s4"}],
         "Volumes": [{"Name": "macOS", "Roles": ["System"]},
                     {"Name": "macOS - Data", "Roles": ["Data"]}]},
        {"ContainerReference": target,
         "CapacityCeiling": 80 * gib, "CapacityFree": 30 * gib,
         "PhysicalStores": [{"DeviceIdentifier": "disk0s5"}],
         "Volumes": [{"Name": f"vol-{r}", "Roles": [r]}
                     for r in roles]},
    ]}


class ResumeTargetTest(unittest.TestCase):
    def test_half_assembled_container_reidentified(self):
        container, kind = pipeline.identify_resume_target(
            resume_fixture(), "disk2", 80)
        self.assertEqual((container, kind), ("disk1", "resume"))

    def test_extra_volume_is_not_resume(self):
        fixture = resume_fixture()
        fixture["Containers"][1]["Volumes"].append(
            {"Name": "extra", "Roles": []})
        container, _ = pipeline.identify_resume_target(
            fixture, "disk2", 80)
        self.assertEqual(container, "")

    def test_preflight_accepts_resume_shape(self):
        def reader(args):
            if args[:2] == ["apfs", "list"]:
                return resume_fixture()
            if args[-1] == "/":
                return {"APFSContainerReference": "disk2"}
            return {"Content": "EFI", "FilesystemType": "msdos",
                    "VolumeName": "EFI"}
        container, error = pipeline.assemble_preflight(
            opts(), plist_reader=reader)
        self.assertEqual((container, error), ("disk1", ""))

    def test_validate_container_resume_refuses_wrong_roles(self):
        from ggpatcher.container import validate_container
        fixture = resume_fixture()
        fixture["Containers"][1]["Volumes"] = fixture[
            "Containers"][1]["Volumes"][:3]
        target = validate_container(fixture, "disk1", "disk2",
                                    resume=True)
        self.assertFalse(target.ok)


class AssembleRunTest(unittest.TestCase):
    def test_assemble_reidentified_logged_and_ok(self):
        import contextlib
        import io
        from ggpatcher import upstream
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            kit = work / "work" / "kit"
            kit.mkdir(parents=True)
            pins = upstream.load_pins()
            (kit / "kit.json").write_text(json.dumps({
                "capabilities": {"partition_target": True},
                "hao_runtime_commit":
                    pins["hao-runtime"]["commit"],
                "hao_patcher_commit":
                    pins["hao-patcher"]["commit"]}))
            (work / "backup").mkdir()
            (work / "backup" / "esp-backup.tar").write_bytes(b"x")
            calls = []

            def runner(cmd, as_user="", log_path=None):
                calls.append((cmd, log_path))
                if "build-assemble" in cmd:
                    # The real stage builds the pinned binary and
                    # writes its provenance; simulate both.
                    import hashlib
                    binary = work / "hao-assemble"
                    binary.write_bytes(b"pinned-binary")
                    binary.chmod(0o755)
                    (work / "hao-assemble.json").write_text(
                        json.dumps({
                            "hao_patcher_commit":
                                pins["hao-patcher"]["commit"],
                            "sha256": hashlib.sha256(
                                b"pinned-binary").hexdigest()}))
                return 0

            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = pipeline.run_pipeline(
                    opts(), work, execute=True,
                    confirm_container="disk1", runner=runner,
                    is_root=True, original_user="alice",
                    assemble_checker=lambda o: ("disk3", ""))
            self.assertEqual(rc, 0)
            assemble = [c for c, _ in calls
                        if "hao-assemble" in c[0]][0]
            self.assertIn("disk3", assemble)
            self.assertNotIn("disk1", assemble)
            log_paths = [p for _, p in calls if p is not None]
            self.assertEqual(log_paths,
                             [work / "logs" / "assemble.log"])
            self.assertIn("OK: Golden Gate assembled into disk3",
                          out.getvalue())
            self.assertIn("OpenCoreピッカー", out.getvalue())
            self.assertTrue((work / "work" / "assemble-complete")
                            .exists())


class ElevationTest(unittest.TestCase):
    def test_one_shot_admin_dialog_no_password_handling(self):
        cmd = pipeline.elevation_command(
            ["python3", "-m", "ggpatcher", "pipeline", "run"], "alice")
        self.assertEqual(cmd[:2], ["osascript", "-e"])
        self.assertIn("with administrator privileges", cmd[2])
        self.assertIn("GG_ORIGINAL_USER=alice", cmd[2])
        self.assertNotIn("password", cmd[2].lower()
                         .replace("administrator privileges", ""))


class StageKitDeclarationsTest(unittest.TestCase):
    """Declarations must not mutate the staged kit (2026-12-30 failure:
    kit.json edited after staging broke kit-files.jsonl verification)."""

    def _staged_kit(self, work):
        import hashlib
        kit = work / "kit-out"
        kit.mkdir()
        manifest = json.dumps({"schema": 1, "assembly": "generic",
                               "config": {}}) + "\n"
        (kit / "kit.json").write_text(manifest)
        digest = hashlib.sha256(manifest.encode()).hexdigest()
        (kit / "kit-files.jsonl").write_text(json.dumps(
            {"path": "kit.json", "type": "file", "mode": 420,
             "sha256": digest}) + "\n")
        return kit

    def test_stage_kit_writes_sidecar_and_leaves_kit_untouched(self):
        from types import SimpleNamespace
        from ggpatcher import cli, upstream
        with tempfile.TemporaryDirectory() as tmp:
            kit = self._staged_kit(Path(tmp))
            before = (kit / "kit.json").read_bytes()
            listing = (kit / "kit-files.jsonl").read_bytes()
            rc = cli.cmd_pipeline_stage_kit(
                SimpleNamespace(kit=str(kit), work=tmp))
            self.assertEqual(rc, 0)
            self.assertEqual((kit / "kit.json").read_bytes(), before)
            self.assertEqual((kit / "kit-files.jsonl").read_bytes(),
                             listing)
            self.assertTrue(upstream.declarations_path(kit).is_file())
            self.assertTrue(cli.kit_supports_partition_target(kit))
            self.assertEqual(
                upstream.kit_commit_problems(kit, upstream.load_pins()),
                [])
            self.assertEqual(upstream.kit_manifest_problems(kit), [])

    def test_edited_kit_json_is_detected_and_refused(self):
        from types import SimpleNamespace
        from ggpatcher import cli, upstream
        with tempfile.TemporaryDirectory() as tmp:
            kit = self._staged_kit(Path(tmp))
            data = json.loads((kit / "kit.json").read_text())
            data["capabilities"] = {"partition_target": True}
            (kit / "kit.json").write_text(json.dumps(data))
            problems = upstream.kit_manifest_problems(kit)
            self.assertEqual(len(problems), 1)
            self.assertIn("kit-files.jsonl", problems[0])
            rc = cli.cmd_pipeline_stage_kit(
                SimpleNamespace(kit=str(kit), work=tmp))
            self.assertEqual(rc, 3)


if __name__ == "__main__":
    unittest.main()


class AssembleBinaryGateTest(unittest.TestCase):
    """A stale hao-assemble in the work dir must never be used
    (2026-12-30: old binary without the already-unmounted fix)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        from ggpatcher import upstream
        self.upstream = upstream
        self.pins = upstream.load_pins()

    def tearDown(self):
        self.tmp.cleanup()

    def _binary(self, commit, sha_ok=True):
        import hashlib
        binary = self.work / "hao-assemble"
        binary.write_bytes(b"fake-binary")
        binary.chmod(0o755)
        sha = hashlib.sha256(b"fake-binary").hexdigest()
        (self.work / "hao-assemble.json").write_text(json.dumps(
            {"hao_patcher_commit": commit,
             "sha256": sha if sha_ok else "0" * 64}))

    def test_missing_binary_refused(self):
        problems = self.upstream.assemble_binary_problems(
            self.work, self.pins)
        self.assertTrue(any("missing" in p for p in problems))

    def test_stale_binary_refused(self):
        self._binary("632c97dc33c99557571cf1ef94618c443aba6336")
        problems = self.upstream.assemble_binary_problems(
            self.work, self.pins)
        self.assertTrue(any("stale binary" in p for p in problems))

    def test_tampered_binary_refused(self):
        self._binary(self.pins["hao-patcher"]["commit"], sha_ok=False)
        problems = self.upstream.assemble_binary_problems(
            self.work, self.pins)
        self.assertTrue(any("provenance sha256" in p
                            for p in problems))

    def test_pinned_binary_accepted(self):
        self._binary(self.pins["hao-patcher"]["commit"])
        self.assertEqual(self.upstream.assemble_binary_problems(
            self.work, self.pins), [])

    def test_old_kit_commit_still_accepted(self):
        kit = self.work / "kit"
        kit.mkdir()
        (kit / "kit.json").write_text("{}")
        (self.work / "kit.ggpatcher.json").write_text(json.dumps({
            "hao_patcher_commit":
                "632c97dc33c99557571cf1ef94618c443aba6336",
            "hao_runtime_commit":
                self.pins["hao-runtime"]["commit"]}))
        self.assertEqual(self.upstream.kit_commit_problems(
            kit, self.pins), [])

    def test_fetch_checks_out_pins(self):
        stages = pipeline.stage_plan(opts(), self.work)
        fetch = [s for s in stages if s.name == "fetch-inputs"][0]
        flat = [" ".join(c) for c in fetch.commands]
        self.assertTrue(any("checkout --detach "
                            + self.pins["hao-patcher"]["commit"] in c
                            for c in flat))
        self.assertTrue(any("checkout --detach "
                            + self.pins["hao-runtime"]["commit"] in c
                            for c in flat))
