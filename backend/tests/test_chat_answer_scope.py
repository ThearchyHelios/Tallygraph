"""A name or label mapped to a different object invalidates a continuation."""
import pytest
from sqlalchemy import select

from app.db.models_ontology import CanonicalEntity
from tests.test_chat_clarification import _assert_asked
from tests.test_chat_intent_conditions import snapshots
from tests.test_chat_object_questions import SCENES, daily_objects  # noqa: F401
from tests.test_modeling_onboarding import iso_env  # noqa: F401


@pytest.mark.parametrize("daily_objects", SCENES, indirect=True)
@pytest.mark.parametrize("grouped", [False, True])
async def test_confirmed_object_code_changes_while_reader_is_in_conversation(iso_env, daily_objects, grouped):
    session, _, _ = iso_env
    ask, label, metric, _ = daily_objects
    start = f"按{label}分组" if grouped else f"1050{label}"
    first = await ask(f"{start} 12月22日的{metric}是多少？")
    await snapshots(session, first)
    entity = await session.scalar(select(CanonicalEntity).filter_by(key="location"))
    entity.members = [{**member, "source_codes": {"daily_reports": "L_B" if member["value"] == "1050" else "L_A"}}
                      for member in entity.members]
    await session.commit()
    second = await ask("那12月21日呢？", follow=True)
    await _assert_asked(second)
    assert "重新" in second["answer"]
    new = await ask(f"1050{label} 12月22日的{metric}是多少？", follow=True)
    snap, = await snapshots(session, new)
    assert "L_B" in snap["sql"] and "L_A" not in snap["sql"]
    assert snap["rows"] == [[1 if label == "网点" else 97]]
