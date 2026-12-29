"""Automated pass scheduler daemon."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import signal
import threading

from .capture import CaptureResult, capture_pass
from .config import GroundStationConfig
from .predictor import SatellitePass, predict_passes, resolve_conflicts
from .store import PassStore
from .tle import ensure_fresh_tles

LOGGER = logging.getLogger(__name__)


class GroundStationScheduler:
    """Continuously monitors orbital passes and triggers automated captures."""

    def __init__(
        self,
        config: GroundStationConfig,
        dry_run: bool = False,
        lookahead_hours: float = 24.0,
    ) -> None:
        self.config = config
        self.dry_run = dry_run
        self.lookahead_hours = lookahead_hours
        self.store = PassStore(config.paths.db_file)
        self._stop_event = threading.Event()
        self._captured_ids: set[str] = set()

    def stop(self) -> None:
        LOGGER.info("Shutdown requested; stopping scheduler...")
        self._stop_event.set()

    def install_signal_handlers(self) -> None:
        def _handler(signum, _frame):
            LOGGER.info("Received signal %d", signum)
            self.stop()

        signal.signal(signal.SIGINT, _handler)
        signal.signal(signal.SIGTERM, _handler)

    def next_scheduled_pass(
        self, now_utc: datetime | None = None
    ) -> tuple[SatellitePass | None, list[SatellitePass]]:
        """Refresh TLEs if stale, predict upcoming passes, and resolve conflicts."""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        tles = ensure_fresh_tles(
            urls=self.config.tle_urls,
            cache_file=self.config.paths.tle_cache_file,
            max_age_hours=self.config.scheduler.tle_refresh_hours,
        )
        passes = predict_passes(
            config=self.config,
            tles=tles,
            start_utc=now,
            hours=self.lookahead_hours,
        )
        scheduled, skipped = resolve_conflicts(
            passes, padding_seconds=self.config.scheduler.padding_seconds
        )
        for sp in skipped:
            LOGGER.debug(
                "Skipped conflicting pass %s (max %.1f deg)",
                sp.pass_id,
                sp.max_elevation_deg,
            )

        for candidate in scheduled:
            if candidate.pass_id not in self._captured_ids and candidate.los_utc > now:
                return candidate, scheduled
        return None, scheduled

    def run_once_for_pass(
        self,
        sat_pass: SatellitePass,
        now_utc: datetime | None = None,
    ) -> CaptureResult:
        """Capture a pass immediately, trimming duration if pass is already underway."""
        now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        pad = self.config.scheduler.padding_seconds
        target_end = sat_pass.los_utc + timedelta(seconds=pad)
        remaining_s = max(10, int(round((target_end - now).total_seconds())))

        pass_dir = self.config.paths.captures_dir / sat_pass.pass_id
        if not self.dry_run:
            self.store.record_start(
                sat_pass=sat_pass,
                frequency_hz=sat_pass.satellite.frequency_hz,
                mode=self.config.scheduler.capture_mode,
                output_dir=pass_dir,
            )

        result = capture_pass(
            config=self.config,
            sat_pass=sat_pass,
            duration_override_s=remaining_s,
            dry_run=self.dry_run,
        )
        self._captured_ids.add(sat_pass.pass_id)

        if not self.dry_run:
            self.store.record_result(sat_pass, result)
        return result

    def run_forever(self) -> None:
        """Main daemon loop: sleep until next pass AOS - padding, then capture."""
        self.install_signal_handlers()
        pad = timedelta(seconds=self.config.scheduler.padding_seconds)

        LOGGER.info(
            "Starting satgs daemon for station %r (%.4f, %.4f) mode=%s dry_run=%s",
            self.config.station.name,
            self.config.station.latitude,
            self.config.station.longitude,
            self.config.scheduler.capture_mode,
            self.dry_run,
        )

        while not self._stop_event.is_set():
            try:
                next_pass, scheduled = self.next_scheduled_pass()
            except Exception:
                LOGGER.exception("Failed to compute schedule; retrying in 60s")
                self._stop_event.wait(60.0)
                continue

            if next_pass is None:
                LOGGER.info(
                    "No passes above %.1f deg in the next %.1fh; sleeping 15m",
                    self.config.scheduler.min_max_elevation_deg,
                    self.lookahead_hours,
                )
                self._stop_event.wait(900.0)
                continue

            now = datetime.now(timezone.utc)
            wake_at = next_pass.aos_utc - pad
            wait_s = (wake_at - now).total_seconds()

            if wait_s > 0:
                # Cap sleep at 30 minutes so TLE refreshes & clock drift stay tight
                sleep_s = min(wait_s, 1800.0)
                LOGGER.info(
                    "Next pass: %s (max %.1f deg, %s) AOS %s UTC (in %.1f min, %d queued)",
                    next_pass.satellite.name,
                    next_pass.max_elevation_deg,
                    next_pass.direction,
                    next_pass.aos_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    wait_s / 60.0,
                    len(scheduled),
                )
                self._stop_event.wait(sleep_s)
                continue

            LOGGER.info(
                "Capturing %s (%s) — max %.1f deg, direction %s",
                next_pass.satellite.name,
                next_pass.pass_id,
                next_pass.max_elevation_deg,
                next_pass.direction,
            )
            result = self.run_once_for_pass(next_pass)
            LOGGER.info(
                "Finished %s: status=%s pipeline=%s images=%d",
                result.pass_id,
                result.status,
                result.pipeline_used,
                len(result.images),
            )
            # Brief cooldown so USB RTL-SDR cleanly releases before next pass
            self._stop_event.wait(5.0)

        LOGGER.info("satgs daemon stopped.")

