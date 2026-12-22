from datetime import timedelta

CONF_UNIQUE_ID = "unique_id"

DOMAIN = "uponorx265"

SIGNAL_UPONOR_STATE_UPDATE = "uponor_state_update"
SCAN_INTERVAL = timedelta(seconds=30)
UNAVAILABLE_THRESHOLD = timedelta(minutes=2)
# How long a connection fault has to last before it is raised as a repair.
# Entities react at UNAVAILABLE_THRESHOLD; a repair asks someone to go and
# look, so it waits out what fixes itself: an R-208 restart (in a test it was
# answering again within 90 s of its cable being plugged back in) and the
# isolated failed polls seen every few hours.
REPAIR_DELAY = timedelta(minutes=10)

STORAGE_KEY = "uponorx265_data"
STORAGE_VERSION = 1

DEVICE_MANUFACTURER = "Uponor"

STATUS_OK                       = 'ok'
STATUS_ERROR_BATTERY            = 'battery_error'
STATUS_ERROR_VALVE              = 'valve_error'
STATUS_ERROR_GENERAL            = 'general_error'
STATUS_ERROR_AIR_SENSOR         = 'air_sensor_error'
STATUS_ERROR_EXT_SENSOR         = 'ext_sensor_error'
STATUS_ERROR_RH_SENSOR          = 'rh_sensor_error'
STATUS_ERROR_RF_SENSOR          = 'rf_sensor_error'   # shown as "No contact with thermostat"
STATUS_WARNING_RF_LOW_SIGNAL    = 'rf_low_signal'
STATUS_ERROR_TAMPER             = 'tamper_error'
STATUS_ERROR_TOO_HIGH_TEMP      = 'api_error'
STATUS_ERROR_COMFAILOUT         = 'comfail_out'
STATUS_ERROR_CONTROLER          = 'comfail_controller'
STATUS_ONLINE                   = 'online'
STATUS_OFFLINE                  = 'offline'
STATUS_ERROR_MAINCONTROLER_FAIL = 'comfail_main_controller'
PRESET_MANUAL = 'ha_controlled'

# Product series. Smatrix Wave Pulse is wireless and built on the X-265
# controller; Smatrix Base Pulse is a wired bus on the X-245. The two run
# parallel thermostat ranges (T-146<->T-166, T-148<->T-168, T-149<->T-169)
# that report identical values for everything except the hardware type, so
# the series has to be resolved before a thermostat can be identified.
SERIES_WAVE = "wave"
SERIES_BASE = "base"

# Repair raised while a controller reports it has lost contact with a
# thermostat. The advice differs by how the thermostat is connected, so there
# is one translation per series; a system whose series cannot be resolved
# gets wording that fits either.
ISSUE_THERMOSTAT_CONTACT_LOST = "thermostat_contact_lost"
THERMOSTAT_CONTACT_LOST_ISSUE_KEYS = {
    SERIES_WAVE: "thermostat_contact_lost_wireless",
    SERIES_BASE: "thermostat_contact_lost_wired",
}

# Repairs raised once a fault between Home Assistant and the controllers has
# lasted REPAIR_DELAY: no answer from the R-208 at all, the R-208 answering
# without the controller it is attached to, or a sub-controller dropping off.
ISSUE_GATEWAY_UNREACHABLE = "gateway_unreachable"
ISSUE_MAIN_CONTROLLER_LOST = "main_controller_lost"
ISSUE_CONTROLLER_LOST = "controller_lost"

# The controller firmware image name (cust_SW_version_update, e.g.
# "X265_121.hex") states the controller model outright. This is a read, not
# an inference, so it is tried first.
CONTROLLER_FIRMWARE_SERIES = {
    "X265": SERIES_WAVE,
    "X245": SERIES_BASE,
}

# Fallback: the controller's own hardware type register. Agrees with the
# firmware image name on every system observed.
CONTROLLER_HARDWARE_SERIES = {
    "1": SERIES_WAVE,
    "0": SERIES_BASE,
}

SERIES_CONTROLLER_MODELS = {
    SERIES_WAVE: "X-265",
    SERIES_BASE: "X-245",
}

# (series, C?_T?_hw_type) -> thermostat model.
#
# The table Uponor's own app uses (Smatrix Pulse 2 for Android, 1.0.5). Codes
# that are absent - 5 has no name in the app either - resolve to None rather
# than to a guess: an unknown model is better than a wrong one (issue #36).
# Field-confirmed so far: Wave 7, Base 0, 3, 7 and 8.
#
# The recessed T-144 and the surface-mounted T-145 report the same values, so
# they share a label.
#
# Deliberately NOT keyed on humidity or floor-temperature readings. Those
# report what a unit is currently sensing, not what it is capable of - a
# T-146 with no RH sensor and a T-169 sitting at 0% RH are indistinguishable
# that way.
BASE_DIAL_MODEL = "T-144/T-145"
THERMOSTAT_MODELS = {
    (SERIES_BASE, "0"): BASE_DIAL_MODEL,
    (SERIES_BASE, "1"): "T-143",
    (SERIES_BASE, "2"): "T-141",
    (SERIES_BASE, "3"): "T-146",
    (SERIES_BASE, "4"): "T-147",
    (SERIES_BASE, "6"): "T-148",
    (SERIES_BASE, "7"): "T-149",
    (SERIES_BASE, "8"): "T-247",
    (SERIES_WAVE, "0"): "T-165",
    (SERIES_WAVE, "1"): "T-163",
    (SERIES_WAVE, "2"): "T-161",
    (SERIES_WAVE, "3"): "T-166",
    (SERIES_WAVE, "4"): "T-167",
    (SERIES_WAVE, "6"): "T-168",
    (SERIES_WAVE, "7"): "T-169",
    (SERIES_WAVE, "8"): "T-267",
}
# The other way round, for a model cached by 1.1.12 or earlier.
THERMOSTAT_MODEL_SERIES = {model: series for (series, _), model in THERMOSTAT_MODELS.items()}

CONF_CREATE_CONTROLLERS = "create_controllers"
CONF_SENSOR_TEMP = "sensor_temperature"
CONF_BINARY_SENSOR_VALVE = "binary_sensor_valve"
CONF_SWITCH_SENSOR_AVG = "switch_sensor_avg"
CONF_CONTROLLER_IO = "controller_io"
CONF_INSTALLER_SETTINGS = "installer_settings"

# Which of the two Base dials a thermostat is, as chosen in the options:
# {thermostat serial number: option}. Changes the model shown, nothing else.
CONF_DIAL_MODELS = "dial_models"
DIAL_MODEL_UNSPECIFIED = "unspecified"
DIAL_MODELS = {"t144": "T-144", "t145": "T-145"}

# The documented default for every optional feature, matching the defaults the
# config flow offers. Config entries created before the 1.1.5 refactor carry
# none of these keys, so setup fills them in - see async_setup_entry.
FLAG_DEFAULTS = {
    CONF_SENSOR_TEMP: True,
    CONF_CREATE_CONTROLLERS: True,
    CONF_BINARY_SENSOR_VALVE: False,
    CONF_SWITCH_SENSOR_AVG: False,
    CONF_CONTROLLER_IO: False,
    CONF_INSTALLER_SETTINGS: False,
}

TOO_HIGH_TEMP_LIMIT = 4508
DEFAULT_TEMP = 20

# Consecutive polls with placeholder room/average temperature (32767) to
# tolerate before reporting no reading / api_error. A single bad poll is
# common while the gateway and controller stay healthy (issue #44); a real
# sensor fault still surfaces after this window.
INVALID_TEMP_HOLD_POLLS = 2

# Floor temperature limits, in Celsius: (lowest, highest) each may be set to.
# These are Uponor's own ranges - thermostat settings menus 05 (high) and 06
# (low), identical in the Smatrix Wave Pulse and Base Pulse manuals - not
# something the gateway reports.
# The manual adds that neither limit may cross the other.
FLOOR_MIN_LIMIT_RANGE = (10, 30)
FLOOR_MAX_LIMIT_RANGE = (20, 35)
FLOOR_LIMIT_STEP = 0.5
