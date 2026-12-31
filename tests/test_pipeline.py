import json
import tempfile
import unittest
from pathlib import Path

from ggpatcher import pipeline
from ggpatcher.options import Options


def opts():
    return Options(container="disk1", esp_device="disk0s2",
                   work="/tmp/gg-test")


def add_carrier(kit, form="producer"):
    """Stage a codeid_carrier input the way the kit holds it."""
    import hashlib
    carrier = (kit / "hooks" / "01-golden-gate-userspace" / "inputs"
               / "codeid_carrier")
    carrier.mkdir(parents=True, exist_ok=True)
    bodies = {"carrier.o": b"carrier-object",
              "libhao_codeid.a": b"codeid-archive"}
    hashes = {}
    for name, body in bodies.items():
        (carrier / name).write_bytes(body)
        hashes[name] = hashlib.sha256(body).hexdigest()
    if form == "producer":
        record = {"carrier_o": hashes["carrier.o"],
                  "hao_runtime": {
                      "commit": "0" * 40,
                      "libhao_codeid_a": hashes["libhao_codeid.a"]}}
    elif form == "outputs":
        record = {"outputs": dict(hashes)}
    elif form == "none":
        record = {"commit": "0" * 40}
    elif form == "mismatch":
        record = {"carrier_o": "0" * 64,
                  "hao_runtime": {"libhao_codeid_a": "1" * 64}}
    (carrier / "build.json").write_text(json.dumps(record))
    return carrier


class StagePlanTest(unittest.TestCase):
    def test_stage_order_and_privilege(self):
        stages = pipeline.stage_plan(opts(), Path("/tmp/gg-test"))
        self.assertEqual(
            [s.name for s in stages],
            ["preflight", "fetch-inputs", "place-inputs",
             "prereq-ours", "made-on-mac", "payload", "ours",
             "kc-link", "kernel-repairs", "stage-kit", "esp-backup",
             "gg-config",
             "refind", "build-assemble", "assemble", "picker",
             "boot-profile", "assistant-app"])
        self.assertEqual([s.name for s in stages if s.privileged],
                         ["kc-link", "esp-backup", "gg-config", "refind",
                          "assemble",
                          "picker", "boot-profile", "assistant-app"])

    def test_assemble_names_target_and_never_erases(self):
        stages = pipeline.stage_plan(opts(), Path("/tmp/gg-test"))
        assemble = next(s for s in stages
                        if s.name == "assemble").commands[0]
        self.assertIn("-container", assemble)
        self.assertIn("disk1", assemble)
        self.assertIn("-confirm-container", assemble)
        flat = " ".join(c for s in stages for cmd in s.commands
                        for c in cmd)
        self.assertNotIn("partitionDisk", flat)
        self.assertNotIn("eraseDisk", flat)


class ResolveKitPathTest(unittest.TestCase):
    """Real GUI options 2026-12-30 22:19: kit=~/gg-build/work
    (the kit's parent) refused a valid sidecar-declared kit."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name)
        self.kit = self.work / "work" / "kit-out"
        self.kit.mkdir(parents=True)
        (self.kit / "kit.json").write_text("{}")
        (self.work / "work" / "kit-out.ggpatcher.json").write_text(
            json.dumps({"capabilities": {"partition_target": True}}))

    def tearDown(self):
        self.tmp.cleanup()

    def resolve(self, kit_field):
        o = opts()
        o.kit = kit_field
        return pipeline.resolve_kit_path(o, self.work)

    def test_empty_kit_field_is_staged_kit_out(self):
        self.assertEqual(self.resolve(""), self.kit)

    def test_explicit_kit_out(self):
        self.assertEqual(self.resolve(str(self.kit)), self.kit)

    def test_kit_parent_descends_to_kit_out(self):
        self.assertEqual(self.resolve(str(self.work / "work")),
                         self.kit)

    def test_work_root_descends_to_kit_out(self):
        self.assertEqual(self.resolve(str(self.work)), self.kit)

    def test_gate_accepts_parent_kit_field(self):
        from ggpatcher.cli import kit_supports_partition_target
        self.assertTrue(kit_supports_partition_target(
            self.resolve(str(self.work / "work"))))

    def test_unknown_kit_returned_as_is_fail_closed(self):
        bogus = self.work / "nowhere"
        self.assertEqual(self.resolve(str(bogus)), bogus)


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
        kit = self.work / "work" / "kit-out"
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
        # Markerless stages re-prove every run (preflight,
        # build-assemble provenance); everything else is skipped.
        self.assertEqual(
            [cmd[3] for cmd, _ in self.calls],
            ["preflight", "pipeline"])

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
         "Volumes": [{"Name": f"vol-{r}", "Roles": [r],
                      "DeviceIdentifier": f"{target}s{i + 1}",
                      "APFSVolumeUUID": f"UUID-{r}"}
                     for i, r in enumerate(roles)]},
    ]}


def write_build_record(work, group_uuid="UUID-Data",
                       esp="disk0s2", aside=False):
    """The failed run's build.json: group-volumes done, recipes failed."""
    folder = work / "work" / "assemble-local" / (
        "work.previous-20261230-120000" if aside else "work")
    folder.mkdir(parents=True, exist_ok=True)
    done = ["layout", "golden-system", "group-volumes",
            "golden-finalize", "boot-and-esp", "hardware"]
    record = {
        "status": "failed",
        "configuration": {"container": "disk9",
                          "confirm_container": "disk9",
                          "esp_partition": esp},
        "target": {"kind": "container"},
        "group_uuid": group_uuid,
        "volumes": {"system": "disk9s1", "data": "disk9s2",
                    "preboot": "disk9s3", "recovery": "disk9s4",
                    "vm": "disk9s5", "esp": esp},
        "steps": [{"name": name, "complete": True} for name in done]
        + [{"name": "recipes", "complete": False}],
    }
    (folder / "build.json").write_text(json.dumps(record))
    return folder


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

    def _reader(self, fixture):
        def reader(args):
            if args[:2] == ["apfs", "list"]:
                return fixture
            if args[-1] == "/":
                return {"APFSContainerReference": "disk2"}
            return {"Content": "EFI", "FilesystemType": "msdos",
                    "VolumeName": "EFI"}
        return reader

    def test_preflight_accepts_resume_shape(self):
        # group-volumes complete, recipes failed (2026-12-30 state),
        # container renumbered disk9 -> disk1 since the record.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            write_build_record(work)
            container, error = pipeline.assemble_preflight(
                opts(), work,
                plist_reader=self._reader(resume_fixture()))
            self.assertEqual((container, error), ("disk1", ""))

    def test_preflight_accepts_posts_stopped_record(self):
        # Stopped in posts after the snapshot (2026-12-30 sixth
        # failure: opencore-generic complete, hao-opencore stopped).
        # hao-patcher 07bf1fae resumes after the snapshot and runs
        # the ESP-writing posts again; the GUI gate must let the
        # record through to it, not refuse the resume shape.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            folder = write_build_record(work)
            record = json.loads(
                (folder / "build.json").read_text())
            done = ["layout", "golden-system", "group-volumes",
                    "golden-finalize", "boot-and-esp", "hardware",
                    "recipes", "cache-build", "cache-install",
                    "snapshot"]
            record["steps"] = (
                [{"name": name, "complete": True} for name in done]
                + [{"name": "posts", "complete": False},
                   {"name": "post opencore-generic",
                    "complete": True},
                   {"name": "post hao-opencore",
                    "complete": False}])
            record["snapshot"] = {
                "volume_uuid": "UUID-System", "snapshots": [],
                "sealed": "No"}
            (folder / "build.json").write_text(json.dumps(record))
            container, error = pipeline.assemble_preflight(
                opts(), work,
                plist_reader=self._reader(resume_fixture()))
            self.assertEqual((container, error), ("disk1", ""))

    def test_resume_record_moved_aside_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            write_build_record(work, aside=True)
            container, error = pipeline.assemble_preflight(
                opts(), work,
                plist_reader=self._reader(resume_fixture()))
            self.assertEqual((container, error), ("disk1", ""))

    def test_unrelated_os_container_refused(self):
        # Five OS volumes but no build.json: not our failed run.
        with tempfile.TemporaryDirectory() as tmp:
            container, error = pipeline.assemble_preflight(
                opts(), Path(tmp),
                plist_reader=self._reader(resume_fixture()))
            self.assertEqual(container, "")
            self.assertIn("build.json", error)

    def test_record_group_mismatch_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            write_build_record(work, group_uuid="UUID-OTHER")
            container, error = pipeline.assemble_preflight(
                opts(), work,
                plist_reader=self._reader(resume_fixture()))
            self.assertEqual(container, "")
            self.assertIn("照合できません", error)

    def test_ambiguous_resume_candidates_refused(self):
        fixture = resume_fixture()
        twin = json.loads(json.dumps(fixture["Containers"][1]))
        twin["ContainerReference"] = "disk3"
        fixture["Containers"].append(twin)
        container, error = pipeline.identify_resume_target(
            fixture, "disk2", 80)
        self.assertEqual(container, "")
        self.assertIn("複数", error)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            write_build_record(work)
            container, error = pipeline.assemble_preflight(
                opts(), work, plist_reader=self._reader(fixture))
            self.assertEqual(container, "")
            self.assertIn("複数", error)

    def test_tahoe_container_never_resume_candidate(self):
        # Running container holds five OS volumes; the only other
        # container is not a resume shape either.
        fixture = resume_fixture(target="disk2", running="disk1")
        container, _ = pipeline.identify_resume_target(
            fixture, "disk2", 80)
        self.assertEqual(container, "")

    def test_decimal_gb_container_not_excluded(self):
        # 86.0GB decimal ceiling with size_gib=86 (diskutil display).
        fixture = resume_fixture()
        fixture["Containers"][1]["CapacityCeiling"] = 86 * 1000 ** 3
        container, kind = pipeline.identify_resume_target(
            fixture, "disk2", 86)
        self.assertEqual((container, kind), ("disk1", "resume"))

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
            add_carrier(kit)
            (kit / "kit.json").write_text(json.dumps({
                "capabilities": {"partition_target": True},
                "hao_runtime_commit":
                    pins["hao-runtime"]["commit"],
                "hao_patcher_commit":
                    pins["hao-patcher"]["commit"]}))
            (work / "backup").mkdir()
            (work / "backup" / "esp-backup.tar").write_bytes(b"x")
            calls = []

            def runner(cmd, as_user="", log_path=None, env=None):
                calls.append((cmd, log_path, env))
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

            import getpass
            import os
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = pipeline.run_pipeline(
                    opts(), work, execute=True,
                    confirm_container="disk1", runner=runner,
                    is_root=True, original_user=getpass.getuser(),
                    assemble_checker=lambda o: ("disk3", ""),
                    # ESP/OC-GoldenGate gate is covered by
                    # GoldenGateOCGateTest; no ESP exists here.
                    gate_checker=lambda o, w: "")
            self.assertEqual(rc, 0)
            assemble = [c for c, _, _ in calls
                        if "hao-assemble" in c[0]][0]
            self.assertIn("disk3", assemble)
            self.assertNotIn("disk1", assemble)
            # Root assemble over a user-owned kit needs SUDO_UID
            # naming the authorizing user (hao ownership check).
            assemble_env = [e for c, _, e in calls
                            if "hao-assemble" in c[0]][0]
            self.assertEqual(assemble_env["SUDO_UID"],
                             str(os.getuid()))
            self.assertEqual(assemble_env["SUDO_USER"],
                             getpass.getuser())
            log_paths = [p for _, p, _ in calls if p is not None]
            self.assertEqual(log_paths,
                             [work / "logs" / "assemble.log"])
            self.assertIn("OK: Golden Gate assembled into disk3",
                          out.getvalue())
            self.assertIn("rEFIndメニュー", out.getvalue())
            self.assertIn("macOS Tahoe", out.getvalue())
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

    def test_elevation_carries_sudo_identity(self):
        # osascript elevation sets no SUDO_UID; hao-assemble's kit
        # ownership check then refuses user-owned paths under root
        # ("/Users/<user> belongs to another user", 2026-12-30).
        import getpass
        import os
        user = getpass.getuser()
        cmd = pipeline.elevation_command(
            ["python3", "-m", "ggpatcher", "recreate", "run"], user)
        self.assertIn(f"SUDO_USER={user}", cmd[2])
        self.assertIn(f"SUDO_UID={os.getuid()}", cmd[2])

    def test_sudo_env_unknown_user_is_empty(self):
        self.assertEqual(
            pipeline.sudo_env_for("gg-no-such-user-xyz"), {})
        self.assertEqual(pipeline.sudo_env_for(""), {})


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
        add_carrier(kit)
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


class CarrierGateTest(unittest.TestCase):
    """codeid_carrier build.json hash format, checked before assembly
    (2026-12-30 fifth failure: outputs form died at recipes)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kit = Path(self.tmp.name) / "kit"
        self.kit.mkdir()
        (self.kit / "kit.json").write_text("{}")
        from ggpatcher import upstream
        self.upstream = upstream
        self.pins = upstream.load_pins()

    def tearDown(self):
        self.tmp.cleanup()

    def test_producer_form_accepted(self):
        add_carrier(self.kit, "producer")
        self.assertEqual(
            self.upstream.kit_carrier_problems(self.kit, self.pins),
            [])

    def test_outputs_form_refused_until_pin_accepts_it(self):
        add_carrier(self.kit, "outputs")
        # A pin whose hao-patcher reads only the producer form refuses
        # the outputs form before assembly.
        pins = json.loads(json.dumps(self.pins))
        pins["hao-patcher"]["carrier_outputs_form_accepted"] = False
        problems = self.upstream.kit_carrier_problems(
            self.kit, pins)
        self.assertEqual(len(problems), 1)
        self.assertIn("outputs", problems[0])
        self.assertIn("producer形式", problems[0])
        # The current pin (hao-patcher 31b86234) accepts both forms,
        # so the existing kit is usable without re-staging.
        self.assertTrue(
            self.pins["hao-patcher"]["carrier_outputs_form_accepted"])
        self.assertEqual(
            self.upstream.kit_carrier_problems(self.kit, self.pins),
            [])

    def test_missing_hashes_refused(self):
        add_carrier(self.kit, "none")
        problems = self.upstream.kit_carrier_problems(
            self.kit, self.pins)
        self.assertTrue(any("記録されていません" in p
                            for p in problems))

    def test_hash_mismatch_refused(self):
        add_carrier(self.kit, "mismatch")
        problems = self.upstream.kit_carrier_problems(
            self.kit, self.pins)
        self.assertTrue(any("一致しません" in p for p in problems))

    def test_no_carrier_refused(self):
        problems = self.upstream.kit_carrier_problems(
            self.kit, self.pins)
        self.assertTrue(any("codeid_carrier" in p for p in problems))

    def test_stage_kit_accepts_outputs_form_at_current_pin(self):
        from types import SimpleNamespace
        from ggpatcher import cli
        add_carrier(self.kit, "outputs")
        rc = cli.cmd_pipeline_stage_kit(
            SimpleNamespace(kit=str(self.kit), work=self.tmp.name))
        self.assertEqual(rc, 0)
        self.assertTrue(
            self.upstream.declarations_path(self.kit).exists())


class GoldenGateOCGateTest(unittest.TestCase):
    """OC-GoldenGate must be real and distinct from Tahoe's OC
    before assembly (2026-12-30 sixth failure: posts wrote Tahoe's
    EFI/OC; hao-patcher 31b86234 guard, mirrored in the GUI gate)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.work = Path(self.tmp.name) / "work"
        self.esp_mount = Path(self.tmp.name) / "esp"
        self.efi = self.esp_mount / "EFI"
        (self.efi / "OC").mkdir(parents=True)
        (self.efi / "OC" / "config.plist").write_bytes(b"tahoe")
        from ggpatcher import upstream
        self.pins = upstream.load_pins()
        kit = self.work / "work" / "kit-out"
        kit.mkdir(parents=True)
        add_carrier(kit)
        (kit / "kit.json").write_text(json.dumps({
            "hao_runtime_commit": self.pins["hao-runtime"]["commit"],
            "hao_patcher_commit": self.pins["hao-patcher"]["commit"]}))
        # partition_target lives ONLY in the sidecar, as on the
        # real machine; the gate must read it from there with an
        # empty kit option (recreate failure 2026-12-30 22:15).
        upstream.declarations_path(kit).write_text(json.dumps(
            {"capabilities": {"partition_target": True}}))
        import hashlib
        binary = self.work / "hao-assemble"
        binary.write_bytes(b"pinned-binary")
        binary.chmod(0o755)
        (self.work / "hao-assemble.json").write_text(json.dumps({
            "hao_patcher_commit": self.pins["hao-patcher"]["commit"],
            "sha256": hashlib.sha256(b"pinned-binary").hexdigest()}))
        (self.work / "backup").mkdir()
        (self.work / "backup" / "esp-backup.tar").write_bytes(b"x")

    def tearDown(self):
        self.tmp.cleanup()

    def _borrower(self, mount=None):
        import contextlib
        mount = str(self.esp_mount if mount is None else mount)

        @contextlib.contextmanager
        def borrow(device):
            yield mount
        return borrow

    def _gate(self, mount=None):
        return pipeline.assemble_gate(
            opts(), self.work, esp_borrower=self._borrower(mount))

    def _make_gg(self, kernel=None):
        import plistlib
        gg = self.efi / "OC-GoldenGate"
        gg.mkdir(exist_ok=True)
        if kernel is None:
            kernel = {"Emulate": {"DummyPowerManagement": True}}
        (gg / "config.plist").write_bytes(
            plistlib.dumps({"Kernel": kernel}))
        return gg

    def test_distinct_real_oc_goldengate_passes(self):
        self._make_gg()
        self.assertEqual(self._gate(), "")

    def test_missing_oc_goldengate_refused(self):
        self.assertIn("OC-GoldenGate", self._gate())
        self.assertIn("ありません", self._gate())

    def test_symlink_to_tahoe_oc_refused(self):
        (self.efi / "OC-GoldenGate").symlink_to(
            self.efi / "OC", target_is_directory=True)
        self.assertIn("実ディレクトリではありません", self._gate())

    def test_missing_config_refused(self):
        (self.efi / "OC-GoldenGate").mkdir()
        self.assertIn("config.plist", self._gate())

    def test_config_symlink_refused(self):
        gg = self.efi / "OC-GoldenGate"
        gg.mkdir()
        (gg / "config.plist").symlink_to(
            self.efi / "OC" / "config.plist")
        self.assertIn("config.plist", self._gate())

    def test_unmountable_esp_refused(self):
        self._make_gg()
        self.assertIn("マウントできず", self._gate(mount=""))

    def test_dummy_pm_only_under_quirks_refused(self):
        # Seventh failure shape (2026-12-30): DummyPowerManagement
        # under Kernel.Quirks is inert; OpenCore reads Kernel.Emulate.
        # The gate refuses before assembly, not in post hao-opencore.
        self._make_gg({"Quirks": {"DummyPowerManagement": True}})
        gate = self._gate()
        self.assertIn("Kernel.Emulate.DummyPowerManagement", gate)
        self.assertIn("誤配置", gate)

    def test_dummy_pm_missing_refused(self):
        self._make_gg({})
        self.assertIn("Kernel.Emulate.DummyPowerManagement", self._gate())

    def test_dummy_pm_quirks_entry_beside_emulate_refused(self):
        self._make_gg({"Emulate": {"DummyPowerManagement": True},
                       "Quirks": {"DummyPowerManagement": True}})
        gate = self._gate()
        self.assertIn("誤配置", gate)
        self.assertNotIn("有効でありません", gate)

    def test_unparseable_gg_config_refused(self):
        gg = self._make_gg()
        (gg / "config.plist").write_bytes(b"golden")
        self.assertIn("plistとして読めません", self._gate())

    def test_problems_helper_directly(self):
        from ggpatcher import esp
        self.assertTrue(esp.golden_gate_oc_problems(self.efi))
        self._make_gg()
        self.assertEqual(esp.golden_gate_oc_problems(self.efi), [])


class FreshPurgeTest(unittest.TestCase):
    def test_clean_kit_junk_removes_ds_store_only(self):
        with tempfile.TemporaryDirectory() as td:
            kit = Path(td) / "kit-out"
            (kit / "post").mkdir(parents=True)
            (kit / ".DS_Store").write_bytes(b"x")
            (kit / "post" / ".DS_Store").write_bytes(b"x")
            (kit / "post" / "keep.txt").write_text("k")
            removed = pipeline.clean_kit_junk(kit)
            self.assertEqual(len(removed), 2)
            self.assertTrue((kit / "post" / "keep.txt").exists())

    def test_fresh_purge_keeps_toolchain_and_backup(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "gg-build"
            for name in ("inputs", "store", "work/kit-out",
                         "toolchain", "backup"):
                (work / name).mkdir(parents=True)
            (work / "work" / "kit-out" / "kit.json").write_text("{}")
            (work / "pipeline-state.json").write_text("{}")
            (work / "sudo-kc.sh").write_text("#!/bin/bash\n")
            removed = pipeline.fresh_purge(work)
            self.assertTrue(removed)
            self.assertFalse((work / "inputs").exists())
            self.assertFalse((work / "work").exists())
            self.assertTrue((work / "toolchain").is_dir())
            self.assertTrue((work / "backup").is_dir())
            self.assertTrue((work / "sudo-kc.sh").exists())

    def test_fresh_purge_refuses_unknown_folder(self):
        with tempfile.TemporaryDirectory() as td:
            work = Path(td) / "somewhere" / "else"
            work.mkdir(parents=True)
            (work / "inputs").mkdir()
            with self.assertRaises(ValueError):
                pipeline.fresh_purge(work)
            self.assertTrue((work / "inputs").exists())
