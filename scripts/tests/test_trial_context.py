"""No credentials, local databases or historical evidence in the trial build."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trial_context as ctx


class CleanContext(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.work = Path(td.name)
        self.repo = self.work / "repo"
        self.repo.mkdir()
        self.git("init", "-q")
        for name in ctx.ENTRY_FILES | {"backend/app/a.py", "frontend/src/home.tsx", "packages/sdk-py/src/api.py"}:
            self.write(name)
        for forbidden in [".env", "codex-session-test.md", "deploy/agentlab.env", "backend/app/.env",
                          "backend/app/data/private.db", "backend/app/data/upload.xlsx", "backend/tests/labels.py",
                          "frontend/src/dev/fixtures/evidence.ts", "frontend/src/run/__tests__/sample.ts",
                          "frontend/src/private.json", "frontend/public/export.csv", "outputs/review/readout.py",
                          "packages/harness/src/local.pem", "data/agentlab.db", "backup/vpn.ovpn"]:
            self.write(forbidden, "SHOULD_NOT_SHIP")
        self.git("add", ".")
        self.git("-c", "user.name=TEST", "-c", "user.email=t@example.com", "commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def write(self, name, text="ok"):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def stage(self, name="test"):
        out = self.work / name
        ctx.stage(self.repo, out)
        return json.loads((out / "BUILD.json").read_text())

    def test_context_includes_changes_but_excludes_private_and_test_material(self):
        first = self.stage()
        self.assertFalse(first["source_dirty"])
        root = self.work / "test" / "context"
        self.assertTrue((root / "frontend/src/home.tsx").exists())
        self.assertTrue((root / "frontend/src/pages/monitoring/snapshotAdvice.json").exists())
        self.assertTrue((root / "packages/sdk-py/src/api.py").exists())
        self.assertFalse(any(p.read_text() == "SHOULD_NOT_SHIP" for p in root.rglob("*") if p.is_file()))
        self.write("backend/app/a.py", "edited")
        updated = self.stage("changed")
        self.assertTrue(updated["source_dirty"])
        self.assertNotEqual(first["context_sha256"], updated["context_sha256"])
        self.assertNotEqual(first["backend_fingerprint"], updated["backend_fingerprint"])
        self.assertEqual(updated, self.stage("repeat"))

    def test_no_symlinks_untracked_sources_or_reused_directories(self):
        self.stage()
        with self.assertRaises(FileExistsError):
            self.stage()
        path = self.write("backend/app/new.py")
        with self.assertRaises(ValueError):
            self.stage("untracked")
        path.unlink()
        path.symlink_to(self.repo / ".env")
        self.git("add", ".")
        with self.assertRaises(ValueError):
            self.stage("link")


if __name__ == "__main__":
    unittest.main()
