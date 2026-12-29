"""TLE downloading, caching, and optional SatNOGS DB active-frequency lookup."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Iterable
import urllib.error
import urllib.request

LOGGER = logging.getLogger(__name__)
USER_AGENT = "satgs/0.1.0 (+https://github.com/local/satgs)"


@dataclass(frozen=True)
class TLERecord:
    name: str
    line1: str
    line2: str
    norad_id: int

    def to_text(self) -> str:
        return f"{self.name}\n{self.line1}\n{self.line2}\n"


def parse_norad_id(line1: str) -> int:
    """Extract the 5-digit NORAD catalog ID from TLE line 1."""
    if not line1.startswith("1 ") or len(line1) < 7:
        raise ValueError(f"Invalid TLE line 1: {line1!r}")
    token = line1[2:7].strip()
    return int(token)


def parse_tle_text(text: str) -> dict[int, TLERecord]:
    """Parse 3-line (or 2-line) TLE text into a mapping of norad_id -> TLERecord."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    records: dict[int, TLERecord] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("1 ") and i + 1 < len(lines) and lines[i + 1].startswith("2 "):
            line1, line2 = line, lines[i + 1]
            norad_id = parse_norad_id(line1)
            records[norad_id] = TLERecord(
                name=f"NORAD-{norad_id}",
                line1=line1,
                line2=line2,
                norad_id=norad_id,
            )
            i += 2
        elif (
            i + 2 < len(lines)
            and lines[i + 1].startswith("1 ")
            and lines[i + 2].startswith("2 ")
        ):
            name, line1, line2 = line, lines[i + 1], lines[i + 2]
            norad_id = parse_norad_id(line1)
            records[norad_id] = TLERecord(
                name=name,
                line1=line1,
                line2=line2,
                norad_id=norad_id,
            )
            i += 3
        else:
            i += 1
    return records


def save_tle_cache(records: dict[int, TLERecord], cache_file: Path) -> None:
    """Atomically write TLE records to disk."""
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cache_file.with_suffix(cache_file.suffix + ".tmp")
    content = "".join(rec.to_text() for rec in sorted(records.values(), key=lambda r: r.norad_id))
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(cache_file)


def load_tle_cache(cache_file: Path) -> dict[int, TLERecord]:
    """Load cached TLE records from disk."""
    if not cache_file.is_file():
        return {}
    return parse_tle_text(cache_file.read_text(encoding="utf-8"))


def cache_age_hours(cache_file: Path, now_utc: datetime | None = None) -> float | None:
    """Return age of TLE cache in hours, or None if missing."""
    if not cache_file.is_file():
        return None
    now = now_utc or datetime.now(timezone.utc)
    mtime = datetime.fromtimestamp(cache_file.stat().st_mtime, tz=timezone.utc)
    return max(0.0, (now - mtime).total_seconds() / 3600.0)


def fetch_tles(
    urls: Iterable[str],
    cache_file: Path,
    timeout: float = 15.0,
) -> dict[int, TLERecord]:
    """Download TLEs from one or more URLs and persist merged results to cache_file."""
    merged: dict[int, TLERecord] = {}
    errors: list[str] = []

    for url in urls:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            parsed = parse_tle_text(body)
            LOGGER.info("Fetched %d TLEs from %s", len(parsed), url)
            merged.update(parsed)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            LOGGER.warning("Failed to fetch TLEs from %s: %s", url, exc)
            errors.append(f"{url}: {exc}")

    if not merged:
        raise RuntimeError(f"Could not fetch any TLEs ({'; '.join(errors)})")

    save_tle_cache(merged, cache_file)
    return merged


def ensure_fresh_tles(
    urls: Iterable[str],
    cache_file: Path,
    max_age_hours: float = 12.0,
    force: bool = False,
    timeout: float = 15.0,
) -> dict[int, TLERecord]:
    """Return fresh TLEs, refreshing from network when stale or missing."""
    age = cache_age_hours(cache_file)
    if not force and age is not None and age < max_age_hours:
        cached = load_tle_cache(cache_file)
        if cached:
            LOGGER.debug("Using cached TLEs (age %.1fh): %s", age, cache_file)
            return cached

    try:
        return fetch_tles(urls, cache_file, timeout=timeout)
    except RuntimeError:
        cached = load_tle_cache(cache_file)
        if cached:
            LOGGER.warning(
                "TLE refresh failed; falling back to stale cache (age %.1fh)",
                age if age is not None else -1.0,
            )
            return cached
        raise


def fetch_satnogs_lrpt_frequency(
    norad_id: int,
    timeout: float = 10.0,
) -> int | None:
    """Query SatNOGS DB for an active 137 MHz LRPT downlink frequency (Hz).

    Meteor-M2 operators occasionally switch between 137.9 MHz and 137.1 MHz.
    Returns the active downlink frequency in Hz if found, else None.
    """
    url = (
        "https://db.satnogs.org/api/transmitters/"
        f"?satellite__norad_cat_id={norad_id}&alive=true&status=active&format=json"
    )
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("SatNOGS DB lookup failed for NORAD %d: %s", norad_id, exc)
        return None

    for tx in payload:
        downlink = tx.get("downlink_low")
        if not isinstance(downlink, int):
            continue
        desc = str(tx.get("description", "")).upper()
        mode = str(tx.get("mode", "")).upper()
        if 137_000_000 <= downlink <= 138_000_000 and (
            "LRPT" in desc or "OQPSK" in mode or "QPSK" in mode
        ):
            LOGGER.info(
                "SatNOGS DB reports NORAD %d active LRPT downlink at %.3f MHz (%s)",
                norad_id,
                downlink / 1e6,
                tx.get("description", ""),
            )
            return downlink
    return None

