"""Persistent manual flights store (server-side).

Stores manual flights in HA .storage and notifies listeners on change.

This module is provider-agnostic: it stores whatever details are provided, but
at minimum needs airline_code, flight_number, dep_airport, arr_airport, and
scheduled times.

Manual records are stored in canonical schema form (dep/arr blocks).
"""
from __future__ import annotations

from asyncio import Lock
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, SIGNAL_MANUAL_FLIGHTS_UPDATED
from .status_resolver import _normalize_status_state
from .status_manager import async_clear_status_cache, async_seed_status_cache
from .travel_metrics import async_record_saved_flight

_STORE_KEY = f"{DOMAIN}.manual_flights"
_STORE_VERSION = 1


def _parse_dt(val: Any) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    if isinstance(val, str):
        dt = dt_util.parse_datetime(val)
        if dt is not None:
            return dt
        try:
            return datetime.fromisoformat(val.replace("Z", "+00:00"))
        except Exception:
            return None
    return None


def _as_iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo:
        return dt_util.as_utc(dt).isoformat()
    return dt_util.as_utc(dt_util.as_local(dt)).isoformat()


def _get_nested(raw: dict[str, Any], *path: str) -> Any:
    cur: Any = raw
    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _best_time(block: Any) -> Any:
    if not isinstance(block, dict):
        return None
    return block.get("scheduled") or block.get("estimated") or block.get("actual")


def _get_include_past_hours(hass: HomeAssistant) -> int:
    entries = hass.config_entries.async_entries(DOMAIN)
    if not entries:
        return 24
    opts = dict(entries[0].options or {})
    try:
        return int(opts.get("include_past_hours", 24))
    except Exception:
        return 24


def validate_manual_flight_window(hass: HomeAssistant, flight: dict[str, Any]) -> None:
    state = _normalize_status_state(flight.get("status_state"), None)
    if state in ("Arrived", "Cancelled", "Landed"):
        if state == "Arrived":
            raise ValueError("This flight has already arrived and cannot be added.")
        if state == "Landed":
            raise ValueError("This flight has already landed and cannot be added.")
        raise ValueError("This flight is cancelled and cannot be added.")

    dep_dt = _parse_dt(_best_time(flight.get("dep")))
    if dep_dt is None:
        return
    dep_utc = dt_util.as_utc(dep_dt) if dep_dt.tzinfo else dt_util.as_utc(dt_util.as_local(dep_dt))
    now = dt_util.utcnow()
    hours_ago = (now - dep_utc).total_seconds() / 3600.0
    include_past_hours = _get_include_past_hours(hass)
    if hours_ago > include_past_hours:
        raise ValueError(
            "This flight is in the past and cannot be added. "
            f"It departed about {hours_ago:.1f} hours ago and your include_past_hours setting is {include_past_hours}."
        )


def _mk_flight_key(airline_code: str, flight_number: str, dep_airport: str, dep_date: str) -> str:
    # dep_date is YYYY-MM-DD
    return f"{airline_code}-{flight_number}-{dep_airport}-{dep_date}"


def _normalize_travellers(travellers: Any) -> list[str]:
    if travellers is None:
        return []
    if isinstance(travellers, str):
        t = travellers.strip()
        return [t] if t else []
    if isinstance(travellers, list):
        out: list[str] = []
        for x in travellers:
            if x is None:
                continue
            s = str(x).strip()
            if s:
                out.append(s)
        return out
    return [str(travellers).strip()]


async def _store(hass: HomeAssistant) -> Store:
    return Store(hass, _STORE_VERSION, _STORE_KEY)


def _normalize_delay_status(val: Any) -> str | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    raw = s.lower().replace(" ", "_")
    if raw in ("on_time", "ontime"):
        return "On Time"
    if raw in ("delayed", "delay"):
        return "Delayed"
    if raw in ("cancelled", "canceled"):
        return "Cancelled"
    if raw in ("arrived", "landed"):
        return "Arrived"
    if raw in ("unknown", "n/a", "na"):
        return "Unknown"
    return " ".join(w.capitalize() for w in raw.split("_"))


async def async_list_manual_flights(hass: HomeAssistant) -> list[dict[str, Any]]:
    st = await _store(hass)
    data = await st.async_load() or {}
    flights = data.get("flights") or []
    if not isinstance(flights, list):
        return []

    # One-time migration: normalize stored status strings to Title Case.
    changed = False
    for f in flights:
        if not isinstance(f, dict):
            continue
        status_state = f.get("status_state")
        norm_state = _normalize_status_state(status_state, None)
        if status_state != norm_state:
            f["status_state"] = norm_state
            changed = True

        delay_status = f.get("delay_status")
        norm_delay = _normalize_delay_status(delay_status)
        if norm_delay and delay_status != norm_delay:
            f["delay_status"] = norm_delay
            changed = True

    if changed:
        await st.async_save({"flights": flights})
        async_dispatcher_send(hass, SIGNAL_MANUAL_FLIGHTS_UPDATED)

    return flights


async def async_save_manual_flights(hass: HomeAssistant, flights: list[dict[str, Any]]) -> None:
    st = await _store(hass)
    await st.async_save({"flights": flights})
    async_dispatcher_send(hass, SIGNAL_MANUAL_FLIGHTS_UPDATED)


async def async_add_manual_flight(
    hass: HomeAssistant,
    *,
    airline_code: str,
    flight_number: str,
    dep_airport: str,
    arr_airport: str,
    dep_scheduled: str,
    arr_scheduled: str | None = None,
    travellers: Any = None,
    notes: str | None = None,
    airline_name: str | None = None,
    airline_logo_url: str | None = None,
    aircraft_image_url: str | None = None,
    aircraft_type: str | None = None,
    dep_airport_name: str | None = None,
    dep_airport_city: str | None = None,
    dep_airport_tz: str | None = None,
    dep_airport_lat: Any = None,
    dep_airport_lon: Any = None,
    arr_airport_name: str | None = None,
    arr_airport_city: str | None = None,
    arr_airport_tz: str | None = None,
    arr_airport_lat: Any = None,
    arr_airport_lon: Any = None,
    record_details: dict[str, Any] | None = None,
) -> str:
    airline_code = str(airline_code).strip().upper()
    flight_number = str(flight_number).strip()
    dep_airport = str(dep_airport).strip().upper()
    arr_airport = str(arr_airport).strip().upper()

    dep_sched_val = dep_scheduled
    arr_sched_val = arr_scheduled

    dep_dt = _parse_dt(dep_sched_val)
    arr_dt = _parse_dt(arr_sched_val)

    dep_iso = _as_iso_utc(dep_dt)
    arr_iso = _as_iso_utc(arr_dt)

    if not dep_iso:
        raise ValueError("dep_scheduled is required and must be a valid datetime")

    dep_date = dep_iso[:10]  # YYYY-MM-DD
    flight_key = _mk_flight_key(airline_code, flight_number, dep_airport, dep_date)

    record = {
        "source": "manual",
        "flight_key": flight_key,
        "airline_code": airline_code,
        "flight_number": flight_number,
        "airline_name": airline_name,
        "airline_logo_url": airline_logo_url,
        "aircraft_image_url": aircraft_image_url,
        "aircraft_type": aircraft_type,
        "dep": {
            "airport": {
                "iata": dep_airport,
                "name": dep_airport_name,
                "city": dep_airport_city,
                "tz": dep_airport_tz,
                "lat": dep_airport_lat,
                "lon": dep_airport_lon,
            },
            "scheduled": dep_iso,
        },
        "arr": {
            "airport": {
                "iata": arr_airport,
                "name": arr_airport_name,
                "city": arr_airport_city,
                "tz": arr_airport_tz,
                "lat": arr_airport_lat,
                "lon": arr_airport_lon,
            },
            "scheduled": arr_iso,
        },
        "travellers": _normalize_travellers(travellers),
        "notes": notes,
        **(record_details or {}),
    }
    await _async_upsert_manual_records(hass, [record])
    return flight_key


async def _async_upsert_manual_records(hass: HomeAssistant, records: list[dict[str, Any]]) -> None:
    lock = hass.data.setdefault(DOMAIN, {}).setdefault("manual_add_lock", Lock())
    new_records = []
    async with lock:
        flights = list(await async_list_manual_flights(hass))
        indices = {flight.get("flight_key"): index for index, flight in enumerate(flights)}
        for record in records:
            key = record["flight_key"]
            if key in indices:
                index = indices[key]
                flights[index] = {**flights[index], **record}
            else:
                indices[key] = len(flights)
                flights.append(record)
                new_records.append(record)
        await async_save_manual_flights(hass, flights)
    for record in new_records:
        await async_record_saved_flight(hass, record)


async def async_add_manual_flight_record(hass: HomeAssistant, flight: dict[str, Any]) -> str:
    """Add a manual flight from a canonical flight dict."""
    return (await async_add_manual_flight_records(hass, [flight]))[0]


async def async_add_manual_flight_records(
    hass: HomeAssistant, flights: list[dict[str, Any]]
) -> list[str]:
    """Validate all selected legs and write them together."""
    records = []
    keys = set()
    for flight in flights:
        try:
            record = _manual_record(hass, flight)
            key = record["flight_key"]
            if key in keys:
                raise ValueError("These flights share the same saved identity. Add one of them.")
        except ValueError as err:
            if len(flights) == 1:
                raise
            dep = _get_nested(flight, "dep", "airport", "iata") or "?"
            arr = _get_nested(flight, "arr", "airport", "iata") or "?"
            raise ValueError(f"{dep} → {arr}: {err}") from err
        keys.add(key)
        records.append(record)

    await _async_upsert_manual_records(hass, records)
    for flight, record in zip(flights, records, strict=True):
        status = flight.get("status")
        if isinstance(status, dict) and status:
            await async_seed_status_cache(
                hass, record["flight_key"], status, updated_at=flight.get("status_updated_at"),
            )
    return [record["flight_key"] for record in records]


def _manual_record(hass: HomeAssistant, flight: dict[str, Any]) -> dict[str, Any]:
    airline_code = str(flight.get("airline_code") or "").strip().upper()
    flight_number = str(flight.get("flight_number") or "").strip()
    dep = flight.get("dep") or {}
    arr = flight.get("arr") or {}
    dep_airport = str((dep.get("airport") or {}).get("iata") or "").strip().upper()
    arr_airport = str((arr.get("airport") or {}).get("iata") or "").strip().upper()
    validate_manual_flight_window(hass, flight)
    if not all((airline_code, flight_number, dep_airport, arr_airport)):
        raise ValueError("airline_code, flight_number, dep_airport, and arr_airport are required")
    dep_iso = _as_iso_utc(_parse_dt(_best_time(dep)))
    if not dep_iso:
        raise ValueError("dep_scheduled is required and must be a valid datetime")

    # The best departure timestamp anchors the existing key. Store the
    # scheduled, estimated, and actual timestamps in their original fields.
    details = {
        key: flight[key]
        for key in (
            "status_state", "status", "status_updated_at",
            "delay_status", "delay_status_key", "delay_minutes",
            "duration_minutes", "duration_scheduled_minutes",
            "duration_estimated_minutes", "duration_actual_minutes",
        )
        if key in flight
    }
    return {
        "source": "manual",
        "flight_key": _mk_flight_key(airline_code, flight_number, dep_airport, dep_iso[:10]),
        "airline_code": airline_code,
        "flight_number": flight_number,
        "airline_name": flight.get("airline_name"),
        "airline_logo_url": flight.get("airline_logo_url"),
        "aircraft_image_url": flight.get("aircraft_image_url"),
        "aircraft_type": flight.get("aircraft_type"),
        "dep": dict(dep),
        "arr": dict(arr),
        "travellers": _normalize_travellers(flight.get("travellers")),
        "notes": flight.get("notes"),
        **details,
    }


async def async_update_manual_flight(
    hass: HomeAssistant, flight_key: str, updates: dict[str, Any]
) -> bool:
    """Update an existing manual flight with new fields."""
    flights = await async_list_manual_flights(hass)
    updated = False
    for i, f in enumerate(flights):
        if f.get("flight_key") != flight_key:
            continue
        flights[i] = {**f, **updates}
        updated = True
        break
    if updated:
        await async_save_manual_flights(hass, flights)
    return updated


async def async_remove_manual_flight(hass: HomeAssistant, flight_key: str) -> bool:
    flights = await async_list_manual_flights(hass)
    before = len(flights)
    flights = [f for f in flights if f.get("flight_key") != flight_key]
    if len(flights) == before:
        return False
    await async_save_manual_flights(hass, flights)
    await async_clear_status_cache(hass, flight_key)
    return True


async def async_clear_manual_flights(hass: HomeAssistant) -> int:
    flights = await async_list_manual_flights(hass)
    n = len(flights)
    keys = [str(f.get("flight_key")) for f in flights if isinstance(f, dict) and f.get("flight_key")]
    await async_save_manual_flights(hass, [])
    for key in keys:
        await async_clear_status_cache(hass, key)
    return n
