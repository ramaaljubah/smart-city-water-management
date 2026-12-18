"""Runtime configuration, loaded from environment variables (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so the project needs no extra dependency."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv(ROOT / ".env")


def _list(name: str, default: str = "") -> list[str]:
    return [v.strip() for v in os.environ.get(name, default).split(",") if v.strip()]


@dataclass
class Settings:
    module_id: str = "water"
    schema_version: str = "3.0"
    host: str = os.environ.get("WATER_HOST", "0.0.0.0")
    port: int = int(os.environ.get("WATER_PORT", "8005"))
    db_path: str = os.environ.get("WATER_DB_PATH", str(ROOT / "data" / "water.db"))
    # mock = in-process partner mocks that follow the V3.0 contracts
    # hub  = real Integration Hub (POST /v1/events, GET /v1/events?since=)
    integration_mode: str = os.environ.get("INTEGRATION_MODE", "mock")
    hub_url: str = os.environ.get("HUB_URL", "")
    operator_key: str = os.environ.get("WATER_OPERATOR_KEY", "")
    hub_api_key: str = os.environ.get("HUB_API_KEY", "")
    hub_poll_seconds: float = float(os.environ.get("HUB_POLL_SECONDS", "2"))
    scheduler_interval_seconds: float = float(os.environ.get("WATER_SCHEDULER_INTERVAL_SECONDS", "2"))
    scheduler_enabled: bool = os.environ.get("WATER_SCHEDULER_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    # The legacy receiver and the optional V3.0 webhook have separate scopes.
    inbound_api_keys: list[str] = field(default_factory=lambda: _list("INBOUND_API_KEYS", "dev-water-key"))
    hub_webhook_api_key: str = os.environ.get("HUB_WEBHOOK_API_KEY", "")
    tz_offset: str = os.environ.get("CITY_TZ_OFFSET", "+02:00")
    freshness_seconds: int = int(os.environ.get("FRESHNESS_SECONDS", "600"))
    task_timeout_seconds: int = int(os.environ.get("TASK_TIMEOUT_SECONDS", "120"))
    closure_window_minutes: int = int(os.environ.get("CLOSURE_WINDOW_MINUTES", "60"))
    # Relationship IDs whose contract directions are enabled (Management enables tested directions)
    enabled_links: list[str] = field(default_factory=lambda: _list("ENABLED_LINKS", "R03,R22,R14,R19,R20,R21"))
    simulation_tick_seconds: float = float(os.environ.get("SIM_TICK_SECONDS", "0"))


settings = Settings()
