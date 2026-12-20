"""Shared base: every entity belongs to one 'ARM Pipeline' device."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PipelineCoordinator


class PipelineEntity(CoordinatorEntity[PipelineCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PipelineCoordinator, key: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)}, name="ARM Pipeline", manufacturer="Ripper",
            model="Disc ripping pipeline", sw_version=(coordinator.data or {}).get("version"),
        )

    def drive(self, name: str) -> dict | None:
        return next((d for d in (self.coordinator.data or {}).get("drives", []) if d["name"] == name), None)


def drive_label(d: dict) -> str:
    """'BU40N' / 'DH16AFSH' rather than sr0 / sr1."""
    words = (d.get("model") or "").split()
    return words[-1] if words else d["name"]
