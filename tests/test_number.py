"""Zone temperature control through normal Home Assistant number entities."""

from homeassistant.exceptions import ServiceValidationError
import pytest

from .conftest import setup_entry

ALL = "number.ducted_ac_all_zones_target_temperature"
ROOM = "number.ducted_ac_room_1_target_temperature"


@pytest.fixture
def linear(melview_api):
    """Linear controller with active, off and spill zones, including zone ten."""
    zones = [
        {
            "id": i,
            "name": f"Room {i}",
            "heat": 20 + j,
            "cool": 26,
            "temp": 22,
            "damper": 128,
            "status": j,
        }
        for j, i in enumerate((1, 2, 10))
    ]
    melview_api.caps.update(linear=1, zonever=2)
    melview_api.caps["zones"] = [dict(z, display=1) for z in zones]
    for z in zones:
        del z["name"]
    melview_api.unit.update(zones=zones, ztc=1, setmode=3, setcool=23, setheat=24)
    return melview_api


async def set_value(hass, entity_id, value):
    """Call the public number action."""
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
    )


async def test_all_and_individual(hass, linear, config_entry):
    """Batch every room while preserving power, spills, dampers and heat settings."""
    await setup_entry(hass, config_entry)
    assert float(hass.states.get(ALL).state) == 26
    await set_value(hass, ALL, 21.5)
    assert linear.commands == ["ZL121.5,ZL221.5,ZL021.5"]
    assert float(hass.states.get(ALL).state) == 21.5
    assert [z["status"] for z in linear.unit["zones"]] == [0, 1, 2]
    linear.unit["setmode"] = 1
    await config_entry.runtime_data.coordinators[0].async_refresh()
    assert hass.states.get(ALL).state == "unknown"
    await set_value(hass, ROOM, 23)
    assert linear.commands[-1] == "ZH123"
    await set_value(hass, ROOM, 23)
    assert len(linear.commands) == 2


async def test_manual_limits_and_missing_zone(hass, linear, config_entry):
    """Reject invalid temperatures and avoid silently applying only part of a group."""
    linear.unit["ztc"] = 0
    await setup_entry(hass, config_entry)
    coord = config_entry.runtime_data.coordinators[0]
    assert float(hass.states.get(ALL).attributes["min"]) == 23
    for value in (21, 24.25):
        with pytest.raises(ServiceValidationError):
            await set_value(hass, ALL, value)
    linear.unit["setmode"] = 1
    await coord.async_refresh()
    assert float(hass.states.get(ALL).attributes["max"]) == 24
    linear.unit["zones"].pop()
    await coord.async_refresh()
    assert hass.states.get(ALL).state == "unavailable"
    assert hass.states.get(ROOM).state != "unavailable"
    assert not linear.commands


@pytest.mark.parametrize("change", [{"damper": 50}, {"temp": None}, {"cool": None}])
async def test_unadjustable_room(hass, linear, config_entry, change):
    """A room without a usable sensor, automatic damper or target blocks the group."""
    linear.unit["zones"][0].update(change)
    await setup_entry(hass, config_entry)
    assert hass.states.get(ROOM).state == "unavailable"
    assert hass.states.get(ALL).state == "unavailable"


@pytest.mark.parametrize("change", [{"setmode": 8}, {"power": 0}])
async def test_inactive_controls(hass, linear, config_entry, change):
    """A single temperature requires a running unit in heating or cooling."""
    linear.unit.update(change)
    await setup_entry(hass, config_entry)
    assert hass.states.get(ALL).state == "unavailable"


async def test_legacy_controller(hass, init_integration):
    """Switch-only controllers retain their original entities."""
    assert hass.states.get(ALL) is None


async def test_late_room(hass, linear, config_entry):
    """An absent configured room blocks the group and is discovered when it returns."""
    late_room = linear.unit["zones"].pop()
    await setup_entry(hass, config_entry)
    assert hass.states.get(ALL).state == "unavailable"
    linear.unit["zones"].append(late_room)
    await config_entry.runtime_data.coordinators[0].async_refresh()
    await hass.async_block_till_done()
    assert (
        float(hass.states.get("number.ducted_ac_room_10_target_temperature").state)
        == 26
    )
    assert float(hass.states.get(ALL).state) == 26
