"""Approximate driving time from home to a job's city.

Two free, keyless services do the work: OpenStreetMap Nominatim turns a place
name into coordinates, and the public OSRM server routes between two points.
Results are cached per city in the drive_times table of jobs.db, so a city
costs two requests the first time it is seen and nothing afterwards.

drive_times.source records how a row came about:
  osrm        computed by OSRM
  manual      set by hand (CLI or Web UI); never overwritten automatically
  unresolved  Nominatim found no such place; not retried
  failed      a network or service error; retried by the next backfill
  origin      the home location's coordinates (row key ORIGIN_KEY)
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any

import requests
from loguru import logger

if TYPE_CHECKING:
    from job_search.core.config import DriveTimeConfig
    from job_search.core.database import DatabaseManager

ORIGIN_KEY = "__origin__"

# Final sources: a cached row with one of these is used as it is.
_SETTLED = frozenset({"osrm", "manual", "unresolved"})

_COUNTRY_NAMES = frozenset({"germany", "deutschland"})

# A location that names no single place to drive to.
_NO_PLACE = frozenset({
    "remote", "european union", "european economic", "europe", "emea", "dach",
    "worldwide",
    *_COUNTRY_NAMES,
})

_STATES = frozenset({
    "baden-württemberg", "baden-wurttemberg", "bavaria", "bayern", "berlin",
    "brandenburg", "bremen", "hamburg", "hesse", "hessen",
    "lower saxony", "niedersachsen", "mecklenburg-western pomerania",
    "mecklenburg-vorpommern", "north rhine-westphalia", "nordrhein-westfalen",
    "rhineland-palatinate", "rheinland-pfalz", "saarland", "saxony", "sachsen",
    "saxony-anhalt", "sachsen-anhalt", "schleswig-holstein", "thuringia",
    "thüringen",
})
# Berlin, Hamburg and Bremen are cities as well as states.
_CITY_STATES = frozenset({"berlin", "hamburg", "bremen"})

_AREA_AFFIXES = ("greater ", " metropolitan area", " metropolitan region", " area", " region")

# Nominatim's usage policy: at most one request per second.
_NOMINATIM_INTERVAL = 1.1
_lock = threading.Lock()
_last_nominatim = 0.0


def _strip_area(part: str) -> str:
    lowered = part.lower()
    for affix in _AREA_AFFIXES:
        if affix.startswith(" ") and lowered.endswith(affix):
            part, lowered = part[: -len(affix)], lowered[: -len(affix)]
        elif not affix.startswith(" ") and lowered.startswith(affix):
            part, lowered = part[len(affix):], lowered[len(affix):]
    return part.strip()


def normalize_city(formatted_location: str | None) -> str | None:
    """Reduce a LinkedIn location to a cache key, or None when it names no place.

    "Wesel, North Rhine-Westphalia, Germany" -> "wesel|north rhine-westphalia"
    "Greater Munich Metropolitan Area"       -> "munich"
    "Hesse, Germany" / "Germany" / "Remote"   -> None
    """
    if not formatted_location:
        return None
    parts = [p.strip() for p in str(formatted_location).split(",") if p.strip()]
    if parts and parts[-1].lower() in _COUNTRY_NAMES:
        parts = parts[:-1]
    if not parts:
        return None
    city = _strip_area(parts[0])
    lowered = city.lower()
    if not city or lowered in _NO_PLACE:
        return None
    if len(parts) == 1 and lowered in _STATES and lowered not in _CITY_STATES:
        return None
    rest = [p.lower() for p in parts[1:2]]
    return "|".join([lowered, *rest])


def geocode_query(city_key: str, formatted_location: str | None) -> str:
    """The text sent to Nominatim for a city key."""
    parts = [p for p in city_key.split("|") if p]
    query = ", ".join(parts)
    if formatted_location and "germany" in formatted_location.lower():
        query += ", Germany"
    return query


def _nominatim_wait() -> None:
    global _last_nominatim
    gap = time.monotonic() - _last_nominatim
    if gap < _NOMINATIM_INTERVAL:
        time.sleep(_NOMINATIM_INTERVAL - gap)
    _last_nominatim = time.monotonic()


def geocode(query: str, cfg: DriveTimeConfig) -> tuple[float, float] | None:
    """(lat, lon) for a place name, or None when Nominatim does not know it.

    Network and HTTP errors raise; the caller records them as 'failed'.
    """
    _nominatim_wait()
    resp = requests.get(
        cfg.nominatim_url,
        params={"q": query, "format": "json", "limit": 1},
        headers={"User-Agent": cfg.user_agent},
        timeout=cfg.timeout_seconds,
    )
    resp.raise_for_status()
    hits = resp.json()
    if not hits:
        return None
    return float(hits[0]["lat"]), float(hits[0]["lon"])


def route(
    origin: tuple[float, float], dest: tuple[float, float], cfg: DriveTimeConfig,
) -> tuple[int, float]:
    """(minutes, km) by car, with the traffic factor applied to the time."""
    (olat, olon), (dlat, dlon) = origin, dest
    url = f"{cfg.osrm_url}/{olon},{olat};{dlon},{dlat}"
    resp = requests.get(
        url,
        params={"overview": "false"},
        headers={"User-Agent": cfg.user_agent},
        timeout=cfg.timeout_seconds,
    )
    resp.raise_for_status()
    data: dict[str, Any] = resp.json()
    if data.get("code") != "Ok" or not data.get("routes"):
        raise RuntimeError(f"OSRM returned {data.get('code')!r}")
    best = data["routes"][0]
    minutes = round(best["duration"] / 60.0 * cfg.traffic_factor)
    return minutes, round(best["distance"] / 1000.0, 1)


def _origin(db: DatabaseManager, cfg: DriveTimeConfig) -> tuple[float, float]:
    row = db.get_drive_time(ORIGIN_KEY)
    # A changed origin in config invalidates the cached coordinates.
    if row and row.get("lat") is not None and row.get("display") == cfg.origin:
        return row["lat"], row["lon"]
    coords = geocode(cfg.origin, cfg)
    if coords is None:
        raise RuntimeError(f"Could not geocode drive_time.origin {cfg.origin!r}")
    db.upsert_drive_time(ORIGIN_KEY, cfg.origin, None, lat=coords[0], lon=coords[1],
                         source="origin")
    return coords


def ensure(
    db: DatabaseManager,
    cfg: DriveTimeConfig,
    city_key: str | None,
    formatted_location: str | None = None,
) -> int | None:
    """Drive minutes for a city, computing and caching them when missing.

    Never raises: a failure is logged and stored as 'failed' so a later
    backfill retries it.
    """
    if not cfg.enabled or not city_key:
        return None
    cached = db.get_drive_time(city_key)
    if cached and cached["source"] in _SETTLED:
        return cached["minutes"]

    display = formatted_location or city_key
    with _lock:
        # Another thread may have resolved it while this one waited.
        cached = db.get_drive_time(city_key)
        if cached and cached["source"] in _SETTLED:
            return cached["minutes"]
        try:
            origin = _origin(db, cfg)
            dest = geocode(geocode_query(city_key, formatted_location), cfg)
            if dest is None:
                logger.info("Drive time: no geocode match for {!r}", display)
                db.upsert_drive_time(city_key, display, None, source="unresolved")
                return None
            minutes, km = route(origin, dest, cfg)
        except Exception as exc:
            logger.warning("Drive time lookup failed for {!r}: {}", display, exc)
            db.upsert_drive_time(city_key, display, None, source="failed")
            return None
        db.upsert_drive_time(city_key, display, minutes, km=km,
                             lat=dest[0], lon=dest[1], source="osrm")
        logger.debug("Drive time {!r}: {} min, {} km", display, minutes, km)
        return minutes


def backfill(
    db: DatabaseManager, cfg: DriveTimeConfig, scope: str | None = "wide",
    limit: int | None = None,
) -> int:
    """Resolve cities that have no drive time yet. Returns how many succeeded."""
    if not cfg.enabled:
        return 0
    done = 0
    for city_key, formatted in db.get_locations_missing_drive_time(scope=scope, limit=limit):
        if ensure(db, cfg, city_key, formatted) is not None:
            done += 1
    return done


def set_manual(db: DatabaseManager, city_key: str, minutes: int,
               display: str | None = None) -> None:
    db.upsert_drive_time(city_key, display or city_key, int(minutes), source="manual")


def format_minutes(minutes: int | None) -> str:
    """180 -> '3h00'; None -> '?'."""
    if minutes is None:
        return "?"
    hours, mins = divmod(int(minutes), 60)
    return f"{hours}h{mins:02d}"
