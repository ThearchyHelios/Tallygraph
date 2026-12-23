"""Exercise a real pre-M10.4 publication and read it after two application starts.

Run from backend with python -m pytest tests/test_domain_upgrade.py. The previous
application is extracted from local git history. No database dump is required.
"""
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest

from tests.appdb import fresh_postgres_database, is_postgres

BASELINE = "627b2919223b5c3eca3f422afd1d3b407026dc9d"


def test_pre_m104_publication_diagnosis_and_pinned_watch_survive(tmp_path):
    current = Path(__file__).resolve().parents[2]
    fixture = Path(__file__).with_name("fixtures") / "domain_upgrade.py"
    previous = tmp_path / "previous"
    git_env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
    if not shutil.which("git") or subprocess.run(
        ["git", "cat-file", "-e", BASELINE], cwd=current, check=False, env=git_env,
    ).returncode:
        pytest.skip(f"Upgrade test requires local git history including {BASELINE}")
    archive = tmp_path / "previous.zip"
    subprocess.run(["git", "archive", "--format=zip", "-o", str(archive), BASELINE, "--",
                    "backend/app", "packages/harness/src", "packages/sdk-py/src"], check=True, cwd=current, env=git_env)
    with ZipFile(archive) as project:
        project.extractall(previous)

    env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENTLAB_", "ANTHROPIC_", "OPENAI_"))}
    env.update(AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_AUTH_MODE="off", AGENTLAB_SCHEDULER="0",
               AGENTLAB_SECRET_KEY="upgrade-exercise-only", AGENTLAB_DATA_DIR=str(tmp_path / "data"),
               PYTHONDONTWRITEBYTECODE="1")

    target = fresh_postgres_database("upgrade") if is_postgres() else contextlib.nullcontext("")
    with target as url:
        env["AGENTLAB_DATABASE_URL"] = url
        for root, step in [(previous, "legacy"), (current, "upgrade"), (current, "restart")]:
            paths = (root / "backend", root / "packages/harness/src", root / "packages/sdk-py/src")
            subprocess.run([sys.executable, str(fixture), step], cwd=paths[0], check=True, timeout=90,
                           env={**env, "PYTHONPATH": os.pathsep.join(map(str, paths))})
