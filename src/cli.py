"""Command-line interface for satgs."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path
import shutil
import subprocess
import sys

from . import __version__
from .capture import capture_pass
from .config import GroundStationConfig, load_config
from .predictor import SatellitePass, predict_passes, resolve_conflicts
from .scheduler import GroundStationScheduler
from .store import PassStore
from .tle import (
    cache_age_hours,
    ensure_fresh_tles,
    fetch_satnogs_lrpt_frequency,
    fetch_tles,
)


def _format_local_or_utc(dt_utc: datetime, use_local: bool) -> str:
    if use_local:
        local_dt = dt_utc.astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M:%S %Z")
    return dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")


def cmd_sync_tles(cfg: GroundStationConfig, _args: argparse.Namespace) -> int:
    records = fetch_tles(cfg.tle_urls, cfg.paths.tle_cache_file)
    print(f"Saved {len(records)} TLEs to {cfg.paths.tle_cache_file}")
    for sat in cfg.satellites:
        status = "FOUND" if sat.norad_id in records else "MISSING"
        print(f"  - {sat.name} (NORAD {sat.norad_id}): {status}")
    return 0


def cmd_predict(cfg: GroundStationConfig, args: argparse.Namespace) -> int:
    tles = ensure_fresh_tles(
        urls=cfg.tle_urls,
        cache_file=cfg.paths.tle_cache_file,
        max_age_hours=cfg.scheduler.tle_refresh_hours,
        force=args.refresh,
    )
    passes = predict_passes(cfg, tles, hours=args.hours)
    scheduled, skipped = resolve_conflicts(
        passes, padding_seconds=cfg.scheduler.padding_seconds
    )
    skipped_ids = {p.pass_id for p in skipped}

    print(
        f"Station: {cfg.station.name} "
        f"({cfg.station.latitude:.4f}, {cfg.station.longitude:.4f}, {cfg.station.elevation_m:.0f}m) | "
        f"Min peak: {cfg.scheduler.min_max_elevation_deg:.0f} deg | Window: {args.hours:g}h"
    )
    if not passes:
        print("No qualifying passes found in this window.")
        return 0

    header = (
        f"{'AOS':<24} {'Dur':>5} {'MaxEl':>6} {'Dir':>5} "
        f"{'Az(AOS->LOS)':>14} {'Freq(MHz)':>10} {'Satellite':<15} {'State'}"
    )
    print(header)
    print("-" * len(header))
    for p in passes:
        state = "CONFLICT" if p.pass_id in skipped_ids else "SCHEDULED"
        dur_str = f"{p.duration_s // 60}m{p.duration_s % 60:02d}s"
        az_str = f"{p.aos_azimuth_deg:5.1f}->{p.los_azimuth_deg:5.1f}"
        print(
            f"{_format_local_or_utc(p.aos_utc, args.local):<24} "
            f"{dur_str:>5} {p.max_elevation_deg:5.1f}° {p.direction:>5} "
            f"{az_str:>14} {p.satellite.frequency_hz / 1e6:10.3f} "
            f"{p.satellite.name:<15} {state}"
        )
    print(f"\nTotal: {len(scheduled)} scheduled, {len(skipped)} skipped due to overlap.")
    return 0


def cmd_check_freq(cfg: GroundStationConfig, _args: argparse.Namespace) -> int:
    print("Querying SatNOGS DB for active 137 MHz LRPT transmitters...")
    for sat in cfg.enabled_satellites:
        detected = fetch_satnogs_lrpt_frequency(sat.norad_id)
        cfg_mhz = sat.frequency_hz / 1e6
        if detected is None:
            print(
                f"  - {sat.name} (NORAD {sat.norad_id}): no active LRPT found in SatNOGS DB "
                f"(config uses {cfg_mhz:.3f} MHz)"
            )
        else:
            det_mhz = detected / 1e6
            match = "MATCH" if detected == sat.frequency_hz else "DIFFERS"
            print(
                f"  - {sat.name} (NORAD {sat.norad_id}): SatNOGS={det_mhz:.3f} MHz, "
                f"config={cfg_mhz:.3f} MHz [{match}]"
            )
    return 0


def cmd_capture(cfg: GroundStationConfig, args: argparse.Namespace) -> int:
    sat = next(
        (
            s
            for s in cfg.satellites
            if s.name.lower() == args.satellite.lower()
            or str(s.norad_id) == args.satellite
        ),
        None,
    )
    if sat is None:
        names = ", ".join(f"{s.name} ({s.norad_id})" for s in cfg.satellites)
        print(f"Unknown satellite {args.satellite!r}. Configured: {names}", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    duration_s = int(args.duration)
    manual_pass = SatellitePass(
        satellite=sat,
        aos_utc=now,
        max_utc=now + timedelta(seconds=duration_s // 2),
        los_utc=now + timedelta(seconds=duration_s),
        max_elevation_deg=90.0,
        aos_azimuth_deg=0.0,
        max_azimuth_deg=0.0,
        los_azimuth_deg=180.0,
        direction="MANUAL",
    )

    store = PassStore(cfg.paths.db_file)
    if not args.dry_run:
        store.record_start(
            manual_pass,
            sat.frequency_hz,
            cfg.scheduler.capture_mode,
            cfg.paths.captures_dir / manual_pass.pass_id,
        )

    result = capture_pass(
        config=cfg,
        sat_pass=manual_pass,
        duration_override_s=duration_s,
        dry_run=args.dry_run,
    )
    if not args.dry_run:
        store.record_result(manual_pass, result)

    print(
        f"Capture {result.pass_id}: status={result.status}, mode={result.mode}, "
        f"pipeline={result.pipeline_used}, images={len(result.images)}, dir={result.output_dir}"
    )
    if result.error:
        print(f"Note: {result.error}")
    return 0 if result.status in {"success", "dry_run", "no_images"} else 1


def cmd_daemon(cfg: GroundStationConfig, args: argparse.Namespace) -> int:
    scheduler = GroundStationScheduler(
        config=cfg,
        dry_run=args.dry_run,
        lookahead_hours=args.lookahead_hours,
    )
    scheduler.run_forever()
    return 0


def cmd_history(cfg: GroundStationConfig, args: argparse.Namespace) -> int:
    store = PassStore(cfg.paths.db_file)
    rows = store.list_recent(limit=args.limit)
    summary = store.summary()
    print(f"Database: {cfg.paths.db_file} | Summary: {summary or 'empty'}")
    if not rows:
        print("No passes recorded yet.")
        return 0

    header = f"{'AOS (UTC)':<22} {'Satellite':<14} {'MaxEl':>6} {'Status':<10} {'Imgs':>4} {'Pipeline':<22}"
    print(header)
    print("-" * len(header))
    for r in rows:
        aos = str(r["aos_utc"])[:19].replace("T", " ")
        print(
            f"{aos:<22} {r['satellite_name']:<14} {r['max_elevation_deg']:5.1f}° "
            f"{r['status']:<10} {r['image_count']:>4} {(r['pipeline_used'] or '-'):<22}"
        )
    return 0


def cmd_doctor(cfg: GroundStationConfig, _args: argparse.Namespace) -> int:
    ok = True
    print(f"satgs {__version__} environment check")
    print("=" * 42)

    # 1. Required CLI binaries
    for binary, required in [
        ("satdump", True),
        ("rtl_sdr", cfg.scheduler.capture_mode == "record"),
        ("rtl_test", False),
        ("rtl_biast", cfg.sdr.bias_tee and cfg.scheduler.capture_mode == "record"),
    ]:
        path = shutil.which(binary)
        if path:
            print(f"[OK]   {binary:<10} -> {path}")
        elif required:
            print(f"[FAIL] {binary:<10} -> not found on PATH (required for mode={cfg.scheduler.capture_mode})")
            ok = False
        else:
            print(f"[WARN] {binary:<10} -> not found (optional)")

    # 2. Check Linux DVB-T kernel module conflict (most common RTL-SDR Linux issue)
    lsmod = shutil.which("lsmod")
    if lsmod:
        proc = subprocess.run([lsmod], capture_output=True, text=True, check=False)
        if "dvb_usb_rtl28xxu" in proc.stdout:
            print(
                "[FAIL] kernel     -> dvb_usb_rtl28xxu is loaded! Blacklist it in "
                "/etc/modprobe.d/blacklist-rtlsdr.conf"
            )
            ok = False
        else:
            print("[OK]   kernel     -> dvb_usb_rtl28xxu is not claiming the dongle")

    # 3. Check USB dongle visibility
    lsusb = shutil.which("lsusb")
    if lsusb:
        proc = subprocess.run([lsusb], capture_output=True, text=True, check=False)
        if "0bda:2838" in proc.stdout or "0bda:2832" in proc.stdout:
            print("[OK]   usb        -> RTL2832U / RTL-SDR dongle detected")
        else:
            print("[WARN] usb        -> no RTL2832U (0bda:2838) detected via lsusb")

    # 4. TLE cache status
    age = cache_age_hours(cfg.paths.tle_cache_file)
    if age is None:
        print(f"[WARN] tles       -> cache missing ({cfg.paths.tle_cache_file}); run `satgs sync-tles`")
    else:
        print(f"[OK]   tles       -> {cfg.paths.tle_cache_file} (age {age:.1f}h)")

    print("=" * 42)
    print("Result:", "READY" if ok else "ACTION NEEDED (see [FAIL] items above)")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="satgs",
        description="Automated Linux weather satellite ground station for RTL-SDR + SatDump",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.toml",
        help="Path to TOML configuration file (default: config.toml)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"satgs {__version__}",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_sync = sub.add_parser("sync-tles", help="Download fresh TLEs from CelesTrak")
    p_sync.set_defaults(func=cmd_sync_tles)

    p_pred = sub.add_parser("predict", help="Show upcoming satellite passes")
    p_pred.add_argument("--hours", type=float, default=24.0, help="Lookahead hours (default: 24)")
    p_pred.add_argument("--local", action="store_true", help="Display timestamps in local timezone")
    p_pred.add_argument("--refresh", action="store_true", help="Force TLE refresh before predicting")
    p_pred.set_defaults(func=cmd_predict)

    p_freq = sub.add_parser(
        "check-freq",
        help="Check SatNOGS DB for current active Meteor LRPT frequencies",
    )
    p_freq.set_defaults(func=cmd_check_freq)

    p_cap = sub.add_parser("capture", help="Manually trigger an immediate capture test")
    p_cap.add_argument("satellite", help="Satellite name or NORAD ID (e.g. 'METEOR-M2 4' or 59051)")
    p_cap.add_argument("--duration", type=int, default=60, help="Capture duration in seconds (default: 60)")
    p_cap.add_argument("--dry-run", action="store_true", help="Print commands without executing")
    p_cap.set_defaults(func=cmd_capture)

    p_daemon = sub.add_parser("daemon", help="Run the continuous pass scheduler daemon")
    p_daemon.add_argument("--dry-run", action="store_true", help="Log planned commands without recording")
    p_daemon.add_argument("--lookahead-hours", type=float, default=24.0, help="Pass search horizon (hours)")
    p_daemon.set_defaults(func=cmd_daemon)

    p_hist = sub.add_parser("history", help="Show recent captured passes from SQLite")
    p_hist.add_argument("--limit", type=int, default=20, help="Max rows to display")
    p_hist.set_defaults(func=cmd_history)

    p_doc = sub.add_parser("doctor", help="Check RTL-SDR drivers, SatDump, and config")
    p_doc.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    try:
        cfg = load_config(args.config)
    except Exception as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    return int(args.func(cfg, args))


if __name__ == "__main__":
    raise SystemExit(main())

