<p align="center">
  <img src="docs/banner.png" alt="TP-Link Toolkit: Bluetooth Wi-Fi setup for Tapo devices" width="100%">
</p>

<p align="center">
  <a href="https://hacs.xyz/docs/faq/custom_repositories/"><img src="https://img.shields.io/badge/Marketplace-custom%20repository-41BDF5?logo=homeassistantcommunitystore&logoColor=white" alt="Marketplace custom repository"></a>
  <a href="https://github.com/Bluscream/ha-tplink-toolkit/releases"><img src="https://img.shields.io/github/v/release/Bluscream/ha-tplink-toolkit?include_prereleases&sort=semver" alt="Release"></a>
  <img src="https://img.shields.io/badge/Home%20Assistant-2026.10%2B-18BCF2?logo=homeassistant&logoColor=white" alt="Home Assistant 2026.10 or newer">
  <img src="https://img.shields.io/badge/python-3.14-3776AB?logo=python&logoColor=white" alt="Python 3.14">
  <a href="LICENSE"><img src="https://img.shields.io/github/license/Bluscream/ha-tplink-toolkit" alt="License GPL-3.0-or-later"></a>
  <br>
  <img src="https://img.shields.io/badge/IoT%20class-local%20polling-2ea44f" alt="Local">
  <img src="https://img.shields.io/badge/cloud-not%20required-2ea44f" alt="No cloud">
  <img src="https://img.shields.io/badge/tested-Tapo%20L430C-0b6f8a" alt="Tested with Tapo L430C">
  <a href="https://docs.astral.sh/ruff/"><img src="https://img.shields.io/badge/lint-ruff%20ALL-D7FF64?logo=ruff&logoColor=black" alt="ruff"></a>
  <img src="https://img.shields.io/badge/types-mypy%20strict-2A6DB2" alt="mypy strict">
</p>

# <img src="custom_components/tplink_toolkit/brand/icon.png" alt="" width="40" align="top"> TP-Link Toolkit

> Not affiliated with or endorsed by TP-Link. "TP-Link" and "Tapo" are trademarks of their owner.

A Home Assistant custom integration that sets up new TP-Link Tapo devices over Bluetooth,
without the Tapo app or a TP-Link account.

Newer Tapo devices, such as the L430C bulb, no longer open a setup Wi-Fi network. They wait
for the Tapo app to hand them Wi-Fi credentials over Bluetooth LE. This integration does that
from Home Assistant instead, then adds the device to the built-in
[TP-Link integration](https://www.home-assistant.io/integrations/tplink/).

## How it works

1. Reset the device. Home Assistant discovers it through any Bluetooth adapter or
   [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html) in range
   and offers to set it up.
2. Pick the Wi-Fi network from the list the device can see, and enter its password.
   Tapo devices only use 2.4 GHz networks.
3. The device joins the network. The integration then starts the TP-Link setup with the
   device's new address.

The device is never bound to a TP-Link cloud account. Setting up a device leaves no entry of the
toolkit behind; the device lives in the TP-Link integration from then on.

To also control the device over Bluetooth, as a fallback when its Wi-Fi fails, add it to
[TP-Link Bluetooth](https://github.com/Bluscream/ha-tplink-ble) as well.

> [!WARNING]
> The Bluetooth login uses a password built into the Tapo app, so it does not prove the identity
> of the device. Anything nearby that answers as the device receives the Wi-Fi password you
> enter. The session itself is encrypted, so Bluetooth proxies only see ciphertext.

## Services

Add **TP-Link Toolkit** once more and choose *Enable the toolkit services* to get these
services. They target a device of the TP-Link integration (`device_id`); those marked with
🔵 also reach a device waiting for setup by its Bluetooth address (`ble_address`).

| Service | What it does |
| :--- | :--- |
| `tplink_toolkit.get_info` 🔵 | Reads device, running, usage, time, firmware, auto-update, cloud and next-event information in one response. MAC, IDs, network and location are redacted unless `redact: false`. |
| `tplink_toolkit.raw_query` 🔵 | Sends one method and returns the reply. Methods that change the device need `allow_write: true`; reset, credentials, Wi-Fi and firmware methods are refused here. |
| `tplink_toolkit.reboot` 🔵 | Restarts the device after a delay. With `device_id` it tries Wi-Fi first, then Bluetooth; the response says which `route` worked. |
| `tplink_toolkit.scan_wifi` 🔵 | Lists the Wi-Fi networks the device can see. |
| `tplink_toolkit.get_rules` | Lists the schedules, countdowns or away-mode rules stored on the device. |
| `tplink_toolkit.set_rules_enabled` | Turns all schedules or all away-mode rules on or off. |
| `tplink_toolkit.set_power_on_state` 🔵 | Restore the last state when power returns, or always start with a custom brightness and color. |
| `tplink_toolkit.factory_reset` 🔵 | Erases the device. Type `RESET` in `confirm`. |
| `tplink_toolkit.change_wifi` 🔵 | Moves the device to another network; needs `confirm: true`. |

Services that change a device are limited to administrators.

```yaml
action: tplink_toolkit.get_info
data:
  device_id: 0123456789abcdef0123456789abcdef
  methods: [get_device_usage, get_latest_fw]
response_variable: info
```

### Entities

The same entry also adds entities to every main device of the TP-Link integration (not to the
sockets of a strip or the sensors of a hub):

| Entity | What it does |
| :--- | :--- |
| **Restart (Bluetooth)** button | Restarts the device over Bluetooth, e.g. when its Wi-Fi hangs; the TP-Link integration's own Restart button uses Wi-Fi. The Bluetooth address is found automatically and stored on the device; devices paired with the Tapo app log in with the credentials their TP-Link entry already has. |
| **Factory reset** button | Erases the device. Disabled by default; enable it on the device page when you need it. |
| **Power-on state** select (lights) | *Last state*, or *Current state*: always start with the brightness and color the light has right now. |

### Debug logging

The toolkit logs discoveries and Bluetooth sessions at debug level. Turn it on while
investigating, without a restart, and off again afterwards:

```yaml
action: logger.set_level
data:
  custom_components.tplink_toolkit: debug
```

### Bluetooth sessions

Sessions with one device run one at a time, at least 5 seconds apart: an L430C rejects a login
that starts right after the previous session ended. A device serves one Bluetooth connection at a
time, so a session cannot start while TP-Link Bluetooth or the Tapo app is connected to it.

## Supported devices

Devices advertising the SRP based onboarding protocol (protocol version 1 or 2 in their
Bluetooth advertisement). Tested with the L430C bulb on firmware 1.0.9. Devices using the newer
TPAP protocol are recognised but not supported yet.

## Installation

Add this repository as a custom repository in the Marketplace (category: integration), install
**TP-Link Toolkit** and restart Home Assistant.

## Development

The Bluetooth protocol lives in python-kasa as `kasa.ble`
([python-kasa#1902](https://github.com/python-kasa/python-kasa/pull/1902)). Until a release
includes it, `custom_components/tplink_toolkit/kasa_ble` carries a copy;
each file names the commit it came from. Refresh it with:

```bash
python scripts/vendor_kasa_ble.py ../python-kasa
```

The icon, logos and banner are drawn as SVG in `docs/`; Home Assistant reads the PNGs from
`custom_components/tplink_toolkit/brand/`. Re-render them with `resvg` on the PATH:

```bash
python scripts/render_brand.py
```

Checks, run in a Linux environment with the dev dependencies installed:

```bash
ruff format --check . && ruff check . && mypy custom_components tests scripts && pytest
```

## License

GPL-3.0-or-later, as the vendored python-kasa code.
