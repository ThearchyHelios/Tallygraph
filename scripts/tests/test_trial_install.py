"""Offline trial deployment checks without reading the user's Docker context."""
from hashlib import sha256
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy/trial"))
import trial


class TrialTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for name in trial.FILES:
            (self.folder / name).write_bytes(b"test")
        (self.folder / "BUILD.json").write_text(json.dumps(dict(
            platform="linux/amd64", image="agentlab:preview", image_id="fixture", manifest_id="archive")))
        self.env = self.folder / "agentlab.env"
        self.example = Path(trial.__file__).with_name("agentlab.env.example").read_text()
        self.env.write_text(self.example)
        (self.folder / "SHA256SUMS").write_text("".join(
            f"{sha256((self.folder / name).read_bytes()).hexdigest()}  {name}\n" for name in trial.FILES))

    def test_fail_closed_config(self):
        for text in ["HOST_PORT=9876", "HTTPS_PROXY=http://localhost", "MODEL=foo", "BAD LINE"]:
            self.env.write_text(self.example + text)
            with self.assertRaises(ValueError):
                trial.config(self.env)
        for text in ("NETWORK=approved", "SCHEDULER=1", "INSTANCE=../test", "HOST_PORT=80"):
            key = text.split("=")[0]
            self.env.write_text("\n".join(text if line.startswith(key) else line
                                         for line in self.example.splitlines()))
            with self.assertRaises(ValueError):
                trial.config(self.env)

    def test_package_is_verified_before_docker(self):
        (self.folder / "image.tar").write_bytes(b"changed")
        with patch.object(trial, "docker") as command, self.assertRaises(ValueError):
            trial.Trial(self.folder)
        command.assert_not_called()

    def test_rejects_conflicts_and_implicit_emulation(self):
        app = trial.Trial(self.folder)
        with patch.object(trial, "docker") as command, patch.object(trial, "resource", return_value=""):
            with self.assertRaisesRegex(ValueError, "平台"):
                app.install("linux/arm64", False)
        command.assert_not_called()
        with patch.object(trial, "docker") as command, patch.object(trial, "resource", return_value="foreign"):
            with self.assertRaisesRegex(ValueError, "实例已存在"):
                app.install("linux/amd64", False)
            with self.assertRaisesRegex(ValueError, "同名镜像"):
                app.load()
        command.assert_not_called()

    def test_default_invocation_is_isolated(self):
        app = trial.Trial(self.folder)
        with patch.object(trial, "docker") as command, patch.object(trial, "resource", return_value=""), \
                patch.object(app, "load"), patch.object(app, "check"), patch.object(app, "assert_data_class"), \
                patch.object(trial.socket, "socket"):
            app.install("linux/amd64", False)
        calls = [call.args for call in command.call_args_list]
        network, = [args for args in calls if args[:2] == ("network", "create")]
        self.assertIn("--internal", network)
        backend, relay = [args for args in calls if args[0] == "run"]
        self.assertIn("AGENTLAB_SCHEDULER=0", backend)
        self.assertIn("AGENTLAB_DISABLE_DOTENV=1", backend)
        self.assertNotIn("-p", backend)
        self.assertIn("127.0.0.1:18751:8000", relay)
        self.assertNotIn("--mount", relay)
        for args in (backend, relay):
            self.assertIn("--pull=never", args)
            self.assertIn("HTTPS_PROXY=", args)
            self.assertNotIn("--env-file", args)
        with patch.object(trial, "resource", return_value="foreign"), patch.object(trial, "docker") as command:
            with self.assertRaisesRegex(ValueError, "归属"):
                app.stop()
        command.assert_not_called()

    def test_demo_only_purge_and_immutable_volume_class(self):
        app = trial.Trial(self.folder)
        with patch.object(trial, "resource", return_value="site"), patch.object(app, "owned"), \
                patch.object(trial, "docker") as command:
            with self.assertRaisesRegex(ValueError, "confirm"):
                app.purge_demo("wrong")
            with self.assertRaisesRegex(ValueError, "卷标"):
                app.purge_demo("demo01")
            app.cfg["DATA_CLASS"] = "site"
            with self.assertRaisesRegex(ValueError, "demo"):
                app.purge_demo("demo01")
        command.assert_not_called()

    def test_rejects_volume_race_and_unexpected_mount(self):
        app = trial.Trial(self.folder)
        with patch.object(trial, "resource", return_value="foreign"), self.assertRaisesRegex(ValueError, "拒绝写入"):
            app.assert_data_class("expected")
        with patch.object(app, "owned"), patch.object(app, "assert_data_class"), \
                patch.object(trial, "resource", return_value='[{"Destination":"/data","RW":true,"Type":"bind"}]'):
            with self.assertRaisesRegex(ValueError, "挂载"):
                app.check()

    def test_upgrade_never_marks_site_data_as_demo_or_copies_live_volume(self):
        old = trial.Trial(self.folder)
        self.env.write_text(self.example.replace("demo01", "demo02"))
        app = trial.Trial(self.folder)
        with patch.object(old, "owned"), patch.object(old, "assert_data_class"), \
                patch.object(trial, "resource", return_value="running"), patch.object(trial, "docker") as command:
            with self.assertRaisesRegex(ValueError, "stop"):
                app.allow_copy(old)
            old.cfg["DATA_CLASS"] = "site"
            with self.assertRaisesRegex(ValueError, "原数据用途"):
                app.allow_copy(old)
        command.assert_not_called()
