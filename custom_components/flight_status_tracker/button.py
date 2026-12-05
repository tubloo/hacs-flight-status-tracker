"""Button entities for Flight Status Tracker."""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from .const import DOMAIN, EVENT_UPDATED, SIGNAL_PREVIEW_UPDATED
from .const import SERVICE_CLEAR_MANUAL_FLIGHTS, SERVICE_REMOVE_MANUAL_FLIGHT
from .const import SERVICE_CLEAR_PREVIEW, SERVICE_CONFIRM_ADD, SERVICE_PREVIEW_FLIGHT, SERVICE_REFRESH_NOW, SERVICE_PRUNE_LANDED
from .preview_store import async_get_preview, async_set_preview
from .manual_store import async_add_manual_flight_record
from .ui_inputs_store import (
    KEY_AIRLINE,
    KEY_DATE,
    KEY_DEP_AIRPORT,
    KEY_FLIGHT_NUMBER,
    KEY_NOTES,
    KEY_TRAVELLERS,
    async_load_inputs,
)
from .directory import async_refresh_builtin_airlines_cache_force, async_refresh_builtin_airports_cache_force
from .selected import get_upcoming_flights

SELECT_ENTITY_ID = "select.flight_status_tracker_remove_flight"
UPCOMING_SENSOR = "sensor.flight_status_tracker_upcoming_flights"

_LOGGER = logging.getLogger(__name__)


async def _notify(_hass: HomeAssistant, title: str, message: str) -> None:
    _LOGGER.info("%s: %s", title, message)


async def _set_preview_error(
    hass: HomeAssistant,
    preview: dict,
    message: str,
    *,
    error_code: str = "confirm_add_failed",
) -> None:
    updated = dict(preview)
    updated["ready"] = False
    updated["error_code"] = error_code
    updated["error"] = message
    updated["hint"] = None
    await async_set_preview(hass, updated)
    async_dispatcher_send(hass, SIGNAL_PREVIEW_UPDATED)


def _extract_flight_key(selected: str) -> str:
    # Accept either a raw flight_key (preferred) or a "flight_key | label" style
    # option from older dashboards.
    sel = (selected or "").strip()
    if not sel or sel in ("unknown", "unavailable", "No flights"):
        return ""
    if " | " in sel:
        return sel.split(" | ", 1)[0].strip()
    return sel


def _is_visible_in_upcoming(hass: HomeAssistant, flight_key: str) -> bool:
    flights = get_upcoming_flights(hass)
    return any(isinstance(f, dict) and f.get("flight_key") == flight_key for f in flights)


def _parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def _get_include_past_hours(hass: HomeAssistant) -> int:
    # Read current options from the first config entry
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return 24
    opts = dict(entries[0].options or {})
    try:
        return int(opts.get("include_past_hours", 24))
    except Exception:
        return 24


class FlightDashboardRemoveSelectedFlightButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Remove Selected Flight"
    _attr_unique_id = "flight_status_tracker_remove_selected_flight"
    _attr_icon = "mdi:airplane-remove"
    _attr_suggested_object_id = "flight_status_tracker_remove_selected_flight"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        st = self.hass.states.get(SELECT_ENTITY_ID)
        if not st or st.state == "No flights":
            return

        flight_key = _extract_flight_key(st.state)
        if not flight_key:
            return

        await self.hass.services.async_call(
            DOMAIN, SERVICE_REMOVE_MANUAL_FLIGHT, {"flight_key": flight_key}, blocking=True
        )


class FlightDashboardClearManualFlightsButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Clear Manual Flights"
    _attr_unique_id = "flight_status_tracker_clear_manual_flights"
    _attr_icon = "mdi:delete-sweep"
    _attr_suggested_object_id = "flight_status_tracker_clear_manual_flights"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, SERVICE_CLEAR_MANUAL_FLIGHTS, {}, blocking=True)


class FlightDashboardRefreshNowButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Refresh Now"
    _attr_unique_id = "flight_status_tracker_refresh_now"
    _attr_icon = "mdi:refresh"
    _attr_suggested_object_id = "flight_status_tracker_refresh_now"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, SERVICE_REFRESH_NOW, {}, blocking=True)


class FlightDashboardPruneLandedButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Remove Landed Flights"
    _attr_unique_id = "flight_status_tracker_remove_landed"
    _attr_icon = "mdi:airplane-off"
    _attr_suggested_object_id = "flight_status_tracker_remove_landed"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, SERVICE_PRUNE_LANDED, {}, blocking=True)


class FlightDashboardConfirmAddPreviewButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Confirm Add Preview"
    _attr_unique_id = "flight_status_tracker_confirm_add_preview"
    _attr_icon = "mdi:check-circle-outline"
    _attr_suggested_object_id = "flight_status_tracker_confirm_add_preview"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        preview = await async_get_preview(self.hass)

        if not preview:
            _LOGGER.info("Flight Status Tracker: No preview found. Run Preview Flight first.")
            return

        if not preview.get("ready"):
            return

        if preview.get("legs"):
            await self.hass.services.async_call(DOMAIN, SERVICE_CONFIRM_ADD, {}, blocking=True)
            return

        flight = preview.get("flight")
        if not isinstance(flight, dict):
            await _set_preview_error(self.hass, preview, "Preview data is invalid. Clear and retry.", error_code="invalid_preview")
            return

        # Ensure travellers always exists (empty allowed)
        if "travellers" not in flight or flight["travellers"] is None:
            flight["travellers"] = []

        try:
            flight_key = await async_add_manual_flight_record(self.hass, flight)
        except Exception as e:
            await _set_preview_error(self.hass, preview, str(e))
            return
        added = {"flight_key": flight_key, **flight}
        await async_set_preview(self.hass, None)

        # Trigger rebuild of upcoming flights sensor
        self.hass.bus.async_fire(EVENT_UPDATED)

        # Wait a bit for sensor rebuild
        visible = False
        for _ in range(10):  # ~2 seconds
            await asyncio.sleep(0.2)
            if flight_key and _is_visible_in_upcoming(self.hass, flight_key):
                visible = True
                break

        if visible:
            return

        # Not visible: check if filtered out by include_past_hours
        include_past_hours = _get_include_past_hours(self.hass)
        dep = _parse_iso(((added.get("dep") or {}).get("scheduled")))
        if dep:
            dep_utc = dt_util.as_utc(dep) if dep.tzinfo else dt_util.as_utc(dt_util.as_local(dep))
            now = dt_util.utcnow()
            hours_ago = (now - dep_utc).total_seconds() / 3600.0
            if hours_ago > include_past_hours:
                _LOGGER.info(
                    "Flight Status Tracker - Saved (filtered): departed ~%.1fh ago, include_past_hours=%s, flight_key=%s",
                    hours_ago,
                    include_past_hours,
                    flight_key,
                )
                return

        _LOGGER.info(
            "Flight Status Tracker - Saved but not visible yet: flight_key=%s",
            flight_key,
        )


class FlightDashboardClearAddPreviewButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Clear Add Preview"
    _attr_unique_id = "flight_status_tracker_clear_add_preview"
    _attr_icon = "mdi:close-circle-outline"
    _attr_suggested_object_id = "flight_status_tracker_clear_add_preview"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, SERVICE_CLEAR_PREVIEW, {}, blocking=True)


class FlightStatusTrackerPreviewFromInputsButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Preview Flight"
    _attr_unique_id = "flight_status_tracker_preview_from_inputs"
    _attr_icon = "mdi:magnify"
    _attr_suggested_object_id = "flight_status_tracker_preview_from_inputs"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        inputs = await async_load_inputs(self.hass)
        airline = str(inputs.get(KEY_AIRLINE) or "").strip().upper()
        flight_number = str(inputs.get(KEY_FLIGHT_NUMBER) or "").strip()
        dep_airport = str(inputs.get(KEY_DEP_AIRPORT) or "").strip().upper()
        date_str = str(inputs.get(KEY_DATE) or "").strip()
        travellers = str(inputs.get(KEY_TRAVELLERS) or "").strip()
        notes = str(inputs.get(KEY_NOTES) or "").strip()

        if not airline or not flight_number or not date_str:
            missing = []
            if not airline:
                missing.append("airline")
            if not flight_number:
                missing.append("flight number")
            if not date_str:
                missing.append("date")
            message = "Enter " + ", ".join(missing) + " before searching."
            await async_set_preview(
                self.hass,
                {
                    "ready": False,
                    "error_code": "missing_inputs",
                    "error": message,
                    "hint": None,
                    "warning": None,
                    "input": {
                        "airline": airline,
                        "flight_number": flight_number,
                        "dep_airport": dep_airport,
                        "date": date_str,
                        "travellers": [travellers] if travellers else [],
                        "notes": notes,
                    },
                },
            )
            async_dispatcher_send(self.hass, SIGNAL_PREVIEW_UPDATED)
            return

        data: dict[str, object] = {
            "airline": airline,
            "flight_number": flight_number,
            "date": date_str,
        }
        if dep_airport:
            data["dep_airport"] = dep_airport
        if travellers:
            data["travellers"] = travellers
        if notes:
            data["notes"] = notes

        await self.hass.services.async_call(DOMAIN, SERVICE_PREVIEW_FLIGHT, data, blocking=True)


class FlightStatusTrackerClearPreviewButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Clear Preview"
    _attr_unique_id = "flight_status_tracker_clear_preview"
    _attr_icon = "mdi:broom"
    _attr_suggested_object_id = "flight_status_tracker_clear_preview"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await self.hass.services.async_call(DOMAIN, SERVICE_CLEAR_PREVIEW, {}, blocking=True)


class FlightStatusTrackerRefreshDirectoryButton(ButtonEntity):
    _attr_name = "Flight Status Tracker Refresh Directory Data"
    _attr_unique_id = "flight_status_tracker_refresh_directory"
    _attr_icon = "mdi:database-refresh"
    _attr_suggested_object_id = "flight_status_tracker_refresh_directory"

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def async_press(self) -> None:
        await async_refresh_builtin_airports_cache_force(self.hass)
        await async_refresh_builtin_airlines_cache_force(self.hass)
        self.hass.bus.async_fire(EVENT_UPDATED)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities) -> None:
    async_add_entities(
        [
            FlightDashboardRemoveSelectedFlightButton(hass),
            FlightDashboardClearManualFlightsButton(hass),
            FlightDashboardRefreshNowButton(hass),
            FlightDashboardPruneLandedButton(hass),
            FlightDashboardConfirmAddPreviewButton(hass),
            FlightDashboardClearAddPreviewButton(hass),
            FlightStatusTrackerPreviewFromInputsButton(hass),
            FlightStatusTrackerClearPreviewButton(hass),
            FlightStatusTrackerRefreshDirectoryButton(hass),
        ]
    )
