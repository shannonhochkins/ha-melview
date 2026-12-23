"""Room and whole-system zone target controls for linear MelView units."""

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfTemperature
from homeassistant.core import callback

from .entity import MelViewBaseEntity

PARALLEL_UPDATES = 1


class MelViewZoneTemperature(MelViewBaseEntity, NumberEntity):
    """Set one room or all configured rooms to the same target."""

    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, zone=None):
        """Keep room identity independent of its name and position."""
        super().__init__(coordinator, coordinator.device)
        self.zone_id = zone.id if zone else None
        self._attr_name = (
            f"{zone.name} target temperature"
            if zone
            else "All zones target temperature"
        )
        self._attr_unique_id = (
            f"{coordinator.get_id()}-zone-{self.zone_id or 'all'}-target"
        )
        self._attr_native_step = 0.5 if coordinator.halfdeg else 1

    def _zone_ids(self):
        if self.zone_id is not None:
            return [self.zone_id]
        return self.coordinator.configured_zone_ids

    @property
    def available(self):
        """All zones must be adjustable for the whole-house control."""
        ids = self._zone_ids()
        return bool(
            super().available
            and self.coordinator.zone_target_limits()
            and ids
            and all(
                self.coordinator.zone_target(self.coordinator.get_zone(i)) is not None
                for i in ids
            )
        )

    @property
    def native_value(self):
        """Show a shared target only when the rooms agree."""
        values = {
            self.coordinator.zone_target(self.coordinator.get_zone(i))
            for i in self._zone_ids()
        }
        return values.pop() if len(values) == 1 else None

    @property
    def native_min_value(self):
        """Minimum target for the current mode."""
        bounds = self.coordinator.zone_target_limits()
        return bounds[0] if bounds else super().native_min_value

    @property
    def native_max_value(self):
        """Maximum target for the current mode."""
        bounds = self.coordinator.zone_target_limits()
        return bounds[1] if bounds else super().native_max_value

    async def async_set_native_value(self, value):
        """Send the requested targets without changing room power or airflow."""
        await self._async_command(
            self.coordinator.async_set_zone_target(self.zone_id, value)
        )
        await self.coordinator.async_refresh()


async def async_setup_entry(hass, entry, async_add_entities):
    """Expose targets for units equipped with a linear controller."""
    for coordinator in entry.runtime_data.coordinators:
        if coordinator.linear_zones:
            async_add_entities([MelViewZoneTemperature(coordinator)])
            _discover_rooms(entry, coordinator, async_add_entities)


def _discover_rooms(entry, coordinator, async_add_entities):
    """Also discover rooms first reported after the unit starts running."""
    known = set()

    @callback
    def add_new_rooms():
        entities = []
        for zone in coordinator.get_zones():
            if zone.id not in known:
                known.add(zone.id)
                entities.append(MelViewZoneTemperature(coordinator, zone))
        if entities:
            async_add_entities(entities)

    add_new_rooms()
    entry.async_on_unload(coordinator.async_add_listener(add_new_rooms))
