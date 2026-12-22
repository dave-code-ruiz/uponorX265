"""Picking T-144 or T-145 for a Base dial in the options flow.

The two report themselves identically, so only the user can tell which it is.
The pick is a label: it is kept by serial number and never affects control.
"""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import CONF_HOST
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr

from custom_components.uponorx265.const import CONF_DIAL_MODELS, DOMAIN
from tests.helpers import MockConfigEntry, thermostat_data

UNIQUE_ID = "uponorx265_test"
KITCHEN, HALL, DISPLAY = "269100001", "268800002", "285600003"


def _live_data(**overrides):
    data = {
        "cust_SW_version_update": "X245_122.hex",
        "sys_controller_1_presence": "1",
        "controller1_id": "419000001",
        "cust_C1_T1_name": "Kitchen",
        "cust_C1_T2_name": "Hall",
        "cust_C1_T3_name": "Office",
    }
    for slot, serial, kind, hw_type in ((1, KITCHEN, "0", "0"), (2, HALL, "0", "0"), (3, DISPLAY, "2", "3")):
        data |= {
            f"C1_thermostat_{slot}_presence": "1",
            f"C1_thermostat{slot}_id": serial,
            f"C1_T{slot}_thermostat_type": kind,
            f"C1_T{slot}_hw_type": hw_type,
            f"C1_T{slot}_sw_version": "11",
            **thermostat_data(f"C1_T{slot}", 20.0),
        }
    return data | overrides


@pytest.fixture
async def setup(hass):
    """Set the entry up, and keep the gateway mocked through later reloads."""
    client = AsyncMock()
    client.get_device_info.return_value = {}
    with patch("custom_components.uponorx265.async_track_time_interval", return_value=lambda: None), \
         patch("custom_components.uponorx265.UponorJnap", return_value=client):
        async def _setup(data=None, **entry_data):
            client.get_data.return_value = data or _live_data()
            config = {CONF_HOST: "192.168.1.10", "name": "Uponor", **entry_data}
            entry = MockConfigEntry(domain=DOMAIN, data=config, options=config, unique_id=UNIQUE_ID)
            entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            return entry
        yield _setup


async def _to_last_page(hass, entry):
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.10"}
    )
    assert result["step_id"] == "features"
    return await hass.config_entries.options.async_configure(result["flow_id"], {})


async def _pick(hass, entry, picks):
    result = await _to_last_page(hass, entry)
    assert result["step_id"] == "dial_models"
    result = await hass.config_entries.options.async_configure(result["flow_id"], picks)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()


def _fields(result):
    return {str(key): key.default() for key in result["data_schema"].schema}


def _device(hass, serial):
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    return next(
        device for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (UNIQUE_ID, serial) in device.identifiers
    )


def _model(hass, serial):
    return _device(hass, serial).model


async def test_the_pick_is_shown_and_can_be_undone(hass, setup):
    entry = await setup()
    assert _model(hass, KITCHEN) == "T-144/T-145"
    assert _fields(await _to_last_page(hass, entry)) == {"Kitchen": "unspecified", "Hall": "unspecified"}

    await _pick(hass, entry, {"Kitchen": "t144", "Hall": "t145"})
    assert entry.data[CONF_DIAL_MODELS] == {KITCHEN: "t144", HALL: "t145"}
    assert (_model(hass, KITCHEN), _model(hass, HALL), _model(hass, DISPLAY)) == ("T-144", "T-145", "T-146")
    assert _fields(await _to_last_page(hass, entry)) == {"Kitchen": "t144", "Hall": "t145"}

    await _pick(hass, entry, {"Kitchen": "unspecified", "Hall": "t145"})
    assert entry.data[CONF_DIAL_MODELS] == {HALL: "t145"}
    assert _model(hass, KITCHEN) == "T-144/T-145"


async def test_a_picked_dial_is_still_a_dial(hass, setup):
    await setup(**{CONF_DIAL_MODELS: {KITCHEN: "t144", DISPLAY: "t145"}})
    proxy = hass.data[UNIQUE_ID]["state_proxy"]

    assert proxy.requires_local_override("C1_T1")
    # A pick held for a unit that is not a Base dial does nothing at all.
    assert proxy.get_thermostat_model("C1_T3") == "T-146"
    assert not proxy.requires_local_override("C1_T3")

    dump = await hass.services.async_call(
        DOMAIN, "dump_hardware_info", {}, blocking=True, return_response=True
    )
    first, _, third = dump["gateways"][0]["thermostats"]
    assert (first["detected_model"], first["chosen_model"]) == ("T-144/T-145", "T-144")
    assert (third["detected_model"], third["chosen_model"]) == ("T-146", None)


async def test_the_pick_does_not_pass_to_a_replacement_unit(hass, setup):
    await setup(_live_data(C1_thermostat1_id="268800009"), **{CONF_DIAL_MODELS: {KITCHEN: "t144"}})
    assert _model(hass, "268800009") == "T-144/T-145"


async def test_rooms_sharing_a_name_are_told_apart(hass, setup):
    entry = await setup(_live_data(cust_C1_T2_name="Kitchen"))
    assert set(_fields(await _to_last_page(hass, entry))) == {"Kitchen (C1_T1)", "Kitchen (C1_T2)"}


async def test_a_room_renamed_in_home_assistant_is_listed_by_that_name(hass, setup):
    entry = await setup()
    dr.async_get(hass).async_update_device(_device(hass, KITCHEN).id, name_by_user="Köök")
    assert set(_fields(await _to_last_page(hass, entry))) == {"Köök", "Hall"}


@pytest.mark.parametrize("overrides", [
    {"cust_SW_version_update": "X265_121.hex"},
    {"C1_T1_thermostat_type": "2", "C1_T1_hw_type": "3", "C1_T2_thermostat_type": "2", "C1_T2_hw_type": "3"},
], ids=["wave", "no_dials"])
async def test_the_page_is_skipped_without_base_dials(hass, setup, overrides):
    entry = await setup(_live_data(**overrides), **{CONF_DIAL_MODELS: {KITCHEN: "t144"}})
    result = await _to_last_page(hass, entry)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_DIAL_MODELS] == {KITCHEN: "t144"}, "earlier picks are kept"
