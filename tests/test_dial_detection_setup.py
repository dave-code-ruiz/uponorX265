"""Issue #45: thermostats cached as dials by an earlier version refused setpoints.

1.1.12 and earlier cached model labels and never dropped them, so a T-247 that
was once labelled T-145 kept being treated as a dial: Home Assistant refused to
set its temperature unless 'HA controlled' was on. These run the real setup
against a mocked gateway, starting from such a cache.
"""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.uponorx265.const import DOMAIN, PRESET_MANUAL, STORAGE_KEY, STORAGE_VERSION
from tests.helpers import MockConfigEntry, thermostat_data

UNIQUE_ID = "uponorx265_test"
DISPLAY, DIAL = "C1_T1", "C1_T2"
IDS = {DISPLAY: "285500001", DIAL: "269100002"}

LIVE_DATA = {
    "cust_SW_version_update": "X245_122.hex",
    "sys_controller_1_presence": "1",
    "controller1_id": "419000001",
    "C1_thermostat_1_presence": "1",
    "C1_thermostat_2_presence": "1",
    "C1_thermostat1_id": IDS[DISPLAY],
    "C1_thermostat2_id": IDS[DIAL],
    "C1_T1_thermostat_type": "2",
    "C1_T1_hw_type": "8",
    "C1_T1_sw_version": "16",
    "C1_T2_thermostat_type": "0",
    "C1_T2_hw_type": "0",
    "C1_T2_sw_version": "11",
    **thermostat_data(DISPLAY, 20.0),
    **thermostat_data(DIAL, 20.0),
}

OLD_CACHE = {
    "thermostats": [DISPLAY, DIAL],
    "ids": IDS,
    "controllers": ["C1"],
    "controller_ids": {"C1": "419000001"},
    "models": {DISPLAY: "T-145", DIAL: "T-144"},
}


@pytest.fixture(autouse=True)
def _no_background_noise():
    """Keep the poll timer out of these tests."""
    with patch("custom_components.uponorx265.async_track_time_interval",
               return_value=lambda: None):
        yield


async def _setup(hass, hass_storage, meta, fails=False):
    hass_storage[f"{STORAGE_KEY}_{UNIQUE_ID}"] = {
        "version": STORAGE_VERSION,
        "key": f"{STORAGE_KEY}_{UNIQUE_ID}",
        "data": {"_meta": meta},
    }
    data = {CONF_HOST: "192.168.1.10", "name": "Uponor"}
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=data, unique_id=UNIQUE_ID)
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_data.return_value = dict(LIVE_DATA)
    if fails:
        client.get_data.side_effect = HomeAssistantError("POST failed: timeout")
    client.get_device_info.return_value = {}
    with patch("custom_components.uponorx265.UponorJnap", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id) is True
        await hass.async_block_till_done()
    return entry, client


def _entity_id(hass, domain, thermostat, suffix):
    return er.async_get(hass).async_get_entity_id(
        domain, DOMAIN, f"{UNIQUE_ID}_{IDS[thermostat]}_{suffix}"
    )


async def _set_temperature(hass, thermostat):
    await hass.services.async_call(
        "climate", "set_temperature",
        {"entity_id": _entity_id(hass, "climate", thermostat, "climate"), "temperature": 21},
        blocking=True,
    )


def _has_manual_preset(hass, thermostat):
    state = hass.states.get(_entity_id(hass, "climate", thermostat, "climate"))
    return PRESET_MANUAL in state.attributes["preset_modes"]


async def test_first_start_after_updating_corrects_a_mislabelled_display_unit(hass, hass_storage):
    entry, client = await _setup(hass, hass_storage, OLD_CACHE)

    await _set_temperature(hass, DISPLAY)
    assert "C1_T1_setpoint" in client.send_data.await_args.args[0]
    assert not _has_manual_preset(hass, DISPLAY)
    assert _entity_id(hass, "switch", DISPLAY, "local_override") is None

    device = dr.async_get(hass).async_get(
        er.async_get(hass).async_get(_entity_id(hass, "climate", DISPLAY, "climate")).device_id
    )
    assert device.model == "T-247"


async def test_a_real_dial_still_needs_ha_controlled(hass, hass_storage):
    _entry, client = await _setup(hass, hass_storage, OLD_CACHE)

    with pytest.raises(ServiceValidationError):
        await _set_temperature(hass, DIAL)
    client.send_data.assert_not_awaited()
    assert _has_manual_preset(hass, DIAL)
    assert _entity_id(hass, "switch", DIAL, "local_override") is not None


async def test_gateway_down_on_that_start_is_put_right_by_the_next_poll(hass, hass_storage):
    _entry, client = await _setup(hass, hass_storage, OLD_CACHE, fails=True)
    assert _entity_id(hass, "climate", DISPLAY, "climate") is not None, "still starts from the cache"

    client.get_data.side_effect = None
    await hass.data[UNIQUE_ID]["state_proxy"].async_update()
    await hass.async_block_till_done()

    assert _has_manual_preset(hass, DIAL)
    assert not _has_manual_preset(hass, DISPLAY)
    with pytest.raises(ServiceValidationError):
        await _set_temperature(hass, DIAL)
