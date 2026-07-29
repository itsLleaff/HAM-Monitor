# HAM Monitor — Home Assistant Integration

[![HACS Compatible](https://img.shields.io/badge/HACS-Custom-blue.svg)](https://hacs.xyz)
[![Home Assistant](https://img.shields.io/badge/Home%20Assistant-2024.1+-blue.svg)](https://www.home-assistant.io)

A custom Home Assistant integration that connects your HA instance to the **HAM (Home Assistant Manager)** dashboard. It forwards entity state changes, system error logs, and heartbeat signals for health monitoring, anomaly detection, and root-cause analysis powered by the Hermes AI agent.

## Features

- **Real-time state monitoring** — Forward entity state changes to HAM filtered by domain (lights, sensors, switches, etc.)
- **System log forwarding** — Automatically scrape and send HA error/warning logs for AI-driven root-cause analysis
- **Heartbeat** — Periodic keepalive pings so HAM can detect offline instances
- **Per-instance ingest token** — Each instance authenticates with its own token; HAM identifies the instance from the token, so telemetry can never be attributed to the wrong site
- **UI-based setup** — Full config flow with connection + token validation and entity domain selection
- **Reconfigurable** — Change monitored domains and intervals via Options Flow without re-entering credentials

## Installation

### Via HACS (Recommended)

1. Open HACS in your Home Assistant instance
2. Click the **⋮** menu (top right) → **Custom repositories**
3. Add this repository URL: `https://github.com/foate/ham-monitor-ha`
4. Select category: **Integration**
5. Click **Add** → find **HAM Monitor** in the list → **Download**
6. Restart Home Assistant

### Manual Installation

1. Copy the `custom_components/ham_monitor/` folder into your Home Assistant `config/custom_components/` directory
2. Restart Home Assistant

## Configuration

### Step 0: Get the ingest token from HAM

In the HAM dashboard, add this instance under **Dashboard → Add Instance**. A one-time
**ingest token** (starts with `hamk_`) is shown — copy it. If you lose it, use the
**rotate ingest token** action on the instance's own page to get a new one.

### Step 1: Connect to HAM Server

1. Go to **Settings → Devices & Services → Add Integration**
2. Search for **HAM Monitor**
3. Enter:
   - **HAM Server URL** — The base URL of your HAM server (e.g., `http://192.168.1.50:1648`)
   - **Ingest Token** — This instance's token from Step 0
4. The integration validates the URL and token before proceeding

### Step 2: Select Entity Domains

Choose which entity domains to monitor. State changes for entities in these domains will be forwarded to HAM:

- Sensor, Binary Sensor, Light, Switch, Climate, Cover, Fan, Lock, Media Player, and more

### Reconfigure Anytime

Go to **Settings → Devices & Services → HAM Monitor → Configure** to:
- Add/remove monitored entity domains
- Toggle system log forwarding
- Adjust heartbeat and log polling intervals

## Data Sent to HAM

HAM identifies the sending instance from the ingest token, so payloads carry no ids.

### State Change Events
```
POST /api/v1/telemetry/events
```
```json
{
  "timestamp": "2026-07-04T12:00:00Z",
  "event_type": "state_changed",
  "payload": {
    "entity_id": "light.living_room",
    "old_state": "on",
    "new_state": "off",
    "attributes": { "brightness": 255 }
  }
}
```

### System Error Logs
```
POST /api/v1/telemetry/logs
```
```json
{
  "timestamp": "2026-07-04T12:00:00Z",
  "error_level": "ERROR",
  "raw_message": "[homeassistant.components.xyz] Component failed to initialize"
}
```

### Heartbeat
```
POST /api/v1/telemetry/events
```
```json
{
  "timestamp": "2026-07-04T12:00:00Z",
  "event_type": "heartbeat",
  "payload": {
    "ha_version": "2025.7.1",
    "instance_name": "Home"
  }
}
```

## Troubleshooting

### "Cannot connect to HAM server"
- Verify your HAM server is reachable: `curl http://<your-ham-ip>:1648/health`
- Check that the URL is reachable from your HA instance (use the host machine's IP, not `localhost`)

### "Authentication failed"
- The ingest token is specific to this instance and shown only once when the instance
  is added in HAM. Rotate it from the instance's page in HAM and reconfigure the integration.

### No events appearing in HAM
- Check Home Assistant logs for `ham_monitor` entries: **Settings → System → Logs**
- Verify at least one entity domain is selected in the integration options
- Confirm the HAM stack's Redis and telemetry workers are running

## Upgrading from v1

v1 entries used a shared secret and a locally generated tenant id. On upgrade the entry
is migrated automatically, but the old shared token no longer works — open the
integration's configuration and enter this instance's ingest token from HAM.

## Requirements

- Home Assistant 2024.1.0 or newer
- HAM server running and reachable over the network
- This instance registered in the HAM dashboard (provides the ingest token)

## License

MIT
