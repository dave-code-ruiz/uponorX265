"""Which model a thermostat is, and whether a dial controls it.

Both follow from the raw signature the gateway reports (series, thermostat
type, hardware type), cached so they are known before the first poll. See
ARCHITECTURE.md "Thermostat model identification".
"""

import pytest

from tests.helpers import make_state_proxy

THERMOSTAT = "C1_T1"
ID_VAR = "C1_thermostat1_id"  # thermostat.replace('T', 'thermostat') + '_id'


def proxy_with(hass, hwid, serial_prefix):
    return make_state_proxy(hass, data={
        f"{THERMOSTAT}_thermostat_type": str(hwid),
        ID_VAR: f"{serial_prefix}00000",
    })


DIAL = {"series": "base", "thermostat_type": "0", "hw_type": "0"}
T247 = {"series": "base", "thermostat_type": "2", "hw_type": "8"}


async def test_dial_without_a_series_has_no_model_but_is_still_a_dial(hass):
    proxy = proxy_with(hass, hwid=0, serial_prefix="2691")
    assert proxy.get_thermostat_model(THERMOSTAT) is None
    assert proxy.requires_local_override(THERMOSTAT)


async def test_thermostat_type_2_without_a_series_is_unknown(hass):
    """This used to return T-146 unconditionally - the bug behind issue #36.

    thermostat_type 2 covers T-146 on Base and T-169 on Wave. With nothing to
    say which system this is, the honest answer is no model at all.
    """
    proxy = proxy_with(hass, hwid=2, serial_prefix="2856")
    assert proxy.get_thermostat_model(THERMOSTAT) is None


async def test_missing_thermostat_type_falls_back_to_cached_signature(hass):
    proxy = make_state_proxy(hass, data={})  # no *_thermostat_type at all
    proxy._storage_metadata = {"signatures": {THERMOSTAT: DIAL}}
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-144/T-145"
    assert proxy.requires_local_override(THERMOSTAT)


async def test_model_labels_cached_by_earlier_versions_are_ignored(hass):
    proxy = make_state_proxy(hass, data={})
    proxy._storage_metadata = {"models": {THERMOSTAT: "T-145"}}
    assert proxy.get_thermostat_model(THERMOSTAT) is None
    assert not proxy.requires_local_override(THERMOSTAT)


async def test_missing_thermostat_type_and_no_cache_is_none(hass):
    proxy = make_state_proxy(hass, data={})
    assert proxy.get_thermostat_model(THERMOSTAT) is None


# ---------------------------------------------------------------------------
# Series-aware detection (issue #36)
#
# Every case below is taken from a real system. Two were confirmed by their
# owners (the 16xT-169 Wave install in issue #36, and gjo55's mixed Base
# install in issue #29); the other two are raw JNAP dumps published in
# ChrisTerBeke/homey-uponor's examples/ directory.
# ---------------------------------------------------------------------------

WAVE_FIRMWARE = "X265_121.hex"
BASE_FIRMWARE = "X245_122.hex"


def system(hass, *, firmware=None, controller_hw=None, thermostat_type, hw_type=None,
           serial_prefix="2855"):
    data = {
        "sys_controller_1_presence": "1",
        f"{THERMOSTAT}_thermostat_type": str(thermostat_type),
        ID_VAR: f"{serial_prefix}00000",
    }
    if firmware is not None:
        data["cust_SW_version_update"] = firmware
    if controller_hw is not None:
        data["C1_hardware_type"] = str(controller_hw)
    if hw_type is not None:
        data[f"{THERMOSTAT}_hw_type"] = str(hw_type)
    return make_state_proxy(hass, data=data)


async def test_wave_hw_type_7_is_t169(hass):
    """The install in issue #36: 16 units reported as T-146, actually T-169."""
    proxy = system(hass, firmware=WAVE_FIRMWARE, controller_hw=1,
                   thermostat_type=2, hw_type=7, serial_prefix="2858")
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-169"


async def test_base_hw_type_3_is_t146(hass):
    """homey-uponor output_1: X245, hw_type 3, RH flat 0 - gjo55's T-146 profile."""
    proxy = system(hass, firmware=BASE_FIRMWARE, controller_hw=0,
                   thermostat_type=2, hw_type=3, serial_prefix="2856")
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-146"


async def test_series_falls_back_to_controller_hardware_type(hass):
    """No firmware string: the controller's own hardware type still resolves it."""
    proxy = system(hass, controller_hw=1, thermostat_type=2, hw_type=7)
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-169"


async def test_firmware_wins_over_controller_hardware_type(hass):
    proxy = system(hass, firmware=BASE_FIRMWARE, controller_hw=1,
                   thermostat_type=2, hw_type=3)
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-146"


async def test_unobserved_hw_type_is_unknown(hass):
    """Code 5 has no name in Uponor's app either - do not invent one."""
    proxy = system(hass, firmware=WAVE_FIRMWARE, controller_hw=1,
                   thermostat_type=2, hw_type=5)
    assert proxy.get_thermostat_model(THERMOSTAT) is None


async def test_missing_hw_type_is_unknown(hass):
    proxy = system(hass, firmware=WAVE_FIRMWARE, controller_hw=1, thermostat_type=2)
    assert proxy.get_thermostat_model(THERMOSTAT) is None


@pytest.mark.parametrize("serial_prefix", ["2691", "2692", "2688"])
async def test_base_dial(hass, serial_prefix):
    """Issue #29 must not regress: Base dials resolve, whatever their serial.

    2691 used to mean T-144, but two owners have a T-145 with that prefix."""
    proxy = system(hass, firmware=BASE_FIRMWARE, controller_hw=0,
                   thermostat_type=0, hw_type=0, serial_prefix=serial_prefix)
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-144/T-145"
    assert proxy.requires_local_override(THERMOSTAT)


async def test_wave_dial(hass):
    proxy = system(hass, firmware=WAVE_FIRMWARE, controller_hw=1,
                   thermostat_type=0, hw_type=0)
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-165"
    assert proxy.requires_local_override(THERMOSTAT)


@pytest.mark.parametrize(("hw_type", "base", "wave"), [
    (1, "T-143", "T-163"),
    (2, "T-141", "T-161"),
    (3, "T-146", "T-166"),
    (4, "T-147", "T-167"),
    (6, "T-148", "T-168"),
    (7, "T-149", "T-169"),
    (8, "T-247", "T-267"),
])
async def test_models_named_by_uponors_app(hass, hw_type, base, wave):
    for firmware, model in ((BASE_FIRMWARE, base), (WAVE_FIRMWARE, wave)):
        proxy = system(hass, firmware=firmware, thermostat_type=2, hw_type=hw_type)
        assert proxy.get_thermostat_model(THERMOSTAT) == model
        assert not proxy.requires_local_override(THERMOSTAT)


@pytest.mark.parametrize(("hw_type", "is_dial"), [(None, True), (0, True), (1, True), (2, False), (7, False)])
async def test_type_0_is_a_dial_only_with_a_dial_hw_type(hass, hw_type, is_dial):
    proxy = system(hass, firmware=BASE_FIRMWARE, thermostat_type=0, hw_type=hw_type)
    assert proxy.requires_local_override(THERMOSTAT) is is_dial


async def test_mixed_base_system_matches_uponors_app(hass):
    """gjo55's dump in issue #45; the models are what the app shows them (#29)."""
    units = {
        # thermostat: (serial prefix, thermostat_type, hw_type, sw_version, model, dial)
        "C1_T1": ("2691", "0", "0", "11", "T-144/T-145", True),
        "C1_T2": ("2692", "0", "0", "11", "T-144/T-145", True),
        "C2_T1": ("2856", "2", "3", "11", "T-146", False),
        "C2_T6": ("2688", "0", "0", "9", "T-144/T-145", True),
    }
    data = {"C1_hardware_type": "0", "C2_hardware_type": "0"}
    for thermostat, (serial, thermostat_type, hw_type, sw_version, _, _) in units.items():
        data[thermostat.replace("T", "thermostat") + "_id"] = f"{serial}00000"
        data[f"{thermostat}_thermostat_type"] = thermostat_type
        data[f"{thermostat}_hw_type"] = hw_type
        data[f"{thermostat}_sw_version"] = sw_version
    proxy = make_state_proxy(hass, data=data)
    # What 1.1.9 cached for the first one; it must not matter any more.
    proxy._storage_metadata = {"models": {"C1_T1": "T-144"}}

    assert {
        thermostat: (proxy.get_thermostat_model(thermostat), proxy.requires_local_override(thermostat))
        for thermostat in units
    } == {thermostat: (model, dial) for thermostat, (*_, model, dial) in units.items()}
    assert all(proxy._is_signature_reliable(thermostat) for thermostat in units)


@pytest.mark.parametrize(("thermostats", "cached_label"), [
    (("C1_T1", "C1_T2", "C1_T3", "C1_T4"), "T-146"),
    (("C1_T1", "C1_T2", "C1_T4"), "T-145"),
], ids=["gateway_1", "gateway_2"])
async def test_t149s_that_were_cached_as_other_models(hass, thermostats, cached_label):
    """skrrichter's dump in issue #45: two gateways, every thermostat a T-149.

    The second gateway's were labelled T-145, so they refused setpoints."""
    data = {"C1_hardware_type": "0"}
    for thermostat in thermostats:
        data[thermostat.replace("T", "thermostat") + "_id"] = "285500000"
        data[f"{thermostat}_thermostat_type"] = "2"
        data[f"{thermostat}_hw_type"] = "7"
        data[f"{thermostat}_sw_version"] = "12"
    proxy = make_state_proxy(hass, data=data)
    proxy._storage_metadata = {"models": dict.fromkeys(thermostats, cached_label)}

    for thermostat in thermostats:
        assert proxy.get_thermostat_model(thermostat) == "T-149"
        assert not proxy.requires_local_override(thermostat)


# ---------------------------------------------------------------------------
# Placeholders and the cache (issue #45)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("fault", [
    {"cust_controller_1_lost": "1"},
    {"sys_controller_1_lost": "1"},
    {f"{THERMOSTAT}_stat_rf_error": "1"},
    {f"{THERMOSTAT}_sw_version": "0"},
])
async def test_placeholder_zeros_do_not_make_a_dial(hass, fault):
    proxy = system(hass, firmware=BASE_FIRMWARE, thermostat_type=0, hw_type=0)
    proxy._data.update({"C1_thermostat_1_presence": "1", **fault})
    proxy._storage_metadata = {"signatures": {THERMOSTAT: T247}}

    assert proxy.get_thermostat_model(THERMOSTAT) == "T-247"
    assert not proxy.requires_local_override(THERMOSTAT)

    await proxy._async_persist_discovery_metadata()
    assert proxy._storage_metadata["signatures"] == {THERMOSTAT: T247}


async def test_a_poll_replaces_cached_labels_with_signatures(hass):
    proxy = system(hass, firmware=BASE_FIRMWARE, thermostat_type=2, hw_type=8)
    proxy._data["C1_thermostat_1_presence"] = "1"
    proxy._storage_metadata = {"models": {THERMOSTAT: "T-145"}}

    await proxy._async_persist_discovery_metadata()

    assert "models" not in proxy._storage_metadata
    assert proxy._storage_metadata["signatures"] == {THERMOSTAT: T247}


async def test_a_replaced_thermostat_is_reidentified(hass):
    proxy = system(hass, firmware=BASE_FIRMWARE, thermostat_type=2, hw_type=8)
    proxy._storage_metadata = {"signatures": {THERMOSTAT: DIAL}}
    assert proxy.get_thermostat_model(THERMOSTAT) == "T-247"
    assert not proxy.requires_local_override(THERMOSTAT)


# ---------------------------------------------------------------------------
# Controller model
# ---------------------------------------------------------------------------

async def test_controller_model_from_firmware(hass):
    proxy = system(hass, firmware=WAVE_FIRMWARE, thermostat_type=2)
    assert proxy.get_controller_hardware("C1") == "X-265"

    proxy = system(hass, firmware=BASE_FIRMWARE, thermostat_type=2)
    assert proxy.get_controller_hardware("C1") == "X-245"


async def test_controller_model_from_hardware_type(hass):
    proxy = system(hass, controller_hw=1, thermostat_type=2)
    assert proxy.get_controller_hardware("C1") == "X-265"

    proxy = system(hass, controller_hw=0, thermostat_type=2)
    assert proxy.get_controller_hardware("C1") == "X-245"


async def test_controller_model_unknown_without_evidence(hass):
    """Serial prefix 4194 appears on both Wave and Base - it proves nothing."""
    proxy = make_state_proxy(hass, data={
        "sys_controller_1_presence": "1",
        "controller1_id": "419469805",
    })
    assert proxy.get_controller_hardware("C1") is None
