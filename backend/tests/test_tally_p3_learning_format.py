"""Settings integration only. No credentials, actual providers or model requests."""
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api import settings
from app.db.models import Provider
from app.tally.host import agent, learn_output
from tests.test_tally_learning_runtime import task


@pytest.mark.parametrize("format", ["openai_tools_strict", "json_schema"])
async def test_create_binding_update_and_required_explicit_rebind(task, format):
    args = dict(name="isolated-" + format, kind="openai_compatible", base_url="http://127.0.0.1:1/v1",
                default_model="local-a", extra={"cap": 2})
    saved = await settings.create_provider(settings.ProviderIn(**args, tally_learning_format=format), task.s)
    declaration = saved.extra[learn_output.SETTING]
    assert saved.extra["cap"] == 2 and declaration["format"] == format
    row = await task.s.get(Provider, saved.id)
    assert learn_output.profile(row)["status"] == "declared"
    assert learn_output.profile(row)["target"] == declaration["target"]
    assert task.prov.id != saved.id
    original = agent.destination(row)
    edit = settings.ProviderPatch(name="renamed")
    same = await settings.update_provider(saved.id, edit, task.s)
    assert same.extra[learn_output.SETTING] == declaration
    result = await settings.update_provider(saved.id, settings.ProviderPatch(default_model="local-b"), task.s)
    assert result.extra[learn_output.SETTING] == declaration
    assert learn_output.profile(row)["status"] == "unsupported"
    assert agent.destination(row) != original
    result = await settings.update_provider(saved.id, settings.ProviderPatch(tally_learning_format=format), task.s)
    assert result.extra["cap"] == 2 and result.extra[learn_output.SETTING]["target"] != declaration["target"]
    assert learn_output.profile(row)["status"] == "declared"
    assert learn_output.profile(task.prov)["status"] == "undeclared"


@pytest.mark.parametrize("change", [dict(default_model=""), dict(kind="mock"), dict(base_url=" ")])
def test_declaring_native_requires_a_target_and_supported_transport(change):
    row = Provider(**{**dict(kind="openai_compatible", base_url="http://127.0.0.1:1/v1",
                            default_model="m", extra={}), **change})
    with pytest.raises(HTTPException) as error:
        settings._declare_learning_output(row, learn_output.TOOLS)
    assert error.value.status_code == 400 and not row.extra


def test_no_implicit_switch_to_tool_or_legacy_mode():
    with pytest.raises(ValidationError):
        settings.ProviderPatch(tally_learning_format="auto")
    row = Provider(kind="openai_compatible", default_model="local", extra={})
    settings._declare_learning_output(row, None)
    assert not row.extra
