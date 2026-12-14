# ADS (Multi-PLC) - Home Assistant Custom Integration

This integration connects one or more Beckhoff TwinCAT PLCs to Home Assistant using ADS (`pyads`).
Each PLC is added as its own config entry and appears as a separate device with its own entities.

## Features

- Multi-PLC support (one config entry per PLC)
- ADS operations are serialized per connection, including reads, writes, notification
  subscriptions, and shutdown. Different PLC connections can operate concurrently.
- Variable-based entities:
  - `sensor`
  - `binary_sensor`
  - `switch`
  - `number`
- Room thermostats with wall and floor sensors, heating, cooling and presets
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
The test environment uses `pyads==3.4.0` to cover the minimum supported version.
`scripts/develop` starts Home Assistant with this repository's `custom_components` directory on `PYTHONPATH`.
If `python3` points to an older Python, run setup with `PYTHON_BIN=python3.13 scripts/setup`.

Run the connection concurrency regression tests with:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### Testing the locally built pyads 3.6.0 wheel

The wheels in `pyAds-build/` target musllinux (Alpine), so they cannot be
installed in the Debian-based VS Code devcontainer or a macOS virtualenv.
Use the dedicated Home Assistant 2026.9.2 development container instead:

```bash
scripts/develop-pyads
```

Run the script on the host with Docker and Python 3, or inside the VS Code
devcontainer. After updating `.devcontainer.json`, run **Dev Containers: Rebuild
Container** once. The devcontainer includes Docker CLI/Compose and uses the
host's Docker daemon; Docker must be running on the host. `PYADS_HOST_WORKSPACE`
is set automatically to the host checkout path so the sibling test container's
bind mounts use host paths, even when the devcontainer uses `/workspaces/...`.
The test container's port is published on the Docker host.

Open <http://localhost:28123>,
complete Home Assistant onboarding, and add **Beckhoff ADS (Multi-PLC)**.
The default architecture is amd64. To test the ARM wheel, run
`PYADS_ARCH=aarch64 scripts/develop-pyads` (Docker must support the selected
architecture). Override the HTTP port with `PYADS_HA_PORT=28124` if needed.

The script selects the normal 3.6.0 wheel using `pyAds-build/<arch>/3.6.0/CURRENT`
and verifies its `SHA256SUMS`. Experimental `3.6.0+ha.build1` wheels and the
3.4.0 baseline are not selected. The image installs the wheel without accessing
PyPI and checks that AdsLib loads and a local ADS port can open and close.
The integration is copied into `.pyads-lab/<arch>/build/ads_multi`, with only
that copy's manifest pinned to `pyads==3.6.0`. The lab installs the locally
built wheel.

Run `scripts/develop-pyads` again after editing the integration or replacing
the wheel/CURRENT file. It refreshes the integration copy and recreates the
container while preserving Home Assistant configuration in
`.pyads-lab/<arch>/config`. Each architecture has its own configuration.
The wheel artifacts and generated lab files are excluded from Git; copy the
`pyAds-build` directory separately on another checkout.

```bash
docker compose -f compose.pyads-lab.yaml logs --follow
docker compose -f compose.pyads-lab.yaml exec homeassistant python -c 'import pyads; from importlib.metadata import version; print(version("pyads")); print(pyads.__file__)'
docker compose -f compose.pyads-lab.yaml down
```

For ARM, prefix these commands with `PYADS_ARCH=aarch64 PYADS_DOCKER_ARCH=arm64`.
The integration's **pyads version** diagnostic should show `3.6.0` after adding
a PLC. Verify PLC reads and notification updates in the UI. The container
needs network access to the PLC and a matching ADS route; on Docker Desktop,
check the reachable host address and AMS Net ID used by the route. The local
ADS-port smoke test does not verify PLC connectivity.

### Integration blueprint

Project structure and development tooling were adapted from
[`ludeeus/integration_blueprint`](https://github.com/ludeeus/integration_blueprint).
The `blueprint_reference/` directory contains example code for development;
the working integration is in `custom_components/ads_multi/`.
See [blueprint origin and update instructions](blueprint_reference/README.md)
for the reviewed upstream commit and the selective update workflow.

## Installation

### Deploying the local wheel to Home Assistant OS (amd64)

To deploy the integration together with the verified local pyads 3.6.0 wheel:

```bash
./deploy.sh --local-pyads --prepare-only  # inspect .pyads-deploy/ads_multi
./deploy.sh --local-pyads               # copy to root@homeassistant.local
```

This uses the same SSH destination as the existing deploy command. It assumes
the SSH app exposes Home Assistant's configuration at `/homeassistant`, as in
the original script. Home Assistant Core sees that same directory as `/config`.
The generated deployment manifest references the included amd64 wheel through
`pyads @ file:///config/custom_components/ads_multi/wheels/...#sha256=...`.

After deployment, restart **Home Assistant Core** from the UI. Core installs
the wheel when loading the integration, using its own dependency installer;
no pip command in the SSH app or access to the Docker socket is needed.
Keep the `wheels` directory and deployment manifest together so Core can
reinstall the dependency after an update. Check the HA logs for installation
errors and the integration's pyads version diagnostic for `3.6.0`.

This deployment is specific to **amd64 HA OS**, with a musl version compatible
with the wheel's `musllinux_1_2` tag. It does not restart HA automatically.
Plain `./deploy.sh` restores the `pyads>=3.4.0` requirement. Home Assistant can
continue using an installed `pyads` version that satisfies it.

### Manual installation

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

### 2) Open Beckhoff ADS Manager

Go to **Settings → Devices & services → Beckhoff ADS (Multi-PLC)** and use
**Configure** on the PLC you want to manage. This opens Beckhoff ADS Manager
on the **Controllers** tab with that PLC highlighted. The header shows the
integration name and version. Home Assistant can offer the native options form
when a configuration entry is unavailable.

### 3) Manage PLCs, entities, and templates

In **Controllers**, use **Add PLC** to enter the connection and route settings
in the Manager. It runs the same Home Assistant connection test as the initial setup.
**Route settings** lets you configure the ADS route and keep, replace, or clear
its password. **Remove PLC** removes the connection, its settings, entities,
and templates from Home Assistant and updates the automatic YAML backup. You
can then use **Add PLC** to set it up again. The ADS route stored on the PLC
and separately saved YAML exports remain available.
**Diagnostics** shows connection status, ADS addressing, and subscription counts.
In **Symbol browser**, choose a PLC, filter by ADS name, and expand structures
and array elements. Select a scalar symbol to read its value. **Refresh
symbols** reads the latest symbol metadata after a TwinCAT change.
For a BOOL symbol, **Use path** opens a new light with the on/off command filled in.

1. In **Templates**, pick an example structure such as `GVL_HA.Lights[1]`.
   Map its relative names such as `bCmdOn` and `bStateOn`, then save the template.
2. In **Entities → Multiple lights**, choose the template and add the array or individual
   light paths from the tree. Give each light a name and override any mapping
   that differs before choosing **Create lights**.
3. Use **Add entity** to create a light, a room thermostat or a standalone PLC variable. Use **Browse**
   beside a symbol field to search the same tree as in **Symbol browser**.
   Expand function blocks and arrays, then click anywhere on a compatible symbol
   row to fill the field. Incompatible symbols are dimmed.

Use the row actions to edit or delete an entity or a template. Selecting several
entity rows lets you delete their configurations together. A writable numeric
PLC variable can have both a number and a sensor entity. Deleting its
configuration removes both. A deleted template leaves the lights already
created from it in place.

The integration writes the command symbol and reads the feedback symbol. Leave
the feedback field empty to use the command symbol for both. Brightness and color
temperature share their configured range across command and feedback. Saved
lights store their own full ADS paths, so later template edits apply to future
uses of the template. YAML backups include both saved lights and templates.

The browser uses the ADS symbols and type information published by the PLC.
ADS Manager checks typed paths against the loaded symbol table before saving.
For example, a command button requires a `BOOL` symbol. You can still enter
paths missing from the table manually. Templates are checked against the sample
structure, if supplied, and again for each light you create. The native options
forms also support manual paths and searchable symbol lists for PLCs with
smaller symbol tables.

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
   It writes entity IDs to `homekit_ads.yaml` and calls `homekit.reload`
   when available. HomeKit Bridge determines which entities can appear in
   Apple Home. Only select a command button if you intend to expose its PLC action.
3. Disable export and save to remove the include. Your manual entries remain
   active. The generated list is retained for reuse. Keep both HomeKit files
   with your Home Assistant backups. Renames and removals in the entity
   registry update the generated list automatically. If a YAML error interrupts
   an update, fix the file and refresh the HomeKit tab. ADS Manager retries
   the update using the original registry identities. If reloading the bridge
   fails, the HomeKit tab shows a warning. Choose **Reload panel** to retry.

The generated file stores permanent entity registry IDs in a checksummed YAML
comment alongside the list. At startup ADS Manager follows those IDs through
renames and drops deleted entities, even if a different PLC command now uses
the old name. Removing a light, sensor or command button from the PLC settings
also removes its ADS export selection, even when the PLC is offline. Select
the entity again if you add it back. Home Assistant stores pending removals
across restarts until ADS Manager can update the generated list.

If you edit `homekit.yaml` while enabling or disabling export, ADS Manager
checks for changes before replacing the file. If it detects an edit, it
cancels the save and rolls back its own change to the generated list.
Refresh the HomeKit tab before trying again.

For an older generated list without registry IDs, ADS Manager
removes the include and leaves the list on disk for reference. Select the
entities again in the HomeKit tab before enabling export.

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

Keep each light or thermostat profile's `id` stable across renames and reordering.
When restoring YAML, explicit IDs take priority over IDs generated from names.
Omit `id` on new profiles to have one assigned. Within one PLC and profile type,
two explicit IDs that normalize to the same value (for example `Hall-1` and
`hall_1`) stop the restore before any changes are made. A light and a thermostat
can share an ID.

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
integers. Use whole-degree limits and steps for integer commands. Valid setpoints
start at the minimum and increase by whole steps. Home Assistant shows the
highest reachable setpoint. For example, 15.1–27 °C in steps of 0.2 °C ends at
26.9 °C. Requests between steps are rejected before either the setpoint or mode
is written. Small floating-point errors are normalized to the exact step.

Enter limits and steps in Celsius, including when Home Assistant uses Fahrenheit.
The thermostat publishes the setpoint, reachable limits and step in the display
unit. A 0.5 °C step becomes 0.9 °F, so increasing 68 °F to 68.9 °F writes 20.5 °C.
Floating point targets support fractional steps such as 0.25 °C and 0.05 °C.

The PLC owns the control loop, sensor selection for regulation, and floor limits.
Changing the displayed temperature source only changes what Home Assistant shows.

- For a fixed operating mode, choose Heat (default), Cool, Heat and cool, or Auto.
- For **PLC mode selection**, enter the integer code of each supported mode.
  Leave unsupported modes blank. The same mapping applies to command and feedback.
- Optionally map heating and cooling activity bits, relative humidity (%),
  controller output (%) and named presets such as Home and Away.
  Home Assistant reports idle only when feedback confirms that all actions
  available in the current mode are inactive. Auto and Heat and cool require
  both activity bits to confirm idle.
- For the setpoint, mode and preset, leave feedback empty to read the command
  symbol. With separate feedback the thermostat waits for the PLC's actual value.
  An unmapped code appears as unknown. Saving a configuration sends no commands.
- Rooms on the same PLC can share measurements. Room measurements and separate
  feedback symbols are read-only for all thermostats, writable variables, light
  channels and buttons. Symbol matching ignores case and is scoped to one PLC.
- Share a command between rooms only for the same role and ADS type, with
  identical setpoint limits and step or identical mode or preset codes.
  A read-only sensor can monitor a command. Writable variables, light channels
  and buttons cannot write to thermostat commands. Use the climate entity to
  set temperatures, modes and presets so the configured limits and codes apply.
  For older configurations the integration blocks conflicting writes at runtime.
  Correct the mappings in ADS Manager. A blocked channel prevents the entire
  light or thermostat command from starting.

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

### ADS Room Climate dashboard card

After updating the integration, restart Home Assistant and refresh your browser.
In an editable dashboard, choose **Edit dashboard → Add card → ADS Room Climate**.
Select the room thermostat and save. The integration registers the card automatically.
It uses Home Assistant's thermostat dial and leaves the standard entity dialog unchanged.

When the card is too narrow for the dial's temperature buttons, a separate
minus and plus row appears below the dial. The layout follows the card width,
including when you resize a dashboard column. Both layouts count steps from the
minimum. The compact control supports the arrow keys, Home and End. If the
native dial rounds a setpoint because the minimum has more decimal places than
the step, the wide card also shows the exact setpoint below it. Use automatic row
height so the button row and any extra sensors have room. The number of
columns alone does not determine the card width.

![ADS Room Climate in Finnish with a 35% output and a floor sensor](docs/ads-room-climate-card.png)
![Narrow card with temperature buttons below the dial](docs/ads-room-climate-card-narrow.png)

The **Controller output** mapping in ADS Manager supplies the `control_output`
attribute in percent. The card displays it once. A missing sample displays a dash,
and rooms without this mapping omit the row. The original sensor remains available
for history and automations. Leave it out of **Additional sensors** to avoid a duplicate.

To customize a room later, edit its card. The visual editor and YAML support the
same settings. Only `type` and `entity` are required. Replace the example entity
IDs with your own.

```yaml
type: custom:ads-room-climate-card
entity: climate.living_room
name: Living room
show_current_as_primary: false
show_modes: true
show_presets: true
show_output: true
output_name: Controller output
show_output_bar: true
sensors:
  - sensor.living_room_floor_temperature
  - sensor.living_room_humidity
```

The switches above show their defaults. With **Show operating modes** enabled,
a room with a single mode shows a read-only **Operating mode** row. Rooms with
multiple modes show selection buttons. Presets appear when configured.
Hide the bar to keep just the percentage.
The bar shows the magnitude up to 100%, while the number retains the sign.
Select any additional sensor row to open its details. Changing the thermostat
keeps the explicit sensor list, so check these selections when copying a card
to another room.

#### Example in a four-section grid

The left card spans 9 of 48 columns. Both cards on the right span 6 columns.
At this width the mode and output values move below their labels.

![Thermostats at 9/48 and 6/48 width](docs/ads-room-climate-grid.png)

#### Optional popup on a dashboard

With [Browser Mod](https://github.com/thomasloven/hass-browser_mod/blob/master/documentation/dashboard-cards.md#popup-card---replace-more-info-dialog-of-an-entity)
installed, add this popup card to a dashboard view. Use your thermostat's entity
ID in both places. Opening its more-info dialog from that view will show the ADS
card. Set `popup_card_all_views` to `true` for all views of this dashboard.
This leaves the system dialog unchanged outside that scope.

```yaml
type: custom:popup-card
target:
  entity_id: climate.living_room
popup_card_all_views: false
card:
  type: custom:ads-room-climate-card
  entity: climate.living_room
```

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

For integer PLC types, the configured range must contain at least one integer.
ADS Manager rounds each command to the nearest integer within that range.
For example, a `BYTE` channel configured for 0.2–100.8 receives values from
1 through 100.

Each control can read a separate feedback symbol in the same range. Otherwise
it reads its command symbol. Control feedback uses ADS notifications when
available. With both RGB and color temperature enabled, Home Assistant starts
in color temperature mode and follows the last color command or changed
feedback. A temporary loss of feedback preserves the last valid value for
comparison, so an unchanged reading keeps the current mode when it returns.
The PLC must handle the physical mode change.

Use the same ADS type wherever you reference a symbol on a given PLC. For
example, a sensor that reads an `INT` brightness feedback symbol must also
use `INT`. This check covers light profiles, additional entities and
standalone variables.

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
