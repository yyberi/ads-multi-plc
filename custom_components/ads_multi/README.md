# ADS (Multi-PLC) - Home Assistant Custom Integration

This integration connects one or more Beckhoff TwinCAT PLCs to Home Assistant using ADS (`pyads`).
Each PLC is added as its own config entry and appears as a separate device with its own entities.

## Features

- Multi-PLC support (one config entry per PLC)
- Variable-based entities:
  - `sensor`
  - `binary_sensor`
  - `switch`
  - `number`
- Room thermostats with wall and floor sensors, heating, cooling and presets
- Editable ADS Room Climate dashboard card with controller output and optional sensors
- Light profiles with optional brightness, color temperature, RGB, sensors and command buttons
- Optional automatic ADS route setup during onboarding
- Hybrid read model:
  - Polling for regular reads
  - ADS notifications for async reads
- Diagnostics entities for:
  - `pyads` version
  - current local IP
  - async subscription count and status

## Requirements

- Home Assistant 2024.12+
- `pyads >= 3.4.0` (installed automatically via `manifest.json`)
- Network access to your PLC(s)
- ADS route configured, or credentials available for automatic route setup

## Development

Local development uses a Python virtual environment in `.venv`.
Use Python 3.13 or newer.

```bash
scripts/setup
scripts/develop
```

`scripts/setup` creates `.venv` and installs the development requirements.
`scripts/develop` starts Home Assistant with this repository's `custom_components` directory on `PYTHONPATH`.
If `python3` points to an older Python, run setup with `PYTHON_BIN=python3.13 scripts/setup`.

## Installation

1. Copy `custom_components/ads_multi/` to:
   - `<config>/custom_components/ads_multi/`
2. Restart Home Assistant.
3. Go to **Settings -> Devices & Services -> Add Integration**.
4. Search for **ADS (Multi-PLC)**.
5. Add each PLC as a separate integration entry.

## Configuration Flow

### 1) Add PLC connection

During initial setup, provide:

- PLC name
- AMS Net ID (for example `192.168.1.100.1.1`)
- PLC IP address (for example `192.168.1.100`)
- ADS port (default `851`)
- Optional route settings:
  - enable automatic route creation
  - route name
  - PLC username/password for route creation
  - Home Assistant hostname or IP address as seen by the PLC. Leave the field
    blank to use the local address selected for the route to that PLC. Set it
    explicitly if the PLC reaches Home Assistant through a container host or NAT.

After connection test succeeds, the PLC entry is created.

### 2) Configure PLCs, variables, lights, and thermostats

In **Settings → Devices & services → Beckhoff ADS (Multi-PLC)**, use
**Configure** on a PLC to open Beckhoff ADS Manager with the PLC highlighted. Use it to
edit route settings, manage YAML backups, view diagnostics, browse symbols,
and manage entities and templates. **Add PLC** opens a form in the Manager and
uses the original connection test. **Remove PLC** removes the connection and
its configuration from Home Assistant and updates the automatic YAML backup.
The ADS route on the PLC remains in place.
**Browse** shows the same symbol tree and search results as **Symbol browser**.
Click a compatible symbol row to fill the field. In **Symbol browser**, **Use path**
on a BOOL symbol fills the on/off command for a new light.
A template can apply the same field mapping to multiple lights.
A light can use separate command and feedback symbols. An empty feedback field
uses the command symbol for both. Templates and saved lights are included in
YAML backups.

## Optional HomeKit export

The **HomeKit** tab in ADS Manager works with an existing
[HomeKit Bridge](https://www.home-assistant.io/integrations/homekit/) configured
in YAML. The export is off by default. Keep the following reference in
`configuration.yaml`.

```yaml
homekit: !include homekit.yaml
```

For example, the original `homekit.yaml` might contain this manual list.

```yaml
- name: Home Assistant
  filter:
    include_entities:
      - cover.garage_door_controller_garage_door
      - sensor.sauna_lampotila
      - select.iv_kone_1_mode
```

1. Open **HomeKit**, enable ADS export and select entities across any PLCs.
   Entities already shared manually are marked `homekit.yaml` and stay under
   manual control. To manage one of those entities from ADS Manager, remove
   its manual entry first and refresh the tab. Keep at least one manual
   inclusion in place.
2. Choose **Save and reload HomeKit**. The first edit saves the original as
   `homekit.yaml.ads_multi.bak`. ADS Manager adds
   `include_entity_globs: !include homekit_ads.yaml` inside the bridge filter.
   It writes exact registry IDs to `homekit_ads.yaml` and calls `homekit.reload`
   when available. HomeKit Bridge determines which entities can appear in
   Apple Home. Only select a command button if you intend to expose its PLC action.
3. Disable export and save to remove the include. Your manual entries remain
   active. The generated list is retained for reuse. Keep both HomeKit files
   with your Home Assistant backups. Renames and removals in the entity
   registry update the generated list automatically.

The editor supports one bridge with a block-style filter and a nonempty
`include_entities` or `include_domains` list. An empty HomeKit filter can
expose all supported entities. Existing custom glob and exclusion filters,
multiple bridges and hand-edited export files are left untouched. If HomeKit
reload is unavailable, check the reference above and restart Home Assistant.

## Settings Backup / Restore (YAML)

Integration keeps a YAML snapshot of all ADS Multi config entries in:

- `/config/ads_multi_settings.yaml`

The snapshot is updated automatically when entries are set up or updated.

Home Assistant administrators can trigger export/import manually via service actions:

- `ads_multi.export_settings`
- `ads_multi.import_settings`

Optional service fields:

- `file_path`: custom `.yaml` or `.yml` path in the Home Assistant configuration
  directory or in an `allowlist_external_dirs` directory. Exports can replace
  an existing ADS Multi settings snapshot at that path.
- `overwrite_existing` (import only, default `true`)

An import validates every PLC entry before applying the settings.

### Route passwords and secrets

Home Assistant stores the route password in the PLC's config entry. Leave the
password field blank when editing the route to keep the current password.
Select **Poista tallennettu salasana** to clear it.

The YAML export contains the PLC and route settings without the password. When
restoring it on a fresh instance, enter the password in the route settings if
automatic route creation requires one. Use an encrypted Home Assistant backup
to transfer the full configuration with its saved credentials.

To restore an older YAML export that contains `route_password_secret`, keep
the corresponding key in `/config/secrets.yaml` available during import.

### Example files

`/config/ads_multi_settings.yaml`

```yaml
version: 1
exported_at: "2026-05-01T08:15:30.000000+00:00"
entries:
  - plc_name: TALO_CX7000
    ams_net_id: "192.168.1.100.1.1"
    ip_address: "192.168.1.100"
    ip_port: 851
    variables:
      - name: MAIN.rRoomTemp
        type: REAL
        friendly_name: Olohuoneen lämpö
        unit: "°C"
        device_class: temperature
        writable: false
        async_read: true
    device_profiles:
      - profile_type: light
        id: mh1_katto
        name: MH1 katto
        on_off:
          name: MAIN.bMh1LightOn
          type: BOOL
        brightness:
          name: MAIN.iMh1Dim
          type: INT
          min: 0
          max: 100
        red: {name: MAIN.nRed, type: BYTE}
        green: {name: MAIN.nGreen, type: BYTE}
        blue: {name: MAIN.nBlue, type: BYTE}
        entities:
          - kind: sensor
            friendly_name: Käyttöaika
            name: MAIN.nSeconds
            type: DWORD
            unit: s
            state_class: total_increasing
          - kind: button
            friendly_name: Nollaa käyttöaika
            name: MAIN.bResetTime
            type: BOOL
          - kind: sensor
            friendly_name: Kytkentäkerrat
            name: MAIN.nCycles
            type: DINT
            state_class: total_increasing
          - kind: button
            friendly_name: Nollaa kytkentäkerrat
            name: MAIN.bResetCycles
            type: BOOL
    enable_route_config: true
    route_name: HA-PLC1
    route_username: plcadmin
    sender_ams: "192.168.1.10.1.1"
```

Note: keep light profile `id` stable. You can change `name`, but if you change `id`, Home Assistant treats it as a new light entity.

## Variable Configuration

Supported variable types in UI:

- `BOOL`
- `BYTE`
- `WORD`
- `DWORD`
- `INT`
- `DINT`
- `REAL`
- `LREAL`
- `STRING`

Variable fields:

- `name` (required): full PLC symbol, e.g. `MAIN.rRoomTemp`
- `type` (required): ADS data type
- `friendly_name` (optional)
- `unit` (optional)
- `device_class` (optional)
- `writable` (optional):
  - writable `BOOL` -> `switch`
  - writable numeric types -> `number`
- `async_read` (optional):
  - enables ADS notification-based updates for that variable

## Room thermostats

In **Entities → Add entity → Room thermostat**, name the room and choose a wall
sensor, a floor sensor or both. Each temperature gets its own Home Assistant
sensor with measurement statistics. With both sensors present, choose which
temperature the thermostat displays. The wall sensor is the default. If the
selected reading is lost, the thermostat reports an unknown temperature and the
other sensor continues to update independently.

Map a writable **Setpoint** in °C. Enter the PLC's limits and increment. The
defaults are 5–35 °C with a 0.5 °C step for floating point commands and 1 °C for
integers. Use whole-degree limits and steps for integer commands. The PLC owns
the control loop, sensor selection for regulation, and floor limits. Changing
the displayed temperature source only changes what Home Assistant shows.

- For a fixed operating mode, choose Heat (default), Cool, Heat and cool, or Auto.
- For **PLC mode selection**, enter the integer code of each supported mode.
  Leave unsupported modes blank. The same mapping applies to command and feedback.
- Optionally map heating and cooling activity bits, relative humidity (%),
  controller output (%) and named presets such as Home and Away.
- For the setpoint, mode and preset, leave feedback empty to read the command
  symbol. With separate feedback the thermostat waits for the PLC's actual value.
  An unmapped code appears as unknown. Saving a configuration sends no commands.

For repeated function blocks, create a **Thermostat template** under **Templates**
using relative paths such as `rWall` and `rTarget`. Under **Entities → Multiple rooms**,
select the template and add structures such as `GVL.Rooms[1]`. Override individual
rooms as needed. Saved rooms keep their mappings when the template changes.
The native options form also accepts a room mapping in YAML.

Example entry under a PLC's `device_profiles` in the YAML backup

```yaml
- profile_type: climate
  id: living_room
  name: Living room
  wall: {name: GVL.Living.rWall, type: REAL}
  floor: {name: GVL.Living.rFloor, type: REAL}
  primary: wall
  target:
    name: GVL.Living.rSet
    type: REAL
    min: 16
    max: 28
    step: 0.5
    feedback: {name: GVL.Living.rActualSet, type: REAL}
  mode:
    name: GVL.Living.nMode
    type: INT
    feedback: {name: GVL.Living.nActualMode, type: INT}
    values: {"off": 0, heat: 10, cool: 20, heat_cool: 30, auto: 40}
  heating: {name: GVL.Living.bHeating, type: BOOL}
  cooling: {name: GVL.Living.bCooling, type: BOOL}
  humidity: {name: GVL.Living.rHumidity, type: REAL}
  output: {name: GVL.Living.rOutput, type: REAL}
  preset:
    name: GVL.Living.nPreset
    type: INT
    values: {Home: 1, Away: 2, Night: 3}
```

For a floor-only heating zone, keep `floor` and `target`, omit `wall` and
`primary`, and replace the `mode` block with `fixed_mode: heat`. Quote `"off"`
in YAML so it remains a string. Keep the profile ID stable across renames.
Backups store room templates under `climate_templates`.

## Light Profiles

In **Entities → Add entity → Light**, enter a name and a `BOOL` on/off command.
The integration overview lists only PLC devices. Lights, sensors and buttons
remain available as individual entities. ADS Manager groups them by light
profile. Enable any combination of the following controls and select their
PLC symbols with **Browse**.

- **Brightness** defaults to a PLC range of 0–100.
- **Color temperature** uses kelvins and defaults to 2700–6500 K.
- **RGB** requires separate red, green and blue command symbols. Each channel
  defaults to 0–255 and can use a different numeric type and range.

Each control can read a separate feedback symbol in the same range. Otherwise
it reads its command symbol. Control feedback uses ADS notifications when
available. With both RGB and color temperature enabled, Home Assistant starts
in color temperature mode and follows the last color command or changed
feedback. The PLC must handle the physical mode change.

### Counters and reset buttons

Under **Additional entities**, use **Add sensor** for each numeric PLC value.
For runtime in seconds, set the unit to `s` to get a duration sensor. Leave the
unit blank for a cycle count. Choose **Increasing counter with resets** for
a cumulative counter that may reset on lamp replacement. Use **Lifetime total**
for a counter that never resets. Leave statistics off for the duration of a
single on period. Sensors use the normal polling interval unless you enable
ADS notifications or another mapping already subscribes to that symbol.

Use **Add button** for each reset request. Map each button to its own `BOOL`
command. A press writes `TRUE` once. The PLC must reset the corresponding
counter and clear the request bit to `FALSE` before the next press. The sensor
shows the PLC reading on its next update. Adding or editing a button sends
no command.

Templates support all these mappings. A light and its attached entities are
managed together on one row. Renaming a light or a sensor keeps its identity.
Changing an attached entity's PLC path creates a new entity.

## Read Modes

### Polling (synchronous)

- Used for regular variables
- Also used as fallback if notification subscription fails
- Poll interval is controlled by `DEFAULT_UPDATE_INTERVAL` in `const.py` (default 30 seconds)
- If a symbol read fails while the PLC is reachable, its value becomes unknown.

### ADS notifications (asynchronous)

- Used when `async_read` is enabled for a variable
- Also used automatically for light feedback and room measurements and feedback
- Notifications update the state as they arrive. Polling keeps its own schedule.
- The integration checks the PLC connection at each polling interval, including
  connections configured entirely for notifications. A lost connection makes
  its entities unavailable. Subscriptions are recreated on reconnect.

## Entity Mapping

| PLC type | Writable | Home Assistant entity |
|---|---|---|
| `BOOL` | No | `binary_sensor` |
| `BOOL` | Yes | `switch` |
| `BYTE/WORD/DWORD/INT/DINT/REAL/LREAL` | No | `sensor` |
| `BYTE/WORD/DWORD/INT/DINT/REAL/LREAL` | Yes | `number` |
| `STRING` | No | `sensor` |
| Room profile | N/A | `climate` and measurement sensors |
| Light profile | N/A | `light` |
| Light sensor (numeric) | No | `sensor` |
| Light command (`BOOL`) | TRUE on press | `button` |

Numeric writes must fit both the configured limits and the PLC data type. For
example, a `BYTE` accepts whole numbers from 0 to 255. Invalid values are
rejected before an ADS write.

## Diagnostics

The integration exposes diagnostic entities, including:

- `pyads` version
- current local IP address
- active async subscription count

Subscription diagnostics include configured, active, and failed async subscription counters.

## Logging / Troubleshooting

Enable debug logging in `configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.ads_multi: debug
```

If async updates do not appear immediately:

- verify PLC route and connectivity
- check integration diagnostics for failed async subscriptions
- confirm symbol names/types match PLC definitions
