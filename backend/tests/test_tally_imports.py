"""A clean process must be able to load the offline study entry points without a credential store."""
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_learning_import_and_masked_url_are_credential_free(tmp_path):
    root = Path(__file__).resolve().parents[2]
    # Do not inherit an application directory, a test database or provider settings.
    probe = """
import sys
from pathlib import Path
from types import SimpleNamespace
root = Path(sys.argv[1])
sys.path[:0] = [str(root / p) for p in ("backend", "packages/harness/src", "packages/sdk-py/src")]
accessed = []
def check(event, args):
    if event == "open" and isinstance(args[0], str) and Path(args[0]).name in (".secret_key", ".env"):
        accessed.append(event)
        raise PermissionError("unexpected credential access")
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo", "socket.sendto"):
        accessed.append(event)
        raise PermissionError("offline check")
sys.addaudithook(check)
import pydantic
import sqlalchemy
from agentlab_harness.agent import structured
from app.tally.host import learning, learn_eligibility, learn_signing, learning_turn, trials
from app.api import tally
from app.data.engine import build_url
from app.tally.host import learn_preflight
for disabled in (True, False):
    result = learn_preflight.inspect(learn_preflight.Request(version=learn_preflight.VERSION,
                                    materials="source text", zone="UTC"), disable_hints=disabled)
    assert result["qualifications"] == dict(submit=None, publish=None)
    assert result["usage"] == dict(model_requests=0, source_reads=0, writes=0)
assert Path(structured.__file__).resolve().is_relative_to(root / "packages" / "harness" / "src")
for module in (learning, learn_eligibility, learn_signing, learning_turn, trials, tally):
    assert Path(module.__file__).resolve().is_relative_to(root / "backend" / "app")
source = SimpleNamespace(kind="postgresql", username="u", host="example.invalid",
                         database="test", port=None, options={})
assert "***" in build_url(source)
assert not accessed, accessed
assert "app.core.crypto" not in sys.modules
assert "app.providers.factory" not in sys.modules
assert "urllib3.util.connection" not in sys.modules
assert "app.tally.host.example" not in sys.modules
assert any(route.path.endswith("/examples/factory") for route in tally.router.routes)
"""
    subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(root)], check=True, cwd=tmp_path,
                   env=dict(AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_SCHEDULER="0",
                            AGENTLAB_DATA_DIR=str(tmp_path), HOME=str(tmp_path)),
                   timeout=60)
    assert not (tmp_path / ".secret_key").exists()


def test_host_and_runtime_share_ports_without_ambient_state():
    from app.tally.host import agent
    from agentlab_harness import dispatch
    from agentlab_harness.agent import structured

    assert agent.Repair is structured.Repair is dispatch.Repair
    assert agent.Dispatch is structured.Dispatch is dispatch.Dispatch
    assert not hasattr(dispatch.invocation_meter, "get")
    for name in ("invocation_trace", "invocation_decision", "accept_named_calls", "native_actions"):
        assert not hasattr(structured, name) and not hasattr(dispatch, name)


def test_missing_credential_store_still_blocks_real_resolution(monkeypatch):
    from app.data.engine import build_url
    from app.providers import factory

    monkeypatch.setitem(sys.modules, "app.core.crypto", None)
    source = SimpleNamespace(kind="postgresql", password=None, options={})
    with pytest.raises(ModuleNotFoundError, match="app.core.crypto"):
        build_url(source, reveal=True)
    with pytest.raises(ModuleNotFoundError, match="app.core.crypto"):
        factory._resolve_key(SimpleNamespace(api_key=None))


def test_resolution_preserves_decryption_precedence_and_propagates_errors(monkeypatch):
    from app.core import crypto
    from app.data.engine import build_url
    from app.providers import factory

    source = SimpleNamespace(kind="postgresql", username="u", host="example.invalid",
                             database="test", port=None, options={})
    provider = SimpleNamespace(kind="openai", api_key=None)
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-fallback")
    assert factory._resolve_key(provider) == "synthetic-fallback"
    provider.api_key = source.password = crypto.encrypt("synthetic-input")
    assert factory._resolve_key(provider) == "synthetic-input"
    assert "synthetic-input" in build_url(source, reveal=True)
    assert "synthetic-input" not in build_url(source)

    def unavailable(_):
        raise OSError("store unavailable")

    monkeypatch.setattr(crypto, "decrypt", unavailable)
    assert "***" in build_url(source)
    with pytest.raises(OSError, match="store unavailable"):
        build_url(source, reveal=True)
    with pytest.raises(OSError, match="store unavailable"):
        factory._resolve_key(provider)
