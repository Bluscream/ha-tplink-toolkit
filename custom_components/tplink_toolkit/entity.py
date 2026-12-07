"""Entities the toolkit adds to devices of the TP-Link integration.

They belong to the toolkit's single entry and attach to the TP-Link device
through its identifier, which Home Assistant records as a device of the toolkit
entry carrying the same identifier and name.

Entities are keyed by the python-kasa device ID rather than the registry ID, so
a device removed from and added back to the TP-Link integration keeps them. A
platform whose factory returns nothing for a device, e.g. the light-only select
before the light entity exists, is asked again when TP-Link adds an entity.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypeGuard

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from kasa.smart import SmartDevice
from kasa.smartcam import SmartCamDevice

from .const import DOMAIN, TPLINK_DOMAIN
from .target import TplinkTarget, resolve_tplink_device

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback


def _kasa_id(device: dr.DeviceEntry) -> str | None:
    ids = sorted(value for domain, value in device.identifiers if domain == TPLINK_DOMAIN)
    return ids[0] if ids else None


def _is_tplink_main_device(device: object, hass: HomeAssistant) -> TypeGuard[dr.DeviceEntry]:
    """Return whether the TP-Link integration owns *device* and it has no parent.

    Children (strip sockets, hub sensors) are left out. The ownership check
    skips the registry entry our own entities create under the toolkit's entry.
    """
    if not isinstance(device, dr.DeviceEntry) or device.via_device_id is not None:
        return False
    owner = hass.config_entries.async_get_entry(device.config_entry_id)
    if owner is None or owner.domain != TPLINK_DOMAIN or _kasa_id(device) is None:
        return False
    if owner.state is ConfigEntryState.LOADED:
        # Older Kasa devices and cameras do not support the toolkit's methods.
        parent = getattr(getattr(owner.runtime_data, "parent_coordinator", None), "device", None)
        return isinstance(parent, SmartDevice) and not isinstance(parent, SmartCamDevice)
    # Not loaded yet, e.g. during startup: the device type is unknown.
    return True


def find_tplink_device(hass: HomeAssistant, kasa_id: str) -> dr.DeviceEntry | None:
    """Return the TP-Link integration's registry device with this python-kasa ID."""
    registry = dr.async_get(hass)
    for entry in hass.config_entries.async_entries(TPLINK_DOMAIN):
        device = registry.async_get_device_by_identifier((TPLINK_DOMAIN, kasa_id), entry.entry_id)
        if device is not None:
            return device
    return None


def _new_entities(
    hass: HomeAssistant,
    devices: Iterable[object],
    done: set[str],
    factory: Callable[[dr.DeviceEntry], Iterable[Entity]],
) -> list[Entity]:
    """Return entities for the devices not handled yet, marking those that got some."""
    entities: list[Entity] = []
    for device in devices:
        if not _is_tplink_main_device(device, hass):
            continue
        kasa_id = _kasa_id(device)
        if kasa_id is None or kasa_id in done:
            continue
        if new := list(factory(device)):
            done.add(kasa_id)
            entities.extend(new)
    return entities


@callback
def _remove_entities(hass: HomeAssistant, entry: ConfigEntry, kasa_ids: set[str]) -> None:
    """Remove the toolkit's entities of devices that left the TP-Link integration."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if entity.unique_id.split("_", 1)[0] in kasa_ids:
            registry.async_remove(entity.entity_id)


def async_setup_device_entities(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    factory: Callable[[dr.DeviceEntry], Iterable[Entity]],
) -> None:
    """Add entities for every TP-Link main device, now and when one is added."""
    registry = dr.async_get(hass)
    #: python-kasa IDs of devices whose entities were created.
    done: set[str] = set()

    @callback
    def _add(devices: Iterable[object]) -> None:
        if entities := _new_entities(hass, devices, done, factory):
            async_add_entities(entities, update_before_add=True)

    _add(list(registry.devices))

    @callback
    def _on_device_created(event: Event[dr.EventDeviceRegistryUpdatedData]) -> None:
        if event.data["action"] == "create":
            _add([registry.async_get(event.data["device_id"])])
        elif event.data["action"] == "remove":
            # HA only removes the entities of the device's own entry; ours
            # would stay behind unlinked and collide when the device returns.
            removed = event.data.get("device")
            if isinstance(removed, dict):
                kasa_ids = {
                    value
                    for domain, value in removed.get("identifiers", ())
                    if domain == TPLINK_DOMAIN
                }
                done.difference_update(kasa_ids)
                # HA unlinks our entities in reaction to the same event; remove
                # them only once that is handled.
                hass.loop.call_soon(_remove_entities, hass, entry, kasa_ids)

    @callback
    def _on_entity_created(event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        # TP-Link registers its entities after the device, so a factory that
        # depends on them (lights) gets another chance here.
        if event.data["action"] != "create":
            return
        entity = er.async_get(hass).async_get(event.data["entity_id"])
        if entity is not None and entity.platform == TPLINK_DOMAIN and entity.device_id:
            _add([registry.async_get(entity.device_id)])

    entry.async_on_unload(
        hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, _on_device_created)
    )
    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, _on_entity_created)
    )


class ToolkitEntity(Entity):
    """An entity on a TP-Link device, resolved to its python-kasa device on use."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, device: dr.DeviceEntry, key: str) -> None:
        """Attach the entity to *device*."""
        # Only called for devices _is_tplink_main_device accepted, which have one.
        kasa_id = _kasa_id(device) or ""
        self._kasa_id = kasa_id
        self._attr_unique_id = f"{kasa_id}_{key}"
        self._attr_translation_key = key
        # Link to TP-Link's own device, as helper integrations do. Device info
        # would create a separate device owned by the toolkit entry instead.
        self.device_entry = device

    def _target(self) -> TplinkTarget:
        """Return the device, raising a translated error when it is not usable."""
        device = find_tplink_device(self.hass, self._kasa_id)
        if device is None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unknown_device")
        return resolve_tplink_device(self.hass, device.id)

    def _try_target(self) -> TplinkTarget | None:
        try:
            return self._target()
        except HomeAssistantError:
            return None
