"""The configured polling interval applies when the integration is set up."""
from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.red_energy.const import DOMAIN, SCAN_INTERVAL_OPTIONS

from tests.real_hass import add_entry

pytestmark = pytest.mark.asyncio


def _coordinator(hass, entry):
    return hass.data[DOMAIN][entry.entry_id]["coordinator"]


@pytest.mark.parametrize("stored, seconds", [
    *SCAN_INTERVAL_OPTIONS.items(),
    (3600, 3600),       # stored as seconds
    ("5min", 1800),     # no longer offered
    (1, 1800),          # would hammer the API
    (None, 1800),
    (["1hour"], 1800),
    (True, 1800),
])
async def test_interval_applied_at_setup_and_after_reload(real_hass, red_energy, stored, seconds):
    entry = await add_entry(real_hass, options={"scan_interval": stored})
    assert _coordinator(real_hass, entry).update_interval == timedelta(seconds=seconds)

    assert await real_hass.config_entries.async_reload(entry.entry_id)
    await real_hass.async_block_till_done()

    assert _coordinator(real_hass, entry).update_interval == timedelta(seconds=seconds)


@pytest.mark.parametrize("options, key", [
    ({}, "30min"),
    ({"scan_interval": "5min"}, "30min"),
    ({"scan_interval": 3600}, "1hour"),
    ({"scan_interval": "2hour"}, "2hour"),
])
async def test_options_form_default_is_always_submittable(real_hass, red_energy, options, key):
    entry = await add_entry(real_hass, options=options)

    form = await real_hass.config_entries.options.async_init(entry.entry_id)

    # Defaults must pass the form's own validation.
    assert form["data_schema"]({})["scan_interval"] == key
