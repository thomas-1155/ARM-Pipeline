"""On/off: busy states and problems (a drive that stopped answering, failed encodes, something needing you)."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity, BinarySensorEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .entity import PipelineEntity, drive_label


@dataclass(frozen=True, kw_only=True)
class PBinary(BinarySensorEntityDescription):
    value: Callable[[dict], bool]


BINARIES: tuple[PBinary, ...] = (
    PBinary(key="is_ripping", name="Ripping", device_class=BinarySensorDeviceClass.RUNNING, value=lambda d: d["ripping"] > 0),
    PBinary(key="is_matching", name="Matching TV episodes", device_class=BinarySensorDeviceClass.RUNNING, value=lambda d: d["matching"]),
    PBinary(key="is_encoding", name="Encoding", device_class=BinarySensorDeviceClass.RUNNING, value=lambda d: d["encoding"]["active"] > 0),
    PBinary(key="needs_attention", name="Needs attention", device_class=BinarySensorDeviceClass.PROBLEM, value=lambda d: d["needs_you"] > 0),
    PBinary(key="encode_errors", name="Encode failures", device_class=BinarySensorDeviceClass.PROBLEM, value=lambda d: d["encoding"]["errors"] > 0),
)


class PipelineBinary(PipelineEntity, BinarySensorEntity):
    entity_description: PBinary

    def __init__(self, coordinator, desc: PBinary) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def is_on(self) -> bool:
        return self.entity_description.value(self.coordinator.data)


class DriveProblem(PipelineEntity, BinarySensorEntity):
    """On when the drive has stopped answering (hung on a disc / dropped off USB) or the app rates it as failing."""
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator, d: dict) -> None:
        super().__init__(coordinator, f"drive_{d['name']}_problem")
        self._name = d["name"]
        self._attr_name = f"Drive {drive_label(d)} problem"

    @property
    def is_on(self) -> bool:
        d = self.drive(self._name)
        return d is None or not d["responding"] or d.get("health") == "failing"

    @property
    def extra_state_attributes(self):
        d = self.drive(self._name) or {}
        return {"responding": d.get("responding", False), "health": d.get("health"), "device": self._name}


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    c = entry.runtime_data
    ents: list[BinarySensorEntity] = [PipelineBinary(c, b) for b in BINARIES]
    ents += [DriveProblem(c, d) for d in c.data.get("drives", [])]
    add(ents)
