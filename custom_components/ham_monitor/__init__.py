"""
HAM Monitor — Home Assistant custom integration.

Forwards entity availability changes (states are masked to online /
unavailable / unknown / offline — real states never leave the instance),
system error logs, and heartbeat pings to the HAM (Home Assistant Monitor)
telemetry backend for health monitoring and root-cause analysis.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_STATE_CHANGED,
    __version__ as HA_VERSION,
)
from homeassistant.core import CoreState, Event, HomeAssistant, callback

from .const import (
    DOMAIN,
    CONF_HAM_URL,
    CONF_API_TOKEN,
    CONF_TENANT_ID,
    CONF_ENTITY_DOMAINS,
    CONF_ENTITY_IDS,
    CONF_ENTITY_EXCLUDE,
    CONF_SEND_LOGS,
    CONF_LOG_POLL_INTERVAL,
    CONF_HEARTBEAT_INTERVAL,
    DEFAULT_ENTITY_DOMAINS,
    DEFAULT_ENTITY_IDS,
    DEFAULT_ENTITY_EXCLUDE,
    DEFAULT_SEND_LOGS,
    DEFAULT_LOG_POLL_INTERVAL,
    DEFAULT_HEARTBEAT_INTERVAL,
    ENDPOINT_TELEMETRY_EVENTS,
    ENDPOINT_TELEMETRY_LOGS,
    ENDPOINT_HEALTH,
)

_LOGGER = logging.getLogger(__name__)

# Key used to store runtime data in hass.data
DATA_KEY = DOMAIN

# Privacy: HAM only needs availability, never real states. States meaning
# "not working" pass through (the backend counts unavailable/unknown as
# unhealthy); every other state is reported as plain "online".
_PASSTHROUGH_STATES = ("unavailable", "unknown", "offline")


def _mask_state(state: str) -> str:
    return state if str(state).lower() in _PASSTHROUGH_STATES else "online"


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate v1 config entries (shared secret + client-side tenant_id) to v2.

    The v2 backend identifies the instance by its per-instance ingest token,
    so the locally generated tenant_id is dropped. The old shared token will
    be rejected by the server — the user must re-enter the ingest token shown
    when the instance was added in HAM.
    """
    if entry.version == 1:
        data = {k: v for k, v in entry.data.items() if k != CONF_TENANT_ID}
        hass.config_entries.async_update_entry(entry, data=data, version=2)
        _LOGGER.warning(
            "HAM Monitor entry migrated to v2. The old shared API token no "
            "longer works — reconfigure with this instance's ingest token from HAM."
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up HAM Monitor from a config entry."""
    ham_url: str = entry.data[CONF_HAM_URL]
    api_token: str = entry.data[CONF_API_TOKEN]

    # Read options (with fallback defaults)
    entity_domains: list[str] = entry.options.get(
        CONF_ENTITY_DOMAINS, DEFAULT_ENTITY_DOMAINS
    )
    entity_ids: list[str] = entry.options.get(CONF_ENTITY_IDS, DEFAULT_ENTITY_IDS)
    entity_exclude: list[str] = entry.options.get(CONF_ENTITY_EXCLUDE, DEFAULT_ENTITY_EXCLUDE)
    send_logs: bool = entry.options.get(CONF_SEND_LOGS, DEFAULT_SEND_LOGS)
    log_poll_interval: int = entry.options.get(
        CONF_LOG_POLL_INTERVAL, DEFAULT_LOG_POLL_INTERVAL
    )
    heartbeat_interval: int = entry.options.get(
        CONF_HEARTBEAT_INTERVAL, DEFAULT_HEARTBEAT_INTERVAL
    )

    # Shared HTTP session — created once, closed on unload
    session = aiohttp.ClientSession(
        headers={
            "Authorization": f"Bearer {api_token}",
            "Content-Type": "application/json",
        },
        timeout=aiohttp.ClientTimeout(total=15),
    )

    # ── Boot-friendliness helpers ─────────────────────────────────────────────
    # Nothing this integration does may delay HA startup: no network calls in
    # async_setup_entry, and all loops wait for HA to finish booting first.
    async def _wait_until_ha_started() -> None:
        if hass.state is CoreState.running:
            return
        started = asyncio.Event()

        @callback
        def _on_started(_event) -> None:
            started.set()

        unsub = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)
        try:
            await started.wait()
        except asyncio.CancelledError:
            unsub()
            raise

    async def _startup_health_check() -> None:
        """Best-effort reachability log line — runs in the background, never
        during setup (an unreachable HAM server must not slow HA boot)."""
        try:
            async with session.get(f"{ham_url}{ENDPOINT_HEALTH}") as resp:
                if resp.status != 200:
                    _LOGGER.warning(
                        "HAM server returned HTTP %s on startup health check — "
                        "will keep retrying in background",
                        resp.status,
                    )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.warning(
                "Could not reach HAM server at %s on startup: %s — "
                "will keep retrying in background",
                ham_url,
                # A total-timeout error stringifies to nothing; name the class
                # instead, or the line ends in a blank and says nothing.
                str(err) or type(err).__name__,
            )

    # ── Telemetry sender helper ──────────────────────────────────────────────
    async def _send_event(event_type: str, payload: dict[str, Any]) -> None:
        """POST a telemetry event to the HAM backend.

        The backend derives the instance from the ingest token — no ids in the
        body. Serialized with default=str so exotic attribute values (datetime,
        Decimal, enums…) can never break telemetry.
        """
        body = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "payload": payload,
        }
        try:
            async with session.post(
                f"{ham_url}{ENDPOINT_TELEMETRY_EVENTS}",
                data=json.dumps(body, default=str),
            ) as resp:
                if resp.status not in (200, 201):
                    _LOGGER.warning(
                        "HAM event endpoint returned %s for %s",
                        resp.status,
                        event_type,
                    )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug(
                "Failed to send %s event to HAM: %s",
                event_type,
                str(err) or type(err).__name__,
            )

    async def _send_log(error_level: str, raw_message: str, source: str = "core") -> None:
        """POST a telemetry log entry to the HAM backend."""
        body = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error_level": error_level,
            "raw_message": raw_message,
            "source": source,
        }
        try:
            async with session.post(
                f"{ham_url}{ENDPOINT_TELEMETRY_LOGS}", json=body
            ) as resp:
                if resp.status not in (200, 201):
                    _LOGGER.debug(
                        "HAM logs endpoint returned %s", resp.status
                    )
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            _LOGGER.debug("Failed to send log to HAM: %s", str(err) or type(err).__name__)

    # Sets for O(1) lookups. Composition: exclusions win over everything;
    # explicitly-picked entities are monitored even if their domain isn't
    # selected; otherwise any entity in a monitored domain is forwarded.
    monitored_domains: set[str] = set(entity_domains)
    monitored_entity_ids: set[str] = set(entity_ids)
    excluded_entity_ids: set[str] = set(entity_exclude)

    def _is_monitored(entity_id: str | None) -> bool:
        if entity_id is None:
            return False
        if entity_id in excluded_entity_ids:
            return False
        if entity_id in monitored_entity_ids:
            return True
        return entity_id.split(".", 1)[0] in monitored_domains

    # ── 1. State-change listener ─────────────────────────────────────────────
    @callback
    def _state_changed_filter(event_or_data) -> bool:
        """Fast synchronous filter — specific entities, else monitored domains.

        HA 2024.4+ passes the event DATA mapping to event filters; older cores
        passed the Event object. Handle both.
        """
        data = getattr(event_or_data, "data", event_or_data)
        return _is_monitored(data.get("entity_id"))

    async def _handle_state_change(event: Event) -> None:
        """Forward an availability change to the HAM backend.

        States are masked (see _mask_state) so actual states never leave the
        instance, and transitions that don't change the masked value (e.g.
        on → off, both "online") aren't sent at all. No attributes either —
        they carry the real state data.
        """
        old_state = event.data.get("old_state")
        new_state = event.data.get("new_state")

        # Skip if entity just appeared (old_state is None) or was removed
        if old_state is None or new_state is None:
            return

        old_masked = _mask_state(old_state.state)
        new_masked = _mask_state(new_state.state)
        if old_masked == new_masked:
            return

        payload: dict[str, Any] = {
            "entity_id": event.data["entity_id"],
            "old_state": old_masked,
            "new_state": new_masked,
        }

        # Detect unavailable transitions — the backend triggers Hermes RCA on these
        event_type = "state_changed"
        if new_state.state == "unavailable" and old_state.state != "unavailable":
            event_type = "unavailable"

        await _send_event(event_type, payload)

    # Register the listener with async_on_unload for automatic cleanup
    entry.async_on_unload(
        hass.bus.async_listen(
            EVENT_STATE_CHANGED,
            _handle_state_change,
            _state_changed_filter,
        )
    )
    if monitored_entity_ids:
        _LOGGER.info(
            "HAM Monitor: listening for state changes on %d specific entities",
            len(monitored_entity_ids),
        )
    else:
        _LOGGER.info(
            "HAM Monitor: listening for state changes in domains: %s",
            ", ".join(sorted(monitored_domains)),
        )

    # ── 2. System log scraper ────────────────────────────────────────────────
    _seen_log_hashes: set[str] = set()
    _log_scraper_task: asyncio.Task | None = None

    def _format_record(record) -> tuple[str, str] | None:
        """Turn one system_log LogEntry into (LEVEL, verbose message).

        HA's LogEntry stores: `.message` — a deque of up to 5 distinct message
        strings, `.name` — the logger, `.source` — (file, line), `.exception`
        — the traceback text. Returns None for levels we don't forward.
        """
        level = str(getattr(record, "level", "") or "").upper()
        if level not in ("ERROR", "WARNING", "CRITICAL"):
            return None

        raw_message = getattr(record, "message", None)
        if raw_message is None or isinstance(raw_message, str):
            msg = raw_message or ""
        else:
            try:  # deque/list of the distinct messages seen for this group
                msg = " | ".join(str(m) for m in raw_message)
            except TypeError:
                msg = str(raw_message)

        logger_name = str(getattr(record, "name", "") or "")
        source = getattr(record, "source", None)
        src = ""
        if isinstance(source, (list, tuple)) and len(source) == 2:
            src = f" ({source[0]}:{source[1]})"

        full_msg = f"{logger_name}{src}: {msg}" if logger_name else (msg or "(no message)")
        exception = str(getattr(record, "exception", "") or "").strip()
        if exception:
            # Keep the last frame + error type — the most useful line
            exc_lines = exception.splitlines()
            if exc_lines:
                full_msg = f"{full_msg} — {exc_lines[-1].strip()}"
        return level, full_msg

    async def _scrape_system_logs() -> None:
        """Periodically read HA system_log records and forward new errors."""
        await _wait_until_ha_started()
        while True:
            try:
                await asyncio.sleep(log_poll_interval)

                if not send_logs:
                    continue

                # hass.data["system_log"] is the LogErrorHandler; `.records` is
                # a DedupStore (an OrderedDict keyed by (logger, source, cause)).
                # Iterating it directly yields the KEY TUPLES — which have no
                # .message/.name and made every entry render as "(no message)".
                # Iterate the values to get the actual LogEntry objects.
                sys_log = hass.data.get("system_log")
                records_obj = getattr(sys_log, "records", None)
                if records_obj is None:
                    continue
                if hasattr(records_obj, "values"):
                    records = list(records_obj.values())
                else:
                    records = list(records_obj)

                for record in records:
                    formatted = _format_record(record)
                    if formatted is None:
                        continue
                    level, full_msg = formatted

                    # Dedup: HA bumps `.timestamp` on each repeat, so a repeat
                    # produces a new hash → re-sent → HAM coalesces and bumps
                    # the ×N count on the existing group.
                    ts = str(getattr(record, "timestamp", ""))
                    log_hash = f"{ts}:{full_msg[:150]}"
                    if log_hash in _seen_log_hashes:
                        continue
                    _seen_log_hashes.add(log_hash)

                    await _send_log(level, full_msg[:2000], source="core")

                # Limit memory — keep only the last 500 hashes
                if len(_seen_log_hashes) > 500:
                    excess = len(_seen_log_hashes) - 500
                    for _ in range(excess):
                        _seen_log_hashes.pop()

                await _scrape_supervisor_logs()

            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error in HAM log scraper loop", exc_info=True)

    # ── 2b. Supervisor / add-on log scraper ─────────────────────────────────
    # On supervised installs (HA OS), the Supervisor proxies per-add-on logs.
    # Each cycle we pull recent lines per source, push the raw tail to HAM for
    # the per-source log tabs, and forward NEW error/warning lines.
    _ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
    _LINE_LEVEL_RE = re.compile(r"\b(CRITICAL|FATAL|ERROR|WARNING|WARN)\b")
    _LEVEL_MAP = {"FATAL": "CRITICAL", "WARN": "WARNING"}
    _tail_hashes: dict[str, str] = {}
    _seen_source_lines: dict[str, set[str]] = {}
    _addon_cache: list[dict[str, str]] = []

    async def _sup_get(path: str, text: bool = False, params: dict | None = None):
        """GET from the Supervisor via HA's hassio handler; None if unavailable."""
        sup = hass.data.get("hassio")
        if sup is None:
            return None
        try:
            return await sup.send_command(path, method="get", return_text=text,
                                          timeout=20, params=params)
        except TypeError:
            # Older cores lack the params kwarg
            try:
                return await sup.send_command(path, method="get", return_text=text, timeout=20)
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None

    async def _list_addons() -> list[dict[str, str]]:
        """Installed & running add-ons as [{slug, name}]. Empty when unsupervised."""
        resp = await _sup_get("/addons")
        if not isinstance(resp, dict):
            return []
        data = resp.get("data", resp) or {}
        addons = data.get("addons") or []
        return [
            {"slug": a.get("slug"), "name": a.get("name") or a.get("slug")}
            for a in addons
            if isinstance(a, dict) and a.get("slug") and a.get("state") == "started"
        ]

    async def _scrape_supervisor_logs() -> None:
        """Pull supervisor + add-on log tails, forward tails and new error lines."""
        if hass.data.get("hassio") is None:
            return

        addons = await _list_addons()
        _addon_cache.clear()
        _addon_cache.extend(addons)

        sources: list[tuple[str, str, str]] = [
            ("core", "Home Assistant", "/core/logs"),
            ("supervisor", "Supervisor", "/supervisor/logs"),
        ] + [(f"addon:{a['slug']}", a["name"], f"/addons/{a['slug']}/logs") for a in addons]

        for source, name, path in sources:
            raw = await _sup_get(path, text=True, params={"lines": 200})
            if not isinstance(raw, str) or not raw.strip():
                continue
            clean = _ANSI_RE.sub("", raw)
            lines = clean.splitlines()[-200:]
            tail = "\n".join(lines)[-60000:]

            tail_hash = hashlib.sha256(tail.encode()).hexdigest()[:16]
            if _tail_hashes.get(source) != tail_hash:
                _tail_hashes[source] = tail_hash
                await _send_event("log_tail", {"source": source, "name": name, "content": tail})

            # Core errors already arrive (with tracebacks) via system_log —
            # only parse error lines out of supervisor/add-on logs.
            if source == "core":
                continue
            seen = _seen_source_lines.setdefault(source, set())
            sent = 0
            for line in lines:
                line = line.strip()
                if not line or sent >= 20:
                    continue
                m = _LINE_LEVEL_RE.search(line)
                if not m:
                    continue
                line_hash = hashlib.sha256(line.encode()).hexdigest()[:16]
                if line_hash in seen:
                    continue
                seen.add(line_hash)
                level = _LEVEL_MAP.get(m.group(1), m.group(1))
                await _send_log(level, line[:2000], source=source)
                sent += 1
            if len(seen) > 1000:
                _seen_source_lines[source] = set(list(seen)[-500:])

    async def _send_log_sources() -> None:
        """Tell HAM which log sources exist (drives the tabs in the logs view)."""
        sources = [{"source": "core", "name": "Home Assistant"}]
        if hass.data.get("hassio") is not None:
            sources.append({"source": "supervisor", "name": "Supervisor"})
            for a in (_addon_cache or await _list_addons()):
                sources.append({"source": f"addon:{a['slug']}", "name": a["name"]})
        await _send_event("log_sources", {"sources": sources})

    if send_logs:
        # Background task: NOT tracked by bootstrap (a plain
        # hass.async_create_task here made HA boot wait on this infinite loop
        # until the bootstrap timeout), and auto-cancelled on entry unload.
        _log_scraper_task = entry.async_create_background_task(
            hass, _scrape_system_logs(), "ham_monitor log scraper"
        )
        _LOGGER.info(
            "HAM Monitor: system log scraper started (interval: %ds)", log_poll_interval
        )

    # ── 3. Entity snapshot ───────────────────────────────────────────────────
    async def _send_snapshot() -> None:
        """Send the full set of monitored entities and their current states.

        Lets HAM know every monitored entity (not just ones that changed), so
        per-domain health can include entities that are already unavailable.
        """
        entities = [
            {"entity_id": s.entity_id, "state": _mask_state(s.state)}
            for s in hass.states.async_all()
            if _is_monitored(s.entity_id)
        ]
        await _send_event("snapshot", {
            "entities": entities[:2000],
            "instance_name": hass.config.location_name,
        })
        _LOGGER.debug("Sent snapshot of %d monitored entities", len(entities))

    # ── 3b. Person / companion-device scan ───────────────────────────────────
    async def _send_person_devices() -> None:
        """Report each Person's companion-app devices: location-permission,
        app/OS versions, owner. Best-effort — degrades to nulls if the mobile
        app doesn't expose a given sensor."""
        try:
            from homeassistant.helpers import entity_registry as er, device_registry as dr
            ent_reg = er.async_get(hass)
            dev_reg = dr.async_get(hass)
        except Exception:  # noqa: BLE001
            return

        def _sensor_state(device_id: str, suffixes: tuple[str, ...]) -> str | None:
            for entry in er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=False):
                if entry.domain != "sensor":
                    continue
                if entry.entity_id.endswith(suffixes):
                    st = hass.states.get(entry.entity_id)
                    if st and st.state not in ("unknown", "unavailable"):
                        return st.state
            return None

        persons = []
        for st in hass.states.async_all("person"):
            name = st.attributes.get("friendly_name") or st.entity_id.split(".", 1)[1]
            trackers = st.attributes.get("device_trackers") or []
            devices = []
            for tracker in trackers:
                tr_entry = ent_reg.async_get(tracker)
                device_id = getattr(tr_entry, "device_id", None) if tr_entry else None
                if not device_id:
                    continue
                dev = dev_reg.async_get(device_id)
                if dev is None:
                    continue
                devices.append({
                    "device": dev.name_by_user or dev.name or "device",
                    "location_permission": _sensor_state(
                        device_id, ("_location_permission", "_location_permissions")),
                    "app_version": (dev.sw_version
                                    or _sensor_state(device_id, ("_app_version",))),
                    "os_version": _sensor_state(device_id, ("_os_version", "_android_os_version")),
                })
            if devices:
                persons.append({"person": st.entity_id, "name": name, "devices": devices})

        if persons:
            await _send_event("person_devices", {"persons": persons})
            _LOGGER.debug("Sent person-device scan for %d persons", len(persons))

    # ── 3c. Battery scan ─────────────────────────────────────────────────────
    async def _send_batteries() -> None:
        """Report every %-based battery sensor with the device it belongs to."""
        try:
            from homeassistant.helpers import entity_registry as er, device_registry as dr
            ent_reg = er.async_get(hass)
            dev_reg = dr.async_get(hass)
        except Exception:  # noqa: BLE001
            ent_reg = dev_reg = None

        items = []
        for st in hass.states.async_all("sensor"):
            attrs = st.attributes
            if attrs.get("device_class") != "battery":
                continue
            if attrs.get("unit_of_measurement") != "%":
                continue
            try:
                level = float(st.state)
            except (ValueError, TypeError):
                continue
            device_name = None
            if ent_reg is not None:
                entry = ent_reg.async_get(st.entity_id)
                if entry and entry.device_id and dev_reg is not None:
                    dev = dev_reg.async_get(entry.device_id)
                    if dev:
                        device_name = dev.name_by_user or dev.name
            items.append({
                "entity_id": st.entity_id,
                "name": attrs.get("friendly_name") or st.entity_id,
                "device": device_name,
                "level": round(level, 1),
            })
        items.sort(key=lambda b: b["level"])
        await _send_event("batteries", {"batteries": items[:500]})
        _LOGGER.debug("Sent battery scan: %d batteries", len(items))

    # ── 3d. System metrics (CPU / RAM / disk / network) ──────────────────────
    def _collect_metrics() -> dict[str, float] | None:
        """Blocking psutil sampling — run in the executor. Network counters are
        cumulative; HAM computes rates from consecutive samples."""
        try:
            import psutil
        except ImportError:
            return None
        try:
            vm = psutil.virtual_memory()
            net = psutil.net_io_counters()
            try:
                disk = psutil.disk_usage(hass.config.config_dir).percent
            except Exception:  # noqa: BLE001
                disk = psutil.disk_usage("/").percent
            return {
                "cpu": psutil.cpu_percent(interval=None),
                "ram": vm.percent,
                "disk": disk,
                "net_rx_total": float(net.bytes_recv),
                "net_tx_total": float(net.bytes_sent),
            }
        except Exception:  # noqa: BLE001
            return None

    # ── 4. Heartbeat timer ───────────────────────────────────────────────────
    _heartbeat_task: asyncio.Task | None = None

    async def _heartbeat_loop() -> None:
        """Send periodic heartbeats; refresh the entity snapshot every 10th beat."""
        await _wait_until_ha_started()
        await _startup_health_check()
        tick = 0
        while True:
            try:
                payload = {
                    # hass.config.version was removed in modern HA — use the
                    # homeassistant.const constant, which works everywhere.
                    "ha_version": HA_VERSION,
                    "instance_name": hass.config.location_name,
                    "heartbeat_interval": heartbeat_interval,
                }
                metrics = await hass.async_add_executor_job(_collect_metrics)
                if metrics:
                    payload["metrics"] = metrics
                await _send_event("heartbeat", payload)
                if tick % 10 == 0:
                    await _send_snapshot()
                    await _send_person_devices()
                    await _send_batteries()
                    await _send_log_sources()
                tick += 1
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Heartbeat send failed", exc_info=True)

            try:
                await asyncio.sleep(heartbeat_interval)
            except asyncio.CancelledError:
                break

    _heartbeat_task = entry.async_create_background_task(
        hass, _heartbeat_loop(), "ham_monitor heartbeat"
    )
    _LOGGER.info(
        "HAM Monitor: heartbeat started (interval: %ds)", heartbeat_interval
    )

    # ── 4. Options update listener ───────────────────────────────────────────
    async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Reload the integration when options change."""
        _LOGGER.info("HAM Monitor options updated — reloading integration")
        await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_options_updated))

    # ── Store session reference for cleanup ──────────────────────────────────
    hass.data.setdefault(DATA_KEY, {})
    hass.data[DATA_KEY][entry.entry_id] = {
        "session": session,
        "heartbeat_task": _heartbeat_task,
        "log_scraper_task": _log_scraper_task,
    }

    _LOGGER.info("HAM Monitor integration loaded — backend=%s", ham_url)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a HAM Monitor config entry."""
    data = hass.data.get(DATA_KEY, {}).pop(entry.entry_id, None)
    if data:
        # Cancel background tasks
        for key in ("heartbeat_task", "log_scraper_task"):
            task: asyncio.Task | None = data.get(key)
            if task and not task.done():
                task.cancel()

        # Close the HTTP session
        session: aiohttp.ClientSession | None = data.get("session")
        if session and not session.closed:
            await session.close()

    _LOGGER.info("HAM Monitor integration unloaded")
    return True
