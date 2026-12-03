"""Base entity and device helpers for ANWB Laadpas."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER
from .coordinator import AnwbLaadpasCoordinator

if TYPE_CHECKING:
    from . import AnwbLaadpasConfigEntry


def _account_key(entry: AnwbLaadpasConfigEntry) -> str:
    return entry.unique_id or entry.entry_id


def account_device_identifier(entry: AnwbLaadpasConfigEntry) -> tuple[str, str]:
    """Return the device identifier of the account."""
    return (DOMAIN, _account_key(entry))


# Home Assistant 2026.9 added `via_device_id` and deprecated `via_device`, which
# stops working in 2027.8. Older versions only know `via_device`.
_USE_VIA_DEVICE_ID = (MAJOR_VERSION, MINOR_VERSION) >= (2026, 9)


def _account_device_fields(entry: AnwbLaadpasConfigEntry) -> dict[str, Any]:
    return {
        "identifiers": {account_device_identifier(entry)},
        "name": "ANWB Laadpas",
        "manufacturer": MANUFACTURER,
        "model": "Account",
        "entry_type": DeviceEntryType.SERVICE,
    }


@callback
def async_register_account_device(
    hass: HomeAssistant, entry: AnwbLaadpasConfigEntry
) -> str:
    """Register the account device before the card devices that hang under it.

    Returns its device registry id.
    """
    return (
        dr.async_get(hass)
        .async_get_or_create(
            config_entry_id=entry.entry_id, **_account_device_fields(entry)
        )
        .id
    )


@callback
def async_get_entry_device(
    hass: HomeAssistant, entry: AnwbLaadpasConfigEntry, identifier: tuple[str, str]
) -> dr.DeviceEntry | None:
    """Return the device with this identifier that belongs to the entry."""
    registry = dr.async_get(hass)
    # Home Assistant 2026.9 added a lookup per config entry and deprecated
    # async_get_device, which stops working in 2027.8.
    if by_identifier := getattr(registry, "async_get_device_by_identifier", None):
        return by_identifier(identifier, entry.entry_id)
    return registry.async_get_device(identifiers={identifier})


def _via_account(coordinator: AnwbLaadpasCoordinator) -> dict[str, Any]:
    """Return the device info field linking a card device to the account."""
    if not _USE_VIA_DEVICE_ID:
        return {"via_device": account_device_identifier(coordinator.config_entry)}
    if coordinator.account_device_id is None:
        return {}
    return {"via_device_id": coordinator.account_device_id}


def card_device_identifier(
    entry: AnwbLaadpasConfigEntry, card_id: str
) -> tuple[str, str]:
    """Return the device identifier of one charging card."""
    return (DOMAIN, f"{_account_key(entry)}_card_{card_id}")


def card_device_name(
    coordinator: AnwbLaadpasCoordinator, card_id: str, card_number: str | None
) -> str:
    """Return the name of a card device: the user's name or the card number."""
    return coordinator.card_name(card_id) or f"Laadpas {card_number or card_id}"


class AnwbLaadpasEntity(CoordinatorEntity[AnwbLaadpasCoordinator]):
    """Base entity, attached to the account or to one card."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AnwbLaadpasCoordinator,
        key: str,
        card_id: str | None = None,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self.card_id = card_id
        if card_id is None:
            self._attr_unique_id = f"{_account_key(entry)}_{key}"
            self._attr_device_info = DeviceInfo(**_account_device_fields(entry))
        else:
            card_number = coordinator.data.cards.get(card_id)
            self._attr_unique_id = f"{_account_key(entry)}_card_{card_id}_{key}"
            self._attr_device_info = DeviceInfo(
                identifiers={card_device_identifier(entry, card_id)},
                name=card_device_name(coordinator, card_id, card_number),
                manufacturer=MANUFACTURER,
                model="Laadpas",
                serial_number=card_number,
                **_via_account(coordinator),
            )
