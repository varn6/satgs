"""Orbital pass prediction and conflict resolution using Skyfield."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re

from skyfield.api import EarthSatellite, load, wgs84

from .config import GroundStationConfig, SatelliteConfig
from .tle import TLERecord

LOGGER = logging.getLogger(__name__)
_TIMESCALE = None


def _get_timescale():
    global _TIMESCALE
    if _TIMESCALE is None:
        # builtin=True uses Skyfield's bundled earth-orientation tables so
        # predictions work offline with zero network downloads.
        _TIMESCALE = load.timescale(builtin=True)
    return _TIMESCALE


def _slugify(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_")


def _pass_direction(aos_az: float, los_az: float) -> str:
    """Classify pass as N->S (descending) or S->N (ascending) from rise/set azimuths."""
    aos_north = aos_az <= 90.0 or aos_az >= 270.0
    los_south = 90.0 < los_az < 270.0
    if aos_north and los_south:
        return "N->S"
    if (not aos_north) and (not los_south):
        return "S->N"
    # Fallback using cos(azimuth) difference
    import math

    return "N->S" if math.cos(math.radians(aos_az)) > math.cos(math.radians(los_az)) else "S->N"


@dataclass(frozen=True)
class SatellitePass:
    satellite: SatelliteConfig
    aos_utc: datetime
    max_utc: datetime
    los_utc: datetime
    max_elevation_deg: float
    aos_azimuth_deg: float
    max_azimuth_deg: float
    los_azimuth_deg: float
    direction: str

    @property
    def duration_s(self) -> int:
        return max(1, int(round((self.los_utc - self.aos_utc).total_seconds())))

    @property
    def pass_id(self) -> str:
        stamp = self.aos_utc.strftime("%Y%m%dT%H%M%SZ")
        return f"{stamp}_{self.satellite.norad_id}_{_slugify(self.satellite.name)}"


def predict_passes_for_satellite(
    sat_cfg: SatelliteConfig,
    tle: TLERecord,
    latitude: float,
    longitude: float,
    elevation_m: float,
    start_utc: datetime,
    end_utc: datetime,
    aos_elevation_deg: float = 5.0,
    min_max_elevation_deg: float = 30.0,
) -> list[SatellitePass]:
    """Compute passes for a single satellite over [start_utc, end_utc]."""
    ts = _get_timescale()
    observer = wgs84.latlon(latitude, longitude, elevation_m=elevation_m)
    sat = EarthSatellite(tle.line1, tle.line2, sat_cfg.name, ts)

    t0 = ts.from_datetime(start_utc.astimezone(timezone.utc))
    t1 = ts.from_datetime(end_utc.astimezone(timezone.utc))

    times, events = sat.find_events(observer, t0, t1, altitude_degrees=aos_elevation_deg)
    difference = sat - observer

    passes: list[SatellitePass] = []
    current_aos = None
    current_max = None

    for ti, ev in zip(times, events):
        if ev == 0:  # Rise above aos_elevation_deg
            current_aos = ti
            current_max = None
        elif ev == 1:  # Culmination (max elevation)
            if current_aos is None:
                # Pass was already above horizon at start_utc
                current_aos = t0
            current_max = ti
        elif ev == 2:  # Set below aos_elevation_deg
            if current_aos is None:
                current_aos = t0
            if current_max is None:
                current_max = current_aos
            t_aos, t_max, t_los = current_aos, current_max, ti
            current_aos = None
            current_max = None

            aos_alt, aos_az, _ = difference.at(t_aos).altaz()
            max_alt, max_az, _ = difference.at(t_max).altaz()
            los_alt, los_az, _ = difference.at(t_los).altaz()

            # Check actual peak in case pass started mid-pass before t0
            peak_el = max(aos_alt.degrees, max_alt.degrees, los_alt.degrees)
            if peak_el < min_max_elevation_deg:
                continue

            aos_dt = t_aos.utc_datetime()
            max_dt = t_max.utc_datetime()
            los_dt = t_los.utc_datetime()
            if los_dt <= aos_dt:
                continue

            passes.append(
                SatellitePass(
                    satellite=sat_cfg,
                    aos_utc=aos_dt,
                    max_utc=max_dt,
                    los_utc=los_dt,
                    max_elevation_deg=round(peak_el, 1),
                    aos_azimuth_deg=round(aos_az.degrees, 1),
                    max_azimuth_deg=round(max_az.degrees, 1),
                    los_azimuth_deg=round(los_az.degrees, 1),
                    direction=_pass_direction(aos_az.degrees, los_az.degrees),
                )
            )

    return passes


def predict_passes(
    config: GroundStationConfig,
    tles: dict[int, TLERecord],
    start_utc: datetime | None = None,
    hours: float = 24.0,
) -> list[SatellitePass]:
    """Predict passes for all enabled satellites in config."""
    start = (start_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    end = start + timedelta(hours=hours)

    all_passes: list[SatellitePass] = []
    for sat_cfg in config.enabled_satellites:
        tle = tles.get(sat_cfg.norad_id)
        if tle is None:
            LOGGER.warning(
                "No TLE found for %s (NORAD %d); skipping",
                sat_cfg.name,
                sat_cfg.norad_id,
            )
            continue

        sat_passes = predict_passes_for_satellite(
            sat_cfg=sat_cfg,
            tle=tle,
            latitude=config.station.latitude,
            longitude=config.station.longitude,
            elevation_m=config.station.elevation_m,
            start_utc=start,
            end_utc=end,
            aos_elevation_deg=config.scheduler.aos_elevation_deg,
            min_max_elevation_deg=config.scheduler.min_max_elevation_deg,
        )
        all_passes.extend(sat_passes)

    all_passes.sort(key=lambda p: p.aos_utc)
    return all_passes


def passes_overlap(a: SatellitePass, b: SatellitePass, padding_seconds: int = 0) -> bool:
    """Return True if two passes overlap when accounting for capture padding."""
    pad = timedelta(seconds=padding_seconds)
    a_start, a_end = a.aos_utc - pad, a.los_utc + pad
    b_start, b_end = b.aos_utc - pad, b.los_utc + pad
    return a_start < b_end and b_start < a_end


def resolve_conflicts(
    passes: list[SatellitePass],
    padding_seconds: int = 0,
) -> tuple[list[SatellitePass], list[SatellitePass]]:
    """Select non-overlapping passes prioritizing (satellite.priority, max_elevation_deg).

    Returns (scheduled_passes, skipped_passes), both sorted chronologically by AOS.
    """
    ranked = sorted(
        passes,
        key=lambda p: (p.satellite.priority, p.max_elevation_deg, -p.aos_utc.timestamp()),
        reverse=True,
    )
    scheduled: list[SatellitePass] = []
    skipped: list[SatellitePass] = []

    for candidate in ranked:
        if any(passes_overlap(candidate, kept, padding_seconds) for kept in scheduled):
            skipped.append(candidate)
        else:
            scheduled.append(candidate)

    scheduled.sort(key=lambda p: p.aos_utc)
    skipped.sort(key=lambda p: p.aos_utc)
    return scheduled, skipped

