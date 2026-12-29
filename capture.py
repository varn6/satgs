"""SatDump and rtl_sdr capture/decode orchestration with automatic pipeline fallback."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import shutil
import subprocess
from typing import Sequence

from .config import GroundStationConfig, SDRConfig
from .predictor import SatellitePass
from .tle import fetch_satnogs_lrpt_frequency

LOGGER = logging.getLogger(__name__)
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
MIN_VALID_IMAGE_BYTES = 4096


@dataclass(frozen=True)
class CaptureResult:
    pass_id: str
    satellite_name: str
    norad_id: int
    frequency_hz: int
    mode: str
    pipeline_used: str | None
    status: str  # "success", "no_images", "failed", "dry_run"
    output_dir: Path
    images: tuple[Path, ...]
    duration_s: int
    error: str | None = None


def build_rtlsdr_record_cmd(
    sdr: SDRConfig,
    frequency_hz: int,
    duration_s: int,
    output_u8_path: Path,
) -> list[str]:
    """Build an `rtl_sdr` command to record raw unsigned 8-bit IQ for duration_s."""
    total_samples = int(sdr.sample_rate) * max(1, int(duration_s))
    cmd = [
        "rtl_sdr",
        "-d",
        str(sdr.device_index),
        "-f",
        str(int(frequency_hz)),
        "-s",
        str(int(sdr.sample_rate)),
        "-g",
        f"{sdr.gain:g}",
    ]
    if sdr.ppm_correction != 0:
        cmd.extend(["-p", str(int(sdr.ppm_correction))])
    cmd.extend(["-n", str(total_samples), str(output_u8_path)])
    return cmd


def build_satdump_offline_cmd(
    pipeline: str,
    baseband_path: Path,
    output_dir: Path,
    sdr: SDRConfig,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build an offline `satdump` baseband decoding command."""
    cmd = [
        "satdump",
        pipeline,
        "baseband",
        str(baseband_path),
        str(output_dir),
        "--samplerate",
        str(int(sdr.sample_rate)),
        "--baseband_format",
        "u8",
    ]
    if sdr.dc_block:
        cmd.append("--dc_block")
    cmd.extend(extra_args)
    return cmd


def build_satdump_live_cmd(
    pipeline: str,
    output_dir: Path,
    sdr: SDRConfig,
    frequency_hz: int,
    duration_s: int,
    extra_args: Sequence[str] = (),
) -> list[str]:
    """Build a `satdump live` command for direct SDR demodulation."""
    cmd = [
        "satdump",
        "live",
        pipeline,
        str(output_dir),
        "--source",
        sdr.source,
        "--samplerate",
        str(int(sdr.sample_rate)),
        "--frequency",
        str(int(frequency_hz)),
        "--gain",
        f"{sdr.gain:g}",
        "--timeout",
        str(max(1, int(duration_s))),
        "--finish_processing",
    ]
    if sdr.dc_block:
        cmd.append("--dc_block")
    if sdr.bias_tee:
        cmd.append("--bias")
    cmd.extend(extra_args)
    return cmd


def find_decoded_images(directory: Path) -> list[Path]:
    """Find non-trivial decoded satellite image files under directory."""
    if not directory.exists():
        return []
    images: list[Path] = []
    for path in sorted(directory.rglob("*")):
        if (
            path.is_file()
            and path.suffix.lower() in IMAGE_EXTENSIONS
            and path.stat().st_size >= MIN_VALID_IMAGE_BYTES
        ):
            images.append(path)
    return images


def _set_bias_tee(device_index: int, enabled: bool) -> None:
    """Toggle RTL-SDR Blog V3 4.5V bias tee using rtl_biast if installed."""
    biast = shutil.which("rtl_biast")
    if not biast:
        LOGGER.warning(
            "sdr.bias_tee=true in record mode, but `rtl_biast` was not found on PATH"
        )
        return
    flag = "1" if enabled else "0"
    subprocess.run(
        [biast, "-d", str(device_index), "-b", flag],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def _run_logged(cmd: list[str], log_file: Path, timeout_s: int | None = None) -> int:
    """Run a subprocess, appending stdout/stderr to log_file, returning exit code."""
    LOGGER.info("Running: %s", " ".join(cmd))
    with log_file.open("a", encoding="utf-8") as log_fh:
        log_fh.write(f"\n=== {datetime.now(timezone.utc).isoformat()} ===\n")
        log_fh.write(f"$ {' '.join(cmd)}\n")
        log_fh.flush()
        proc = subprocess.run(
            cmd,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            timeout=timeout_s,
            check=False,
        )
    return proc.returncode


def _write_pass_metadata(
    sat_pass: SatellitePass,
    result: CaptureResult,
) -> None:
    """Write a self-describing pass_meta.json sidecar for downstream tooling/UI."""
    meta = {
        "pass_id": sat_pass.pass_id,
        "satellite": sat_pass.satellite.name,
        "norad_id": sat_pass.satellite.norad_id,
        "aos_utc": sat_pass.aos_utc.isoformat(),
        "max_utc": sat_pass.max_utc.isoformat(),
        "los_utc": sat_pass.los_utc.isoformat(),
        "max_elevation_deg": sat_pass.max_elevation_deg,
        "aos_azimuth_deg": sat_pass.aos_azimuth_deg,
        "max_azimuth_deg": sat_pass.max_azimuth_deg,
        "los_azimuth_deg": sat_pass.los_azimuth_deg,
        "direction": sat_pass.direction,
        "frequency_hz": result.frequency_hz,
        "capture_mode": result.mode,
        "pipeline_used": result.pipeline_used,
        "status": result.status,
        "duration_s": result.duration_s,
        "images": [str(p.relative_to(result.output_dir)) for p in result.images],
        "error": result.error,
        "recorded_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    meta_path = result.output_dir / "pass_meta.json"
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")


def resolve_capture_frequency(
    config: GroundStationConfig,
    sat_pass: SatellitePass,
) -> int:
    """Return configured frequency, optionally overridden by live SatNOGS DB lookup."""
    freq = sat_pass.satellite.frequency_hz
    if config.scheduler.check_satnogs_frequency:
        detected = fetch_satnogs_lrpt_frequency(sat_pass.satellite.norad_id)
        if detected is not None:
            return detected
    return freq


def capture_pass(
    config: GroundStationConfig,
    sat_pass: SatellitePass,
    duration_override_s: int | None = None,
    dry_run: bool = False,
) -> CaptureResult:
    """Execute capture and decoding for a single satellite pass."""
    sat = sat_pass.satellite
    pad = config.scheduler.padding_seconds
    duration_s = (
        int(duration_override_s)
        if duration_override_s is not None
        else sat_pass.duration_s + 2 * pad
    )
    frequency_hz = resolve_capture_frequency(config, sat_pass)
    mode = config.scheduler.capture_mode

    pass_dir = config.paths.captures_dir / sat_pass.pass_id
    decoded_dir = pass_dir / "decoded"
    log_file = pass_dir / "capture.log"

    if dry_run:
        if mode == "live":
            cmd = build_satdump_live_cmd(
                pipeline=sat.pipeline,
                output_dir=decoded_dir,
                sdr=config.sdr,
                frequency_hz=frequency_hz,
                duration_s=duration_s,
                extra_args=sat.extra_args,
            )
            LOGGER.info("[DRY RUN] %s", " ".join(cmd))
        else:
            u8_path = pass_dir / "baseband.u8"
            rec_cmd = build_rtlsdr_record_cmd(config.sdr, frequency_hz, duration_s, u8_path)
            dec_cmd = build_satdump_offline_cmd(
                sat.pipeline, u8_path, decoded_dir, config.sdr, sat.extra_args
            )
            LOGGER.info("[DRY RUN] record: %s", " ".join(rec_cmd))
            LOGGER.info("[DRY RUN] decode: %s", " ".join(dec_cmd))
        return CaptureResult(
            pass_id=sat_pass.pass_id,
            satellite_name=sat.name,
            norad_id=sat.norad_id,
            frequency_hz=frequency_hz,
            mode=mode,
            pipeline_used=sat.pipeline,
            status="dry_run",
            output_dir=pass_dir,
            images=(),
            duration_s=duration_s,
        )

    pass_dir.mkdir(parents=True, exist_ok=True)
    decoded_dir.mkdir(parents=True, exist_ok=True)

    try:
        if mode == "live":
            result = _capture_live(
                config, sat_pass, frequency_hz, duration_s, pass_dir, decoded_dir, log_file
            )
        else:
            result = _capture_record_and_decode(
                config, sat_pass, frequency_hz, duration_s, pass_dir, decoded_dir, log_file
            )
    except Exception as exc:
        LOGGER.exception("Capture failed for %s", sat_pass.pass_id)
        result = CaptureResult(
            pass_id=sat_pass.pass_id,
            satellite_name=sat.name,
            norad_id=sat.norad_id,
            frequency_hz=frequency_hz,
            mode=mode,
            pipeline_used=None,
            status="failed",
            output_dir=pass_dir,
            images=(),
            duration_s=duration_s,
            error=str(exc),
        )

    _write_pass_metadata(sat_pass, result)
    return result


def _capture_live(
    config: GroundStationConfig,
    sat_pass: SatellitePass,
    frequency_hz: int,
    duration_s: int,
    pass_dir: Path,
    decoded_dir: Path,
    log_file: Path,
) -> CaptureResult:
    sat = sat_pass.satellite
    if not shutil.which("satdump"):
        raise RuntimeError("`satdump` binary not found on PATH")

    cmd = build_satdump_live_cmd(
        pipeline=sat.pipeline,
        output_dir=decoded_dir,
        sdr=config.sdr,
        frequency_hz=frequency_hz,
        duration_s=duration_s,
        extra_args=sat.extra_args,
    )
    # Allow extra grace time after --timeout so SatDump can finish product generation
    rc = _run_logged(cmd, log_file, timeout_s=duration_s + 300)
    images = tuple(find_decoded_images(decoded_dir))

    if images:
        status = "success"
        err = None
    elif rc != 0:
        status = "failed"
        err = f"satdump exited with code {rc} (see {log_file})"
    else:
        status = "no_images"
        err = "Pass completed cleanly, but no images were decoded"

    return CaptureResult(
        pass_id=sat_pass.pass_id,
        satellite_name=sat.name,
        norad_id=sat.norad_id,
        frequency_hz=frequency_hz,
        mode="live",
        pipeline_used=sat.pipeline if images else None,
        status=status,
        output_dir=pass_dir,
        images=images,
        duration_s=duration_s,
        error=err,
    )


def _capture_record_and_decode(
    config: GroundStationConfig,
    sat_pass: SatellitePass,
    frequency_hz: int,
    duration_s: int,
    pass_dir: Path,
    decoded_dir: Path,
    log_file: Path,
) -> CaptureResult:
    sat = sat_pass.satellite
    if not shutil.which("rtl_sdr"):
        raise RuntimeError("`rtl_sdr` binary not found on PATH (install rtl-sdr package)")
    if not shutil.which("satdump"):
        raise RuntimeError("`satdump` binary not found on PATH")

    baseband_path = pass_dir / "baseband.u8"
    rec_cmd = build_rtlsdr_record_cmd(config.sdr, frequency_hz, duration_s, baseband_path)

    if config.sdr.bias_tee:
        _set_bias_tee(config.sdr.device_index, True)
    try:
        rec_rc = _run_logged(rec_cmd, log_file, timeout_s=duration_s + 60)
    finally:
        if config.sdr.bias_tee:
            _set_bias_tee(config.sdr.device_index, False)

    if rec_rc != 0 or not baseband_path.is_file() or baseband_path.stat().st_size == 0:
        return CaptureResult(
            pass_id=sat_pass.pass_id,
            satellite_name=sat.name,
            norad_id=sat.norad_id,
            frequency_hz=frequency_hz,
            mode="record",
            pipeline_used=None,
            status="failed",
            output_dir=pass_dir,
            images=(),
            duration_s=duration_s,
            error=f"rtl_sdr failed (rc={rec_rc}); see {log_file}",
        )

    # Try primary pipeline first, then fallbacks (e.g. 72k -> 80k LRPT)
    pipelines_to_try = [sat.pipeline, *sat.fallback_pipelines]
    winning_pipeline: str | None = None
    images: tuple[Path, ...] = ()

    for idx, pipeline in enumerate(pipelines_to_try):
        attempt_dir = decoded_dir if idx == 0 else pass_dir / f"decoded_{pipeline}"
        attempt_dir.mkdir(parents=True, exist_ok=True)
        dec_cmd = build_satdump_offline_cmd(
            pipeline=pipeline,
            baseband_path=baseband_path,
            output_dir=attempt_dir,
            sdr=config.sdr,
            extra_args=sat.extra_args,
        )
        _run_logged(dec_cmd, log_file, timeout_s=900)
        found = tuple(find_decoded_images(attempt_dir))
        if found:
            winning_pipeline = pipeline
            images = found
            LOGGER.info(
                "Decoded %d image(s) for %s using pipeline %s",
                len(found),
                sat.name,
                pipeline,
            )
            break
        LOGGER.info(
            "Pipeline %s produced 0 images for %s; trying next fallback if any",
            pipeline,
            sat.name,
        )

    if images and config.scheduler.delete_baseband_on_success:
        try:
            baseband_path.unlink()
            LOGGER.info("Deleted baseband %s after successful decode", baseband_path)
        except OSError as exc:
            LOGGER.warning("Could not delete baseband %s: %s", baseband_path, exc)

    return CaptureResult(
        pass_id=sat_pass.pass_id,
        satellite_name=sat.name,
        norad_id=sat.norad_id,
        frequency_hz=frequency_hz,
        mode="record",
        pipeline_used=winning_pipeline,
        status="success" if images else "no_images",
        output_dir=pass_dir,
        images=images,
        duration_s=duration_s,
        error=None if images else f"No images decoded across {pipelines_to_try}; baseband kept at {baseband_path}",
    )

