"""Exercise denial before Docker load; no access to the host daemon."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import trial_image as audit


class LayerCheck(unittest.TestCase):
    def test_excludes_private_material_in_any_layer(self):
        for path in ("data/agentlab.db", "data/uploads/file.csv", "var/tmp/.env", "root/.aws/config",
                     "app/backend/.env.local", "app/real.key", "app/path/client.pem", "Users/foo/project",
                     "etc/profile/client.ovpn", "app/codex-session-private.md", "../other", "/absolute"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                audit._member(path)

    def test_runtime_sources_and_public_trust(self):
        for path in ("app/backend/app/data/engine.py", "app/web/app.js", "etc/ssl/certs/A.pem",
                     "opt/venv/lib/python3.12/site-packages/certifi/cacert.pem"):
            audit._member(path)
