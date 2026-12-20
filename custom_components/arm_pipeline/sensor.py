"""Sensors: drives, ripping, matching, encoding, what needs you, disk space."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorEntityDescription, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfInformation, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import PipelineEntity, drive_label


@dataclass(frozen=True, kw_only=True)
class PSensor(SensorEntityDescription):
    value: Callable[[dict], Any]
    attrs: Callable[[dict], dict] | None = None


def _finish(d: dict) -> datetime | None:
    t = d["encoding"]["finish"]
    return datetime.fromtimestamp(t, tz=timezone.utc) if t else None


SENSORS: tuple[PSensor, ...] = (
    PSensor(key="ripping", name="Discs ripping", icon="mdi:disc", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["ripping"]),
    PSensor(key="tv_to_match", name="TV waiting to be matched", icon="mdi:television-classic", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["stages"]["tv_to_match"]),
    PSensor(key="unmatched", name="Unmatched episodes", icon="mdi:help-box-multiple", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["stages"]["unmatched"]),
    PSensor(key="extras_review", name="Extras to approve", icon="mdi:gift-outline", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["extras_review"]),
    PSensor(key="encode_progress", name="Encode progress", icon="mdi:movie-cog", native_unit_of_measurement=PERCENTAGE,
            suggested_display_precision=0, value=lambda d: d["encoding"]["progress"] if d["encoding"]["active"] else None,
            attrs=lambda d: {"file": d["encoding"]["file"], "fps": d["encoding"]["fps"]}),
    PSensor(key="encode_queue", name="Encode queue", icon="mdi:tray-full", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["encoding"]["queue"],
            attrs=lambda d: {"tv_waiting": d["stages"]["tv_to_encode"], "movies_waiting": d["stages"]["movies_to_encode"]}),
    PSensor(key="encode_finish", name="Encoding done at", device_class=SensorDeviceClass.TIMESTAMP, value=_finish),
    PSensor(key="needs_you", name="Needs you", icon="mdi:hand-back-right", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["needs_you"], attrs=lambda d: {"items": d["needs_you_list"]}),
    PSensor(key="two_parters", name="Two-parters to join", icon="mdi:puzzle", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["two_parters"]),
    PSensor(key="redo_open", name="Discs to re-rip", icon="mdi:replay", state_class=SensorStateClass.MEASUREMENT,
            value=lambda d: d["redo_open"]),
    PSensor(key="scratch_free", name="Ripper SSD free", device_class=SensorDeviceClass.DATA_SIZE,
            native_unit_of_measurement=UnitOfInformation.GIGABYTES, state_class=SensorStateClass.MEASUREMENT,
            suggested_display_precision=0, entity_category=EntityCategory.DIAGNOSTIC,
            value=lambda d: d["disk"]["scratch"]["free_gb"]),
    PSensor(key="nas_used", name="NAS used", icon="mdi:nas", native_unit_of_measurement=PERCENTAGE,
            state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=0, entity_category=EntityCategory.DIAGNOSTIC,
            value=lambda d: d["disk"]["nas"]["used_pct"]),
    PSensor(key="cpu_temp", name="Ripper CPU temperature", device_class=SensorDeviceClass.TEMPERATURE,
            native_unit_of_measurement=UnitOfTemperature.CELSIUS, state_class=SensorStateClass.MEASUREMENT,
            entity_category=EntityCategory.DIAGNOSTIC, value=lambda d: d["cpu_temp"]),
    PSensor(key="version", name="App version", icon="mdi:information-outline", entity_category=EntityCategory.DIAGNOSTIC,
            value=lambda d: d["version"]),
)


class PipelineSensor(PipelineEntity, SensorEntity):
    entity_description: PSensor

    def __init__(self, coordinator, desc: PSensor) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def native_value(self):
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self):
        f = self.entity_description.attrs
        return f(self.coordinator.data) if f else None


class DriveSensor(PipelineEntity, SensorEntity):
    """One per drive: what it's doing ('ripping', 'disc in', 'not responding', ...)."""
    _attr_icon = "mdi:disc-player"

    def __init__(self, coordinator, d: dict) -> None:
        super().__init__(coordinator, f"drive_{d['name']}")
        self._name = d["name"]
        self._attr_name = f"Drive {drive_label(d)}"

    @property
    def available(self) -> bool:
        return super().available and self.drive(self._name) is not None

    @property
    def native_value(self):
        return (self.drive(self._name) or {}).get("state")

    @property
    def extra_state_attributes(self):
        d = self.drive(self._name) or {}
        return {k: d.get(k) for k in ("title", "type", "progress", "step", "tray", "health", "model", "job_id")} | {"device": self._name}


class DriveProgress(PipelineEntity, SensorEntity):
    _attr_icon = "mdi:progress-download"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator, d: dict) -> None:
        super().__init__(coordinator, f"drive_{d['name']}_progress")
        self._name = d["name"]
        self._attr_name = f"Drive {drive_label(d)} rip progress"

    @property
    def available(self) -> bool:
        return super().available and self.drive(self._name) is not None

    @property
    def native_value(self):
        return (self.drive(self._name) or {}).get("progress")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    c = entry.runtime_data
    ents: list[SensorEntity] = [PipelineSensor(c, s) for s in SENSORS]
    for d in c.data.get("drives", []):
        ents += [DriveSensor(c, d), DriveProgress(c, d)]
    add(ents)
