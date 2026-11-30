"""Sticky last-valid temperature for transient 32767 polls (issue #44).

A single poll can return room_temperature=32767 while the gateway stays online
and cust_controller_*_lost / RF error stay clear. Treating that as api_error
for one cycle punched holes in graphs; keep the last good reading for
INVALID_TEMP_HOLD_POLLS consecutive bad polls, then fall through to
api_error / None.
"""

from custom_components.uponorx265.const import (
    INVALID_TEMP_HOLD_POLLS,
    STATUS_ERROR_CONTROLER,
    STATUS_ERROR_TOO_HIGH_TEMP,
    STATUS_OK,
)
from tests.helpers import make_state_proxy
from tests.test_connection_status import HEALTHY, MAIN_LOST, _polled


def _set_poll(proxy, data):
    """Apply a successful poll's payload and refresh temperature holds."""
    proxy._data = dict(data)
    proxy._update_temperature_holds()


async def test_single_placeholder_keeps_last_room_temperature(hass):
    proxy = _polled(hass, HEALTHY)
    _set_poll(proxy, HEALTHY)

    assert proxy.get_temperature("C1_T1") == 22.0
    assert proxy.get_status("C1_T1") == STATUS_OK

    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})

    assert proxy.get_temperature("C1_T1") == 22.0
    assert proxy.get_status("C1_T1") == STATUS_OK
    assert proxy._invalid_room_temp_streak["C1_T1"] == 1


async def test_hold_window_then_api_error(hass):
    proxy = _polled(hass, HEALTHY)
    _set_poll(proxy, HEALTHY)

    for expected_streak in range(1, INVALID_TEMP_HOLD_POLLS + 1):
        _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})
        assert proxy.get_temperature("C1_T1") == 22.0, (
            f"should still hold on bad poll #{expected_streak}"
        )
        assert proxy.get_status("C1_T1") == STATUS_OK
        assert proxy._invalid_room_temp_streak["C1_T1"] == expected_streak

    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})

    assert proxy.get_temperature("C1_T1") is None
    assert proxy.get_status("C1_T1") == STATUS_ERROR_TOO_HIGH_TEMP
    assert "C1_T1" not in proxy._held_room_temp


async def test_valid_poll_resets_streak(hass):
    proxy = _polled(hass, HEALTHY)
    _set_poll(proxy, HEALTHY)
    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})
    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})
    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "734"})  # 23.0 C

    assert proxy.get_temperature("C1_T1") == 23.0
    assert proxy.get_status("C1_T1") == STATUS_OK
    assert proxy._invalid_room_temp_streak["C1_T1"] == 0


async def test_controller_lost_clears_hold_immediately(hass):
    proxy = _polled(hass, HEALTHY)
    _set_poll(proxy, HEALTHY)
    _set_poll(proxy, MAIN_LOST)

    assert proxy.get_status("C1_T1") == STATUS_ERROR_CONTROLER
    assert proxy.get_temperature("C1_T1") is None
    assert "C1_T1" not in proxy._held_room_temp


async def test_placeholder_without_prior_reading_is_still_api_error(hass):
    """No last value to keep: same as before #44 for a cold placeholder."""
    proxy = _polled(hass, {**HEALTHY, "C1_T1_room_temperature": "32767"})
    _set_poll(proxy, {**HEALTHY, "C1_T1_room_temperature": "32767"})

    assert proxy.get_temperature("C1_T1") is None
    assert proxy.get_status("C1_T1") == STATUS_ERROR_TOO_HIGH_TEMP


async def test_average_temperature_is_held_the_same_way(hass):
    data = {
        **HEALTHY,
        "C1_average_room_temperature": "716",  # 22.0 C
    }
    proxy = _polled(hass, data)
    _set_poll(proxy, data)
    assert proxy.get_controller_avgtemp("C1") == 22.0

    for _ in range(INVALID_TEMP_HOLD_POLLS):
        _set_poll(proxy, {**data, "C1_average_room_temperature": "32767"})
        assert proxy.get_controller_avgtemp("C1") == 22.0

    _set_poll(proxy, {**data, "C1_average_room_temperature": "32767"})
    assert proxy.get_controller_avgtemp("C1") is None
