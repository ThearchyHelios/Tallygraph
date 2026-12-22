"""Test an independent, stdlib-only copy with no import path into the application."""
from copy import deepcopy
from datetime import timedelta
import json
import shutil
import subprocess
import sys
from pathlib import Path

from app.monitoring import runtime_snapshot as snapshot
from app.monitoring import snapshot_advice
from tests.test_snapshot_sampling import NOW, artifact, samples, watch  # noqa: F401
from tests.test_snapshot_signals import report

CLI = Path(__file__).resolve().parents[2] / "scripts/analyze-monitoring-snapshot.py"


def analyze(folder, *bodies):
    local = folder / "offline.py"
    shutil.copyfile(CLI, local)
    args = []
    for i, doc in enumerate(bodies):
        file = folder / f"SECRET_FILE_{i}.json"
        file.write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        args.append(str(file))
    p = subprocess.run([sys.executable, "-I", "-S", str(local), *args], cwd=folder,
                       capture_output=True, text=True, timeout=8)
    text = p.stdout + p.stderr
    assert "SECRET" not in text and "Traceback" not in text
    return p.returncode, text


async def test_single_legacy_current_and_comparison(samples, tmp_path):
    assert Path(snapshot_advice.__file__).read_text() in CLI.read_text()
    samples.add(watch())
    artifact(samples, "r", NOW, **report(provider="unconfigured"))
    await samples.flush()
    doc = await snapshot.runtime_snapshot(samples, 7)
    rc, text = analyze(tmp_path, doc)
    assert rc == 0 and "未配置真实模型" in text
    for finding in doc["diagnostics"]["findings"]:
        assert snapshot_advice.RULES[finding["reason"]][2] in text
    old = deepcopy(doc)
    del old["diagnostics"]
    assert "旧版" in analyze(tmp_path, old)[1]
    newer = deepcopy(doc)
    newer["generated_at_utc"] = (NOW + timedelta(hours=1)).isoformat()
    assert "匿名计数对照" in analyze(tmp_path, doc, newer)[1]
    for a, b in [(newer, doc), (old, newer), (doc, dict(newer, window_days=14)),
                 (doc, dict(newer, runtime=dict(newer["runtime"], schema_fingerprint="abcabcabcabc")))]:
        assert "不可直接比较" in analyze(tmp_path, a, b)[1]


async def test_bad_files_fail_without_echo(samples, tmp_path):
    doc = await snapshot.runtime_snapshot(samples, 7)
    wrong = deepcopy(doc)
    wrong["diagnostics"]["findings"][0]["reason"] = "SECRET_KEY"
    for bad in [b"SECRET", b'{"a":1,"a":2}', b" " * 262145, b'[' * 9000, [], {}, wrong,
                dict(doc, format="SECRET"), dict(doc, SECRET_NAME=True), dict(doc, window_days=True),
                dict(doc, recent_reports=[{"status": "failed", "SECRET": 2}]),
                dict(doc, current=dict(doc["current"], watches={"SECRET": 1})),
                dict(doc, observations=dict(doc["observations"], count=-1))]:
        rc, text = analyze(tmp_path, bad)
        assert rc == 2 and "无法解读" in text
