"""V 的公开 R8 复测工具。只运行本树未改的原始 Tally 队列，不判断产品资格。

在 V 根目录用获准的 venv/bin/python -IBS scripts/phase-public-baseline.py <完整 HEAD>。
仅在 macOS 离线沙箱运行。首错保留临时现场，禁止自动重跑。
"""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
STOP = ROOT.parent / "ops" / "STOP"
R8 = "0551861e7384a3a432d7d060063be00ea41aa400"
R8_NODES = "2b7911e2b95886cef1823f7705c87134dab3d5d0d909bf67898c1122acf578f7"
BRANCH = "arch/d1-20261229-V"
MODULES = {
    "app": ROOT / "backend/app",
    "tests": ROOT / "backend/tests",
    "agentlab_harness": ROOT / "packages/harness/src/agentlab_harness",
    "agentlab_sdk": ROOT / "packages/sdk-py/src/agentlab_sdk",
    "agentlab_tui": ROOT / "packages/tui/src/agentlab_tui",
}


def guard():
    if Path.cwd() != ROOT or ROOT.name != "V" or STOP.parent.is_symlink() or not STOP.parent.is_dir():
        raise SystemExit("V root / ops unavailable")
    try:
        STOP.lstat()
    except FileNotFoundError:
        return
    os._exit(92)  # Do not unwind fixtures or remove the scene.


def require(condition, reason):
    if not condition:
        raise SystemExit(reason)


def git(*args):
    guard()
    return subprocess.check_output(
        ["/usr/bin/git", "-c", "core.fsmonitor=false", *args], text=True,
        env={"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"},
    ).strip()


def cohort(head):
    require(git("symbolic-ref", "--short", "HEAD") == BRANCH, "wrong branch")
    require(git("rev-parse", "--show-toplevel") == str(ROOT), "wrong checkout")
    require(git("rev-parse", "HEAD") == head, "HEAD mismatch")
    files = [p for p in git("ls-tree", "-r", "--name-only", R8, "--", "backend/tests").splitlines()
             if Path(p).parent == Path("backend/tests") and Path(p).match("test_tally_*.py")]
    require(len(files) == 67, "R8 file count changed")
    require(not git("diff", "--no-ext-diff", "--name-only", R8, "--", *files),
            "R8 tests changed, review separately")
    require(not git("status", "--porcelain", "--", "backend", "packages/harness/src",
                    "packages/sdk-py/src", "packages/tui/src"),
            "uncommitted runtime or test changes")
    return files


def run(head):
    files = cohort(head)
    require(sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode, "use -IBS")
    require(sys.version_info[:2] == (3, 12), "requires Python 3.12")
    venv = Path(sys.executable).parents[1]
    guard()
    tmp = Path(tempfile.mkdtemp(dir=ROOT / "scripts", prefix="phase-public-scratch."))
    allowed = [venv, Path(sys.base_prefix), *MODULES.values(), tmp]
    config = [ROOT, *(p.parent for p in MODULES.values()), ROOT / "backend/pytest.ini",
              ROOT / "backend/pyproject.toml", Path(__file__).resolve()]
    profile = f"""(version 1)
(allow default)
(deny network*)
(deny file-write*)
(allow file-write* (literal "/dev/null") (subpath {json.dumps(str(tmp))}))
(deny file-read-data (subpath "/Users"))
(allow file-read-data
  {' '.join('(subpath ' + json.dumps(str(p)) + ')' for p in allowed)}
  {' '.join('(literal ' + json.dumps(str(p)) + ')' for p in config)})"""
    env = dict(PATH="/usr/bin:/bin", LANG="en_US.UTF-8", HOME=str(tmp), TMPDIR=str(tmp), TZ="UTC",
               AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_SCHEDULER="0", AGENTLAB_DATA_DIR=str(tmp),
               PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    guard()
    print(f"input={head} cohort={R8} files={len(files)}", flush=True)
    proc = subprocess.Popen(
        ["/usr/bin/sandbox-exec", "-p", profile, sys.executable, "-IBS", "-c",
         "import runpy; runpy.run_path('scripts/phase-public-baseline.py')['measure']()",
         *files], env=env, stdin=subprocess.DEVNULL, start_new_session=True,
    )
    while proc.poll() is None:
        if os.path.lexists(STOP):
            proc.kill()
            proc.wait()
            raise SystemExit(92)
        try:
            proc.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass
    guard()
    if proc.returncode:
        print("retained", tmp.name, flush=True)
        raise SystemExit(proc.returncode)
    require(cohort(head) == files, "inputs changed")
    guard()
    shutil.rmtree(tmp)


def measure():
    from collections import Counter
    from urllib.parse import unquote, urlsplit

    guard()
    tmp = Path(os.environ["TMPDIR"]).resolve()
    require(tmp.parent == ROOT / "scripts" and tmp.name.startswith("phase-public-scratch."),
            "invalid scratch root")
    # Keep raw pytest diagnostics local. Never print parametrized IDs or fixture data.
    diagnostics = os.fdopen(os.dup(2), "w")
    guard()
    with (tmp / "pytest.log").open("xb") as log:
        os.dup2(log.fileno(), 1)
        os.dup2(log.fileno(), 2)
    connections = blocked_loopback_binds = 0

    def audit(event, args):
        nonlocal connections, blocked_loopback_binds
        if event == "open" and args[2] & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR):
            guard()
        elif event in {"os.mkdir", "os.rename", "os.remove", "os.rmdir", "os.symlink", "os.link"}:
            guard()
        elif event == "socket.bind" and args[1] == ("::1", 0):
            # urllib3 imports probe IPv6 support. Refuse the bind before it reaches the OS.
            blocked_loopback_binds += 1
            raise PermissionError("offline")
        elif event == "subprocess.Popen" and args[0] in ("uname", "file"):
            # platform.platform() handles OSError. Keep the SDK metadata probes offline.
            raise PermissionError("subprocess disabled")
        elif event in {"socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo",
                       "subprocess.Popen", "os.system"}:
            frame = sys._getframe(1)
            chain = []
            while frame and len(chain) < 12:
                chain.append((Path(frame.f_code.co_filename).name, frame.f_code.co_name))
                frame = frame.f_back
            print("blocked", event, chain, file=diagnostics, flush=True)
            os._exit(95)
        elif event == "sqlite3.connect":
            guard()
            db = os.fsdecode(args[0])
            if db.startswith("file:"):
                db = unquote(urlsplit(db).path)
            if db != ":memory:" and not Path(db).resolve().is_relative_to(tmp):
                print("blocked non-temporary DB", file=diagnostics, flush=True)
                os._exit(96)
            connections += 1

    sys.addaudithook(audit)
    sys.path[:0] = list(dict.fromkeys(str(p.parent) for p in MODULES.values()))
    sys.path.append(str(Path(sys.executable).parents[1] / "lib/python3.12/site-packages"))
    import pytest

    def origins():
        counts = Counter()
        for name, mod in sys.modules.copy().items():
            top = name.partition(".")[0]
            if top not in MODULES or mod is None:
                continue
            paths = list(getattr(mod, "__path__", ()))
            if getattr(mod, "__file__", None):
                paths.append(mod.__file__)
            require(paths and all(Path(p).resolve().is_relative_to(MODULES[top]) for p in paths),
                    "non-local import: " + top)
            counts[top] += 1
        return counts

    def layer(node):
        key = Path(node.split("::", 1)[0]).stem.split("_")[2]
        return key if key in {"r4", "r5", "r6", "r7", "r8"} else "core"

    class Counts:
        def __init__(self):
            self.nodes = []
            self.called = Counter()
            self.skipped = 0

        def pytest_sessionstart(self, session):
            guard()
            from app.core.config import settings
            from app.db.base import engine

            require(settings.data_dir.resolve().parent == tmp and not settings.db_path.exists()
                    and not settings.scheduler and not settings.database_url and not settings.checkpoint_url
                    and settings.checkpoint_path.parent == settings.data_dir
                    and engine.url.drivername == "sqlite+aiosqlite"
                    and Path(engine.url.database) == settings.db_path, "unisolated runtime")
            require(origins()["app"] > 0, "app missing")

        def pytest_collection_finish(self, session):
            guard()
            if session.testsfailed:
                return  # Keep pytest's original collection error visible.
            self.nodes = [item.nodeid for item in session.items]
            require({item.path.resolve() for item in session.items} == {Path(p).resolve() for p in sys.argv[1:]}
                    and len(set(self.nodes)) == len(self.nodes), "incomplete or duplicate collection")
            imported = origins()
            require(all(imported[k] for k in ("app", "tests", "agentlab_harness"))
                    and "app.tally" in sys.modules, "product not loaded")
            fingerprint = hashlib.sha256("\n".join(sorted(self.nodes)).encode()).hexdigest()
            print("isolated=sqlite origins=V pytest=" + pytest.__version__, file=diagnostics, flush=True)
            print("collected", len(self.nodes), dict(Counter(map(layer, self.nodes))), fingerprint,
                  file=diagnostics, flush=True)
            if fingerprint != R8_NODES:
                pytest.exit("cohort differs from R8", returncode=4)

        def pytest_runtest_logstart(self, nodeid, location):
            guard()

        def pytest_runtest_logreport(self, report):
            guard()
            if report.failed:
                # A failed qualification assertion must be inspected before any teardown or retry.
                print("first failure", layer(report.nodeid), self.nodes.index(report.nodeid) + 1,
                      report.when, file=diagnostics, flush=True)
                print(report.longreprtext, flush=True)
                os._exit(1)
            if report.skipped or hasattr(report, "wasxfail"):
                self.skipped += 1
            elif report.when == "call" and report.passed:
                self.called[layer(report.nodeid)] += 1

    counts = Counts()
    guard()
    result = pytest.main(["-x", "-p", "no:cacheprovider", "-p", "pytest_asyncio.plugin",
                          "--basetemp", str(tmp / "fixtures"), *sys.argv[1:]], plugins=[counts])
    guard()
    status = int(result) or int(bool(counts.skipped or counts.called.total() != len(counts.nodes)))
    summary = dict(passed_calls=counts.called, skipped_or_xfail=counts.skipped, local_modules=origins(),
                   sqlite_connections=connections, blocked_loopback_binds=blocked_loopback_binds, exit=status)
    print(json.dumps(summary, sort_keys=True), file=diagnostics, flush=True)
    raise SystemExit(status)


if __name__ == "__main__":
    guard()
    require(len(sys.argv) == 2, "pass the expected full HEAD")
    run(sys.argv[1])
