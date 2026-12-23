"""Optional real-model provider for isolated, synthetic monitoring journeys."""
import os
from pathlib import Path
from urllib.parse import urlsplit

from app.core.crypto import encrypt
from app.db.models import Provider


async def configure_watch_provider(session, model: str) -> None:
    endpoint = Path(os.environ["AGENTLAB_WATCH_LIVE_ENDPOINT_FILE"]).read_text().strip()
    target = urlsplit(endpoint)
    if target.scheme != "http" or target.hostname not in ("localhost", "127.0.0.1", "::1"):
        raise ValueError("The watch browser test expects an isolated loopback provider.")
    session.add(Provider(
        name="watch-assistant", kind="openai_compatible", default_model=model,
        base_url=endpoint, api_key=encrypt("local"), enabled=True,
    ))
    await session.commit()
