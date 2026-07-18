"""Constants for the HAM Monitor integration."""

DOMAIN = "ham_monitor"

# ── Configuration Keys ───────────────────────────────────────────────────────
CONF_HAM_URL = "ham_url"
CONF_API_TOKEN = "api_token"
CONF_ENTITY_DOMAINS = "entity_domains"
CONF_ENTITY_IDS = "entity_ids"
CONF_ENTITY_EXCLUDE = "entity_exclude"
CONF_SEND_LOGS = "send_logs"
CONF_LOG_POLL_INTERVAL = "log_poll_interval"
CONF_HEARTBEAT_INTERVAL = "heartbeat_interval"

# Legacy key from config entry v1 — removed by async_migrate_entry
CONF_TENANT_ID = "tenant_id"

# ── Defaults ─────────────────────────────────────────────────────────────────
DEFAULT_ENTITY_DOMAINS = [
    "sensor",
    "binary_sensor",
    "light",
    "switch",
    "climate",
    "cover",
    "fan",
    "lock",
    "media_player",
]

# Extra specific entities to monitor IN ADDITION to the selected domains
# (works even if the entity's domain isn't selected).
DEFAULT_ENTITY_IDS: list[str] = []
# Entities to always exclude — overrides both domain and explicit-include.
DEFAULT_ENTITY_EXCLUDE: list[str] = []

DEFAULT_SEND_LOGS = True
DEFAULT_LOG_POLL_INTERVAL = 60       # seconds
DEFAULT_HEARTBEAT_INTERVAL = 30      # seconds

# ── API Endpoints (appended to HAM base URL) ─────────────────────────────────
ENDPOINT_HEALTH = "/health"
ENDPOINT_PING = "/api/v1/telemetry/ping"
ENDPOINT_TELEMETRY_EVENTS = "/api/v1/telemetry/events"
ENDPOINT_TELEMETRY_LOGS = "/api/v1/telemetry/logs"
