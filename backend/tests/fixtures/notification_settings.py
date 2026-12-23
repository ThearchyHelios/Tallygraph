"""Keep notification settings and the cached public URL local to each scenario."""
from contextlib import asynccontextmanager

from sqlalchemy import delete, select

from app.core import public_url
from app.db.base import SessionLocal
from app.db.models import Setting


@asynccontextmanager
async def notification_settings(*, address: str | None = None, clear_run: bool = False):
    group = public_url.SETTING_GROUP
    keys = [group, "run"] if clear_run else [group]
    async with SessionLocal() as session:
        before = {k: v for k, v in await session.execute(
            select(Setting.key, Setting.value).where(Setting.key.in_(keys)))}
        await session.execute(delete(Setting).where(Setting.key.in_(keys)))
        if address is not None:
            session.add(Setting(key=group, value={**before.get(group, {}), "public_base_url": address}))
        await session.commit()
    try:
        await public_url.refresh()
        yield
    finally:
        async with SessionLocal() as session:
            await session.execute(delete(Setting).where(Setting.key.in_(keys)))
            session.add_all([Setting(key=k, value=v) for k, v in before.items()])
            await session.commit()
            await public_url.refresh(session)
