"""Solar Sentinel -- aiohttp web server and main refresh loop.

Orchestrates HA data fetching (ha_api), persistence (storage), and the
panel color-coding logic. Route handlers are thin; they return cached data
or delegate to ha_api for on-demand requests (history, sun)."""

import asyncio
import datetime
import json
import logging
import os
import time
import zoneinfo

from aiohttp import web

import ha_api
import storage

_LOG_LEVEL = getattr(logging, os.environ.get("LOG_LEVEL", "info").upper(), logging.INFO)
logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
# The frontend polls several endpoints per refresh; one access line per request floods the log.
logging.getLogger("aiohttp.access").setLevel(
    logging.DEBUG if _LOG_LEVEL <= logging.DEBUG else logging.WARNING)
_LOGGER = logging.getLogger(__name__)

VERSION = "2026.12.2"
_STARTUP_TS = str(int(time.time()))  # cache-busts static assets once per addon start/restart

_inverters: list = []        # discovered inverter descriptors
_panels_cache: list = []     # latest computed panel states
_ha_tz: str = ""             # HA timezone string
_ha_location: dict = {}      # {"latitude", "longitude", "elevation"} from HA /config
_grid_entities: dict = {}    # {"import_id", "import_unit", "export_id", "export_unit"}
_batteries: list = []        # discovered battery descriptors
_battery_discovered: bool = False
_fast_retry_count: int = 0   # consecutive all-unavailable refreshes; drives post-restart fast retry
_prev_panel_count: int = 0   # panel count last cycle; INFO log when it changes
_prev_producing: bool = False # was array producing last cycle; INFO log on wake/sleep transitions
_grid_discovery_ts: float = 0.0    # monotonic time of last grid entity discovery
_battery_discovery_ts: float = 0.0 # monotonic time of last battery discovery
_REDISCOVER_INTERVAL = 3600        # re-read Energy Dashboard config once per hour


# ── Color coding ─────────────────────────────────────────────────────────

_MIN_AVG_W = 5.0        # default; overridden by settings min_avg_w
_WARM_THRESHOLD = 150.0  # fallback when peak_panel_w is 0
_PEAK_EFFICIENCY = 0.95  # real-world panels rarely hit STC rating; full orange at 95% of rated W

def _gradient_color(t: float) -> str:
    """t in 0..1: pale yellow at 0, dark orange at 1."""
    t = min(max(t, 0.0), 1.0)
    hue = round(55 - t * 33)
    sat = round(70 + t * 30)
    lit = round(82 - t * 34)
    return f"hsl({hue},{sat}%,{lit}%)"

def _compute_color(power_w: float, avg_w: float, status: str, peak_w: float = 0.0) -> str:
    if status != "online":
        return "gray"
    if avg_w < _MIN_AVG_W:
        return "gray"
    if peak_w > 0:
        t = min(1.0, power_w / (peak_w * _PEAK_EFFICIENCY))
    else:
        scale = min(1.0, avg_w / _WARM_THRESHOLD)
        t = (power_w / avg_w) * scale
    return _gradient_color(t)


# ── Refresh loop ─────────────────────────────────────────────────────────

async def do_refresh() -> bool:
    """Returns True if all discovered panels are unavailable (signals fast retry to caller)."""
    global _panels_cache, _ha_tz, _ha_location, _inverters, _grid_entities, _batteries, _battery_discovered, _prev_panel_count, _prev_producing, _grid_discovery_ts, _battery_discovery_ts

    if not _ha_tz:
        _ha_tz = await ha_api.get_ha_timezone()
        _LOGGER.info("HA timezone: %s", _ha_tz or "(unknown)")

    if not _ha_location:
        _ha_location = await ha_api.get_ha_location()
        if _ha_location:
            _LOGGER.info("HA location: lat=%s lon=%s",
                         _ha_location.get("latitude"), _ha_location.get("longitude"))
        else:
            _LOGGER.warning("HA location unavailable; sun times for past dates "
                            "will fall back to live sun.sun values.")

    if not _inverters:
        _LOGGER.info("Running inverter discovery...")
        _inverters = await ha_api.discover_solar_inverters()
        if not _inverters:
            _LOGGER.warning("No solar inverters discovered. Is the Energy Dashboard configured?")
            _panels_cache = []
            return

    if (not _grid_entities or not _grid_entities.get("import_id")
            or (time.monotonic() - _grid_discovery_ts) > _REDISCOVER_INTERVAL):
        _LOGGER.debug("Running grid entity discovery...")
        _grid_entities = await ha_api.discover_grid_entities()
        _grid_discovery_ts = time.monotonic()

    if (not _battery_discovered
            or (time.monotonic() - _battery_discovery_ts) > _REDISCOVER_INTERVAL):
        _LOGGER.debug("Running battery discovery...")
        _batteries = await ha_api.discover_battery_sources()
        _battery_discovered = True
        _battery_discovery_ts = time.monotonic()

    power_ids = [inv["entity_id"] for inv in _inverters]
    states = await ha_api.get_entity_states_batch(power_ids)

    today_wh_map = await ha_api.get_today_wh(_inverters, _ha_tz)
    layout = storage.get_layout()

    panels = []
    for inv in _inverters:
        eid = inv["entity_id"]
        state = states.get(eid, {})
        raw = state.get("state", "unavailable")

        if raw in ("unavailable", "unknown"):
            status = "unavailable"
            power_w = 0.0
        else:
            try:
                val = float(raw)
                # Sunpower reports in kW; convert to W for consistent display
                power_w = val * 1000 if inv.get("power_unit") == "kW" else val
                status = "online"
            except (ValueError, TypeError):
                status = "unavailable"
                power_w = 0.0

        energy_eid = inv.get("energy_entity_id")
        wh_raw = today_wh_map.get(energy_eid) if energy_eid else None

        panels.append({
            "entity_id": eid,
            "name": layout.get(eid) or inv["name"],
            "power_w": power_w,
            "today_wh": wh_raw,
            "status": status,
        })

    online = [p for p in panels if p["status"] == "online"]
    avg_w = sum(p["power_w"] for p in online) / len(online) if online else 0.0
    total_w = sum(p["power_w"] for p in online)

    # Suppress stale cached readings (e.g. SunPower holds last value after dusk).
    # When the array average is below the minimum meaningful threshold, zero everything out.
    settings = storage.get_settings()
    min_avg_w = float(settings.get("min_avg_w", _MIN_AVG_W))
    peak_panel_w = float(settings.get("peak_panel_w", 300))
    if avg_w < min_avg_w:
        for p in panels:
            p["power_w"] = 0.0
        avg_w = 0.0
        total_w = 0.0

    for p in panels:
        p["color"] = _compute_color(p["power_w"], avg_w, p["status"], peak_panel_w)

    _panels_cache = panels
    all_unavailable = bool(panels) and all(p["status"] == "unavailable" for p in panels)

    now_producing = total_w > 0
    panel_count_changed = len(panels) != _prev_panel_count
    production_changed = now_producing != _prev_producing

    if all_unavailable:
        _LOGGER.info("Refreshed: %d panel(s) [all unavailable]", len(panels))
    elif panel_count_changed:
        _LOGGER.info("Refreshed: %d panel(s), %.0f W total, %.0f W avg", len(panels), total_w, avg_w)
    elif production_changed and now_producing:
        _LOGGER.info("Array online: %.0f W total, %.0f W avg across %d panel(s)", total_w, avg_w, len(panels))
    elif production_changed and not now_producing:
        _LOGGER.info("Array offline: production dropped to 0 W")
    else:
        _LOGGER.debug("Refreshed: %d panel(s), %.0f W total, %.0f W avg", len(panels), total_w, avg_w)

    _prev_panel_count = len(panels)
    _prev_producing = now_producing
    return all_unavailable


_MAX_FAST_RETRIES = 10  # up to 5 minutes of 30s retries before giving up and using normal interval

async def refresh_loop():
    global _fast_retry_count
    while True:
        try:
            all_unavailable = await do_refresh()
        except Exception:
            _LOGGER.exception("Refresh failed")
            all_unavailable = False

        settings = storage.get_settings()
        interval = min(3600, max(30, int(settings.get("refresh_interval", 300))))

        if all_unavailable and _fast_retry_count < _MAX_FAST_RETRIES:
            _fast_retry_count += 1
            interval = 30
            _LOGGER.info("All panels unavailable; fast retry %d/%d in 30s", _fast_retry_count, _MAX_FAST_RETRIES)
        else:
            _fast_retry_count = 0

        await asyncio.sleep(interval)


# ── Route handlers ────────────────────────────────────────────────────────

async def handle_index(request):
    base = request.headers.get("X-Ingress-Path", "").rstrip("/")
    return web.Response(
        text=_build_html(base),
        content_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


async def handle_icon(request):
    return web.FileResponse("/app/icon.png")


def _js(path):
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return web.Response(text=content, content_type="application/javascript",
                        headers={"Cache-Control": "no-store"})

def _css(path):
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    return web.Response(text=content, content_type="text/css",
                        headers={"Cache-Control": "no-store"})

async def handle_app_css(request):    return _css("/app/app.css")
async def handle_app_js(request):     return _js("/app/app.js")
async def handle_state_js(request):   return _js("/app/state.js")
async def handle_utils_js(request):   return _js("/app/utils.js")
async def handle_arc_js(request):     return _js("/app/arc.js")
async def handle_charts_js(request):  return _js("/app/charts.js")
async def handle_panels_js(request):  return _js("/app/panels.js")
async def handle_layout_js(request):  return _js("/app/layout.js")
async def handle_mobile_js(request):  return _js("/app/mobile.js")
async def handle_mobile_css(request): return _css("/app/mobile.css")


async def handle_api_panels(request):
    online = [p for p in _panels_cache if p["status"] == "online"]
    avg_w = sum(p["power_w"] for p in online) / len(online) if online else 0.0
    total_w = sum(p["power_w"] for p in online)
    payload = {
        "panels": _panels_cache,
        "total_w": round(total_w, 1),
        "avg_w": round(avg_w, 1),
        "count": len(_inverters),
        "timestamp": int(datetime.datetime.now().timestamp()),
        "grid_available": bool(_grid_entities.get("import_id") or _grid_entities.get("export_id")),
        "has_export": bool(_grid_entities.get("export_id")),
        "battery_available": bool(_batteries),
    }
    return web.Response(text=json.dumps(payload), content_type="application/json")


async def handle_api_sun(request):
    date_str = request.rel_url.query.get("date", "")

    try:
        tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc
    today_str = datetime.datetime.now(tz).strftime("%Y-%m-%d")

    if not date_str or date_str == today_str or not _ha_location:
        state = await ha_api.get_sun_state()
        attrs = state.get("attributes", {})
        times = ha_api.extract_sun_times(attrs, _ha_tz)
        moon_phase = await ha_api.get_moon_state()
        if moon_phase:
            times["moon_phase"] = moon_phase
    else:
        times = ha_api.compute_sun_times(
            date_str,
            _ha_location["latitude"],
            _ha_location["longitude"],
            _ha_tz,
        )
        times["moon_phase"] = ha_api.compute_moon_phase(date_str)

    return web.Response(text=json.dumps(times), content_type="application/json")


async def handle_api_history(request):
    date_str = request.rel_url.query.get("date", "")
    if not date_str:
        try:
            tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
        except Exception:
            tz = datetime.timezone.utc
        date_str = datetime.datetime.now(tz).strftime("%Y-%m-%d")

    power_ids = [inv["entity_id"] for inv in _inverters]
    history = await ha_api.get_panel_history(power_ids, date_str, _ha_tz)

    # Fall back to long-term statistics (hourly resolution) if recorder has no data
    statistics_fallback = False
    if not history:
        _LOGGER.debug("No recorder data for %s, trying statistics fallback", date_str)
        history = await ha_api.get_panel_history_from_statistics(power_ids, date_str, _ha_tz)
        statistics_fallback = bool(history)

    # Convert kW -> W for inverters that report in kW
    kw_ids = {inv["entity_id"] for inv in _inverters if inv.get("power_unit") == "kW"}
    for eid, points in history.items():
        if eid in kw_ids:
            for pt in points:
                pt["w"] = pt["w"] * 1000

    return web.Response(
        text=json.dumps({"date": date_str, "panels": history, "statistics_fallback": statistics_fallback}),
        content_type="application/json",
    )


async def handle_api_layout_get(request):
    return web.Response(
        text=json.dumps(storage.get_layout()),
        content_type="application/json",
    )


async def handle_api_layout_post(request):
    try:
        data = await request.json()
        result = storage.save_layout(data)
        # Apply updated names to cache immediately
        for p in _panels_cache:
            if p["entity_id"] in result and result[p["entity_id"]]:
                p["name"] = result[p["entity_id"]]
        return web.Response(text=json.dumps(result), content_type="application/json")
    except Exception:
        _LOGGER.exception("Failed to save layout")
        return web.Response(status=400, text="Bad request")


async def handle_api_settings_get(request):
    return web.Response(
        text=json.dumps(storage.get_settings()),
        content_type="application/json",
    )


async def handle_api_settings_post(request):
    try:
        data = await request.json()
        result = storage.save_settings(data)
        asyncio.ensure_future(do_refresh())
        return web.Response(text=json.dumps(result), content_type="application/json")
    except Exception:
        _LOGGER.exception("Failed to save settings")
        return web.Response(status=400, text="Bad request")


async def handle_api_rename(request):
    try:
        data = await request.json()
        entity_id = data.get("entity_id", "").strip()
        name = data.get("name", "").strip()
        if not entity_id:
            return web.Response(status=400, text="Missing entity_id")
        # The panel is visible to non-admin users, and this call renames in HA's
        # registry with the add-on's own access, so only discovered panels qualify.
        if not any(i["entity_id"] == entity_id for i in _inverters):
            return web.Response(status=404, text="Not a discovered panel")

        ha_name = name if name else None
        await ha_api.rename_entity(entity_id, ha_name)

        # Update our layout storage
        layout = storage.get_layout()
        if name:
            layout[entity_id] = name
        else:
            layout.pop(entity_id, None)
        storage.save_layout(layout)

        # Apply to panels cache immediately
        for p in _panels_cache:
            if p["entity_id"] == entity_id:
                if name:
                    p["name"] = name
                else:
                    inv = next((i for i in _inverters if i["entity_id"] == entity_id), None)
                    p["name"] = inv["name"] if inv else entity_id
                break

        return web.Response(
            text=json.dumps({"ok": True, "entity_id": entity_id, "name": name}),
            content_type="application/json",
        )
    except Exception:
        _LOGGER.exception("Failed to rename panel")
        return web.Response(status=400, text="Bad request")


async def handle_api_rediscover(request):
    global _inverters, _grid_entities, _batteries, _battery_discovered
    _LOGGER.info("Manual re-discovery triggered")
    _inverters = []
    _grid_entities = {}
    _batteries = []
    _battery_discovered = False
    try:
        await do_refresh()
    except Exception:
        _LOGGER.exception("Manual re-discovery failed")
    result = {
        "status": "ok",
        "panels": len(_inverters),
        "grid": bool(_grid_entities.get("import_id") or _grid_entities.get("export_id")),
        "batteries": len(_batteries),
    }
    _LOGGER.info("Manual re-discovery found %d panel(s), grid=%s, %d battery source(s)",
                 result["panels"], result["grid"], result["batteries"])
    return web.Response(text=json.dumps(result), content_type="application/json")


async def handle_api_grid_get(request):
    return web.Response(
        text=json.dumps(storage.get_grid()),
        content_type="application/json",
    )


async def handle_api_grid_post(request):
    try:
        data = await request.json()
        result = storage.save_grid(data)
        return web.Response(text=json.dumps(result), content_type="application/json")
    except Exception:
        _LOGGER.exception("Failed to save grid")
        return web.Response(status=400, text="Bad request")


_DETAIL_CLASSES = {"power", "energy", "current", "voltage", "frequency", "temperature", "timestamp"}
_DETAIL_GROUP = {
    "power": "sensors", "energy": "sensors",
    "current": "diagnostics", "voltage": "diagnostics",
    "frequency": "diagnostics", "temperature": "diagnostics",
    "timestamp": "diagnostics",
}
_DETAIL_ORDER = {"power": 0, "energy": 1, "temperature": 2, "voltage": 3,
                 "current": 4, "frequency": 5, "timestamp": 6}


async def handle_api_panel_detail(request):
    entity_id = request.rel_url.query.get("entity_id", "").strip()
    ts_param = request.rel_url.query.get("ts", "").strip()
    if not entity_id:
        return web.Response(status=400, text="Missing entity_id")
    inv = next((i for i in _inverters if i["entity_id"] == entity_id), None)
    if not inv:
        return web.Response(status=404, text="Inverter not found")

    device_eids = inv.get("device_entity_ids", [])
    # Channel entities were already filtered to this panel; some integrations
    # name their channels "mppt1", "mppt2", so the MPPT exclusion must not apply.
    if inv.get("channel") is None:
        device_eids = [eid for eid in device_eids if "mppt" not in eid.lower()]
    states = await ha_api.get_entity_states_batch(device_eids)

    historical_ts = None
    if ts_param:
        try:
            ts_ms = int(ts_param)
            target_dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=datetime.timezone.utc)
            historical_ts = ts_ms
            detail_eids = [
                eid for eid in device_eids
                if states.get(eid, {}).get("attributes", {}).get("device_class", "") in _DETAIL_CLASSES
            ]
            hist_vals = await ha_api.get_entity_states_at_time(detail_eids, target_dt)
            for eid, val in hist_vals.items():
                if eid in states:
                    states[eid] = dict(states[eid])
                    states[eid]["state"] = val
        except (ValueError, TypeError):
            pass

    sensors = []
    for eid in device_eids:
        state = states.get(eid, {})
        attrs = state.get("attributes", {})
        dc = attrs.get("device_class", "")
        if dc not in _DETAIL_CLASSES:
            continue
        sensors.append({
            "entity_id": eid,
            "name": attrs.get("friendly_name", eid),
            "value": state.get("state", "unavailable"),
            "unit": attrs.get("unit_of_measurement", ""),
            "device_class": dc,
            "group": _DETAIL_GROUP.get(dc, "other"),
        })

    sensors.sort(key=lambda s: (0 if s["group"] == "sensors" else 1,
                                _DETAIL_ORDER.get(s["device_class"], 99)))
    return web.Response(
        text=json.dumps({"entity_id": entity_id, "sensors": sensors, "historical_ts": historical_ts}),
        content_type="application/json",
    )


async def handle_api_panel_chart(request):
    entity_id = request.rel_url.query.get("entity_id", "").strip()
    range_str = request.rel_url.query.get("range", "30d")
    if not entity_id:
        return web.Response(status=400, text="Missing entity_id")
    inv = next((i for i in _inverters if i["entity_id"] == entity_id), None)
    if not inv:
        return web.Response(status=404, text="Inverter not found")

    try:
        tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc

    now = datetime.datetime.now(tz)
    range_map = {
        "7d":  (7,   "hour"),
        "30d": (30,  "hour"),
        "90d": (90,  "hour"),
        "6m":  (180, "day"),
        "1y":  (365, "day"),
    }
    days, period = range_map.get(range_str, (30, "hour"))
    start_local = (now - datetime.timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local.astimezone(datetime.timezone.utc)
    end_utc = now.astimezone(datetime.timezone.utc)

    points = await ha_api.get_entity_stats_for_chart(entity_id, start_utc, end_utc, period)

    if inv.get("power_unit") == "kW":
        for pt in points:
            pt["w"] = pt["w"] * 1000

    return web.Response(
        text=json.dumps({"entity_id": entity_id, "range": range_str, "points": points}),
        content_type="application/json",
    )


_MONTH_ABBR = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
               'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def _pad_hourly(points, local_day, tz, now):
    """Fill zero-kWh slots for every hour from midnight to the current hour."""
    existing_by_hour = {}
    for pt in points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        existing_by_hour[dt.hour] = pt
    max_hour = now.hour if local_day.date() == now.date() else 23
    result = []
    for h in range(max_hour + 1):
        if h in existing_by_hour:
            result.append(existing_by_hour[h])
        else:
            hour_dt = local_day.replace(hour=h, minute=0, second=0, microsecond=0)
            label = f"{h % 12 or 12}{'a' if h < 12 else 'p'}"
            result.append({"ts_ms": int(hour_dt.timestamp() * 1000), "label": label, "kwh": 0.0})
    return result


def _label_hourly(points, tz):
    result = []
    for pt in points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        h = dt.hour
        result.append({"ts_ms": pt["ts_ms"], "label": f"{h % 12 or 12}{'a' if h < 12 else 'p'}", "kwh": pt["kwh"]})
    return result


def _aggregate_weekly(daily_points, tz):
    """Bucket daily kWh into Sun-Sat weeks; return up to 5 most recent weeks."""
    by_week = {}
    for pt in daily_points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        days_since_sunday = (dt.weekday() + 1) % 7
        week_start = (dt - datetime.timedelta(days=days_since_sunday)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        ts_ms = int(week_start.timestamp() * 1000)
        by_week[ts_ms] = by_week.get(ts_ms, 0.0) + pt["kwh"]
    result = []
    for ts_ms in sorted(by_week)[-5:]:
        dt = datetime.datetime.fromtimestamp(ts_ms / 1000, tz=tz)
        result.append({"ts_ms": ts_ms, "label": f"{dt.month}/{dt.day}", "kwh": round(by_week[ts_ms], 2)})
    return result


def _aggregate_monthly(points, tz):
    """Bucket kWh into calendar months; return up to 12 most recent."""
    by_month = {}
    for pt in points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        key = (dt.year, dt.month)
        by_month[key] = by_month.get(key, 0.0) + pt["kwh"]
    result = []
    for year, month in sorted(by_month)[-12:]:
        month_start = datetime.datetime(year, month, 1, tzinfo=tz)
        result.append({
            "ts_ms": int(month_start.timestamp() * 1000),
            "label": _MONTH_ABBR[month],
            "kwh": round(by_month[(year, month)], 2),
        })
    return result


def _aggregate_yearly(points, tz):
    """Bucket kWh into calendar years."""
    by_year = {}
    for pt in points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        by_year[dt.year] = by_year.get(dt.year, 0.0) + pt["kwh"]
    result = []
    for year in sorted(by_year):
        year_start = datetime.datetime(year, 1, 1, tzinfo=tz)
        result.append({"ts_ms": int(year_start.timestamp() * 1000), "label": str(year), "kwh": round(by_year[year], 2)})
    return result


async def handle_api_array_chart(request):
    range_str = request.rel_url.query.get("range", "today")
    date_str = request.rel_url.query.get("date", "")

    if not _inverters:
        return web.Response(
            text=json.dumps({"range": range_str, "points": [], "total_kwh": 0}),
            content_type="application/json",
        )

    power_ids = [inv["entity_id"] for inv in _inverters]
    kw_ids = {inv["entity_id"] for inv in _inverters if inv.get("power_unit") == "kW"}
    min_avg_w = float(storage.get_settings().get("min_avg_w", _MIN_AVG_W))

    try:
        tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc

    now = datetime.datetime.now(tz)

    if range_str == "today":
        if date_str:
            try:
                d = datetime.datetime.strptime(date_str, "%Y-%m-%d")
                local_day = d.replace(tzinfo=tz)
            except Exception:
                local_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            local_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = local_day.astimezone(datetime.timezone.utc)
        end_utc = (local_day + datetime.timedelta(days=1)).astimezone(datetime.timezone.utc)
        raw = await ha_api.get_array_stats_chart(power_ids, kw_ids, start_utc, end_utc, "hour", tz, min_avg_w)
        points = _pad_hourly(_label_hourly(raw, tz), local_day, tz, now)

    elif range_str == "week":
        # Last 5 Sun-Sat weeks (current partial + 4 prior)
        days_since_sunday = (now.weekday() + 1) % 7
        this_sunday = (now - datetime.timedelta(days=days_since_sunday)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        start_local = this_sunday - datetime.timedelta(weeks=4)
        start_utc = start_local.astimezone(datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        raw = await ha_api.get_array_stats_chart(power_ids, kw_ids, start_utc, end_utc, "day", tz, min_avg_w)
        points = _aggregate_weekly(raw, tz)

    elif range_str == "month":
        # Current month + previous 11 (12 months total)
        month = now.month - 11
        year = now.year
        while month <= 0:
            month += 12
            year -= 1
        start_local = datetime.datetime(year, month, 1, tzinfo=tz)
        start_utc = start_local.astimezone(datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        raw = await ha_api.get_array_stats_chart(power_ids, kw_ids, start_utc, end_utc, "month", tz, min_avg_w)
        points = _aggregate_monthly(raw, tz)

    else:  # year
        # All available years (up to 10 years back as a reasonable cap)
        start_local = datetime.datetime(max(now.year - 10, 2015), 1, 1, tzinfo=tz)
        start_utc = start_local.astimezone(datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        raw = await ha_api.get_array_stats_chart(power_ids, kw_ids, start_utc, end_utc, "month", tz, min_avg_w)
        points = _aggregate_yearly(raw, tz)

    total_kwh = round(sum(p["kwh"] for p in points), 2)

    return web.Response(
        text=json.dumps({"range": range_str, "points": points, "total_kwh": total_kwh}),
        content_type="application/json",
    )


def _grid_point_zero():
    return {"import_kwh": 0.0, "export_kwh": 0.0, "solar_kwh": 0.0, "consumed_solar_kwh": 0.0}


async def handle_api_grid_chart(request):
    range_str = request.rel_url.query.get("range", "today")
    date_str  = request.rel_url.query.get("date", "")

    import_id   = _grid_entities.get("import_id")
    import_unit = _grid_entities.get("import_unit", "kWh")
    export_id   = _grid_entities.get("export_id")
    export_unit = _grid_entities.get("export_unit", "kWh")
    has_export  = bool(export_id)

    empty = web.Response(
        text=json.dumps({"range": range_str, "has_export": has_export,
                         "import_total": 0, "export_total": 0, "points": []}),
        content_type="application/json",
    )
    if not import_id and not export_id:
        return empty

    # Split channel panels share their inverter's Energy Dashboard source, so dedupe.
    solar_energy_ids = list(dict.fromkeys(inv["array_energy_entity_id"] for inv in _inverters
                                          if inv.get("array_energy_entity_id")))
    solar_wh_eids = {inv["array_energy_entity_id"] for inv in _inverters
                     if inv.get("array_energy_entity_id") and inv.get("array_energy_unit") == "Wh"}

    try:
        tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc

    now = datetime.datetime.now(tz)

    if range_str == "today":
        if date_str:
            try:
                d = datetime.datetime.strptime(date_str, "%Y-%m-%d")
                local_day = d.replace(tzinfo=tz)
            except Exception:
                local_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        else:
            local_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start_utc = local_day.astimezone(datetime.timezone.utc)
        end_utc   = (local_day + datetime.timedelta(days=1)).astimezone(datetime.timezone.utc)
        period    = "hour"
    elif range_str == "week":
        days_since_sunday = (now.weekday() + 1) % 7
        this_sunday = (now - datetime.timedelta(days=days_since_sunday)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        start_utc = (this_sunday - datetime.timedelta(weeks=4)).astimezone(datetime.timezone.utc)
        end_utc   = now.astimezone(datetime.timezone.utc)
        period    = "day"
        local_day = None
    elif range_str == "month":
        m, y = now.month - 11, now.year
        while m <= 0:
            m += 12; y -= 1
        start_utc = datetime.datetime(y, m, 1, tzinfo=tz).astimezone(datetime.timezone.utc)
        end_utc   = now.astimezone(datetime.timezone.utc)
        period    = "month"
        local_day = None
    else:  # year
        start_utc = datetime.datetime(max(now.year - 10, 2015), 1, 1, tzinfo=tz).astimezone(
            datetime.timezone.utc)
        end_utc   = now.astimezone(datetime.timezone.utc)
        period    = "month"
        local_day = None

    raw = await ha_api.get_grid_stats_chart(
        import_id, import_unit, export_id, export_unit,
        solar_energy_ids, solar_wh_eids,
        start_utc, end_utc, period,
    )

    points = []
    if range_str == "today":
        by_hour = {}
        for pt in raw:
            dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
            by_hour[dt.hour] = pt
        max_hour = now.hour if local_day.date() == now.date() else 23
        for h in range(max_hour + 1):
            label = f"{h % 12 or 12}{'a' if h < 12 else 'p'}"
            ts_ms = int(local_day.replace(hour=h).timestamp() * 1000)
            p = dict(by_hour.get(h, _grid_point_zero()))
            p["label"] = label; p["ts_ms"] = ts_ms
            points.append(p)

    elif range_str == "week":
        by_week: dict = {}
        for pt in raw:
            dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
            d_off = (dt.weekday() + 1) % 7
            wk = int((dt - datetime.timedelta(days=d_off)).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
            acc = by_week.setdefault(wk, _grid_point_zero())
            for k in acc:
                acc[k] = round(acc[k] + pt.get(k, 0.0), 3)
        for wk in sorted(by_week)[-5:]:
            dt = datetime.datetime.fromtimestamp(wk / 1000, tz=tz)
            p = dict(by_week[wk]); p["label"] = f"{dt.month}/{dt.day}"; p["ts_ms"] = wk
            points.append(p)

    elif range_str == "month":
        by_month: dict = {}
        for pt in raw:
            dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
            key = (dt.year, dt.month)
            acc = by_month.setdefault(key, _grid_point_zero())
            for k in acc:
                acc[k] = round(acc[k] + pt.get(k, 0.0), 3)
        for (yr, mo) in sorted(by_month)[-12:]:
            ts_ms = int(datetime.datetime(yr, mo, 1, tzinfo=tz).timestamp() * 1000)
            p = dict(by_month[(yr, mo)]); p["label"] = _MONTH_ABBR[mo]; p["ts_ms"] = ts_ms
            points.append(p)

    else:  # year
        by_year: dict = {}
        for pt in raw:
            dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
            acc = by_year.setdefault(dt.year, _grid_point_zero())
            for k in acc:
                acc[k] = round(acc[k] + pt.get(k, 0.0), 3)
        for yr in sorted(by_year):
            ts_ms = int(datetime.datetime(yr, 1, 1, tzinfo=tz).timestamp() * 1000)
            p = dict(by_year[yr]); p["label"] = str(yr); p["ts_ms"] = ts_ms
            points.append(p)

    return web.Response(
        text=json.dumps({
            "range": range_str,
            "has_export": has_export,
            "import_total": round(sum(p["import_kwh"] for p in points), 2),
            "export_total": round(sum(p["export_kwh"] for p in points), 2),
            "points": points,
        }),
        content_type="application/json",
    )


def _bat_zero():
    return {"charged_kwh": 0.0, "discharged_kwh": 0.0}


def _aggregate_battery_weekly(daily_points, tz):
    by_week: dict = {}
    for pt in daily_points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        d_off = (dt.weekday() + 1) % 7
        wk = int((dt - datetime.timedelta(days=d_off)).replace(
            hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        acc = by_week.setdefault(wk, _bat_zero())
        acc["charged_kwh"]    = round(acc["charged_kwh"]    + pt.get("charged_kwh", 0.0), 3)
        acc["discharged_kwh"] = round(acc["discharged_kwh"] + pt.get("discharged_kwh", 0.0), 3)
    result = []
    for wk in sorted(by_week)[-5:]:
        dt = datetime.datetime.fromtimestamp(wk / 1000, tz=tz)
        p = dict(by_week[wk]); p["label"] = f"{dt.month}/{dt.day}"; p["ts_ms"] = wk
        result.append(p)
    return result


def _aggregate_battery_monthly(daily_points, tz):
    by_month: dict = {}
    for pt in daily_points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        key = (dt.year, dt.month)
        acc = by_month.setdefault(key, _bat_zero())
        acc["charged_kwh"]    = round(acc["charged_kwh"]    + pt.get("charged_kwh", 0.0), 3)
        acc["discharged_kwh"] = round(acc["discharged_kwh"] + pt.get("discharged_kwh", 0.0), 3)
    result = []
    for (yr, mo) in sorted(by_month)[-12:]:
        ts_ms = int(datetime.datetime(yr, mo, 1, tzinfo=tz).timestamp() * 1000)
        p = dict(by_month[(yr, mo)]); p["label"] = _MONTH_ABBR[mo]; p["ts_ms"] = ts_ms
        result.append(p)
    return result


def _aggregate_battery_yearly(daily_points, tz):
    by_year: dict = {}
    for pt in daily_points:
        dt = datetime.datetime.fromtimestamp(pt["ts_ms"] / 1000, tz=tz)
        acc = by_year.setdefault(dt.year, _bat_zero())
        acc["charged_kwh"]    = round(acc["charged_kwh"]    + pt.get("charged_kwh", 0.0), 3)
        acc["discharged_kwh"] = round(acc["discharged_kwh"] + pt.get("discharged_kwh", 0.0), 3)
    result = []
    for yr in sorted(by_year):
        ts_ms = int(datetime.datetime(yr, 1, 1, tzinfo=tz).timestamp() * 1000)
        p = dict(by_year[yr]); p["label"] = str(yr); p["ts_ms"] = ts_ms
        result.append(p)
    return result


async def handle_api_battery_status(request):
    if not _batteries:
        return web.Response(
            text=json.dumps({"batteries": []}),
            content_type="application/json",
        )

    entity_ids = []
    for bat in _batteries:
        for key in ("power_entity_id", "soc_entity_id", "mode_entity_id"):
            eid = bat.get(key)
            if eid:
                entity_ids.append(eid)

    states = await ha_api.get_entity_states_batch(entity_ids)
    today_kwh = await ha_api.get_battery_today_kwh(_batteries, _ha_tz)
    invert_global = storage.get_settings().get("invert_battery_power", False)

    result_list = []
    for bat in _batteries:
        power_w = 0.0
        direction = "idle"
        power_eid = bat.get("power_entity_id")
        if power_eid and power_eid in states:
            raw = states[power_eid].get("state", "unavailable")
            if raw not in ("unavailable", "unknown"):
                try:
                    val = float(raw)
                    if bat.get("power_unit") == "kW":
                        val *= 1000
                    if invert_global or bat.get("invert_power", False):
                        val = -val
                    # HA Standard: positive = discharging, negative = charging
                    if val > 10:
                        direction = "discharging"
                        power_w = val
                    elif val < -10:
                        direction = "charging"
                        power_w = abs(val)
                    else:
                        direction = "idle"
                        power_w = 0.0
                except (ValueError, TypeError):
                    pass

        soc_pct = None
        soc_eid = bat.get("soc_entity_id")
        if soc_eid and soc_eid in states:
            raw = states[soc_eid].get("state", "unavailable")
            if raw not in ("unavailable", "unknown"):
                try:
                    soc_pct = round(float(raw), 1)
                except (ValueError, TypeError):
                    pass

        mode = None
        mode_eid = bat.get("mode_entity_id")
        if mode_eid and mode_eid in states:
            raw = states[mode_eid].get("state", "")
            if raw and raw not in ("unavailable", "unknown"):
                mode = raw

        result_list.append({
            "idx": bat["idx"],
            "name": bat["name"],
            "soc_pct": soc_pct,
            "power_w": round(power_w, 0),
            "direction": direction,
            "today_charged_kwh": today_kwh.get(bat.get("charge_energy_id"), 0.0),
            "today_discharged_kwh": today_kwh.get(bat.get("discharge_energy_id"), 0.0),
            "mode": mode,
        })

    return web.Response(
        text=json.dumps({"batteries": result_list}),
        content_type="application/json",
    )


async def handle_api_battery_chart(request):
    idx = int(request.rel_url.query.get("idx", "0"))
    range_str = request.rel_url.query.get("range", "today")
    date_str = request.rel_url.query.get("date", "")

    bat = next((b for b in _batteries if b["idx"] == idx), None)
    if not bat:
        return web.Response(
            text=json.dumps({"range": range_str, "type": "soc", "points": []}),
            content_type="application/json",
        )

    try:
        tz = zoneinfo.ZoneInfo(_ha_tz) if _ha_tz else datetime.timezone.utc
    except Exception:
        tz = datetime.timezone.utc

    now = datetime.datetime.now(tz)

    if range_str == "today":
        if not date_str:
            date_str = now.strftime("%Y-%m-%d")
        soc_eid = bat.get("soc_entity_id")
        if not soc_eid:
            return web.Response(
                text=json.dumps({"range": range_str, "type": "soc", "points": []}),
                content_type="application/json",
            )
        points = await ha_api.get_battery_soc_history(soc_eid, date_str, _ha_tz)
        return web.Response(
            text=json.dumps({"range": range_str, "type": "soc", "points": points}),
            content_type="application/json",
        )

    charge_id    = bat.get("charge_energy_id")
    charge_unit  = bat.get("charge_unit", "kWh")
    discharge_id = bat.get("discharge_energy_id")
    discharge_unit = bat.get("discharge_unit", "kWh")

    if range_str == "week":
        days_since_sunday = (now.weekday() + 1) % 7
        this_sunday = (now - datetime.timedelta(days=days_since_sunday)).replace(
            hour=0, minute=0, second=0, microsecond=0)
        start_utc = (this_sunday - datetime.timedelta(weeks=4)).astimezone(datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        period = "day"
    elif range_str == "month":
        m, y = now.month - 11, now.year
        while m <= 0:
            m += 12; y -= 1
        start_utc = datetime.datetime(y, m, 1, tzinfo=tz).astimezone(datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        period = "month"
    else:  # year
        start_utc = datetime.datetime(max(now.year - 10, 2015), 1, 1, tzinfo=tz).astimezone(
            datetime.timezone.utc)
        end_utc = now.astimezone(datetime.timezone.utc)
        period = "month"

    raw = await ha_api.get_battery_stats_chart(
        charge_id, charge_unit, discharge_id, discharge_unit,
        start_utc, end_utc, period,
    )

    if range_str == "week":
        points = _aggregate_battery_weekly(raw, tz)
    elif range_str == "month":
        points = _aggregate_battery_monthly(raw, tz)
    else:
        points = _aggregate_battery_yearly(raw, tz)

    return web.Response(
        text=json.dumps({
            "range": range_str,
            "type": "kwh",
            "points": points,
            "charged_total":    round(sum(p["charged_kwh"] for p in points), 2),
            "discharged_total": round(sum(p["discharged_kwh"] for p in points), 2),
        }),
        content_type="application/json",
    )


async def handle_api_weather(request):
    data = await ha_api.get_weather_forecast(_ha_tz)
    return web.Response(text=json.dumps(data), content_type="application/json")


async def handle_api_about(request):
    ha_version = await ha_api.get_ha_version()
    mode = "Docker" if os.environ.get("HA_BASE_URL") else "Supervisor"
    return web.Response(
        text=json.dumps({
            "version": VERSION,
            "ha_version": ha_version,
            "mode": mode,
            "inverters_found": len(_inverters),
            "ha_tz": _ha_tz,
        }),
        content_type="application/json",
    )


async def handle_api_debug(request):
    """Solar/battery/integration debug info for issue reporting. No sensitive data is included."""
    mode = "Docker" if os.environ.get("HA_BASE_URL") else "Supervisor"
    debug = await ha_api.get_debug_info()
    debug["solar_sentinel_version"] = VERSION
    debug["mode"] = mode
    debug["inverters_discovered"] = len(_inverters)
    debug["panels"] = [
        {k: inv.get(k) for k in ("entity_id", "energy_entity_id", "channel", "power_unit")}
        for inv in _inverters
    ]
    debug["grid_entities"] = _grid_entities
    return web.Response(
        text=json.dumps(debug, indent=2),
        content_type="application/json",
    )


# ── HTML template injection ───────────────────────────────────────────────

def _build_html(base: str) -> str:
    with open("/app/index.html", "r", encoding="utf-8") as f:
        template = f.read()
    return (template
            .replace("{{BASE}}", base)
            .replace("{{VERSION}}", VERSION)
            .replace("{{TS}}", _STARTUP_TS))


# ── Startup and app wiring ────────────────────────────────────────────────

async def on_startup(app):
    asyncio.ensure_future(refresh_loop())


def main():
    app = web.Application()
    app.on_startup.append(on_startup)

    app.router.add_get("/",                       handle_index)
    app.router.add_get("/icon.png",               handle_icon)
    app.router.add_get("/app.css",                handle_app_css)
    app.router.add_get("/app.js",                 handle_app_js)
    app.router.add_get("/state.js",               handle_state_js)
    app.router.add_get("/utils.js",               handle_utils_js)
    app.router.add_get("/arc.js",                 handle_arc_js)
    app.router.add_get("/charts.js",              handle_charts_js)
    app.router.add_get("/panels.js",              handle_panels_js)
    app.router.add_get("/layout.js",              handle_layout_js)
    app.router.add_get("/mobile.js",              handle_mobile_js)
    app.router.add_get("/mobile.css",             handle_mobile_css)
    app.router.add_get("/api/panels",             handle_api_panels)
    app.router.add_get("/api/sun",                handle_api_sun)
    app.router.add_get("/api/history",            handle_api_history)
    app.router.add_get("/api/layout",             handle_api_layout_get)
    app.router.add_post("/api/layout",            handle_api_layout_post)
    app.router.add_get("/api/settings",           handle_api_settings_get)
    app.router.add_post("/api/settings",          handle_api_settings_post)
    app.router.add_post("/api/rename",             handle_api_rename)
    app.router.add_post("/api/rediscover",        handle_api_rediscover)
    app.router.add_get("/api/about",              handle_api_about)
    app.router.add_get("/api/debug",              handle_api_debug)
    app.router.add_get("/api/grid",               handle_api_grid_get)
    app.router.add_post("/api/grid",              handle_api_grid_post)
    app.router.add_get("/api/panel_detail",       handle_api_panel_detail)
    app.router.add_get("/api/panel_chart",        handle_api_panel_chart)
    app.router.add_get("/api/array_chart",        handle_api_array_chart)
    app.router.add_get("/api/grid_chart",         handle_api_grid_chart)
    app.router.add_get("/api/battery_status",     handle_api_battery_status)
    app.router.add_get("/api/battery_chart",      handle_api_battery_chart)
    app.router.add_get("/api/weather",            handle_api_weather)

    port = int(os.environ.get("INGRESS_PORT", 8100))
    _LOGGER.info("Solar Sentinel v%s starting on port %d", VERSION, port)
    web.run_app(app, host="0.0.0.0", port=port)


if __name__ == "__main__":
    main()
