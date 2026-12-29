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
             "kc-link", "stage-kit", "esp-backup", "assemble"])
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


class ElevationTest(unittest.TestCase):
    def test_one_shot_admin_dialog_no_password_handling(self):
        cmd = pipeline.elevation_command(
            ["python3", "-m", "ggpatcher", "pipeline", "run"], "alice")
        self.assertEqual(cmd[:2], ["osascript", "-e"])
        self.assertIn("with administrator privileges", cmd[2])
        self.assertIn("GG_ORIGINAL_USER=alice", cmd[2])
        self.assertNotIn("password", cmd[2].lower()
                         .replace("administrator privileges", ""))


if __name__ == "__main__":
    unittest.main()
