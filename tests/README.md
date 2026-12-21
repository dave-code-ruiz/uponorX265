# Test environment

## Setup

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-test-env.ps1
```

Add `-Force` to rebuild `.venv` from scratch. `pytest-homeassistant` requires
Python 3.14.2 or later, so the default `-PythonVersion 3.14` is the one to use.

Running the script over an existing `.venv` that still has
`pytest-homeassistant-custom-component` in it is safe: the script uninstalls both
pytest plugins before installing the requirements, because the two must never
share a venv.

## Running

```powershell
.venv\Scripts\python.exe -m pytest
```

`pytest.ini` sets `testpaths = tests` and `asyncio_mode = auto`, so a bare
`pytest` runs the whole suite.

## Why running on Windows needs a shim

The Home Assistant pytest plugin imports `homeassistant.runner` while loading,
and `runner` imports the POSIX-only `fcntl` and `resource` modules at module
scope. On Windows that makes the plugin unimportable, so pytest dies during
plugin loading, before collecting a single test.

`tests/_win_stubs/` holds minimal stand-ins for those two modules. The setup
script puts that directory on the interpreter's path with a `.pth` file in the
venv's `site-packages` — a `.pth` rather than `conftest.py` because plugin entry
points load before any conftest is read, while `.pth` files run at interpreter
startup.

The stubs define only the handful of names `runner` actually touches, so any
other POSIX call reaching through them raises `AttributeError` rather than
quietly succeeding as a no-op. `.pth` entries are appended after the stdlib on
`sys.path`, so on Linux and macOS the real modules still win.

This is only about *importability*. Nothing in the suite runs Home Assistant's
CLI entrypoint, so neither the single-instance lock nor the file-descriptor
limit is ever exercised.

## Which HA version the suite runs against

The suite runs on `pytest-homeassistant`, Home Assistant's own test package. Each
of its releases pins the matching `homeassistant` release, and
`requirements_test.txt` leaves it unpinned, so a fresh `.venv` and the nightly
CI run always test the newest Home Assistant. To pick up a new HA release
locally, rerun the setup script.

It is installed with its `bluetooth` extra even though this integration has no
Bluetooth code. The plugin's autouse `mock_bluetooth_adapters` fixture patches
`habluetooth` for every test, and without the extra pip takes the newest
`habluetooth` that `homeassistant`'s loose requirement allows. `habluetooth` 10
made every test error at setup that way. The extra pins the version that HA
release ships with.

Until December 2026 the suite ran on the community package
`pytest-homeassistant-custom-component`. Its last release, 0.13.375, pins HA
2026.10.4, and its README now sends developers to `pytest-homeassistant`, so
"latest" had quietly stopped moving.

### The one thing to watch

The shims in [`helper.py`](../custom_components/uponorx265/helper.py) prefer the
HA 2026.8+ APIs (`async_get_device_by_identifier`, `async_get_devices`,
`via_device_id`, `config_entry_id`) and fall back to the older ones on earlier
cores. Nothing declares a minimum HA version, so those fallbacks are still live
for users on old cores — and the only thing covering the first three is
[`test_ha_compat_shims.py`](test_ha_compat_shims.py), which exercises them by
calling the deprecated APIs on purpose. The `config_entry_id` fallback needs no
old API to be callable, so
[`test_device_config_entry_ids.py`](test_device_config_entry_ids.py) covers it
on every core.

HA 2026.9 raises on exactly those APIs, so on a 2026.9+ core those three tests
skip themselves rather than fail. That is the honest outcome — the branches are
unreachable there, not broken — but it does mean **a run on latest alone leaves
the fallbacks uncovered**.

CI therefore runs a second job on HA 2026.8 from
[`requirements_test_ha2026_8.txt`](../requirements_test_ha2026_8.txt).
`pytest-homeassistant` has no release that old, so that job stays on
`pytest-homeassistant-custom-component==0.13.357`, with `habluetooth` capped
below 10 for the same `mock_bluetooth_adapters` reason as above. The two
plugins differ in two ways the suite has to absorb, and both are marked to go
with this job:

- `MockConfigEntry` lives in a different module, so test files import it from
  [`helpers.py`](helpers.py), which tries both.
- Only `pytest-homeassistant`'s `hass` fixture enables custom integrations by
  itself, so [`conftest.py`](conftest.py) keeps an autouse fixture requesting
  `enable_custom_integrations`.

If you touch the shims, run against both. The 2026.8 run needs its own venv:

```powershell
.venv\Scripts\python.exe -m pytest                                    # latest: 179 passed, 3 skipped
powershell -ExecutionPolicy Bypass -File scripts\setup-test-env.ps1 -Requirements requirements_test_ha2026_8.txt -Venv .venv-ha2026.8
.venv-ha2026.8\Scripts\python.exe -m pytest                           # HA 2026.8: 181 passed, 1 skipped
```

The fallbacks can be deleted outright — along with those tests, the 2026.8 CI
job, its requirements file and the two compat points above — once the
integration declares a minimum of HA 2026.8.

### Climate temperature names (HA 2026.11)

`UponorClimate` gives its unit and temperatures under both the `native_` names
HA 2026.11 introduced and the old ones earlier cores read; see the comment on
`_attr_native_temperature_unit` in
[`climate.py`](../custom_components/uponorx265/climate.py).
[`test_climate_native_temperature.py`](test_climate_native_temperature.py)
checks the values on every core, but its no-deprecation-warning check skips
itself on cores older than 2026.11, where there is nothing to warn about. It
runs, and passes, on the latest run; it skips on the 2026.8 run. The old names
can go once the integration requires HA 2026.11.

### Registry validation (HA 2026.12)

HA 2026.12's entity registry refuses an `area_id` or a newly added label that is
not in the area or label registry. Tests that put an area or label on an entity
have to create it first;
[`test_installer_mode_entity_cleanup.py`](test_installer_mode_entity_cleanup.py)
does. The integration's own restore path only ever copies values from a
registry entry that already exists, and catches the `ValueError` regardless.
