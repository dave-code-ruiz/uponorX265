import asyncio
import math
import logging
from datetime import timedelta

import voluptuous as vol

from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform

from homeassistant.const import CONF_HOST, CONF_NAME, ATTR_DEVICE_ID
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession


import homeassistant.util.dt as dt_util

from .const import (
    BASE_DIAL_MODEL,
    CONF_DIAL_MODELS,
    DIAL_MODELS,
    DOMAIN,
    SIGNAL_UPONOR_STATE_UPDATE,
    SCAN_INTERVAL,
    UNAVAILABLE_THRESHOLD,
    REPAIR_DELAY,
    STORAGE_KEY,
    STORAGE_VERSION,
    STATUS_OK,
    STATUS_ERROR_BATTERY,
    STATUS_ERROR_VALVE,
    STATUS_ERROR_GENERAL,
    STATUS_ERROR_AIR_SENSOR,
    STATUS_ERROR_EXT_SENSOR,
    STATUS_ERROR_RH_SENSOR,
    STATUS_ERROR_RF_SENSOR,
    STATUS_WARNING_RF_LOW_SIGNAL,
    STATUS_ERROR_TAMPER,
    STATUS_ERROR_TOO_HIGH_TEMP,
    STATUS_ERROR_COMFAILOUT,
    STATUS_ERROR_CONTROLER,
    STATUS_ONLINE,
    STATUS_OFFLINE,
    STATUS_ERROR_MAINCONTROLER_FAIL,
    TOO_HIGH_TEMP_LIMIT,
    INVALID_TEMP_HOLD_POLLS,
    DEFAULT_TEMP,
    DEVICE_MANUFACTURER,
    FLAG_DEFAULTS,
    CONTROLLER_FIRMWARE_SERIES,
    CONTROLLER_HARDWARE_SERIES,
    SERIES_CONTROLLER_MODELS,
    SERIES_WAVE,
    THERMOSTAT_MODELS,
    THERMOSTAT_MODEL_SERIES,
    CONF_INSTALLER_SETTINGS,
    ISSUE_THERMOSTAT_CONTACT_LOST,
    THERMOSTAT_CONTACT_LOST_ISSUE_KEYS,
    ISSUE_GATEWAY_UNREACHABLE,
    ISSUE_MAIN_CONTROLLER_LOST,
    ISSUE_CONTROLLER_LOST,
)
from .jnap import UponorJnap
from .helper import (
    get_unique_id_from_config_entry,
    _async_get_device_by_identifier,
    _device_config_entry_ids,
    _via_device_kwargs,
)

from homeassistant.components.climate.const import (
    PRESET_AWAY,
    PRESET_COMFORT,
    PRESET_ECO
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CLIMATE, Platform.SWITCH, Platform.SENSOR, Platform.BINARY_SENSOR, Platform.SELECT, Platform.NUMBER]

# Registered once for the domain rather than per config entry, so they have to
# be removed once the last entry goes - see async_unload_entry.
DOMAIN_SERVICES = ("set_variable", "dump_hardware_info", "dump_raw_data")

# Label for the R-208 -> main controller link in the transition log lines.
MAIN_CONTROLLER_LINK = "main controller"


def _format_duration(delta: timedelta) -> str:
    """A log-friendly duration, to the second: 0:03:12."""
    return str(timedelta(seconds=round(delta.total_seconds())))


def _repair_delay_minutes() -> str:
    """REPAIR_DELAY for the repair texts, so they cannot drift from the constant."""
    return str(round(REPAIR_DELAY.total_seconds() / 60))


SET_VARIABLE_SCHEMA = vol.Schema(
    {
        vol.Required("var_name"): str,
        vol.Required("var_value"): vol.Any(str, int, float),
        vol.Optional(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    }
)


def _get_all_state_proxies(hass: HomeAssistant) -> dict:
    """Return {unique_id: state_proxy} for every loaded uponorx265 config entry."""
    proxies = {}
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = hass.data.get(entry.unique_id)
        if data:
            proxies[entry.unique_id] = data["state_proxy"]
    return proxies


def _resolve_target_proxies(hass: HomeAssistant, call) -> list:
    """Resolve which gateway(s) a service call targets.

    Multiple gateways (config entries) can be configured, so a call without
    'device_id' is only unambiguous when exactly one gateway is loaded.
    """
    all_proxies = _get_all_state_proxies(hass)
    device_ids = call.data.get(ATTR_DEVICE_ID)

    if not device_ids:
        if len(all_proxies) == 1:
            return list(all_proxies.values())
        _LOGGER.warning(
            "uponorx265.set_variable: %d gateways are configured; specify 'device_id' "
            "to target a specific one",
            len(all_proxies),
        )
        return []

    dev_reg = device_registry.async_get(hass)
    targeted = {}
    for device_id in device_ids:
        device = dev_reg.async_get(device_id)
        if device is None:
            continue
        for entry_id in _device_config_entry_ids(device):
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry and entry.domain == DOMAIN and entry.unique_id in all_proxies:
                targeted[entry.unique_id] = all_proxies[entry.unique_id]
    return list(targeted.values())


def _migrate_entity_unique_ids(hass: HomeAssistant, config_entry: ConfigEntry, unique_instance_id: str) -> None:
    """Migrate entity registry entries to the current unique_id formats.

    Three historical format changes are handled, composing so that an upgrade
    from any older version lands on the current format in one pass:
    - pre-1.1.2: bare ids (no config-entry prefix) gain the prefix
    - pre-1.1.5: climate ids (no '_climate' suffix) gain the suffix
    - the gateway status sensor drops the embedded gateway id
    """
    ent_reg = entity_registry.async_get(hass)
    entries = entity_registry.async_entries_for_config_entry(ent_reg, config_entry.entry_id)
    prefix = f"{unique_instance_id}_"

    def _entity_preference_key(entry):
        """Prefer the oldest row, then an entity id without a numeric suffix."""
        _, separator, suffix = entry.entity_id.rpartition("_")
        return (
            entry.created_at,
            bool(separator and suffix.isdigit()),
            entry.entity_id,
        )

    for entry in entries:
        new_unique_id = entry.unique_id
        if not new_unique_id.startswith(prefix):
            new_unique_id = f"{prefix}{new_unique_id}"
        if entry.domain == "climate" and not new_unique_id.endswith("_climate"):
            new_unique_id = f"{new_unique_id}_climate"
        # The gateway status sensor used to embed the resolved gateway id
        # (MAC when resolvable, the host with dots stripped when not). That id
        # changes the first time MAC resolution starts working, which silently
        # changed this unique_id and left the previous entity behind holding
        # the good entity_id - so the new one came back as
        # sensor.uponor_gateway_status_2. Collapse every historical form to
        # the id-free one, which cannot drift.
        if entry.domain == "sensor" and new_unique_id.endswith("_gateway_status"):
            new_unique_id = f"{prefix}gateway_status"

        if new_unique_id == entry.unique_id:
            continue

        # Scenario 2: an entity with the new unique_id already exists (created
        # as a duplicate by a version that lacked this migration).
        existing_entity_id = ent_reg.async_get_entity_id(entry.domain, DOMAIN, new_unique_id)
        if existing_entity_id is not None:
            existing_entry = ent_reg.async_get(existing_entity_id)
            is_gateway_status = (
                entry.domain == "sensor"
                and new_unique_id == f"{prefix}gateway_status"
                and existing_entry is not None
                and existing_entry.config_entry_id == config_entry.entry_id
            )
            if is_gateway_status:
                # Keep the original registry row, which normally owns the
                # unsuffixed entity_id and all of the user's customizations.
                # created_at also makes this deterministic for less common
                # combinations of several historical gateway ids.
                if _entity_preference_key(entry) < _entity_preference_key(existing_entry):
                    ent_reg.async_remove(existing_entry.entity_id)
                    ent_reg.async_update_entity(entry.entity_id, new_unique_id=new_unique_id)
                    kept_entity_id = entry.entity_id
                    removed_entity_id = existing_entry.entity_id
                else:
                    ent_reg.async_remove(entry.entity_id)
                    kept_entity_id = existing_entry.entity_id
                    removed_entity_id = entry.entity_id
                _LOGGER.info(
                    "Merged duplicate gateway status entities; kept %s and removed %s",
                    kept_entity_id,
                    removed_entity_id,
                )
                continue

            # For all other migrations, retain the already-canonical row.
            _LOGGER.info(
                "Removing stale entity %s (unique_id '%s') because '%s' already exists as %s",
                entry.entity_id, entry.unique_id, new_unique_id, existing_entity_id,
            )
            ent_reg.async_remove(entry.entity_id)
            continue

        # Scenario 1: safe to rename in-place.
        try:
            ent_reg.async_update_entity(entry.entity_id, new_unique_id=new_unique_id)
            _LOGGER.info(
                "Migrated entity %s unique_id: '%s' -> '%s'",
                entry.entity_id, entry.unique_id, new_unique_id,
            )
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.warning(
                "Failed to migrate entity %s unique_id '%s': %s",
                entry.entity_id, entry.unique_id, exc,
            )

def _get_registered_gateway_id(
    hass: HomeAssistant, config_entry: ConfigEntry, unique_instance_id: str
) -> str | None:
    """Return the best existing gateway identifier for an unconfirmed fallback."""
    dev_reg = device_registry.async_get(hass)
    candidates = []
    for device in device_registry.async_entries_for_config_entry(
        dev_reg, config_entry.entry_id
    ):
        if device.via_device_id is not None:
            continue
        for identifier_domain, identifier in device.identifiers:
            if identifier_domain == unique_instance_id:
                candidates.append(
                    (
                        device.model != "R-208",
                        device.created_at,
                        device.id,
                        identifier,
                    )
                )

    if not candidates:
        return None
    return min(candidates)[-1]


def _migrate_gateway_device_id(hass: HomeAssistant, config_entry: ConfigEntry, unique_instance_id: str, new_gateway_id: str) -> None:
    """Reconcile the gateway device's identifier with a newly-resolved MAC.

    The gateway device's identifier has changed format over time (host-based
    with dots stripped -> lowercase MAC -> uppercase MAC), and the host-based
    fallback itself can drift across restarts (DHCP reassigning the IP while
    MAC resolution keeps failing, e.g. gateway and HA host on different
    subnets — see the "Gateway ID" section of ARCHITECTURE.md). Guessing at
    specific old id strings would miss that drift and leave a fresh orphaned
    device behind on every IP change. Instead, this identifies the gateway
    device structurally: for a given config entry there is exactly one
    device with no via_device (the root of the gateway/controller/thermostat
    hierarchy) — whatever identifier it currently holds, that's the old
    gateway device to reconcile. Renames it in place if no device already
    exists under the new identifier, or merges it (including attached
    entities, child devices, and user customization) if one does.
    """
    if new_gateway_id is None:
        return

    dev_reg = device_registry.async_get(hass)
    new_identifier = (unique_instance_id, new_gateway_id)
    new_device = _async_get_device_by_identifier(
        dev_reg, new_identifier, config_entry.entry_id
    )

    old_device = next(
        (
            device
            for device in device_registry.async_entries_for_config_entry(dev_reg, config_entry.entry_id)
            if device.via_device_id is None and new_identifier not in device.identifiers
        ),
        None,
    )
    if old_device is None:
        return

    if new_device is None:
        # First time resolving to this identifier: rename the existing device in place.
        dev_reg.async_update_device(old_device.id, new_identifiers={new_identifier})
        _LOGGER.info(
            "Migrated gateway device identifier for %s to '%s'",
            unique_instance_id, new_gateway_id,
        )
        return

    # A new device already exists (created by a prior restart). Move every
    # reference away from the old device before removing it: Home Assistant
    # otherwise deletes attached entity rows and clears child parent links.
    if old_device.area_id and not new_device.area_id:
        dev_reg.async_update_device(new_device.id, area_id=old_device.area_id)
    if old_device.name_by_user and not new_device.name_by_user:
        dev_reg.async_update_device(new_device.id, name_by_user=old_device.name_by_user)

    ent_reg = entity_registry.async_get(hass)
    for entity_entry in entity_registry.async_entries_for_device(
        ent_reg, old_device.id, include_disabled_entities=True
    ):
        ent_reg.async_update_entity(entity_entry.entity_id, device_id=new_device.id)

    for child_device in device_registry.async_entries_for_config_entry(
        dev_reg, config_entry.entry_id
    ):
        if child_device.via_device_id == old_device.id:
            dev_reg.async_update_device(
                child_device.id,
                via_device_id=new_device.id,
            )

    dev_reg.async_remove_device(old_device.id)
    _LOGGER.info(
        "Removed orphaned gateway device (%s) for %s, superseded by '%s'",
        old_device.id, unique_instance_id, new_gateway_id,
    )


def _register_gateway_devices(hass: HomeAssistant, config_entry: ConfigEntry, unique_instance_id: str, state_proxy) -> None:
    """Explicitly register the gateway and controller devices before platform setup.

    Thermostat/controller entities declare a `via_device` pointing at their
    parent, but the parent device is otherwise only created as a side effect
    of a specific entity (a controller sensor, gated behind
    CONF_CREATE_CONTROLLERS) which may load after — or never, if that entity
    is disabled. Registering the devices up front guarantees the parent
    always exists regardless of platform order or which optional entities
    are enabled.
    """
    dev_reg = device_registry.async_get(hass)
    gateway_identifier = (unique_instance_id, state_proxy.get_gateway_id())
    # The MAC goes in as a connection, not just as part of the identifier
    # string: HA matches DHCP leases against connections, which is how the
    # entry recovers when the gateway is handed a new IP.
    gateway_mac = state_proxy.get_gateway_mac()
    gateway_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={gateway_identifier},
        connections=(
            {(device_registry.CONNECTION_NETWORK_MAC, gateway_mac)}
            if gateway_mac
            else set()
        ),
        manufacturer=DEVICE_MANUFACTURER,
        name=state_proxy.get_integration_name(),
        model=state_proxy.get_model(),
        sw_version=state_proxy.get_gateway_sw_version(),
        hw_version=state_proxy.get_gateway_hw_version(),
        serial_number=state_proxy.get_gateway_serial(),
    )
    controllers = state_proxy.get_active_controllers() or state_proxy.get_cached_controllers()
    for controller in controllers:
        dev_reg.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(unique_instance_id, state_proxy.get_controller_id(controller))},
            manufacturer=DEVICE_MANUFACTURER,
            name=state_proxy.get_controller_name(controller),
            model=state_proxy.get_controller_hardware(controller),
            sw_version=state_proxy.get_controller_version(controller),
            serial_number=state_proxy.get_controller_id(controller),
            **_via_device_kwargs(gateway_device, gateway_identifier),
        )


def _refresh_device_metadata(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    unique_instance_id: str,
    state_proxy,
    thermostats,
) -> None:
    """Rewrite device model and firmware once live data has actually arrived.

    On a cached startup the first update is dispatched as a background task,
    so platform setup - and every `device_info` evaluated by it - runs against
    an empty `_data`. Values with a cached fallback survive that: the
    thermostat signature is persisted in the discovery metadata, so the model
    resolves.
    Everything read straight from `_data` resolves to None, and stays None for
    the whole session, because `device_info` is only consulted when an entity
    is added. That is what leaves the controller model and every firmware
    version blank on the device pages while `dump_hardware_info` - which reads
    the same getters live - reports all of them correctly.

    Re-running the registration with populated data reconciles both. It is
    done once per setup rather than on every poll: these values change only
    when hardware is swapped or firmware is flashed, and both mean a restart.
    """
    _register_gateway_devices(hass, config_entry, unique_instance_id, state_proxy)

    dev_reg = device_registry.async_get(hass)
    for thermostat in thermostats:
        identifier = (unique_instance_id, state_proxy.get_thermostat_id(thermostat))
        device = _async_get_device_by_identifier(
            dev_reg, identifier, config_entry.entry_id
        )
        if device is None:
            continue

        updates = {}
        model = state_proxy.get_thermostat_model(thermostat)
        # A thermostat that is identified but has no known model loses any
        # label an earlier version put there; one that is not leaves it alone.
        if model != device.model and (
            model is not None or state_proxy.get_thermostat_signature(thermostat)
        ):
            updates["model"] = model
        sw_version = state_proxy.get_version(thermostat)
        if sw_version is not None and sw_version != device.sw_version:
            updates["sw_version"] = sw_version

        if updates:
            _LOGGER.debug(
                "Refreshing device metadata for %s: %s", thermostat, updates
            )
            dev_reg.async_update_device(device.id, **updates)


def _remove_unsupported_local_override_entities(hass: HomeAssistant, config_entry: ConfigEntry, unique_instance_id: str, state_proxy, thermostats) -> None:
    """Remove local-override switches created for thermostats that do not support the feature."""
    ent_reg = entity_registry.async_get(hass)
    stale_unique_ids = {
        f"{unique_instance_id}_{state_proxy.get_thermostat_id(thermostat)}_local_override"
        for thermostat in thermostats
        if state_proxy.get_thermostat_signature(thermostat)
        and not state_proxy.requires_local_override(thermostat)
    }
    for entry in entity_registry.async_entries_for_config_entry(ent_reg, config_entry.entry_id):
        if entry.domain == "switch" and entry.unique_id in stale_unique_ids:
            _LOGGER.info(
                "Removing switch %s: thermostat does not support local override",
                entry.entity_id,
            )
            ent_reg.async_remove(entry.entity_id)


# The features installer mode makes writable. Each pair shares one
# unique_id between its read-only and writable form, but the entity registry
# is keyed by (domain, platform, unique_id) - so the domain change makes them
# two independent rows rather than one renamed entity.
#
# (unique_id suffix, domain when installer mode is off, domain when it is on)
INSTALLER_MODE_ENTITY_PAIRS = (
    ("_relay_config", "sensor", "select"),
    ("_pump_management", "sensor", "select"),
    ("_bypass_enable", "binary_sensor", "switch"),
    ("_floor_min_limit", "sensor", "number"),
    ("_floor_max_limit", "sensor", "number"),
)

# Registry fields that belong to the user rather than to the integration, and
# so should follow a feature across an installer mode toggle.
#
# device_class and unit_of_measurement are deliberately absent: those
# overrides are typed against the domain they were set on, and a
# BinarySensorDeviceClass means nothing to a switch. disabled_by is absent for
# a different reason - writing it schedules a config entry reload, and this
# runs inside setup.
CARRIED_REGISTRY_FIELDS = (
    "aliases",
    "area_id",
    "categories",
    "hidden_by",
    "icon",
    "labels",
    "name",
)


def _remove_stale_installer_mode_entities(hass: HomeAssistant, config_entry: ConfigEntry) -> dict:
    """Drop the entities stranded by a change to the installer mode flag.

    Toggling `installer_settings` swaps relay config and pump management
    between `sensor` and `select`, bypass between `binary_sensor` and
    `switch`, and the floor temperature limits between `sensor` and `number`.
    Only the side matching the current flag is ever created again,
    so the other side lingers in the registry as an unavailable entity that
    nothing will write to - and it keeps holding its entity_id, which is why
    the replacement comes back as `..._2` after toggling twice.

    The stale row's *state* is not salvageable - an entity_id cannot move
    between domains, so recorder history cannot follow the flag - but
    everything the user put on it can be. Its customizations are returned
    keyed by the row that replaces it, for
    `_restore_installer_mode_customizations()` to apply once platform setup
    has created that row.

    Runs on every setup rather than only on a change, so entries that were
    toggled by an earlier version get cleaned up on their next restart.
    """
    installer_settings = config_entry.data.get(CONF_INSTALLER_SETTINGS, False)
    # suffix -> (domain the current flag creates, domain it leaves behind)
    domains = {
        suffix: (writable, read_only) if installer_settings else (read_only, writable)
        for suffix, read_only, writable in INSTALLER_MODE_ENTITY_PAIRS
    }

    ent_reg = entity_registry.async_get(hass)
    carried = {}
    for entry in entity_registry.async_entries_for_config_entry(ent_reg, config_entry.entry_id):
        for suffix, (live_domain, stale_domain) in domains.items():
            if entry.domain != stale_domain or not entry.unique_id.endswith(suffix):
                continue

            # Only worth rescuing when the replacement does not exist yet. If
            # it does - an entry toggled back and forth by a version without
            # this cleanup - it is the row the user has been living with, and
            # its own customizations outrank the stale twin's.
            if ent_reg.async_get_entity_id(live_domain, DOMAIN, entry.unique_id) is None:
                carried[(live_domain, entry.unique_id)] = {
                    "object_id": entry.entity_id.split(".", 1)[1],
                    **{field: getattr(entry, field) for field in CARRIED_REGISTRY_FIELDS},
                }

            _LOGGER.info(
                "Removing %s stranded by installer mode (installer_settings=%s); "
                "the same data is now exposed by the %s entity",
                entry.entity_id,
                installer_settings,
                live_domain,
            )
            ent_reg.async_remove(entry.entity_id)
            break

    return carried


def _restore_installer_mode_customizations(hass: HomeAssistant, carried: dict) -> None:
    """Put the user's customizations back on the entities that replaced them.

    Must run after `async_forward_entry_setups()`: the replacement rows do not
    exist until their platform registers them. The stale twin was removed
    before platform setup, so its object_id is free for the replacement to
    take - which is what turns a renamed `binary_sensor.kitchen_bypass` into
    `switch.kitchen_bypass` rather than `switch.uponor_bypass_kitchen`.

    Only non-empty values are applied, so a field the user never set on the
    old row never clears one the platform just supplied.
    """
    if not carried:
        return

    ent_reg = entity_registry.async_get(hass)
    for (domain, unique_id), customizations in carried.items():
        entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, unique_id)
        if entity_id is None:
            # The flag says this side should exist, but the platform did not
            # create it: a controller or thermostat that is no longer present,
            # or a gateway that answered with less than it used to.
            _LOGGER.debug(
                "Nothing replaced the removed %s entity for '%s'; "
                "its customizations are not restored",
                domain, unique_id,
            )
            continue

        updates = {
            field: customizations[field]
            for field in CARRIED_REGISTRY_FIELDS
            if customizations[field]
        }

        wanted_entity_id = f"{domain}.{customizations['object_id']}"
        if wanted_entity_id != entity_id and not ent_reg.async_is_registered(wanted_entity_id):
            updates["new_entity_id"] = wanted_entity_id

        if not updates:
            continue

        try:
            ent_reg.async_update_entity(entity_id, **updates)
        except (ValueError, KeyError) as exc:
            _LOGGER.warning(
                "Could not carry the customizations of the removed entity onto %s: %s",
                entity_id, exc,
            )
        else:
            _LOGGER.info(
                "Carried the customizations of the removed twin onto %s (now %s)",
                entity_id, updates.get("new_entity_id", entity_id),
            )


def _sync_entry_config(hass: HomeAssistant, config_entry: ConfigEntry) -> None:
    """Reconcile entry.data with entry.options, filling in feature defaults."""
    # The options flow reads entry.data and writes entry.options, while every
    # platform reads entry.data - so the two have to be kept in step or an
    # options change never reaches the entities.
    #
    # Merge rather than replace: options win over data, a key only data holds
    # survives (a wholesale replace would drop it), and any feature flag
    # neither carries falls back to its documented default. Entries created
    # before the 1.1.5 refactor have none of those keys, so without the
    # defaults data and options can never compare equal and this ran on every
    # single setup.
    #
    # Deliberately does NOT touch the device or entity registries. This block
    # used to call async_clear_config_entry() on both first, which deletes
    # every entity row belonging to the entry - taking custom names,
    # entity_ids, areas and icons with it, and re-registering under fresh
    # entity_ids - and it ran before both migrations, leaving them an empty
    # device list and nothing to migrate.
    merged = {**FLAG_DEFAULTS, **config_entry.data, **(config_entry.options or {})}
    if merged != dict(config_entry.data) or merged != dict(config_entry.options):
        hass.config_entries.async_update_entry(config_entry, data=merged, options=merged)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    _sync_entry_config(hass, config_entry)

    host = config_entry.data[CONF_HOST]
    unique_id = get_unique_id_from_config_entry(config_entry)
    # Storage must be keyed per config entry, otherwise multiple gateways
    # (config entries) overwrite each other's cached thermostat/controller data.
    store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}_{unique_id}")
    session = async_get_clientsession(hass)

    state_proxy = UponorStateProxy(hass, host, session, store, unique_id, config_entry)
    _LOGGER.debug(f"host {host} {config_entry} {unique_id}")
    await state_proxy.async_load_storage()

    thermostats = state_proxy.get_cached_thermostats()
    started_from_cache = bool(thermostats)
    if started_from_cache and not state_proxy.has_cached_signatures():
        # The first start after updating from 1.1.12 or earlier, whose cached
        # model labels cannot be trusted (issue #45). Wait for one poll, so
        # the entities are built from what the thermostats are. If it fails,
        # carry on from the cache as usual; the next poll puts it right.
        await state_proxy.async_update()
    elif started_from_cache:
        hass.async_create_task(state_proxy.async_update())
    else:
        # Raises ConfigEntryNotReady when the gateway does not answer: with
        # nothing cached there is nothing to build entities from.
        await state_proxy.async_first_update()
        thermostats = state_proxy.get_active_thermostats()

    # Resolving the gateway id is a JNAP round trip, so it is only awaited on
    # the path that is already waiting on the network.
    #
    # A cached start deliberately does not wait for the gateway - that is the
    # whole point of caching thermostats, so entities come back after a
    # restart even while the gateway is still booting. There is also nothing
    # to look up: this entry has been set up before, so
    # _get_registered_gateway_id() has already read the identifier its gateway
    # device is registered under, and get_gateway_id() returns exactly that.
    # The backgrounded update above resolves the MAC properly and calls
    # _async_retry_gateway_id(), which migrates the registry if it ever
    # differs - so a changed or previously-unresolved id still converges,
    # just without holding platform setup behind an 8-second timeout when the
    # gateway is unreachable.
    #
    # On a first setup there is no registered id to fall back on, and
    # async_update() above has already paid the network cost, so resolve here:
    # device_info reads get_gateway_id() during platform setup and would
    # otherwise register everything under the host-derived form.
    if not started_from_cache:
        resolved_gateway_id = await state_proxy.async_resolve_gateway_id()
        if state_proxy._gateway_id is not None:
            _migrate_gateway_device_id(
                hass, config_entry, unique_id, resolved_gateway_id
            )

    hass.data[unique_id] = {
        "state_proxy": state_proxy,
        "thermostats": thermostats,
    }

    if not hass.services.has_service(DOMAIN, "set_variable"):
        hass.services.async_register(
            DOMAIN, "set_variable", _create_set_variable_handler(hass), schema=SET_VARIABLE_SCHEMA
        )

    if not hass.services.has_service(DOMAIN, "dump_hardware_info"):
        hass.services.async_register(
            DOMAIN, "dump_hardware_info", _create_dump_hardware_handler(hass),
            supports_response=SupportsResponse.ONLY,
        )

    if not hass.services.has_service(DOMAIN, "dump_raw_data"):
        hass.services.async_register(
            DOMAIN, "dump_raw_data", _create_dump_raw_data_handler(hass),
            supports_response=SupportsResponse.ONLY,
        )

    # Migrate entity unique_ids from older formats (pre-1.1.2 bare ids,
    # pre-1.1.5 climate ids without '_climate' suffix).
    # Must run before platform setup so HA matches existing registry entries
    # to the new unique_ids instead of creating duplicate entities.
    _migrate_entity_unique_ids(hass, config_entry, unique_id)

    # Same reason - must run before platform setup, so the registry no longer
    # holds the stranded read-only/writable twin when the platforms register
    # the side the current installer_settings value asks for.
    carried_customizations = _remove_stale_installer_mode_entities(hass, config_entry)

    # Register gateway/controller devices before platform setup: CLIMATE and
    # SWITCH load before SENSOR, and their entities' via_device would
    # otherwise reference a controller device that doesn't exist yet.
    _register_gateway_devices(hass, config_entry, unique_id, state_proxy)

    # Forward setup for "climate" and "switch" platforms (done outside of the event loop)
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    # The replacement entities exist now, so what was rescued from the twins
    # removed above can be put back on them.
    _restore_installer_mode_customizations(hass, carried_customizations)

    # Track time interval for updates (use async function)
    cancel_interval = async_track_time_interval(hass, state_proxy.async_update, SCAN_INTERVAL)
    config_entry.async_on_unload(cancel_interval)

    config_entry.async_on_unload(config_entry.add_update_listener(async_update_options))

    return True


async def async_update_options(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Update options."""
    _LOGGER.debug("Update setup entry: %s, data: %s, options: %s", entry.entry_id, entry.data, entry.options)
    # async_reload() unloads first when the entry is loaded, and sets up
    # cleanly when it is not (including after a failed initial setup), so an
    # explicit unload here only tears the entry down twice.
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.debug("Unloading setup entry: %s, data: %s, options: %s", config_entry.entry_id, config_entry.data, config_entry.options)
    unload_ok = await hass.config_entries.async_unload_platforms(
        config_entry, PLATFORMS
    )
    if unload_ok:
        entry_data = hass.data.pop(get_unique_id_from_config_entry(config_entry), None)
        # An open repair would otherwise stay up until the next restart for an
        # entry that is disabled or removed. After a reload, a fault that is
        # still there is raised again: a thermostat on the first poll, a
        # connection fault once it has lasted REPAIR_DELAY again.
        if isinstance(entry_data, dict) and entry_data.get("state_proxy") is not None:
            entry_data["state_proxy"].clear_issues()

        # The services are registered on the domain, not on the entry, so
        # unloading the last entry has to take them with it. Left behind, they
        # stay callable with handlers that resolve to no state proxies and
        # return silently. This entry may still report LOADED while its own
        # unload is in flight, hence <= 1 rather than == 0.
        loaded_entries = [
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.state is ConfigEntryState.LOADED
        ]
        if len(loaded_entries) <= 1:
            for service in DOMAIN_SERVICES:
                hass.services.async_remove(DOMAIN, service)

    return unload_ok


def _create_set_variable_handler(hass: HomeAssistant):
    """Build the uponorx265.set_variable service handler bound to this hass instance.

    Supports multiple gateways: pass 'device_id' (any device belonging to the
    target gateway) to disambiguate when more than one gateway is configured.
    """
    async def handle_set_variable(call) -> None:
        var_name = call.data.get('var_name')
        var_value = call.data.get('var_value')
        if not var_name:
            return

        proxies = _resolve_target_proxies(hass, call)
        if not proxies:
            return

        for proxy in proxies:
            await proxy.async_set_variable(var_name, var_value)

    return handle_set_variable


def _create_dump_hardware_handler(hass: HomeAssistant):
    """Build the uponorx265.dump_hardware_info service handler.

    Returns hardware IDs and capability flags for every thermostat and
    controller as a service response, visible directly in Developer Tools.
    """
    async def handle_dump_hardware_info(call) -> dict:
        all_proxies = _get_all_state_proxies(hass)
        if not all_proxies:
            _LOGGER.warning("dump_hardware_info: no gateways loaded")
            return {}

        result = {"gateways": []}

        for unique_id, proxy in all_proxies.items():
            gateway = {
                "gateway_id": proxy.get_gateway_id(),
                "gateway_model": proxy.get_model(),
                "gateway_serial": proxy.get_gateway_serial(),
                "gateway_hw_version": proxy.get_gateway_hw_version(),
                # firmwareNumber is what the Uponor app shows; firmwareVersion
                # is the same value in dotted form. Both are dumped so a report
                # can be matched against either.
                "gateway_sw_version": proxy.get_gateway_sw_version(),
                "gateway_firmware_version": proxy._device_info.get("firmwareVersion"),
                "controllers": [],
                "thermostats": [],
            }

            thermostats = hass.data.get(unique_id, {}).get("thermostats", [])
            seen_controllers = set()
            for thermostat in thermostats:
                controller = thermostat.split('_')[0]
                if controller not in seen_controllers:
                    seen_controllers.add(controller)
                    ctrl_id = proxy.get_controller_id(controller)
                    gateway["controllers"].append({
                        "controller": controller,
                        "sn_start": ctrl_id[:4] if ctrl_id else None,
                        "hardware_type_raw": proxy._data.get(controller + '_hardware_type'),
                        "detected_model": str(proxy.get_controller_hardware(controller)),
                        "sw_version": proxy.get_controller_version(controller),
                        "relays_config": proxy._data.get(controller + '_controller_relays_config'),
                    })

                t_id = proxy.get_thermostat_id(thermostat)
                gateway["thermostats"].append({
                    "thermostat": thermostat,
                    "sn_start": t_id[:4] if t_id else None,
                    "hardware_type_raw": proxy._data.get(thermostat + '_thermostat_type'),
                    # _hw_type is what actually separates the parallel Wave and
                    # Base ranges (issue #36), so a report is not diagnosable
                    # without it. sw_version is dumped raw as well as formatted:
                    # the controller encoding is confirmed (289 -> "1.21", and
                    # the firmware image is X265_121.hex), the thermostat one
                    # is not, and only the raw value can settle it.
                    "hw_type_raw": proxy._data.get(thermostat + '_hw_type'),
                    "sw_version_raw": proxy._data.get(thermostat + '_sw_version'),
                    "sw_version": proxy.get_version(thermostat),
                    "detected_model": str(proxy.get_detected_model(thermostat)),
                    "chosen_model": proxy.get_chosen_dial_model(thermostat),
                    "has_humidity_control": proxy.has_humidity_control(thermostat),
                    "has_humidity_sensor": proxy.has_humidity_sensor(thermostat),
                    "has_floor_temperature": proxy.has_floor_temperature(thermostat),
                    "is_public_device": proxy.is_public_device(thermostat),
                    "is_sensor_only": proxy.is_sensor_only(thermostat),
                })

            result["gateways"].append(gateway)

        return result

    return handle_dump_hardware_info


def _create_dump_raw_data_handler(hass: HomeAssistant):
    """Build the uponorx265.dump_raw_data service handler.

    Returns the complete raw data dict received from the gateway,
    visible directly in Developer Tools → Services.
    """
    async def handle_dump_raw_data(call) -> dict:
        all_proxies = _get_all_state_proxies(hass)
        if not all_proxies:
            _LOGGER.warning("dump_raw_data: no gateways loaded")
            return {}

        if len(all_proxies) == 1:
            proxy = next(iter(all_proxies.values()))
            return dict(proxy._data)

        return {uid: dict(proxy._data) for uid, proxy in all_proxies.items()}

    return handle_dump_raw_data


class UponorStateProxy:
    def __init__(self, hass, host, session, store, unique_id, config_entry):
        self._hass = hass
        self._client = UponorJnap(host, session)
        self._store = store
        self._host = host
        self._data = {}
        self._storage_data = {}
        self._storage_metadata = {}
        self.next_sp_from_dt = None
        self._unique_id = unique_id
        self._config_entry = config_entry
        self._last_successful_update = None
        self._unavailable_since = None
        self._update_lock = asyncio.Lock()
        self._storage_lock = asyncio.Lock()
        # Whether the current outage has been logged at warning level, and
        # whether it has lasted long enough to be raised as a repair.
        self._outage_logged = False
        self._gateway_issue_raised = False
        self._gateway_id = None
        self._registered_gateway_id = _get_registered_gateway_id(
            hass, config_entry, unique_id
        )
        self._stale_override_switches_cleaned = False
        self._device_metadata_refreshed = False
        self._device_info = {}
        # Controller links the gateway currently reports lost -> since when,
        # and those of them that have lasted long enough to be a repair.
        self._links_lost_since = {}
        self._link_issues_raised = set()
        # Thermostats their controller has lost contact with -> since when.
        self._thermostats_lost_since = {}
        # Last valid Celsius readings and how many consecutive polls have
        # returned the 32767 placeholder without a real link fault (#44).
        self._held_room_temp = {}
        self._invalid_room_temp_streak = {}
        self._held_avg_temp = {}
        self._invalid_avg_temp_streak = {}
        _LOGGER.debug(f"Configdata = {self._config_entry}")
    # Controlers config  
    def get_active_controllers(self):
        active = []
        for c in range(1, 5):
            var = 'sys_controller_' + str(c) + '_presence'
            if var in self._data and self._data[var] == "1":
                active.append('C' + str(c))
        return active  
        
    def get_controller_id(self, controller):
        var = controller.replace('C', 'controller') + '_id'
        if var in self._data:
            return self._data[var]
        return self._storage_metadata.get("controller_ids", {}).get(controller)
        
    def is_main_controller_lost(self):
        """True while the R-208 reports it has lost the controller it is attached to.

        This is the comm module's own view (a `cust_` variable). While it is
        set, everything the gateway relays from the controller side is
        placeholder data - room temperatures come back as the 32767 "no
        value" sentinel, which is what used to surface as "API error" on every
        thermostat (issue #40). It is a fault between the R-208 and the
        controller, not between Home Assistant and the R-208.
        """
        return self._data.get('cust_controller_1_lost') == "1"

    def is_controller_lost(self, controller):
        """True while the gateway cannot reach this controller.

        Every controller is reached through the main one, so losing that
        loses all of them; a sub-controller can also drop off on its own.
        """
        if self.is_main_controller_lost():
            return True
        var = controller.replace('C', 'sys_controller_') + '_lost'
        return self._data.get(var) == "1"

    def is_controller_available(self, controller):
        """Gateway reachable and the gateway in contact with this controller."""
        return bool(self.is_available()) and not self.is_controller_lost(controller)

    def is_thermostat_available(self, thermostat):
        """Whether this thermostat's values are real readings.

        While its controller is lost the gateway still answers, but with
        placeholders - a 32767 setpoint reads as 1802 C - so the thermostat's
        entities go unavailable instead of reporting or acting on them. The
        status sensors stay available to say why.
        """
        return self.is_controller_available(thermostat.split('_')[0])

    def is_thermostat_contact_lost(self, thermostat):
        """True while the controller reports it has lost contact with this thermostat.

        The third link in the chain, after HA -> R-208 and R-208 -> controller.
        Measured on a Wave Pulse system by pulling a T-169's battery: nothing
        changes for about an hour - the gateway keeps relaying the last room
        temperature and humidity it received - and then `_stat_rf_error`,
        `_stat_cb_fallbk_heatalarm` and `_stat_cb_actuator` all go to 1 in the
        same poll, and the controller heats the room on a fixed fallback cycle
        (about 13 min on, 7 off) instead of regulating it. All three clear in
        the first poll after the thermostat is back.

        A thermostat that hangs (one knocked off the wall, say) looks the same
        to the controller, and an e-ink display keeps showing its last image,
        so the thermostat itself gives no sign of it.
        """
        return self._data.get(thermostat + '_stat_rf_error') == "1"

    def has_live_readings(self, thermostat):
        """Whether this thermostat's measurements are current readings.

        False while its controller is lost (placeholders) and while the
        controller has lost contact with the thermostat (the last values it
        received, repeated). The climate entity stays available in the second
        case - the setpoint lives in the controller, and the controller is
        still driving the room - but without a current temperature.
        """
        return (
            self.is_thermostat_available(thermostat)
            and not self.is_thermostat_contact_lost(thermostat)
        )

    def is_in_fallback(self, thermostat):
        """True while the controller runs this room on its fallback cycle."""
        return self._data.get(thermostat + '_stat_cb_fallbk_heatalarm') == "1"

    def get_controller_status(self, controller):
        if self.is_controller_lost(controller):
            return STATUS_ERROR_CONTROLER
        # These used to be built without the underscore (C1stat_...), which
        # matches no gateway variable, so neither state could ever be reported.
        if self._data.get(controller + '_stat_out_module_com_lost') == "1":
            return STATUS_ERROR_COMFAILOUT
        if self._data.get(controller + '_stat_general_system_alarm') == "1":
            return STATUS_ERROR_GENERAL
        return STATUS_OK
        
    def get_product_series(self, controller=None):
        """Resolve Smatrix Wave Pulse vs Base Pulse for this system.

        The controller firmware image name states the model outright
        ("X265_121.hex" / "X245_122.hex"), so that is read first. Failing
        that, the controller's own hardware type register carries the same
        distinction. The serial number does NOT: prefix 4194 has been seen on
        both Wave and Base controllers.
        """
        firmware = self._data.get('cust_SW_version_update')
        if firmware:
            series = CONTROLLER_FIRMWARE_SERIES.get(firmware.split('_')[0].upper())
            if series is not None:
                return series

        candidates = [controller] if controller is not None else self.get_active_controllers()
        for candidate in candidates:
            raw_type = self._data.get(str(candidate) + '_hardware_type')
            if raw_type is not None:
                series = CONTROLLER_HARDWARE_SERIES.get(str(raw_type))
                if series is not None:
                    return series
        return None

    def get_controller_hardware(self, controller):
        """The controller's model: X-265 (Wave Pulse) or X-245 (Base Pulse)."""
        series = self.get_product_series(controller)
        if series is None:
            return None
        return SERIES_CONTROLLER_MODELS.get(series)

    def get_controller_name(self, controller):
        configured_name = self._config_entry.data.get(controller.lower())
        if configured_name:
            return configured_name
        var = 'cust_' + controller.replace('C', 'Controller') + '_Name'
        if var in self._data:
            return self._data[var]
        cached_name = self._storage_metadata.get("controller_names", {}).get(controller)
        if cached_name:
            return cached_name
        # Fall back to a generated name ("<gateway name> Controller 1") so
        # controller devices are never registered unnamed.
        return f"{self.get_integration_name()} {controller.replace('C', 'Controller ')}"

    def get_integration_name(self) -> str:
        """Return the user-configured name for this integration instance (gateway)."""
        return self._config_entry.data.get(CONF_NAME, DEVICE_MANUFACTURER)

    def get_gateway_id(self) -> str:
        """Return the confirmed MAC, retained registry ID, or host fallback."""
        return (
            self._gateway_id
            or self._registered_gateway_id
            or self._host.replace('.', '')
        )

    async def async_resolve_gateway_id(self) -> str:
        """Resolve and cache the gateway MAC, retaining a stable fallback.

        The gateway reports its own MAC as `deviceID` in the JNAP core action,
        so this is a read rather than a network-topology guess. That replaces
        the previous getmac/ARP lookup, which could only see a gateway on the
        same broadcast domain, needed an executor hop to stay off the event
        loop, and returned nothing at all on a cold ARP cache - the drift that
        left an orphaned gateway device behind.

        The normalised form is unchanged ("AA:BB:CC:DD:EE:FF" -> "AABBCCDDEEFF"), so
        an install that already resolved a MAC keeps the exact identifier it
        registered and nothing migrates.

        A gateway that does not answer the core action keeps a previously
        registered id, or the host form on a new install. Neither fallback is
        stored in _gateway_id, so later polls keep trying.
        """
        if self._gateway_id is not None:
            return self._gateway_id

        await self.async_load_device_info()
        mac = self._device_info.get("deviceID")
        _LOGGER.debug("JNAP GetDeviceInfo deviceID for %s returned: %s", self._host, mac)

        if not mac:
            # A previous successful run may already have registered a stable
            # MAC identifier. Retain that exact identity instead of migrating
            # it backwards to the IP-derived fallback after one failed lookup.
            if self._registered_gateway_id is None:
                self._registered_gateway_id = _get_registered_gateway_id(
                    self._hass, self._config_entry, self._unique_id
                )
            fallback_id = self.get_gateway_id()
            _LOGGER.warning(
                "Gateway %s did not report a deviceID; retaining gateway id %s "
                "until it resolves on a later poll",
                self._host,
                fallback_id,
            )
            return fallback_id

        self._gateway_id = mac.replace(':', '').upper()
        return self._gateway_id

    async def _async_retry_gateway_id(self) -> None:
        """Second chance at the MAC after a startup fallback, then repair the registry."""
        resolved = await self.async_resolve_gateway_id()
        if self._gateway_id is None:
            return

        _LOGGER.info(
            "Resolved gateway MAC for %s after starting on fallback id %s: %s",
            self._host,
            self._registered_gateway_id or self._host.replace('.', ''),
            resolved,
        )
        _migrate_gateway_device_id(
            self._hass, self._config_entry, self._unique_id, resolved
        )

    def get_pump_management(self):
        var = 'sys_pump_management'
        return self._data.get(var)

    async def async_set_pump_management(self, value):
        var = 'sys_pump_management'
        await self._client.send_data({var: value})
        self._data[var] = value
        self._hass.async_create_task(self.call_state_update())

    def is_autoupdate(self):
        var = 'cust_Enable_SW_Update'
        return var in self._data and self._data[var] == "1"

    async def async_set_autoupdate(self, set_on):
        var = 'cust_Enable_SW_Update'
        data = "1" if set_on else "0"
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())

    def get_gateway_status(self):
        # is_available() returns a bool. This used to test it against None,
        # which never matched, so the sensor could not show Offline: during a
        # real outage it kept reporting whatever the last successful poll said.
        if not self.is_available():
            return STATUS_OFFLINE
        if self.is_main_controller_lost():
            return STATUS_ERROR_MAINCONTROLER_FAIL
        return STATUS_ONLINE
        
    def get_controller_relayconfig(self, controller):
        var = controller + '_controller_relays_config'
        if var in self._data:
            match self._data[var]:
                case "1":
                    return "not_in_use"
                case "3":
                    return "pump_heater"
                case "4":
                    return "pump_eco_comfort"
                case "7":
                    return "not_configured"
        return None

    async def async_set_controller_relayconfig(self, controller, value):
        var = controller + '_controller_relays_config'
        await self._client.send_data({var: value})
        self._data[var] = value
        self._hass.async_create_task(self.call_state_update())

    def get_controller_version(self, controller):
        var = controller + '_sw_version'
        if var in self._data:
            # Uppercase for the same reason as get_version: the encoding is
            # hex. Controller versions observed so far are all digits
            # (289 -> "1.21", matching the X265_121.hex image name), so this
            # only shows up on a revision that reaches A-F.
            hexver = hex(int(self._data[var])).replace('0x', '').upper()
            return hexver[:-2] + '.' + hexver[-2:]
        return None

    def get_controller_avgtemp(self, controller):
        var = controller + '_average_room_temperature'
        if var in self._data:
            temp = int(self._data[var])
            if self._raw_temp_is_valid(temp):
                return round((temp - 320) / 18, 1)
        return self._held_avg_temp.get(controller)

    def get_bypass_enable(self, thermostat):
        return self._data.get(thermostat + '_bypass_enable') == "1"

    async def async_set_bypass_enable(self, thermostat, value):
        var = thermostat + '_bypass_enable'
        data = "1" if value else "0"
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())

    def get_pump_relay(self, controller):
        var = controller + '_stat_pump_relay'
        return self._data.get(var) == "1"

    def get_boiler_demand(self, controller):
        var = controller + '_stat_demand'
        return self._data.get(var) == "1"

    def get_inavg(self, thermostat):
        var = thermostat.replace('_T', '_channel_') + '_ave_temp'
        return self._data.get(var) == "1"
        
    async def async_iset_inavg(self, thermostat, override):
        var = thermostat.replace('_T', '_channel_') + '_ave_temp'
        data = "1" if override else "0"
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())        

    def _get_room_name_from_data(self, thermostat):
        var = 'cust_' + thermostat + '_name'
        return self._data.get(var)

    def _get_thermostat_id_from_data(self, thermostat):
        var = thermostat.replace('T', 'thermostat') + '_id'
        return self._data.get(var)

    def _compose_storage_payload(self):
        payload = dict(self._storage_data)
        if self._storage_metadata:
            payload["_meta"] = self._storage_metadata
        return payload

    # -------------------------------------------------------------------------
    # Storage
    # -------------------------------------------------------------------------

    async def async_load_storage(self):
        async with self._storage_lock:
            await self._async_load_storage_unlocked()

    async def _async_load_storage_unlocked(self):
        """Load storage while the caller holds _storage_lock."""
        data = await self._store.async_load()
        if not isinstance(data, dict):
            self._storage_data = {}
            self._storage_metadata = {}
            return

        self._storage_metadata = data.get("_meta", {}) if isinstance(data.get("_meta", {}), dict) else {}
        self._storage_data = {key: value for key, value in data.items() if key != "_meta"}
      
    def get_cached_thermostats(self):
        thermostats = self._storage_metadata.get("thermostats", [])
        ids = self._storage_metadata.get("ids", {})
        if isinstance(thermostats, list) and thermostats and all(ids.get(thermostat) for thermostat in thermostats):
            return thermostats
        return []

    def get_cached_controllers(self):
        controllers = self._storage_metadata.get("controllers", [])
        ids = self._storage_metadata.get("controller_ids", {})
        if isinstance(controllers, list) and controllers and all(ids.get(controller) for controller in controllers):
            return controllers
        return []

    def is_available(self):
        return self._last_successful_update is not None and dt_util.now() - self._last_successful_update <= UNAVAILABLE_THRESHOLD

    async def _async_persist_discovery_metadata(self):
        controllers = self.get_active_controllers()
        if not controllers:
            return
            
        thermostats = self.get_active_thermostats()
        if not thermostats:
            return

        async with self._storage_lock:
            # Merge with previously cached thermostats so that a transient
            # JNAP response missing one thermostat does not permanently remove
            # it from cache and hide its entity after the next HA restart.
            cached_controllers = self._storage_metadata.get("controllers", [])
            merged_controllers = list(dict.fromkeys(
                controllers + [t for t in cached_controllers if t not in controllers]
            ))

            cached_thermostats = self._storage_metadata.get("thermostats", [])
            merged_thermostats = list(dict.fromkeys(
                thermostats + [t for t in cached_thermostats if t not in thermostats]
            ))

            new_metadata = {
                "gateway_id": self._data.get('cust_ip_device'),
                "controllers": merged_controllers,
                "controller_names" : {
                    **self._storage_metadata.get("controller_names", {}),
                    **{
                        controller: controller_name
                        for controller in self.get_active_controllers()
                        if (controller_name := self.get_controller_name(controller))
                    },
                },
                "controller_ids": {
                    **self._storage_metadata.get("controller_ids", {}),
                    **{
                        controller: controller_id
                        for controller in self.get_active_controllers()
                        if (controller_id := self.get_controller_id(controller))
                    },
                },
                "thermostats": merged_thermostats,
                "ids": {
                    **self._storage_metadata.get("ids", {}),
                    **{
                        thermostat: thermostat_id
                        for thermostat in thermostats
                        if (thermostat_id := self._get_thermostat_id_from_data(thermostat))
                    },
                },
                "rooms": {
                    **self._storage_metadata.get("rooms", {}),
                    **{
                        thermostat: room_name
                        for thermostat in thermostats
                        if (room_name := self._get_room_name_from_data(thermostat))
                    },
                },
                # What each thermostat reported about itself, not the model
                # derived from it: a cached label outlives the rule that
                # produced it (issue #45).
                "signatures": {
                    **self._cached_signatures(),
                    **{
                        thermostat: signature
                        for thermostat in thermostats
                        if self._is_signature_reliable(thermostat)
                        and (signature := self._read_signature(thermostat))
                    },
                },
                "humidity": list(dict.fromkeys(
                    [thermostat for thermostat in thermostats if thermostat + '_rh' in self._data and int(self._data[thermostat + '_rh']) != 0]
                    + self._storage_metadata.get("humidity", [])
                )),
                "floor": list(dict.fromkeys(
                    [thermostat for thermostat in thermostats if thermostat + '_external_temperature' in self._data and int(self._data[thermostat + '_external_temperature']) != 32767]
                    + self._storage_metadata.get("floor", [])
                )),
                "battery": list(dict.fromkeys(
                    [thermostat for thermostat in thermostats if self.has_battery(thermostat)]
                    + self._storage_metadata.get("battery", [])
                )),
                "cooling_available": self._data.get('sys_cooling_available') == "1",
            }

            if new_metadata != self._storage_metadata:
                self._storage_metadata = new_metadata
                await self._store.async_save(self._compose_storage_payload())

    # -------------------------------------------------------------------------
    # Thermostat config
    # -------------------------------------------------------------------------

    def get_active_thermostats(self):
        active = []
        for c in range(1, 5):
            var = 'sys_controller_' + str(c) + '_presence'
            if var in self._data and self._data[var] != "1":
                continue
            for i in range(1, 13):
                var = 'C' + str(c) + '_thermostat_' + str(i) + '_presence'
                if var in self._data and self._data[var] == "1":
                    active.append('C' + str(c) + '_T' + str(i))
        return active

    def get_room_name(self, thermostat):
        configured_name = self._config_entry.data.get(thermostat.lower())
        if configured_name:
            return configured_name        
        room_name = self._get_room_name_from_data(thermostat)
        if room_name is not None:
            return room_name
        cached_rooms = self._storage_metadata.get("rooms", {})
        if thermostat in cached_rooms:
            return cached_rooms[thermostat]
        return thermostat

    def get_thermostat_id(self, thermostat):
        thermostat_id = self._get_thermostat_id_from_data(thermostat)
        if thermostat_id is not None:
            return thermostat_id
        cached_ids = self._storage_metadata.get("ids", {})
        if thermostat in cached_ids:
            return cached_ids[thermostat]
        return thermostat

    def has_cached_signatures(self):
        """False for a cache written by 1.1.12 or earlier."""
        return isinstance(self._storage_metadata.get("signatures"), dict)

    def _cached_signatures(self):
        return self._storage_metadata["signatures"] if self.has_cached_signatures() else {}

    def _read_signature(self, thermostat):
        """The values identifying this thermostat in the last poll, or None."""
        thermostat_type = self._data.get(thermostat + '_thermostat_type')
        if thermostat_type is None:
            return None
        hw_type = self._data.get(thermostat + '_hw_type')
        return {
            "series": self.get_product_series(thermostat.split('_')[0]),
            "thermostat_type": str(thermostat_type),
            "hw_type": None if hw_type is None else str(hw_type),
        }

    def _is_signature_reliable(self, thermostat):
        """Whether the last poll describes the thermostat rather than a placeholder.

        A dial is all zeros, which is also what a slot holds when nothing has
        been heard from its thermostat. A real dial still reports a firmware
        version; Uponor's app makes the same distinction.
        """
        return (
            not self.is_controller_lost(thermostat.split('_')[0])
            and not self.is_thermostat_contact_lost(thermostat)
            and str(self._data.get(thermostat + '_sw_version')) != "0"
        )

    def get_thermostat_signature(self, thermostat):
        """What identifies this thermostat: {series, thermostat_type, hw_type}, or None.

        Cached, so that the model and the dial check are available before the
        first poll, and stay put while the readings are placeholders.
        """
        live = self._read_signature(thermostat)
        if live is not None and self._is_signature_reliable(thermostat):
            return live
        return self._cached_signatures().get(thermostat) or live

    def get_thermostat_model(self, thermostat):
        """The model to show: the detected one, or the user's pick for a Base dial."""
        return self.get_chosen_dial_model(thermostat) or self.get_detected_model(thermostat)

    def get_chosen_dial_model(self, thermostat):
        """T-144 or T-145 as picked in the options, or None.

        The two cannot be told apart, so the user may say which it is. Kept by
        serial number, and only applied while the thermostat reports itself as
        a Base dial, so the pick never ends up on another unit.
        """
        if self.get_detected_model(thermostat) != BASE_DIAL_MODEL:
            return None
        chosen = self._config_entry.data.get(CONF_DIAL_MODELS, {})
        return DIAL_MODELS.get(chosen.get(self.get_thermostat_id(thermostat)))

    def get_detected_model(self, thermostat):
        """The thermostat's model, or None when it cannot be told.

        The Wave and Base ranges run in parallel and report the same codes, so
        the model is looked up by series and hardware type together (issue
        #36). Nothing may depend on the label being right: whether the
        thermostat is a dial is decided by requires_local_override().
        """
        signature = self.get_thermostat_signature(thermostat)
        if signature is None:
            return None
        hw_type = signature["hw_type"]
        if signature["thermostat_type"] == "0":
            # Not every dump of a dial includes the hardware type.
            hw_type = hw_type or "0"
        elif hw_type == "0":
            # The app gives this combination no model name.
            hw_type = None
        model = THERMOSTAT_MODELS.get((signature["series"], hw_type))
        if model is None:
            _LOGGER.debug(
                "Unrecognised thermostat %s: %s sn_start=%s - reporting no model. "
                "Please attach this line to a report so it can be mapped.",
                thermostat, signature, self.get_thermostat_id(thermostat)[:4],
            )
        return model

    def get_model(self):
        return "R-208"

    async def async_load_device_info(self):
        """Fetch the gateway's own identity once per setup.

        Best-effort: a gateway that does not answer the core action still has
        a fully working attribute set, so a failure here must not take the
        integration down with it.
        """
        if self._device_info:
            return
        try:
            self._device_info = await self._client.get_device_info() or {}
        except Exception as exc:  # pylint: disable=broad-except
            # Left empty rather than marked failed: the gateway id depends on
            # this, so a later poll must be free to try again.
            _LOGGER.debug("Could not read gateway device info: %s", exc)
            return
        _LOGGER.debug("Gateway device info: %s", self._device_info)

    def get_gateway_sw_version(self):
        """The comm module's firmware, as the Uponor app reports it.

        The app shows the plain firmwareNumber (e.g. 20006006), so that is
        what is surfaced here - an owner comparing the two sees the same
        string. firmwareVersion carries the same value in dotted form
        ("Sky_smatrixrelease_2_0_6_6_locked" -> 2.0.6.6) and is in the
        hardware dump for anyone who wants it.
        """
        number = self._device_info.get("firmwareNumber")
        return str(number) if number is not None else None

    def get_gateway_mac(self):
        """The gateway's MAC, or None if it has never reported one.

        Deliberately separate from get_gateway_id(): that is a registry key
        which may be a host-derived fallback, while this is only ever a real
        MAC. Recording it as a device *connection* is what lets Home
        Assistant's DHCP discovery recognise the gateway after it changes IP.
        """
        mac = self._device_info.get("deviceID")
        return device_registry.format_mac(mac) if mac else None

    def get_gateway_hw_version(self):
        version = self._device_info.get("hardwareVersion")
        return str(version) if version is not None else None

    def get_gateway_serial(self):
        """The printed serial, falling back to the identifier when unknown."""
        return self._device_info.get("serialNumber") or self.get_gateway_id()

    def get_version(self, thermostat):
        """The thermostat's firmware revision, e.g. raw 12 -> "C".

        Uponor renders these as uppercase hex; a thermostat revision is a
        single digit, so it is shown without the major/minor split that
        get_controller_version applies.
        """
        var = thermostat + '_sw_version'
        if var in self._data:
            return hex(int(self._data[var])).replace("0x", "").upper()
        return None

    # -------------------------------------------------------------------------
    # Temperatures & humidity

    @staticmethod
    def _raw_temp_is_valid(raw: int) -> bool:
        """False for the 32767 'no value' sentinel and other out-of-range raws."""
        return raw != 32767 and raw <= TOO_HIGH_TEMP_LIMIT

    def _update_temperature_holds(self):
        """Refresh sticky last-valid temps after a successful poll (issue #44).

        A placeholder 32767 without controller_lost / RF error keeps the last
        good Celsius value for INVALID_TEMP_HOLD_POLLS polls, then clears so
        get_temperature / get_status can report no reading / api_error.
        """
        for thermostat in self.get_active_thermostats():
            controller = thermostat.split("_")[0]
            var = thermostat + "_room_temperature"
            if var not in self._data:
                continue
            raw = int(self._data[var])
            if self._raw_temp_is_valid(raw):
                self._held_room_temp[thermostat] = round((raw - 320) / 18, 1)
                self._invalid_room_temp_streak[thermostat] = 0
                continue
            if self.is_controller_lost(controller) or self.is_thermostat_contact_lost(
                thermostat
            ):
                self._held_room_temp.pop(thermostat, None)
                self._invalid_room_temp_streak[thermostat] = 0
                continue
            streak = self._invalid_room_temp_streak.get(thermostat, 0) + 1
            self._invalid_room_temp_streak[thermostat] = streak
            if streak > INVALID_TEMP_HOLD_POLLS:
                self._held_room_temp.pop(thermostat, None)

        for controller in self.get_active_controllers():
            var = controller + "_average_room_temperature"
            if var not in self._data:
                continue
            raw = int(self._data[var])
            if self._raw_temp_is_valid(raw):
                self._held_avg_temp[controller] = round((raw - 320) / 18, 1)
                self._invalid_avg_temp_streak[controller] = 0
                continue
            if self.is_controller_lost(controller):
                self._held_avg_temp.pop(controller, None)
                self._invalid_avg_temp_streak[controller] = 0
                continue
            streak = self._invalid_avg_temp_streak.get(controller, 0) + 1
            self._invalid_avg_temp_streak[controller] = streak
            if streak > INVALID_TEMP_HOLD_POLLS:
                self._held_avg_temp.pop(controller, None)

    def get_temperature(self, thermostat):
        var = thermostat + '_room_temperature'
        if var in self._data and self._raw_temp_is_valid(int(self._data[var])):
            return round((int(self._data[var]) - 320) / 18, 1)
        return self._held_room_temp.get(thermostat)

    def get_min_limit(self, thermostat):
        var = thermostat + '_minimum_setpoint'
        if var in self._data:
            return round((int(self._data[var]) - 320) / 18, 1)

    def get_max_limit(self, thermostat):
        var = thermostat + '_maximum_setpoint'
        if var in self._data:
            return round((int(self._data[var]) - 320) / 18, 1)

    def has_humidity_sensor(self, thermostat):
        var = thermostat + '_rh'
        if var in self._data:
            return int(self._data[var]) != 0
        return thermostat in self._storage_metadata.get("humidity", [])

    def get_humidity(self, thermostat):
        var = thermostat + '_rh'
        if var in self._data:
            return int(self._data[var])

    def has_humidity_control(self, thermostat):
        var = thermostat + '_rh_control'
        if var in self._data:
            return int(self._data[var])

    def is_public_device(self, thermostat):
        var = thermostat + '_system_device_public'
        if var in self._data:
            return int(self._data[var])

    def is_sensor_only(self, thermostat):
        var = thermostat + '_sensor_only'
        if var in self._data:
            return int(self._data[var])

    def has_floor_temperature(self, thermostat):
        var = thermostat + '_external_temperature'
        if var in self._data:
            return int(self._data[var]) != 32767
        return thermostat in self._storage_metadata.get("floor", [])

    def has_battery(self, thermostat):
        """Whether this thermostat runs on batteries.

        Wave Pulse thermostats are wireless and battery powered; Base Pulse
        ones are powered over their bus cable. The gateway reports
        `_stat_battery_error` for both, so the variable cannot decide it - the
        series does. On a cached start the series is not known yet when the
        entities are built, so the answer from earlier polls is cached. A
        cache written before that existed still has the thermostat's model,
        which belongs to one series; without that fallback the entities would
        only appear from the second restart after an update.
        """
        series = self.get_product_series(thermostat.split('_')[0])
        if series is not None:
            return series == SERIES_WAVE
        cached = self._storage_metadata.get("battery")
        if cached is not None:
            return thermostat in cached
        model = self._storage_metadata.get("models", {}).get(thermostat)
        return THERMOSTAT_MODEL_SERIES.get(model) == SERIES_WAVE

    def is_battery_low(self, thermostat):
        """True while the thermostat reports a low battery.

        Never yet seen set on real hardware: pulling a battery cuts the power
        outright and raises `_stat_rf_error` an hour later instead. How long
        before a battery runs flat the thermostat starts reporting this is
        unknown.
        """
        return self._data.get(thermostat + '_stat_battery_error') == "1"

    def get_floor_temperature(self, thermostat):
        var = thermostat + '_external_temperature'
        if var in self._data:
            temp = int(self._data[var])
            if temp != 32767 and temp <= TOO_HIGH_TEMP_LIMIT:
                return round((temp - 320) / 18, 1)
        return None

    # The floor limits are reported for every thermostat, probe or not - a
    # unit without one just carries the 20/26 C defaults - so the values say
    # nothing about whether a floor sensor exists. Gate on
    # has_floor_temperature() instead.
    def get_floor_min_limit(self, thermostat):
        var = thermostat + '_minimum_floor_setpoint'
        if var in self._data:
            return round((int(self._data[var]) - 320) / 18, 1)

    def get_floor_max_limit(self, thermostat):
        var = thermostat + '_maximum_floor_setpoint'
        if var in self._data:
            return round((int(self._data[var]) - 320) / 18, 1)

    async def async_set_floor_min_limit(self, thermostat, temp):
        var = thermostat + '_minimum_floor_setpoint'
        data = str(round(temp * 18 + 320))
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())

    async def async_set_floor_max_limit(self, thermostat, temp):
        var = thermostat + '_maximum_floor_setpoint'
        data = str(round(temp * 18 + 320))
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())

    # -------------------------------------------------------------------------
    # Temperature setpoint
    # -------------------------------------------------------------------------

    def get_setpoint(self, thermostat):
        var = thermostat + '_setpoint'
        if var in self._data:
            raw = int(self._data[var])
            temp = math.floor((raw - 320) / 1.8) / 10
            return math.floor((raw - self.get_active_setback(thermostat, temp) - 320) / 1.8) / 10

    def get_setpoint_raw(self, thermostat):
        """Get the raw setpoint value (with offset applied, as stored in the system)"""
        var = thermostat + '_setpoint'
        if var in self._data:
            return math.floor((int(self._data[var]) - 320) / 1.8) / 10
        return None

    def get_active_setback(self, thermostat, temp):
        min_lim = self.get_min_limit(thermostat)
        max_lim = self.get_max_limit(thermostat)
        if (min_lim is not None and abs(temp - min_lim) < 0.05) or \
           (max_lim is not None and abs(temp - max_lim) < 0.05):
            return 0

        cool_setback = 0
        var_cool_setback = 'sys_heat_cool_offset'
        if var_cool_setback in self._data and self.is_cool_enabled():
            cool_setback = int(self._data[var_cool_setback]) * -1

        return cool_setback + self._get_active_eco_setback(thermostat)

    def _get_active_eco_setback(self, thermostat):
        var = thermostat + '_eco_offset'
        if var not in self._data or not self.is_setback_active(thermostat):
            return 0

        mode = -1 if self.is_cool_enabled() else 1
        return int(self._data[var]) * mode

    def requires_local_override(self, thermostat):
        """Whether a dial on the thermostat sets the temperature.

        Such a thermostat takes a setpoint from here only while local override
        is on; every other one takes it directly. Decided by what the
        thermostat reports, never by its model label (issue #45). Hardware
        type 1 is the public model, whose dial is under the cover: Uponor's
        app offers it the override too.
        """
        signature = self.get_thermostat_signature(thermostat)
        return (
            signature is not None
            and signature["thermostat_type"] == "0"
            and signature["hw_type"] in (None, "0", "1")
        )

    def get_local_override(self, thermostat):
        var = thermostat + '_pub_setpoint_override'
        return var in self._data and int(self._data[var]) != 0

    async def async_local_override(self, thermostat, override):
        var = thermostat + '_pub_setpoint_override'
        data = "1" if override else "0"
        await self._client.send_data({var: data})
        self._data[var] = data
        if not override:
            # Re-poll immediately so HA displays the setpoint the physical dial has set,
            # rather than the last HA-set value.
            self._hass.async_create_task(self.async_update())
        else:
            self._hass.async_create_task(self.call_state_update())

    # -------------------------------------------------------------------------
    # State
    # -------------------------------------------------------------------------

    def is_active(self, thermostat):
        var = thermostat + '_stat_cb_actuator'
        if var in self._data:
            return self._data[var] == "1"

    def get_pwm(self, thermostat):
        var = thermostat + '_ufh_pwm_output'
        if var in self._data:
            return int(self._data[var])

    def get_status(self, thermostat):
        # First, because every reading below is a placeholder while the
        # controller is out of reach - the room temperature in particular,
        # which would otherwise be reported as STATUS_ERROR_TOO_HIGH_TEMP.
        if self.is_controller_lost(thermostat.split('_')[0]):
            return STATUS_ERROR_CONTROLER
        # Next, because the thermostat's other flags are then as stale as its
        # readings, and this is what explains the readings being unavailable.
        if self.is_thermostat_contact_lost(thermostat):
            return STATUS_ERROR_RF_SENSOR
        var = thermostat + '_stat_battery_error'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_BATTERY
        var = thermostat + '_stat_valve_position_err'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_VALVE
        var = thermostat + '_stat_air_sensor_error'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_AIR_SENSOR
        var = thermostat + '_stat_external_sensor_err'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_EXT_SENSOR
        var = thermostat + '_stat_rh_sensor_error'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_RH_SENSOR
        var = thermostat + '_stat_tamper_alarm'
        if var in self._data and self._data[var] == "1":
            return STATUS_ERROR_TAMPER
        var = thermostat + '_room_temperature'
        if var in self._data and not self._raw_temp_is_valid(int(self._data[var])):
            # Placeholder without a held last value (or hold window exhausted).
            # While _held_room_temp still has a reading we treat the glitch as
            # OK so graphs and automations do not see a one-poll api_error (#44).
            if thermostat not in self._held_room_temp:
                return STATUS_ERROR_TOO_HIGH_TEMP
        # A warning, so last: the thermostat is still being heard.
        if self._data.get(thermostat + '_stat_rf_low_sig_warning') == "1":
            return STATUS_WARNING_RF_LOW_SIGNAL

        return STATUS_OK

    # -------------------------------------------------------------------------
    # HVAC modes
    # -------------------------------------------------------------------------

    async def async_switch_to_cooling(self):
        for thermostat in self._hass.data[self._unique_id]['thermostats']:
            if self.get_setpoint(thermostat) == self.get_min_limit(thermostat):
                await self.async_set_setpoint(thermostat, self.get_max_limit(thermostat))
        await self._client.send_data({'sys_heat_cool_mode': '1'})
        self._data['sys_heat_cool_mode'] = '1'
        self._hass.async_create_task(self.call_state_update())

    async def async_switch_to_heating(self):
        for thermostat in self._hass.data[self._unique_id]['thermostats']:
            if self.get_setpoint(thermostat) == self.get_max_limit(thermostat):
                await self.async_set_setpoint(thermostat, self.get_min_limit(thermostat))
        await self._client.send_data({'sys_heat_cool_mode': '0'})
        self._data['sys_heat_cool_mode'] = '0'
        self._hass.async_create_task(self.call_state_update())

    async def async_turn_on(self, thermostat):
        await self.async_load_storage()
        off_temp = self.get_max_limit(thermostat) if self.is_cool_enabled() else self.get_min_limit(thermostat)
        last_temp = self._storage_data.get(thermostat, DEFAULT_TEMP)
        if last_temp == off_temp:
            # A poisoned memo (recorded while already at the off value) must
            # not strand the room off forever.
            last_temp = DEFAULT_TEMP
        await self.async_set_setpoint(thermostat, last_temp)

    async def async_turn_off(self, thermostat):
        off_temp = self.get_max_limit(thermostat) if self.is_cool_enabled() else self.get_min_limit(thermostat)
        current = self.get_setpoint(thermostat)
        async with self._storage_lock:
            await self._async_load_storage_unlocked()
            if current != off_temp:
                # Don't record the off value itself as the restore target.
                self._storage_data[thermostat] = current
                await self._store.async_save(self._compose_storage_payload())
        await self.async_set_setpoint(thermostat, off_temp)

    async def async_remember_setpoint(self, thermostat, temp):
        """Record a target temperature requested while the room is off, so turn_on restores it."""
        async with self._storage_lock:
            await self._async_load_storage_unlocked()
            self._storage_data[thermostat] = temp
            await self._store.async_save(self._compose_storage_payload())

    async def async_set_preset_mode(self, preset_mode):
        if preset_mode in (PRESET_AWAY, PRESET_ECO):
            await self.async_set_away(True)
        elif preset_mode == PRESET_COMFORT:
            await self.async_set_away(False)

    # -------------------------------------------------------------------------
    # Cooling
    # -------------------------------------------------------------------------

    def is_cool_available(self):
        var = 'sys_cooling_available'
        if var in self._data:
            return self._data[var] == "1"
        # Fallback to cached value when _data is not yet populated (startup with cached thermostats)
        return self._storage_metadata.get("cooling_available", False)

    def is_cool_enabled(self):
        var = 'sys_heat_cool_mode'
        if var in self._data:
            return self._data[var] == "1"

    # -------------------------------------------------------------------------
    # Away & Eco
    # -------------------------------------------------------------------------

    def is_away(self):
        var = 'sys_forced_eco_mode'
        return var in self._data and self._data[var] == "1"

    async def async_set_away(self, is_away):
        var = 'sys_forced_eco_mode'
        data = "1" if is_away else "0"
        await self._client.send_data({var: data})
        self._data[var] = data
        self._hass.async_create_task(self.call_state_update())

    def is_eco(self, thermostat):
        if self.get_eco_setback(thermostat) == 0:
            return False
        var = thermostat + '_stat_cb_comfort_eco_mode'
        var_temp = 'cust_Temporary_ECO_Activation'
        return (var in self._data and self._data[var] == "1") or (
                    var_temp in self._data and self._data[var_temp] == "1")

    def is_setback_active(self, thermostat):
        return self.is_away() or self.is_eco(thermostat)

    def get_eco_setback(self, thermostat):
        var = thermostat + '_eco_offset'
        if var in self._data:
            return round(int(self._data[var]) / 18, 1)

    def get_last_update(self):
        return self.next_sp_from_dt

    async def call_state_update(self):
        async_dispatcher_send(self._hass, SIGNAL_UPONOR_STATE_UPDATE)

    # -------------------------------------------------------------------------
    # Polling & reload
    # -------------------------------------------------------------------------

    async def async_update(self, _=None):
        if self._update_lock.locked():
            _LOGGER.debug("Skipping Uponor update because a previous update is still running")
            return

        async with self._update_lock:
            self.next_sp_from_dt = dt_util.now()
            try:
                data = await self._client.get_data()
            except Exception as ex:  # pylint: disable=broad-except
                self._handle_unreachable(ex)
                return

            await self._async_handle_answer(data)

    async def async_first_update(self):
        """The first poll of a setup that has nothing cached to start from.

        Without an answer there is nothing to build entities from, so this
        raises ConfigEntryNotReady and Home Assistant retries the setup with a
        backoff. Setup used to carry on with no thermostats instead, and only
        came right because the integration reloaded itself every two minutes
        while the gateway was down - a reload that has since been removed.
        """
        async with self._update_lock:
            self.next_sp_from_dt = dt_util.now()
            try:
                data = await self._client.get_data()
            except Exception as ex:  # pylint: disable=broad-except
                raise ConfigEntryNotReady(
                    f"Uponor gateway {self._host} is not responding: {ex}"
                ) from ex

            await self._async_handle_answer(data)

    async def _async_handle_answer(self, data):
        """A poll got an answer: take it in, and close any outage it ends."""
        now = dt_util.now()
        self._data = data
        if self._unavailable_since is not None:
            # Info for an outage that was announced, debug for a failed poll
            # that never made anything unavailable.
            (_LOGGER.info if self._outage_logged else _LOGGER.debug)(
                "Uponor gateway %s is responding again after %s",
                self._host, _format_duration(now - self._unavailable_since),
            )
        if self._gateway_issue_raised:
            self._gateway_issue_raised = False
            ir.async_delete_issue(self._hass, DOMAIN, self._gateway_issue_id())
        self._last_successful_update = now
        self._unavailable_since = None
        self._outage_logged = False
        self._track_controller_links(now)
        self._track_thermostat_contact(now)
        self._update_temperature_holds()

        # Everything below works on a response that has already arrived.
        # It is kept out of the failure path on purpose: an error here used
        # to be logged as "unable to update" and counted towards
        # unavailability - indistinguishable in the log from a gateway
        # dropping off the network - while the entities never received the
        # fresh data.
        try:
            await self._async_process_update()
        except Exception:  # pylint: disable=broad-except
            _LOGGER.exception(
                "Error processing data from Uponor gateway %s", self._host
            )

        self._hass.async_create_task(self.call_state_update())

    async def _async_process_update(self):
        """Bookkeeping that follows a successful poll."""
        await self._async_persist_discovery_metadata()

        # Runs here rather than at setup because model detection is
        # only authoritative with live data; on a cache-based startup
        # it would treat dial thermostats as unsupported.
        if not self._stale_override_switches_cleaned:
            self._stale_override_switches_cleaned = True
            _remove_unsupported_local_override_entities(
                self._hass, self._config_entry, self._unique_id,
                self, self.get_active_thermostats(),
            )

        # device_info was evaluated during platform setup, which on a
        # cached startup happens before any live data exists. Now that
        # it does, reconcile the registry with it.
        await self.async_load_device_info()
        if not self._device_metadata_refreshed:
            self._device_metadata_refreshed = True
            _refresh_device_metadata(
                self._hass, self._config_entry, self._unique_id,
                self, self.get_active_thermostats(),
            )

        # The MAC may not have been resolvable at setup. Retry here so
        # the session converges on the real identifier rather than
        # running on the host fallback until the next restart.
        if self._gateway_id is None:
            await self._async_retry_gateway_id()

    def _handle_unreachable(self, ex):
        """A poll got no usable answer from the gateway.

        Logged at warning level once, when the entities go unavailable, and
        once at info level when it ends (in _async_handle_answer). A failed
        poll that the next one makes up for - one every few hours on a
        healthy system - makes nothing unavailable and is only debug.

        Polling simply carries on. This used to reload the whole entry once
        the gateway had been silent for UNAVAILABLE_THRESHOLD, which could
        not help: the JNAP client holds nothing but the address and Home
        Assistant's shared HTTP session, so a reload rebuilt the same client
        and polled the same address, and a gateway that moves to a new address
        is followed by DHCP discovery instead. The reload also threw away the
        state that limited it to once per cooldown, so a long outage reloaded
        the entry every two minutes - rewriting every entity, logging it all
        again, restarting the outage clock and withdrawing open repairs.
        """
        now = dt_util.now()
        if self._unavailable_since is None:
            self._unavailable_since = now

        if self.is_available():
            _LOGGER.debug("Uponor gateway %s did not answer a poll: %s", self._host, ex)
        elif not self._outage_logged:
            self._outage_logged = True
            _LOGGER.warning("Uponor gateway %s is not responding: %s", self._host, ex)
        else:
            _LOGGER.debug("Uponor gateway %s is still not responding: %s", self._host, ex)

        # Entities are push-updated, so without this nothing re-reads
        # `available` during an outage: they kept their last state, and the
        # gateway status sensor never got to show Offline.
        self._hass.async_create_task(self.call_state_update())

        if not self._gateway_issue_raised and now - self._unavailable_since >= REPAIR_DELAY:
            self._gateway_issue_raised = True
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                self._gateway_issue_id(),
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_GATEWAY_UNREACHABLE,
                translation_placeholders={
                    "name": self.get_integration_name(),
                    "host": self._host,
                    "minutes": _repair_delay_minutes(),
                },
            )

    def _gateway_issue_id(self):
        return f"{ISSUE_GATEWAY_UNREACHABLE}_{self._config_entry.entry_id}"

    def _known_controllers(self):
        """Controllers seen live this session or cached from an earlier one."""
        cached = self._storage_metadata.get("controllers", [])
        return list(dict.fromkeys(
            self.get_active_controllers() + (cached if isinstance(cached, list) else [])
        ))

    def _track_controller_links(self, now):
        """Log once when the gateway loses a controller, and once when it is back.

        These are the events behind issue #40. The gateway itself keeps
        answering throughout, so they never showed up as a failed poll; with
        both sides logged, a gap in polling just before a "lost" line points
        at the R-208 restarting, while a gateway that stays reachable points at
        the link between the R-208 and the controller.
        """
        if self.is_main_controller_lost():
            # Sub-controller flags are relayed through the main controller,
            # so they mean nothing while it is out of reach: keep their state.
            lost = {
                link for link in self._links_lost_since if link != MAIN_CONTROLLER_LINK
            } | {MAIN_CONTROLLER_LINK}
        else:
            lost = {
                f"controller {controller}"
                for controller in self._known_controllers()
                if self._data.get(controller.replace('C', 'sys_controller_') + '_lost') == "1"
            }

        for link in sorted(lost - self._links_lost_since.keys()):
            self._links_lost_since[link] = now
            _LOGGER.warning(
                "Uponor gateway %s reports it has lost contact with the %s; "
                "the affected thermostats are unavailable until it recovers",
                self._host, link,
            )
        for link in sorted(self._links_lost_since.keys() - lost):
            since = self._links_lost_since.pop(link)
            _LOGGER.info(
                "Uponor gateway %s is in contact with the %s again after %s",
                self._host, link, _format_duration(now - since),
            )
            if link in self._link_issues_raised:
                self._link_issues_raised.discard(link)
                ir.async_delete_issue(self._hass, DOMAIN, self._link_issue_id(link))

        # Only a loss that lasts: the reports behind #40 cleared by themselves
        # within a few minutes. Measured from when the loss was first seen, so
        # a gateway outage in between does not restart the clock.
        for link, since in sorted(self._links_lost_since.items()):
            if link not in self._link_issues_raised and now - since >= REPAIR_DELAY:
                self._link_issues_raised.add(link)
                self._create_link_issue(link)

    def _link_controller(self, link):
        """The controller behind a lost link, or None for the main controller link."""
        if link == MAIN_CONTROLLER_LINK:
            return None
        return link.removeprefix("controller ")

    def _link_issue_id(self, link):
        controller = self._link_controller(link)
        if controller is None:
            return f"{ISSUE_MAIN_CONTROLLER_LOST}_{self._config_entry.entry_id}"
        return f"{ISSUE_CONTROLLER_LOST}_{self._config_entry.entry_id}_{controller}"

    def _create_link_issue(self, link):
        controller = self._link_controller(link)
        placeholders = {
            "name": self.get_integration_name(),
            "minutes": _repair_delay_minutes(),
        }
        if controller is None:
            # Every controller is reached through the main one, so nothing at
            # all can be read or changed.
            severity = ir.IssueSeverity.ERROR
            translation_key = ISSUE_MAIN_CONTROLLER_LOST
        else:
            severity = ir.IssueSeverity.WARNING
            translation_key = ISSUE_CONTROLLER_LOST
            placeholders["controller_name"] = self.get_controller_name(controller)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._link_issue_id(link),
            is_fixable=False,
            severity=severity,
            translation_key=translation_key,
            translation_placeholders=placeholders,
        )

    def _known_thermostats(self):
        """Thermostats seen live this session or cached from an earlier one."""
        cached = self._storage_metadata.get("thermostats", [])
        return list(dict.fromkeys(
            self.get_active_thermostats() + (cached if isinstance(cached, list) else [])
        ))

    def _track_thermostat_contact(self, now):
        """Log and raise a repair once when a thermostat stops reporting, clear both when it is back.

        The status sensor already said `rf_sensor_error` before this existed,
        and a room went four days on a frozen reading without anyone seeing it:
        a diagnostic sensor on a device page is not a notification.
        """
        lost = set()
        for thermostat in self._known_thermostats():
            if self.is_controller_lost(thermostat.split('_')[0]):
                # Relayed through a controller the gateway cannot reach, so
                # its flags are placeholders: keep whatever state it had.
                if thermostat in self._thermostats_lost_since:
                    lost.add(thermostat)
            elif self.is_thermostat_contact_lost(thermostat):
                lost.add(thermostat)

        for thermostat in sorted(lost - self._thermostats_lost_since.keys()):
            self._thermostats_lost_since[thermostat] = now
            _LOGGER.warning(
                "Uponor controller %s has lost contact with the thermostat in %s (%s); "
                "its readings are unavailable until it reports again",
                thermostat.split('_')[0], self.get_room_name(thermostat), thermostat,
            )
            self._create_contact_lost_issue(thermostat)
        for thermostat in sorted(self._thermostats_lost_since.keys() - lost):
            since = self._thermostats_lost_since.pop(thermostat)
            _LOGGER.info(
                "The thermostat in %s (%s) is reporting again after %s",
                self.get_room_name(thermostat), thermostat, _format_duration(now - since),
            )
            ir.async_delete_issue(self._hass, DOMAIN, self._contact_issue_id(thermostat))

    def _contact_issue_id(self, thermostat):
        return f"{ISSUE_THERMOSTAT_CONTACT_LOST}_{self._config_entry.entry_id}_{thermostat}"

    def _create_contact_lost_issue(self, thermostat):
        # Not persistent: Home Assistant does not unload entries on shutdown,
        # so a persistent issue could outlive the fault with nothing left to
        # clear it. A fault that is still there is raised again by the first
        # poll after the restart.
        series = self.get_product_series(thermostat.split('_')[0])
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            self._contact_issue_id(thermostat),
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=THERMOSTAT_CONTACT_LOST_ISSUE_KEYS.get(
                series, ISSUE_THERMOSTAT_CONTACT_LOST
            ),
            translation_placeholders={"room_name": self.get_room_name(thermostat)},
        )

    def clear_issues(self):
        """Withdraw every repair this gateway has raised, e.g. when the entry unloads."""
        for thermostat in self._thermostats_lost_since:
            ir.async_delete_issue(self._hass, DOMAIN, self._contact_issue_id(thermostat))
        for link in self._link_issues_raised:
            ir.async_delete_issue(self._hass, DOMAIN, self._link_issue_id(link))
        self._link_issues_raised.clear()
        if self._gateway_issue_raised:
            self._gateway_issue_raised = False
            ir.async_delete_issue(self._hass, DOMAIN, self._gateway_issue_id())

    async def async_set_variable(self, var_name, var_value):
        _LOGGER.debug("Called set variable: name: %s, value: %s", var_name, var_value)
        await self._client.send_data({var_name: var_value})
        self._data[var_name] = var_value
        self._hass.async_create_task(self.call_state_update())

    async def async_set_target_temperature(self, thermostat, temp):
        if self.is_setback_active(thermostat):
            await self.async_set_setback_target(thermostat, temp)
            return

        await self.async_set_setpoint(thermostat, temp)

    async def async_set_setback_target(self, thermostat, temp):
        current_target = self.get_setpoint(thermostat)
        if current_target is None:
            await self.async_set_setpoint(thermostat, temp)
            return

        active_eco_setback = self._get_active_eco_setback(thermostat)
        comfort_target = current_target + active_eco_setback / 18
        mode = -1 if self.is_cool_enabled() else 1
        offset = round((comfort_target - temp) * 18 / mode)

        if offset < 0:
            _LOGGER.warning(
                "Requested setback target %.1f for %s would require a negative eco offset; using 0 instead",
                temp,
                thermostat,
            )
            offset = 0

        var = thermostat + '_eco_offset'
        await self._client.send_data({var: offset})
        self._data[var] = offset
        self._hass.async_create_task(self.call_state_update())

    async def async_set_setpoint(self, thermostat, temp):
        var = thermostat + '_setpoint'
        setpoint = int(temp * 18 + self.get_active_setback(thermostat, temp) + 320)
        await self._client.send_data({var: setpoint})
        self._data[var] = setpoint
        self._hass.async_create_task(self.call_state_update())
