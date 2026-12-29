"""Configuration loading and validation for satgs."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import tomllib


@dataclass(frozen=True)
class StationConfig:
    name: str
    latitude: float
    longitude: float
    elevation_m: float = 0.0


@dataclass(frozen=True)
class PathsConfig:
    data_dir: Path
    tle_cache_file: Path
    db_file: Path
    captures_dir: Path


@dataclass(frozen=True)
class SDRConfig:
    source: str = "rtlsdr"
    device_index: int = 0
    sample_rate: int = 1_024_000
    gain: float = 42.0
    bias_tee: bool = False
    ppm_correction: int = 0
    dc_block: bool = True


@dataclass(frozen=True)
class SchedulerConfig:
    min_max_elevation_deg: float = 30.0
    aos_elevation_deg: float = 5.0
    tle_refresh_hours: float = 12.0
    capture_mode: str = "record"  # "record" or "live"
    delete_baseband_on_success: bool = True
    padding_seconds: int = 10
    check_satnogs_frequency: bool = False


@dataclass(frozen=True)
class SatelliteConfig:
    name: str
    norad_id: int
    frequency_hz: int
    pipeline: str
    enabled: bool = True
    fallback_pipelines: tuple[str, ...] = ()
    priority: int = 0
    extra_args: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroundStationConfig:
    station: StationConfig
    paths: PathsConfig
    sdr: SDRConfig
    scheduler: SchedulerConfig
    tle_urls: tuple[str, ...]
    satellites: tuple[SatelliteConfig, ...]
    config_path: Path | None = None

    @property
    def enabled_satellites(self) -> list[SatelliteConfig]:
        return [s for s in self.satellites if s.enabled]


def _resolve_path(base_dir: Path, raw_path: str) -> Path:
    p = Path(raw_path).expanduser()
    if p.is_absolute():
        return p
    return (base_dir / p).resolve()


def load_config(path: str | Path) -> GroundStationConfig:
    """Load and validate a TOML ground station config file."""
    cfg_path = Path(path).expanduser().resolve()
    if not cfg_path.is_file():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")

    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)

    base_dir = cfg_path.parent

    st_raw = raw.get("station", {})
    lat = float(st_raw["latitude"])
    lon = float(st_raw["longitude"])
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"station.latitude must be between -90 and 90, got {lat}")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"station.longitude must be between -180 and 180, got {lon}")

    station = StationConfig(
        name=str(st_raw.get("name", "satgs-station")),
        latitude=lat,
        longitude=lon,
        elevation_m=float(st_raw.get("elevation_m", 0.0)),
    )

    p_raw = raw.get("paths", {})
    data_dir = _resolve_path(base_dir, str(p_raw.get("data_dir", "./data")))
    paths = PathsConfig(
        data_dir=data_dir,
        tle_cache_file=_resolve_path(
            base_dir, str(p_raw.get("tle_cache_file", str(data_dir / "tles.txt")))
        ),
        db_file=_resolve_path(
            base_dir, str(p_raw.get("db_file", str(data_dir / "passes.db")))
        ),
        captures_dir=_resolve_path(
            base_dir, str(p_raw.get("captures_dir", str(data_dir / "captures")))
        ),
    )

    sdr_raw = raw.get("sdr", {})
    sample_rate = int(sdr_raw.get("sample_rate", 1_024_000))
    if sample_rate <= 0:
        raise ValueError(f"sdr.sample_rate must be positive, got {sample_rate}")
    sdr = SDRConfig(
        source=str(sdr_raw.get("source", "rtlsdr")),
        device_index=int(sdr_raw.get("device_index", 0)),
        sample_rate=sample_rate,
        gain=float(sdr_raw.get("gain", 42.0)),
        bias_tee=bool(sdr_raw.get("bias_tee", False)),
        ppm_correction=int(sdr_raw.get("ppm_correction", 0)),
        dc_block=bool(sdr_raw.get("dc_block", True)),
    )

    sch_raw = raw.get("scheduler", {})
    capture_mode = str(sch_raw.get("capture_mode", "record")).lower()
    if capture_mode not in {"live", "record"}:
        raise ValueError(
            f"scheduler.capture_mode must be 'live' or 'record', got {capture_mode!r}"
        )
    min_max_el = float(sch_raw.get("min_max_elevation_deg", 30.0))
    aos_el = float(sch_raw.get("aos_elevation_deg", 5.0))
    if not (0.0 <= aos_el < 90.0):
        raise ValueError(f"scheduler.aos_elevation_deg must be in [0, 90), got {aos_el}")
    if not (aos_el <= min_max_el <= 90.0):
        raise ValueError(
            f"scheduler.min_max_elevation_deg ({min_max_el}) must be >= aos_elevation_deg ({aos_el}) and <= 90"
        )

    scheduler = SchedulerConfig(
        min_max_elevation_deg=min_max_el,
        aos_elevation_deg=aos_el,
        tle_refresh_hours=float(sch_raw.get("tle_refresh_hours", 12.0)),
        capture_mode=capture_mode,
        delete_baseband_on_success=bool(sch_raw.get("delete_baseband_on_success", True)),
        padding_seconds=int(sch_raw.get("padding_seconds", 10)),
        check_satnogs_frequency=bool(sch_raw.get("check_satnogs_frequency", False)),
    )

    tle_raw = raw.get("tle", {})
    tle_urls = tuple(
        str(u)
        for u in tle_raw.get(
            "urls",
            ["https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle"],
        )
    )

    sats_raw = raw.get("satellites", [])
    if not sats_raw:
        raise ValueError("At least one [[satellites]] entry is required in config")

    satellites: list[SatelliteConfig] = []
    for entry in sats_raw:
        satellites.append(
            SatelliteConfig(
                name=str(entry["name"]),
                norad_id=int(entry["norad_id"]),
                frequency_hz=int(entry["frequency_hz"]),
                pipeline=str(entry["pipeline"]),
                enabled=bool(entry.get("enabled", True)),
                fallback_pipelines=tuple(str(p) for p in entry.get("fallback_pipelines", [])),
                priority=int(entry.get("priority", 0)),
                extra_args=tuple(str(a) for a in entry.get("extra_args", [])),
            )
        )

    return GroundStationConfig(
        station=station,
        paths=paths,
        sdr=sdr,
        scheduler=scheduler,
        tle_urls=tle_urls,
        satellites=tuple(satellites),
        config_path=cfg_path,
    )

