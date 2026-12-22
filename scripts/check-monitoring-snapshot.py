"""Run the export dialog in Chromium against a fresh, local-only app.

Build the frontend first. Run with python scripts/check-monitoring-snapshot.py
or pass --dist <vite output> and --out <new evidence directory>.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import socket
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=ROOT / "frontend/dist")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--samples", type=Path, help="Also replay the synthetic normal, fault and recovered JSON fixtures")
    args = parser.parse_args()
    if not (args.dist / "index.html").is_file():
        parser.error("Build the frontend before running the browser check.")
    out = args.out or Path(tempfile.mkdtemp(prefix="agentlab-snapshot-"))
    out.mkdir(exist_ok=args.out is None, parents=True)
    for key in tuple(os.environ):
        if key.startswith(("AGENTLAB_", "ANTHROPIC_", "OPENAI_")):
            os.environ.pop(key)
    os.environ.update(AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_SCHEDULER="0", AGENTLAB_WEB_DIST=str(args.dist.resolve()))
    sys.path.insert(0, str(ROOT / "backend"))
    import tests.conftest as isolation
    import uvicorn
    from app.core.artifact_store import put_json
    from app.db.base import Base, engine
    from app.main import app

    if (engine.url.get_backend_name() != "sqlite"
            or Path(engine.url.database).resolve() != (isolation._TMP / "agentlab.db").resolve()):
        raise RuntimeError("Expected an isolated, disposable SQLite database")
    async with engine.begin() as db:
        await db.run_sync(Base.metadata.create_all)
    # Plant secret fields only in this synthetic file. The API must export
    # classification codes without copying any of these strings.
    await put_json({
        "status": "completed", "summary_markdown": "SITE_CANARY_SUMMARY",
        "investigation": {"planner_mode": "planner_offline_deterministic_fallback", "SITE_CANARY_FIELD": 7},
        "ai_runtime": {"provider_kind": "offline", "unavailable_reason": "SITE_CANARY_ERROR"},
        "factor_decomposition": {"status": "stopped_at_parent_unclosed", "note": "SITE_CANARY_FACTOR"},
        "narrative_mode": "fact_card_fallback", "sql": "SITE_CANARY_SQL",
    }, kind="diagnosis_report", run_id="SITE_CANARY_RUN")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", access_log=False, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    raise RuntimeError("Could not start the isolated web server")
                await asyncio.sleep(0.05)
            command = ["node", str(Path(__file__).with_suffix(".mjs")), str(port), str(out.resolve())]
            if args.samples:
                command.append(str(args.samples.resolve()))
            check = await asyncio.create_subprocess_exec(*command, cwd=ROOT)
            try:
                return await asyncio.wait_for(check.wait(), timeout=120)
            except TimeoutError:
                check.terminate()
                await check.wait()
                raise
        finally:
            server.should_exit = True
            await task
            await engine.dispose()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
