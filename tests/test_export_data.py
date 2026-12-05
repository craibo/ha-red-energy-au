"""red_energy.export_data writes a real file (run against a real Home Assistant)."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import stat
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.components import persistent_notification
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.util import dt as dt_util

from custom_components.red_energy import export
from custom_components.red_energy.api import RedEnergyAPI
from custom_components.red_energy.const import DOMAIN

from tests.real_hass import ACCOUNT, CONSUMER, PERSONAL_VALUES, add_entry, raw_property

pytestmark = pytest.mark.asyncio

YESTERDAY = dt_util.now().date() - timedelta(days=1)


def _exports(hass) -> list[Path]:
    folder = Path(hass.config.path("red_energy_exports"))
    return sorted(folder.iterdir()) if folder.is_dir() else []


async def _export(hass, context=None, **data) -> None:
    await hass.services.async_call(DOMAIN, "export_data", data, blocking=True, context=context)


async def test_json_export_covers_the_last_days(real_hass, red_energy):
    await add_entry(real_hass)

    await _export(real_hass, format="json", days=7)

    [path] = _exports(real_hass)
    assert path.suffix == ".json"
    [service] = json.loads(path.read_text())["accounts"][0]["services"]
    assert service["service"] == "electricity"
    assert service["consumer_number"] == CONSUMER
    assert [day["date"] for day in service["daily_data"]] == [
        (YESTERDAY - timedelta(days=n)).isoformat() for n in range(6, -1, -1)
    ]
    assert service["daily_data"][0]["import_usage"] == 1.5


async def test_long_export_is_fetched_in_chunks_without_duplicates(real_hass, red_energy):
    await add_entry(real_hass)
    red_energy.usage_requests.clear()

    await _export(real_hass, days=365)

    assert all((last - first).days < 90 for _, first, last in red_energy.usage_requests)
    [path] = _exports(real_hass)
    dates = [d["date"] for d in json.loads(path.read_text())["accounts"][0]["services"][0]["daily_data"]]
    assert dates == [(YESTERDAY - timedelta(days=n)).isoformat() for n in range(364, -1, -1)]


async def test_csv_export(real_hass, red_energy):
    await add_entry(real_hass)

    await _export(real_hass, format="csv", days=3)

    [path] = _exports(real_hass)
    assert path.suffix == ".csv"
    rows = list(csv.DictReader(io.StringIO(path.read_text())))
    assert [row["date"] for row in rows] == [
        (YESTERDAY - timedelta(days=n)).isoformat() for n in (2, 1, 0)
    ]
    assert rows[0]["consumer_number"] == CONSUMER
    assert rows[0]["import_usage"] == "1.5"


@pytest.mark.parametrize("export_format", ["json", "csv"])
async def test_export_holds_no_personal_data(real_hass, red_energy, export_format):
    await add_entry(real_hass)

    await _export(real_hass, format=export_format, days=5)

    [path] = _exports(real_hass)
    text = path.read_text()
    for value in PERSONAL_VALUES:
        assert value not in text
    assert ACCOUNT not in path.name and CONSUMER not in path.name


async def test_address_derived_property_id_is_not_exported(real_hass, red_energy):
    prop = raw_property()
    del prop["accountNumber"]
    prop["address"] = {"street": "1 Example Street", "city": "Testville", "postcode": "2000"}
    red_energy.properties = [prop]
    synthetic = "property_1_Example_Street_Testville_2000"
    await add_entry(real_hass, data={
        "username": "test@example.com", "password": red_energy.password,
        "selected_accounts": [synthetic], "services": ["electricity"],
    })

    await _export(real_hass, days=2)

    [path] = _exports(real_hass)
    assert "Example" not in path.read_text()


async def test_file_and_folder_are_owner_only_and_not_public(real_hass, red_energy):
    await add_entry(real_hass)
    old_umask = os.umask(0)
    try:
        await _export(real_hass)
        await _export(real_hass)
    finally:
        os.umask(old_umask)

    first, second = _exports(real_hass)
    assert first != second, "an export never replaces an earlier one"
    assert stat.S_IMODE(first.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(first.stat().st_mode) == 0o600
    assert first.parent == Path(real_hass.config.path("red_energy_exports"))
    assert "www" not in first.relative_to(real_hass.config.config_dir).parts


async def test_symlinked_export_folder_is_refused(real_hass, red_energy):
    await add_entry(real_hass)
    public = Path(real_hass.config.path("www"))
    public.mkdir()
    Path(real_hass.config.path("red_energy_exports")).symlink_to(public)

    with pytest.raises(HomeAssistantError):
        await _export(real_hass)

    assert list(public.iterdir()) == []


async def test_existing_file_or_symlink_is_not_written_through(tmp_path):
    folder = tmp_path / "red_energy_exports"
    folder.mkdir()
    target = tmp_path / "target"
    target.write_text("keep")
    (folder / "taken.json").symlink_to(target)
    (folder / "present.json").write_text("keep")

    for name in ("taken.json", "present.json"):
        with pytest.raises(OSError):
            export.write_export_file(str(folder), name, "new")

    assert target.read_text() == "keep"
    assert (folder / "present.json").read_text() == "keep"


@pytest.mark.parametrize("text", ["=1+1", "+1", "-1", "@cmd", "\tx", "\rx", "\nx"])
async def test_csv_formula_cells_are_neutralised(text):
    assert export.csv_safe(text) == "'" + text


@pytest.mark.parametrize("text", [
    " =1+1", "   +1", "\u00a0=1+1", "\u3000@cmd", " \u00a0 -1", "\ufeff=1+1", "\u200b=1+1",
    "\uff1d1+1", "\uff0b1", "\uff0d1", "\uff20cmd", " \uff1d1", "|cmd", " |cmd", "\uff5ccmd",
], ids=ascii)
async def test_disguised_csv_formula_cells_are_neutralised(text):
    assert export.csv_safe(text) == "'" + text


async def test_negative_numbers_stay_numeric_in_the_file(real_hass, red_energy):
    normal_day = red_energy.day

    def solar_day(when):
        raw = normal_day(when)
        raw["halfHours"][0]["generationKwh"] = 4.0
        return raw

    red_energy.day = solar_day
    await add_entry(real_hass)

    await _export(real_hass, format="csv", days=1)

    [path] = _exports(real_hass)
    [row] = csv.DictReader(io.StringIO(path.read_text()))
    assert row["usage"] == "-2.5"


async def test_csv_numbers_and_plain_text_are_untouched():
    assert export.csv_safe(-1.5) == -1.5
    assert export.csv_safe("kWh") == "kWh"
    assert export.csv_safe(" kWh") == " kWh"
    assert export.csv_safe("a|b=c") == "a|b=c"
    assert export.csv_safe("") == ""
    assert export.csv_safe(None) is None


async def test_formula_in_api_string_is_neutralised_in_the_file(real_hass, red_energy):
    red_energy.properties = [raw_property(consumer="=HYPERLINK(1)")]
    await add_entry(real_hass)

    await _export(real_hass, format="csv", days=1)

    [path] = _exports(real_hass)
    [row] = csv.DictReader(io.StringIO(path.read_text()))
    assert row["consumer_number"] == "'=HYPERLINK(1)"


async def test_notification_gives_the_path(real_hass, red_energy):
    await add_entry(real_hass)

    await _export(real_hass)

    [path] = _exports(real_hass)
    notifications = persistent_notification._async_get_or_create_notifications(real_hass)
    assert str(path) in notifications["red_energy_export"]["message"]


async def test_export_fails_loudly_when_usage_cannot_be_fetched(real_hass, red_energy, monkeypatch):
    await add_entry(real_hass)
    coordinator = next(iter(real_hass.data[DOMAIN].values()))["coordinator"]

    async def unreachable(*args):
        raise TimeoutError

    monkeypatch.setattr(coordinator.api, "get_usage_data", unreachable)

    with pytest.raises(HomeAssistantError):
        await _export(real_hass)

    assert _exports(real_hass) == []


async def test_non_admin_users_are_refused(real_hass, red_energy):
    await add_entry(real_hass)
    await real_hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
    user = await real_hass.auth.async_create_user("Guest", group_ids=[GROUP_ID_USER])

    with pytest.raises(Unauthorized):
        await _export(real_hass, context=Context(user_id=user.id))

    assert _exports(real_hass) == []


async def test_gas_export_holds_the_latest_billed_period(real_hass, red_energy, monkeypatch):
    bill = {
        "fromDate": (YESTERDAY - timedelta(days=40)).isoformat(),
        "toDate": (YESTERDAY - timedelta(days=10)).isoformat(),
        "consumptionMj": 900.0,
        "totalChargesDollar": 55.0,
    }

    async def billed(api, *args):
        return [bill]

    async def bills(api):
        return []

    monkeypatch.setattr(RedEnergyAPI, "get_billed_usage", billed)
    monkeypatch.setattr(RedEnergyAPI, "get_bills", bills)
    red_energy.properties = [raw_property(utility="G")]
    await add_entry(real_hass)

    await _export(real_hass, days=30)

    [path] = _exports(real_hass)
    [service] = json.loads(path.read_text())["accounts"][0]["services"]
    assert service["daily_data"] == []
    assert service["billed_periods"][0]["consumption_mj"] == 900.0


async def test_second_export_is_refused_while_one_is_running(real_hass, red_energy, monkeypatch):
    await add_entry(real_hass)
    coordinator = next(iter(real_hass.data[DOMAIN].values()))["coordinator"]
    fetch = coordinator.api.get_usage_data
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(*args):
        started.set()
        await release.wait()
        return await fetch(*args)

    monkeypatch.setattr(coordinator.api, "get_usage_data", slow)
    first = asyncio.create_task(_export(real_hass, days=2))
    await started.wait()

    with pytest.raises(ServiceValidationError, match="already running"):
        await asyncio.wait_for(_export(real_hass, days=2), 5)

    release.set()
    await first
    assert len(_exports(real_hass)) == 1


async def test_export_works_again_after_a_failed_one(real_hass, red_energy, monkeypatch):
    await add_entry(real_hass)
    coordinator = next(iter(real_hass.data[DOMAIN].values()))["coordinator"]
    fetch = coordinator.api.get_usage_data
    monkeypatch.setattr(coordinator.api, "get_usage_data", AsyncMock(side_effect=TimeoutError))
    with pytest.raises(HomeAssistantError):
        await _export(real_hass)
    monkeypatch.setattr(coordinator.api, "get_usage_data", fetch)

    await _export(real_hass)

    assert len(_exports(real_hass)) == 1
