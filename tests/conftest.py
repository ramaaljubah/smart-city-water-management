import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("WATER_DB_PATH", ":memory:")
os.environ.setdefault("INTEGRATION_MODE", "mock")

from fastapi.testclient import TestClient  # noqa: E402

from water_app.clock import clock  # noqa: E402
from water_app.main import create_app  # noqa: E402
from water_app.service import WaterService  # noqa: E402

API_KEY = "dev-water-key"


@pytest.fixture
def svc():
    clock.reset()
    s = WaterService(db_path=":memory:", mode="mock")
    yield s
    clock.reset()


@pytest.fixture
def client(svc):
    return TestClient(create_app(svc))


def envelope(svc, *, source, key, payload, message_type="task_request", relationship_id=None, **extra):
    """Build a partner-originated envelope with the shared adapter's envelope builder."""
    from water_app import contracts as K
    import uuid
    link = K.find_link(key, source)
    body = {"task_type": key, **payload} if message_type == "task_request" else payload
    env = svc.adapter.envelope(message_type=message_type, source=source, target_module="water", payload=body,
                               correlation_id=str(uuid.uuid4()),
                               relationship_id=relationship_id if relationship_id is not None else (link.relationship_id if link else "R00"),
                               event_type=key if message_type == "event" else None,
                               task_id=str(uuid.uuid4()) if message_type == "task_request" else None)
    env.update(extra)
    return env
