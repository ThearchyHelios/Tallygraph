"""Only organization channels explicitly open to independently verified alerts are selectable."""
from __future__ import annotations

import pytest

from app.core.crypto import encrypt
from app.db.models import NotifyChannel
from app.notify.monitoring import EVENT, selected
from tests.test_definition_guide import CASES, prepare_guide
from tests.test_definition_maintenance import _team
from tests.test_modeling_onboarding import iso_env  # noqa: F401

ENDPOINT = "/api/notify/monitoring-channels"


async def add_channel(session, name, **overrides):
    values = dict(scope="global", format="generic", url=encrypt("https://example.invalid/private"),
                  secret=encrypt("do-not-project"), events=[EVENT], enabled=True)
    row = NotifyChannel(name=name, **{**values, **overrides})
    session.add(row)
    await session.flush()
    return row


def reference(item):
    return dict(kind="notify_channel", id=item["id"], revision=item["revision"])


@pytest.mark.parametrize("scene", CASES, ids=lambda s: s[0])
async def test_only_authorized_and_configured_recipient_groups_are_selectable(iso_env, scene):
    session, _, _ = iso_env
    await prepare_guide(iso_env, scene)
    async with _team(session, "caliber_owner") as (reader, reviewer, builder, admin, _):
        assert (await reader.get(ENDPOINT)).status_code == (await reviewer.get(ENDPOINT)).status_code == 403
        assert (await builder.get(ENDPOINT)).json() == {"items": []}
        valid = await add_channel(session, scene[1])
        for name, invalid in (
            ("财务群 https://example.invalid/secret", {}), ("同名组", {}), ("同名组 ", {}),
            ("sales@example.invalid", {}), ("私人", dict(scope="user")), ("仅工作流", dict(scope="app")), ("已关闭", dict(enabled=False)),
            ("组织未授权", dict(events=["task.opened"])), ("缺地址", dict(url="")),
            ("地址无效", dict(url=encrypt("bad"))), ("格式未知", dict(format="unknown")),
            ("邮件未启用", dict(format="email", url=encrypt("test@example.invalid"))),
        ):
            await add_channel(session, name, **invalid)
        await session.commit()
        response = await builder.get(ENDPOINT)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert response.json() == (await admin.get(ENDPOINT)).json()
        [choice] = response.json()["items"]
        assert choice == dict(id=valid.id, name=scene[1], format="generic", revision=choice["revision"])
        ref = reference(choice)
        assert await selected(session, [ref]) == [valid]
        for malformed in ([], [ref, ref], [dict(ref, target="raw")], [dict(ref, kind="webhook")],
                          [dict(id=valid.id)], [dict(ref, revision="stale")], ["placeholder"], {}):
            assert not await selected(session, malformed)
        valid.url = encrypt("https://example.invalid/reassigned")
        await session.commit()
        assert not await selected(session, [ref])
        [changed] = (await builder.get(ENDPOINT)).json()["items"]
        assert changed["revision"] != choice["revision"]
        assert await selected(session, [reference(changed)]) == [valid]
        revoked = await admin.patch("/api/notify/channels/" + valid.id, json={"events": []})
        assert revoked.is_success, revoked.text
        assert not await selected(session, [reference(changed)])
        assert (await builder.get(ENDPOINT)).json() == {"items": []}
