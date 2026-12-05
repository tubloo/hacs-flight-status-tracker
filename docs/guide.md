# Flight Status Tracker - Detailed Guide

This document is the "long form" companion to `README.md`.

## What This Integration Does

Flight Status Tracker tracks upcoming flights in Home Assistant:

- You add flights using minimal inputs (airline code, flight number, date).
- You can preview a flight before saving it.
- The integration keeps statuses updated with smart polling and rate limiting.
- Airports/airlines can be enriched from inbuilt datasets or provider-first lookup (configurable).

## Key Entities

Common entities you will use in dashboards:

- Flight list summary: `sensor.flight_status_tracker_upcoming_flights`
- Per-flight entities: dynamic `sensor.*` entities with attribute `flight_key` (entity_id can vary)
- Add/Preview: `sensor.flight_status_tracker_add_preview` (attribute `preview`)
- Add inputs:
  - `text.flight_status_tracker_add_flight_airline`
  - `text.flight_status_tracker_add_flight_number`
  - `date.flight_status_tracker_add_flight_date`
  - `text.flight_status_tracker_add_flight_dep_airport` (optional)
  - `text.flight_status_tracker_add_flight_travellers` (optional)
  - `text.flight_status_tracker_add_flight_notes` (optional)
- Add actions:
  - `button.flight_status_tracker_preview_from_inputs`
  - `button.flight_status_tracker_confirm_add_preview`
  - `button.flight_status_tracker_clear_preview`
- Maintenance:
  - `button.flight_status_tracker_refresh_now`
  - `button.flight_status_tracker_remove_landed`
  - `button.flight_status_tracker_remove_selected_flight`
  - `button.flight_status_tracker_refresh_directory` (force refresh airport/airline directory cache; entity_id may vary)

Note: Home Assistant also creates `update.flight_status_tracker_update` (normal update entity).

## Dashboard Cards (Recommended)

The recommended dashboard package is the companion frontend repo:
- `https://github.com/tubloo/hacs-flight-status-cards`

Provided card types:
- `custom:flight-status-tracker-list-card`
- `custom:flight-status-tracker-add-card`
- `custom:flight-status-tracker-remove-card`
- `custom:flight-status-tracker-diagnostics-card`

Use `docs/lovelace/*.yaml` in this repo as reference templates.

## End-to-End Flow

1. Set inputs (airline + number + date; optionally departure airport, travellers, notes).
2. Press `button.flight_status_tracker_preview_from_inputs`.
3. Confirm the preview in `sensor.flight_status_tracker_add_preview` looks correct.
4. Press `button.flight_status_tracker_confirm_add_preview` to save the flight.
5. The flight appears as a per-flight entity (dynamic `sensor.*` with attribute `flight_key`) and is counted in `sensor.flight_status_tracker_upcoming_flights`.

## Providers

The integration separates providers by responsibility:

- Schedule provider: used for preview/add to resolve airports and timing details.
- Schedule provider is strict: preview/add only queries the provider you selected.
- Status provider: used for ongoing updates (status/times/optional gates/terminals).
- Position provider: optional; used for live position. Disabled by default.
- Directory enrichment: airport/airline metadata can use:
  - `inbuilt` (OpenFlights/Airportsdata), or
  - `provider` (selected provider first, then inbuilt fallback).

## Options (Common)

These are configured in the integration Options UI (Settings > Devices & Services > Flight Status Tracker > Options).

### List / horizon

- Include past hours: include flights that departed recently.
- Days ahead: how far into the future to include flights.
- Max flights: maximum number of flights kept in the list.

### Providers

- Schedule provider: used for preview/add to find airports and timing details.
  - There is no schedule `auto` mode. You must select one schedule provider.
  - Preview/add uses only the selected provider (no cross-provider fallback).
  - If AeroDataBox omits the scheduled departure, preview can use a predicted or revised departure. A later AeroDataBox status refresh can fill in the missing schedule on the same flight.
  - Preview payloads expose both airport-local (`dep/arr.*_local`) and Home Assistant-local (`dep/arr.*_viewer_local`) timestamps.
- Status provider: used for ongoing status updates.
- Position provider: optional; adds live position when supported.
- Airline/Airport data source is always hybrid: selected provider first, then inbuilt cache.

Provider capability summary:
- `aerodatabox`: schedule + status + structured movement/status fields + live position (when available by source/plan).
- `flightapi`: schedule + status; limited/no position support.
- If the selected provider does not return a record for the requested date/flight, preview returns `no_match`.

Validation rule:
- Options must include at least one usable external provider with credentials.
- Local/mock-only setups are blocked in Options validation.

### Auto-removal (cleanup)

- Auto-remove past flights: if enabled, flights with status Arrived/Cancelled/Landed are removed after a delay.
- Auto-remove flight (minutes after arrival): how long after arrival before removing the flight.
  - Note: the manual prune service (`flight_status_tracker.prune_landed`) still takes an `hours` parameter.

### Polling schedule (simple explanation)

Instead of polling constantly, the integration uses a time-based schedule:

- Far from departure: poll infrequently (e.g., once per day).
- Near departure: poll more often.
- Mid-flight: poll at a steady cadence.
- Near arrival: poll more often.
- After arrival: stop polling, and then auto-removal can remove the flight from the list.

The schedule is configured using these options:

- Far-Future threshold (hours before departure): when Far-Future starts.
- Far-Future poll interval (minutes): how often to poll in Far-Future.
- Prepare to Travel poll interval (minutes): how often to poll before the Take Off window starts.
- Take Off window starts/ends (minutes before/after departure) + Take Off poll interval: extra-frequent polling around takeoff.
- Mid Flight poll interval (minutes): polling between the Take Off window and the Landing window.
- Landing window starts/ends (minutes before/after arrival) + Landing poll interval: extra-frequent polling around landing.
- Post Arrival stop polling (minutes): hard stop for status polling after arrival.

Validation rules (to prevent accidental over-polling):
- Far-Future / Prepare to Travel / Mid Flight poll intervals must be **at least 5 minutes**.
- Take Off and Landing poll intervals may be set as low as **1 minute**.
- Post Arrival stop polling (minutes) must be **at least** the Landing window “minutes after arrival”.

Directory caching is handled internally and refreshed about monthly.

## Defaults When Options Were Never Opened

In some HA setups, `entry.options` can be empty until you open the Options UI at least once.
The integration still behaves with these defaults:

- Include past hours: 24
- Days ahead: 120
- Auto-remove past flights: true
- Auto-remove flight (minutes after arrival): 60
- Internal minimum API poll floor: 5 (not user-configurable)
- Position provider: disabled

## Status Refresh Policy (High Level)

The integration aims to reduce provider calls:

- Status refresh frequency increases as departure approaches and while in-flight.
- After arrival/cancellation, refresh stops and the flight becomes eligible for pruning.

Exact refresh intervals depend on your configured polling schedule.

## API Call Metrics

The integration exposes diagnostic API usage sensors:

- `sensor.flight_status_tracker_api_calls_today`
- `sensor.flight_status_tracker_api_calls_this_month`
- `sensor.flight_status_tracker_api_calls_this_year`
- `sensor.flight_status_tracker_api_calls`

Sensor states:

- Daily, monthly, yearly, and lifetime provider API calls recorded by the integration.

Key attributes:

- `provider`: the active provider used for diagnostics display.
- `provider_calls` on daily/monthly/yearly sensors: period total for the active provider.
- `provider_flows` on `sensor.flight_status_tracker_api_calls`: focused lifetime counters split by flow (`status`, `schedule`, `position`, `directory`, `usage`).
- `providers`: detailed per-provider lifetime counters split by flow and outcomes (`success`, `rate_limited`, `quota_exceeded`, etc.).

This gives a single-provider-focused diagnostics model for dashboard cards while preserving full lifetime per-provider detail for debugging.

## Travel Activity Metrics

The integration also exposes travel activity sensors:

- `sensor.flight_status_tracker_flights_today`
- `sensor.flight_status_tracker_flights_this_month`
- `sensor.flight_status_tracker_flights_this_year`
- `sensor.flight_status_tracker_flights_lifetime`
- `sensor.flight_status_tracker_distance_today`
- `sensor.flight_status_tracker_distance_this_month`
- `sensor.flight_status_tracker_distance_this_year`
- `sensor.flight_status_tracker_distance_lifetime`

These metrics are recorded when a new flight is saved into the integration.

- Flight sensors count newly saved flights.
- Distance sensors accumulate great-circle route distance in `km`.
- Rebuilds, status refreshes, and auto-prune do not change these totals.
- Updating an existing saved flight does not increment the counters again.

## Upgrade Notes

### v2.1.2

- Added canonical pre-departure status mapping so AeroDataBox states `CheckIn`, `Boarding`, and `GateClosed` normalize to `Scheduled`.

### v2.1.1

- Added rate-limit retry behavior for AeroDataBox and FlightAPI (`429` only, `Retry-After` aware, jittered backoff).
- Hardened rebuild/watchdog flow to avoid overlapping rebuild races and improve scheduler continuity under burst triggers.
- Improved direct add-flight failure feedback and provider rate-limit/quota error surfacing in schedule lookup.

### v2.1.0

- Provider scope reduced to supported providers only: `aerodatabox` and `flightapi`.
- Preview/add schedule lookup is strictly single-provider (selected provider only).
- Directory enrichment docs and diagnostics examples were updated to match the current provider model.

### v2.0.2

- Refresh scheduling safety net: if smart per-flight scheduling cannot compute a next refresh while active flights still exist, a fallback refresh is scheduled so updates do not stall.
- `status_updated_at` now advances when a provider response includes usable signal fields, even if the payload also carries an error marker.

### v0.3.0

- Polling uses an internal 5-minute floor for non-critical windows.
- Auto-removal of past flights is configured in **minutes** after arrival (instead of hours).

### v0.3.1

- Performance: reduced repeated directory-cache disk reads and reduced per-flight polling config parsing.

### v0.3.2

- Reliability: startup/reload and refresh scheduling fixes, including safe rebuild retry on errors.
- Startup behavior: manual-flight update listener now attaches before the first rebuild, reducing cases where flights appeared empty until a later trigger.
- Startup latency: directory warmup/refresh no longer blocks initial entity rendering.
- Services: idempotent service registration plus cleanup when the last integration entry unloads.
- Schedule lookup: mock fixtures no longer preempt configured providers unless explicitly selected.

### v1.0.0

- Added scheduler watchdog self-healing for stale/missed scheduling state.
- Added per-flight `ui` display block so dashboards can use precomputed backend values and reduce heavy template work.
- Watchdog diagnostics are now exposed in flight sensor attributes (`last_rebuild_at`, `next_refresh_at`, `watchdog_last_*`).

### v1.0.1

- Polling windows renamed/simplified to: Far-Future, Prepare to Travel, Take Off, Mid Flight, Landing, Post Arrival.
- Prepare to Travel now replaces the previous mid/near pre-departure split.
- Take Off and Landing poll intervals now allow a minimum of 1 minute.

### v1.0.3

- Removed schedule provider `auto` mode.
- Schedule lookup now always uses the explicitly selected provider.
- For backward compatibility, legacy saved `schedule_provider: auto` is coerced to `flightapi`.

## Storage / Data

Stored locally under `/config/.storage/`:

- `flight_status_tracker.manual_flights`: your saved flights
- `flight_status_tracker.add_preview`: the current preview state
- `flight_status_tracker.ui_inputs`: persisted UI inputs (optional convenience)
- `flight_status_tracker.directory_cache`: cached airports/airlines data (refreshed about monthly)

## Privacy Notes

- API requests go directly from your Home Assistant to the configured providers using your keys.
- Travellers/notes are stored locally in Home Assistant storage.

## Troubleshooting

### Arrived flight still shows in the list

Auto-prune only removes flights when:

- `status_state` is Arrived/Cancelled/Landed, and
- arrival time is older than `now - auto_remove_after_arrival_minutes`.

Actions:

- Press `button.flight_status_tracker_refresh_now` to force a rebuild.
- Press `button.flight_status_tracker_remove_landed` (or call `flight_status_tracker.prune_landed`) to prune immediately.

### Preview is empty / never becomes ready

- Check `sensor.flight_status_tracker_add_preview` attribute `preview` for `error` / `hint`.
- Ensure schedule provider is configured and has a valid API key.
- Ensure the selected schedule provider has data for that date/flight; preview does not fallback to other providers.
- Try adding `dep_airport` for disambiguation (same flight number can exist across routes).

### Entities show with unexpected IDs

If you previously installed older versions, Home Assistant may preserve entity IDs.
The integration works fine, but dashboards must reference the IDs present on your system.

## Uninstall / Cleanup

See `README.md` for the short checklist. If you want to remove all data, also delete the storage
keys listed above and restart Home Assistant.
