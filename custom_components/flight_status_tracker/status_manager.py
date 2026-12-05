"""Status update manager with smart refresh scheduling."""
from __future__ import annotations

from datetime import datetime, timedelta
import logging
from zoneinfo import ZoneInfo
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .status_resolver import apply_status
from .directory import get_airport
from .status_providers import async_fetch_status


_LOGGER = logging.getLogger(__name__)
_STATUS_REFRESH_STORE_VERSION = 1
_STATUS_REFRESH_STORE_KEY = f"{DOMAIN}.status_refresh_state"
CONF_DELAY_GRACE_MINUTES = "delay_grace_minutes"


def _status_store(hass: HomeAssistant) -> Store:
    return Store(hass, _STATUS_REFRESH_STORE_VERSION, _STATUS_REFRESH_STORE_KEY)


async def _load_status_cache(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    try:
        data = await _status_store(hass).async_load()
    except Exception:
        _LOGGER.warning("Failed to load persisted status refresh state; using empty state", exc_info=True)
        return {}
    cache = data.get("cache") if isinstance(data, dict) else None
    if not isinstance(cache, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in cache.items():
        if isinstance(key, str) and isinstance(value, dict):
            out[key] = dict(value)
    return out


async def _save_status_cache(hass: HomeAssistant, cache: dict[str, dict[str, Any]]) -> None:
    try:
        await _status_store(hass).async_save({"cache": cache})
    except Exception:
        _LOGGER.warning("Failed to persist status refresh state", exc_info=True)


async def async_clear_status_cache(hass: HomeAssistant, flight_key: str | None = None) -> None:
    try:
        cache = await _load_status_cache(hass)
        if flight_key:
            cache.pop(flight_key, None)
        else:
            cache.clear()
        await _save_status_cache(hass, cache)
    except Exception:
        _LOGGER.warning("Failed to clear persisted status refresh state", exc_info=True)


async def async_seed_status_cache(
    hass: HomeAssistant,
    flight_key: str,
    status: dict[str, Any],
    *,
    updated_at: str | None = None,
    next_check_at: datetime | None = None,
) -> None:
    """Seed one persisted cache entry using fresh preview status."""
    if not flight_key or not isinstance(status, dict) or not status:
        return
    try:
        cache = await _load_status_cache(hass)
        now = dt_util.utcnow()
        cache[flight_key] = {
            "status": status,
            "updated_at": updated_at or now.isoformat(),
            "next_check": (next_check_at or (now + timedelta(minutes=5))).isoformat(),
        }
        await _save_status_cache(hass, cache)
    except Exception:
        _LOGGER.warning("Failed to seed persisted status refresh state", exc_info=True)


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


def _persisted_status_snapshot(flight: dict[str, Any]) -> dict[str, Any]:
    return {
        "status_state": flight.get("status_state"),
        "status_updated_at": flight.get("status_updated_at"),
        "status": dict(flight.get("status") or {}) if isinstance(flight.get("status"), dict) else None,
        "delay_status": flight.get("delay_status"),
        "delay_status_key": flight.get("delay_status_key"),
        "delay_minutes": flight.get("delay_minutes"),
        "duration_minutes": flight.get("duration_minutes"),
        "duration_scheduled_minutes": flight.get("duration_scheduled_minutes"),
        "duration_estimated_minutes": flight.get("duration_estimated_minutes"),
        "duration_actual_minutes": flight.get("duration_actual_minutes"),
        "aircraft_image_url": flight.get("aircraft_image_url"),
        "aircraft_type": flight.get("aircraft_type"),
        "dep": dict(flight.get("dep") or {}) if isinstance(flight.get("dep"), dict) else None,
        "arr": dict(flight.get("arr") or {}) if isinstance(flight.get("arr"), dict) else None,
    }


def _date_in_tz(val: Any, tzname: str | None) -> str | None:
    dt = _parse_dt(val)
    if not dt:
        return None
    if dt.tzinfo is None and tzname:
        try:
            dt = dt.replace(tzinfo=ZoneInfo(tzname))
        except Exception:
            pass
    elif dt.tzinfo is not None and tzname:
        try:
            dt = dt.astimezone(ZoneInfo(tzname))
        except Exception:
            pass
    return dt.date().isoformat()


def _status_date_mismatch(flight: dict[str, Any], status: dict[str, Any]) -> bool:
    dep = flight.get("dep") or {}
    dep_air = dep.get("airport") or {}
    tzname = dep_air.get("tz")
    flight_dep = dep.get("scheduled_local") or dep.get("scheduled")
    status_dep = status.get("dep_scheduled") or status.get("dep_estimated") or status.get("dep_actual")
    if not flight_dep or not status_dep:
        return False
    flight_date = _date_in_tz(flight_dep, tzname)
    status_date = _date_in_tz(status_dep, tzname)
    if not flight_date or not status_date:
        return False
    return flight_date != status_date


def _backfill_scheduled_times(flight: dict[str, Any], status: dict[str, Any]) -> None:
    """Fill missing schedules only from an AeroDataBox match for the same leg."""
    if (flight.get("source") or "manual") != "manual" or status.get("provider") != "aerodatabox":
        return
    dep = flight.get("dep") or {}
    arr = flight.get("arr") or {}
    if dep.get("scheduled") and arr.get("scheduled"):
        return
    dep_air = dep.get("airport") or {}
    arr_air = arr.get("airport") or {}
    if not dep_air.get("iata") or not arr_air.get("iata"):
        return
    if (dep_air["iata"], arr_air["iata"]) != (status.get("dep_iata"), status.get("arr_iata")):
        return
    tzname = status.get("dep_tz") or dep_air.get("tz")
    saved_time = (
        dep.get("scheduled_local") or dep.get("scheduled") or dep.get("estimated_local") or dep.get("estimated")
    )
    reported_time = (
        status.get("dep_scheduled_local") or status.get("dep_scheduled") or status.get("dep_estimated")
    )
    saved_date = _date_in_tz(saved_time, tzname)
    if not saved_date or saved_date != _date_in_tz(reported_time, tzname):
        return
    for side, movement in (("dep", dep), ("arr", arr)):
        if movement.get("scheduled"):
            continue
        scheduled = _parse_dt(status.get(f"{side}_scheduled") or status.get(f"{side}_scheduled_local"))
        if scheduled and scheduled.tzinfo:
            movement["scheduled"] = dt_util.as_utc(scheduled).isoformat()


def _best_time(flight: dict[str, Any], side: str, keys: list[str]) -> datetime | None:
    block = flight.get(side) or {}
    for k in keys:
        dt = _parse_dt(block.get(k))
        if dt:
            return dt_util.as_utc(dt) if dt.tzinfo else dt_util.as_utc(dt_util.as_local(dt))
    return None


def _compute_delay_status(flight: dict[str, Any], grace_minutes: int) -> tuple[str, int | None]:
    state = (flight.get("status_state") or "unknown").lower()
    if state in ("cancelled", "canceled"):
        return "Cancelled", None

    dep = flight.get("dep") or {}
    arr = flight.get("arr") or {}

    dep_sched = _parse_dt(dep.get("scheduled"))
    dep_est = _parse_dt(dep.get("actual") or dep.get("estimated"))
    arr_sched = _parse_dt(arr.get("scheduled"))
    arr_est = _parse_dt(arr.get("actual") or arr.get("estimated"))

    ref_sched = None
    ref_est = None
    if arr_sched and arr_est:
        ref_sched, ref_est = arr_sched, arr_est
    elif dep_sched and dep_est:
        ref_sched, ref_est = dep_sched, dep_est

    if not ref_sched or not ref_est:
        return "Unknown", None

    delta = dt_util.as_utc(ref_est) - dt_util.as_utc(ref_sched)
    minutes = int(round(delta.total_seconds() / 60))
    if minutes > grace_minutes:
        return "Delayed", minutes
    return "On Time", minutes


def _duration_minutes(dep_dt: datetime | None, arr_dt: datetime | None) -> int | None:
    if not dep_dt or not arr_dt:
        return None
    dep_utc = dt_util.as_utc(dep_dt) if dep_dt.tzinfo else dt_util.as_utc(dt_util.as_local(dep_dt))
    arr_utc = dt_util.as_utc(arr_dt) if arr_dt.tzinfo else dt_util.as_utc(dt_util.as_local(arr_dt))
    delta = (arr_utc - dep_utc).total_seconds() / 60.0
    if delta < 0:
        return None
    return int(round(delta))


def _compute_durations(flight: dict[str, Any]) -> dict[str, int | None]:
    dep = flight.get("dep") or {}
    arr = flight.get("arr") or {}

    dep_sched = _parse_dt(dep.get("scheduled"))
    arr_sched = _parse_dt(arr.get("scheduled"))
    dep_est = _parse_dt(dep.get("actual") or dep.get("estimated"))
    arr_est = _parse_dt(arr.get("actual") or arr.get("estimated"))
    dep_act = _parse_dt(dep.get("actual"))
    arr_act = _parse_dt(arr.get("actual"))

    scheduled = _duration_minutes(dep_sched, arr_sched)
    estimated = _duration_minutes(dep_est, arr_est)
    actual = _duration_minutes(dep_act, arr_act)

    best = actual if actual is not None else (estimated if estimated is not None else scheduled)

    return {
        "duration_scheduled_minutes": scheduled,
        "duration_estimated_minutes": estimated,
        "duration_actual_minutes": actual,
        "duration_minutes": best,
    }


def _coerce_state_by_time(flight: dict[str, Any], now: datetime, future_grace_minutes: int = 90) -> None:
    """Prevent impossible states when scheduled times are clearly in the future."""
    state = (flight.get("status_state") or "unknown").lower()
    if state not in ("en route", "arrived", "cancelled", "canceled"):
        return

    dep = _best_time(flight, "dep", ["actual", "estimated", "scheduled"])
    if not dep:
        return

    now_utc = dt_util.as_utc(now)
    if now_utc < dep - timedelta(minutes=future_grace_minutes):
        flight["status_state"] = "Scheduled"


def _apply_assumed_arrival(flight: dict[str, Any], now: datetime, grace_minutes: int = 15) -> None:
    """If provider hasn't updated after arrival + grace, assume arrival."""
    state = (flight.get("status_state") or "unknown").lower()
    if state in ("arrived", "cancelled", "canceled", "landed"):
        return

    arr = _best_time(flight, "arr", ["actual", "estimated", "scheduled"])
    if not arr:
        return
    now_utc = dt_util.as_utc(now)
    if now_utc <= arr + timedelta(minutes=grace_minutes):
        return

    updated_at = _parse_dt(flight.get("status_updated_at"))
    if updated_at and dt_util.as_utc(updated_at) >= arr + timedelta(minutes=grace_minutes):
        return

    flight["status_state"] = "Arrived"
    status = flight.get("status") if isinstance(flight.get("status"), dict) else {}
    if not isinstance(status, dict):
        status = {}
    status.setdefault("provider", (status.get("provider") or "unknown"))
    status["error"] = "assumed_arrival"
    status["error_message"] = "No provider update after arrival; assumed Arrived."
    flight["status"] = status


def _polling_config(options: dict[str, Any]) -> dict[str, int]:
    """Parse polling schedule options once per update cycle.

    Returns a dict of ints (seconds/minutes/hours) to keep this module lightweight.
    """
    def _opt_int(key: str, default: int) -> int:
        try:
            return int(options.get(key, default))
        except Exception:
            return default

    # Fixed minimum API polling interval (minutes). Kept at 5 for call rationing.
    min_poll_minutes = 5
    min_poll_seconds = max(60, min_poll_minutes * 60)

    far_thr_hours = max(0, _opt_int("far_before_dep_threshold_hours", 6))
    far_int_minutes = max(min_poll_minutes, _opt_int("far_before_dep_interval_minutes", 1440))
    prepare_to_travel_raw = options.get(
        "prepare_to_travel_interval_minutes",
        options.get("near_before_dep_interval_minutes", options.get("mid_before_dep_interval_minutes", 20)),
    )
    try:
        prepare_to_travel_minutes = int(prepare_to_travel_raw)
    except Exception:
        prepare_to_travel_minutes = 20
    prepare_to_travel_minutes = max(min_poll_minutes, prepare_to_travel_minutes)

    dep_pre_minutes = max(0, _opt_int("dep_window_pre_minutes", 10))
    dep_post_minutes = max(0, _opt_int("dep_window_post_minutes", 10))
    # Take Off window can be as low as 1 minute regardless of global minimum.
    dep_int_minutes = max(1, _opt_int("dep_window_interval_minutes", 10))

    mid_flight_int_minutes = max(min_poll_minutes, _opt_int("mid_flight_interval_minutes", 30))

    arr_pre_minutes = max(0, _opt_int("arr_window_pre_minutes", 10))
    arr_post_minutes = max(0, _opt_int("arr_window_post_minutes", 10))
    # Landing window can be as low as 1 minute regardless of global minimum.
    arr_int_minutes = max(1, _opt_int("arr_window_interval_minutes", 15))

    stop_after_arr_minutes = max(0, _opt_int("stop_refresh_after_arrival_minutes", 60))

    return {
        "min_poll_minutes": min_poll_minutes,
        "min_poll_seconds": min_poll_seconds,
        "far_thr_hours": far_thr_hours,
        "far_int_seconds": max(min_poll_seconds, far_int_minutes * 60),
        "prepare_to_travel_int_seconds": max(min_poll_seconds, prepare_to_travel_minutes * 60),
        "dep_pre_minutes": dep_pre_minutes,
        "dep_post_minutes": dep_post_minutes,
        "dep_int_seconds": max(60, dep_int_minutes * 60),
        "mid_flight_int_seconds": max(min_poll_seconds, mid_flight_int_minutes * 60),
        "arr_pre_minutes": arr_pre_minutes,
        "arr_post_minutes": arr_post_minutes,
        "arr_int_seconds": max(60, arr_int_minutes * 60),
        "stop_after_arr_minutes": stop_after_arr_minutes,
    }


def compute_next_refresh_seconds(
    flight: dict[str, Any],
    now: datetime,
    cfg: dict[str, int],
) -> int | None:
    """Compute next refresh interval in seconds.

    Strategy:
    - More frequent near departure/arrival or in-flight.
    - Less frequent when far out.
    - Stop once the flight is sufficiently in the past.
    - Always respect a minimum TTL to ration provider calls.
    """
    now = dt_util.as_utc(now)

    ttl_seconds = cfg["min_poll_seconds"]
    far_thr_hours = cfg["far_thr_hours"]
    dep_pre_minutes = cfg["dep_pre_minutes"]
    dep_post_minutes = cfg["dep_post_minutes"]
    arr_pre_minutes = cfg["arr_pre_minutes"]
    arr_post_minutes = cfg["arr_post_minutes"]
    stop_after_arr_minutes = cfg["stop_after_arr_minutes"]

    dep = _best_time(flight, "dep", ["actual", "estimated", "scheduled"])
    arr = _best_time(flight, "arr", ["actual", "estimated", "scheduled"])
    state = (flight.get("status_state") or "unknown").lower()

    def _cap_before_arrival(seconds: int) -> int:
        if not arr:
            return max(60, seconds)
        arr_window_start = arr - timedelta(minutes=arr_pre_minutes)
        if now >= arr_window_start:
            return max(60, seconds)
        to_arrival_window = int((arr_window_start - now).total_seconds())
        if to_arrival_window <= 0:
            return max(60, seconds)
        return max(60, min(seconds, to_arrival_window))

    if not dep and not arr:
        return None

    # If far in the past, stop refreshing even if provider never marked Arrived.
    if arr and now > arr + timedelta(minutes=stop_after_arr_minutes):
        return None

    # Stop refreshing once arrived/cancelled.
    if state in ("arrived", "cancelled", "canceled", "landed"):
        return None

    dep_refresh_anchor = _best_time(flight, "dep", ["scheduled", "estimated", "actual"])
    if dep_refresh_anchor:
        refresh_start = dep_refresh_anchor - timedelta(hours=48)
        if now < refresh_start:
            return max(60, int((refresh_start - now).total_seconds()))

    # Take Off window
    if dep:
        dep_window_start = dep - timedelta(minutes=dep_pre_minutes)
        dep_window_end = dep + timedelta(minutes=dep_post_minutes)
        if dep_window_start <= now <= dep_window_end:
            return _cap_before_arrival(max(ttl_seconds, cfg["dep_int_seconds"]))

    # Landing window
    if arr:
        arr_window_start = arr - timedelta(minutes=arr_pre_minutes)
        arr_window_end = arr + timedelta(minutes=arr_post_minutes)
        if arr_window_start <= now <= arr_window_end:
            return max(ttl_seconds, cfg["arr_int_seconds"])

    # Mid Flight (between end of Take Off window and start of Landing window)
    if dep and arr:
        mid_start = dep + timedelta(minutes=dep_post_minutes)
        mid_end = arr - timedelta(minutes=arr_pre_minutes)
        if mid_start <= now <= mid_end:
            return _cap_before_arrival(max(ttl_seconds, cfg["mid_flight_int_seconds"]))

    if dep and now < dep:
        delta = dep - now
        if delta > timedelta(hours=far_thr_hours):
            # Guard rail: never let a far-future interval skip past the
            # prepare-to-travel boundary (dep - far threshold).
            boundary = dep - timedelta(hours=far_thr_hours)
            to_boundary_seconds = int((boundary - now).total_seconds())
            if to_boundary_seconds > 0:
                return _cap_before_arrival(max(60, min(cfg["far_int_seconds"], to_boundary_seconds)))
            return _cap_before_arrival(max(60, cfg["prepare_to_travel_int_seconds"]))
        return _cap_before_arrival(max(ttl_seconds, cfg["prepare_to_travel_int_seconds"]))

    # Fallback: periodic but not frequent
    return _cap_before_arrival(max(ttl_seconds, 60 * 60))




async def async_update_statuses(
    hass: HomeAssistant,
    options: dict[str, Any],
    flights: list[dict[str, Any]],
    *,
    refresh_due: bool = True,
) -> tuple[list[dict[str, Any]], datetime | None]:
    """Apply cached status, refresh due flights, and return next refresh time.

    This avoids a fixed polling interval and instead computes a per-flight
    next_check to reduce API usage while keeping nearby flights fresh.
    """
    cache = await _load_status_cache(hass)
    now = dt_util.utcnow()
    configured_provider = (options.get("status_provider") or "aerodatabox").lower()
    grace_minutes = int(options.get(CONF_DELAY_GRACE_MINUTES, 10))
    poll_cfg = _polling_config(options)

    # Apply cached status to all flights first
    for f in flights:
        key = f.get("flight_key")
        if not key:
            continue
        cached = cache.get(key)
        if not cached:
            continue
        status = cached.get("status")
        if isinstance(status, dict):
            cached_provider = (status.get("provider") or "").lower()
            if cached_provider and cached_provider != configured_provider:
                cache.pop(key, None)
                continue
        if isinstance(status, dict):
            # If cached status appears to be for a different operating date, drop it and refetch.
            if _status_date_mismatch(f, status):
                cache.pop(key, None)
                continue
            f["status"] = status
            f["status_updated_at"] = cached.get("updated_at")
            f["next_status_check_at"] = cached.get("next_check")
            apply_status(f, status)
            _coerce_state_by_time(f, now)
            _apply_assumed_arrival(f, now)
        delay_state, delay_minutes = _compute_delay_status(f, grace_minutes)
        f["delay_status"] = delay_state
        f["delay_status_key"] = (delay_state or "unknown").lower().replace(" ", "_")
        f["delay_minutes"] = delay_minutes
        f.update(_compute_durations(f))

    # Determine which flights are due
    due: list[dict[str, Any]] = []
    next_times: list[datetime] = []

    force_refresh = bool(hass.data.get(DOMAIN, {}).get("force_status_refresh"))
    if force_refresh:
        # Force refresh all flights once, then clear the flag
        hass.data.get(DOMAIN, {})["force_status_refresh"] = False

    for f in flights:
        key = f.get("flight_key")
        if not key:
            continue
        cached = cache.get(key, {})
        next_check = cached.get("next_check")
        if isinstance(next_check, str):
            next_check_dt = _parse_dt(next_check)
        elif isinstance(next_check, datetime):
            next_check_dt = next_check
        else:
            next_check_dt = None

        dep_refresh_anchor = _best_time(f, "dep", ["scheduled", "estimated", "actual"])
        if not force_refresh and dep_refresh_anchor:
            deferred_start_dt = dep_refresh_anchor - timedelta(hours=48)
            if now < deferred_start_dt:
                next_check_dt = max(
                    dt_util.as_utc(next_check_dt) if next_check_dt else deferred_start_dt,
                    deferred_start_dt,
                )
                f["next_status_check_at"] = next_check_dt.isoformat()
                next_times.append(next_check_dt)
                continue

        if force_refresh or not next_check_dt or now >= dt_util.as_utc(next_check_dt):
            due.append(f)
        else:
            f["next_status_check_at"] = next_check_dt.isoformat()
            next_times.append(dt_util.as_utc(next_check_dt))

    if not refresh_due:
        next_time = min(next_times) if next_times else None
        if due:
            # Keep startup/provider-light passes call-free but ensure overdue
            # flights are refreshed shortly after boot in normal cycle.
            next_time = now + timedelta(seconds=10)
        return flights, next_time

    # Refresh due flights (sequential to limit API calls)
    for f in due:
        flight_now = dt_util.utcnow()
        previous_snapshot = _persisted_status_snapshot(f)
        state = (f.get("status_state") or "unknown").lower()
        if state in ("arrived", "cancelled", "canceled", "landed"):
            key = f.get("flight_key")
            if key:
                cache.pop(key, None)
            continue
        # Ensure airport TZ is available before status lookup (helps date selection)
        dep_air = ((f.get("dep") or {}).get("airport") or {})
        arr_air = ((f.get("arr") or {}).get("airport") or {})
        if dep_air.get("iata") and not dep_air.get("tz"):
            try:
                dep_info = await get_airport(hass, options, dep_air.get("iata"))
                if dep_info and dep_info.get("tz"):
                    dep_air["tz"] = dep_info.get("tz")
            except Exception:
                pass
        if arr_air.get("iata") and not arr_air.get("tz"):
            try:
                arr_info = await get_airport(hass, options, arr_air.get("iata"))
                if arr_info and arr_info.get("tz"):
                    arr_air["tz"] = arr_info.get("tz")
            except Exception:
                pass
        if dep_air or arr_air:
            dep = (f.get("dep") or {})
            arr = (f.get("arr") or {})
            dep["airport"] = dep_air
            arr["airport"] = arr_air
            f["dep"] = dep
            f["arr"] = arr
        status_provider = (options.get("status_provider") or "aerodatabox").lower()
        try:
            status = await async_fetch_status(hass, options, f)
        except Exception as e:
            status = {
                "provider": status_provider,
                "error": "fetch_exception",
                "error_message": str(e),
            }
        # Stamp refresh time per flight, at the moment this flight's provider calls complete.
        fetched_at = dt_util.utcnow()
        fetched_at_iso = fetched_at.isoformat()
        key = f.get("flight_key")
        if not key:
            continue
        if isinstance(status, dict):
            # If provider returns an error without useful fields, keep last status but surface error
            if status.get("error"):
                prev_status = f.get("status") if isinstance(f.get("status"), dict) else {}
                has_signal = any(
                    status.get(k)
                    for k in (
                        "provider_state",
                        "dep_estimated",
                        "arr_estimated",
                        "dep_actual",
                        "arr_actual",
                        "position",
                        "arr_iata",
                        "dep_iata",
                    )
                )
                if isinstance(prev_status, dict) and prev_status and not has_signal:
                    prev_status.setdefault("provider", status_provider)
                    for k in ("error", "error_code", "error_message", "detail", "retry_after"):
                        if status.get(k) is not None:
                            prev_status[k] = status.get(k)
                    f["status"] = prev_status
                else:
                    f["status"] = status
                    # Provider returned usable signal fields; treat this as a fresh
                    # status observation for "last updated" semantics.
                    f["status_updated_at"] = fetched_at_iso
                    apply_status(f, status)
                    _coerce_state_by_time(f, flight_now)
                    _apply_assumed_arrival(f, flight_now)
            else:
                f["status"] = status
                f["status_updated_at"] = fetched_at_iso
                _backfill_scheduled_times(f, status)
                apply_status(f, status)
                _coerce_state_by_time(f, flight_now)
                _apply_assumed_arrival(f, flight_now)

        else:
            # No status from provider: keep last data but surface error
            prev_status = f.get("status") if isinstance(f.get("status"), dict) else {}
            if not isinstance(prev_status, dict):
                prev_status = {}
            prev_status.setdefault("provider", status_provider)
            prev_status["error"] = "no_status"
            prev_status["error_message"] = "Provider returned no status"
            f["status"] = prev_status

        _apply_assumed_arrival(f, flight_now)

        delay_state, delay_minutes = _compute_delay_status(f, grace_minutes)
        f["delay_status"] = delay_state
        f["delay_status_key"] = (delay_state or "unknown").lower().replace(" ", "_")
        f["delay_minutes"] = delay_minutes
        f.update(_compute_durations(f))
        if (f.get("source") or "manual") == "manual":
            current_snapshot = _persisted_status_snapshot(f)
            if current_snapshot != previous_snapshot:
                from .manual_store import async_update_manual_flight

                await async_update_manual_flight(
                    hass,
                    key,
                    current_snapshot,
                )
        # Compute next refresh time
        refresh_seconds = compute_next_refresh_seconds(f, flight_now, poll_cfg)
        if refresh_seconds is None:
            cache.pop(key, None)
            continue
        # Anchor next-check to the actual completion time of this flight refresh
        # to avoid immediate re-due loops when a cycle takes long.
        next_dt = dt_util.utcnow() + timedelta(seconds=refresh_seconds)
        f["next_status_check_at"] = next_dt.isoformat()
        cache[key] = {
            "status": f.get("status") if isinstance(f.get("status"), dict) else status,
            # Keep the timestamp of the latest successful status fetch.
            "updated_at": f.get("status_updated_at"),
            "next_check": next_dt.isoformat(),
        }
        next_times.append(next_dt)

    # Drop cache entries for flights that are no longer present.
    active_keys = {
        f.get("flight_key")
        for f in flights
        if isinstance(f, dict) and isinstance(f.get("flight_key"), str) and f.get("flight_key")
    }
    for cached_key in list(cache.keys()):
        if cached_key not in active_keys:
            cache.pop(cached_key, None)

    await _save_status_cache(hass, cache)
    next_time = min(next_times) if next_times else None
    return flights, next_time
