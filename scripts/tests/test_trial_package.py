"""Acceptance for the trial tar and non-destructive packaging entry."""
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import package_trial as package


class PackagingTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.target = self.root / "agentlab-fixture-linux-amd64.tar"
        self.files = set(package.RUNTIME) | {"BUILD.json", "image.tar"}
        for name in self.files:
            (self.bundle / name).write_text(name)

    def test_exact_export_is_checked_inside_and_outside(self):
        digest = package.archive(self.bundle, self.target)
        self.assertEqual(digest, package.checksum(self.target))
        self.assertEqual(self.target.with_suffix(".tar.sha256").read_text(), f"{digest}  {self.target.name}\n")
        with tarfile.open(self.target) as archive:
            self.assertEqual(set(archive.getnames()), {
                self.target.stem + "/" + name for name in self.files | {"SHA256SUMS"}})
            script = archive.getmember(self.target.stem + "/deploy.sh")
            self.assertEqual(script.mode, 0o755)
            self.assertFalse(script.uname or script.gname)
            for name in self.files:
                self.assertEqual(archive.extractfile(self.target.stem + "/" + name).read().decode(), name)

    def test_rejects_private_extra_missing_or_linked_files(self):
        item = self.bundle / "agentlab.env"
        item.write_text("DONT_INCLUDE")
        with self.assertRaises(ValueError):
            package.archive(self.bundle, self.target)
        item.unlink()
        item = self.bundle / "README.md"
        item.unlink()
        with self.assertRaises(ValueError):
            package.archive(self.bundle, self.target)
        item.symlink_to(self.bundle / "trial.py")
        with self.assertRaises(ValueError):
            package.archive(self.bundle, self.target)
        self.assertFalse(self.target.exists())

    def test_rejects_existing_output_tag_and_cleanup(self):
        with patch.object(package.subprocess, "check_output", return_value=b"exists") as command:
            with self.assertRaises(FileExistsError):
                package.build("new", "linux/amd64", self.root)
            with self.assertRaisesRegex(ValueError, "版本"):
                package.build("../bad", "linux/amd64", self.root / "new")
            command.assert_not_called()
            with self.assertRaises(FileExistsError):
                package.build("existing", "linux/amd64", self.root / "new")
        self.assertFalse((self.root / "new").exists())
        result = subprocess.run(["bash", str(package.ROOT / "scripts/package-docker.sh"),
                                 "--trial", "--version", "fixture", "--platform", "linux/amd64",
                                 "--out", str(self.root / "new"), "--keep", "1"], capture_output=True)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"--keep", result.stderr)
        self.assertFalse((self.root / "new").exists())
