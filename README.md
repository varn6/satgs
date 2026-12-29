# satgs — Automated Linux Weather Satellite Ground Station

Automated orbital pass predictor, scheduler daemon, and SatDump / `rtl_sdr` wrapper built for an **RTL-SDR Blog V3** + bundled **V-dipole antenna kit** on Linux.

Targets active 137 MHz weather satellites (**Meteor-M2-4** and **Meteor-M2-3** LRPT), automatically handling:
- Daily CelesTrak TLE caching & Skyfield pass prediction
- Single-SDR overlap conflict resolution (by priority & peak elevation)
- Both `record` mode (`rtl_sdr` → offline `satdump` with automatic **72k → 80k** fallback and baseband cleanup) and `live` mode (`satdump live`)
- Optional SatNOGS DB active-frequency checks (for when Meteor switches between `137.9` and `137.1 MHz`)
- Self-describing `pass_meta.json` sidecars + SQLite pass history (`data/passes.db`)

---

## 1. Linux SDR Prerequisites

### Install RTL-SDR tools & blacklist the DVB-T kernel driver
```bash
sudo apt update
sudo apt install -y rtl-sdr usbutils

# Prevent Linux's DVB-T TV driver from claiming the RTL-SDR dongle
sudo tee /etc/modprobe.d/blacklist-rtlsdr.conf <<'EOF'
blacklist dvb_usb_rtl28xxu
blacklist rtl2832
blacklist rtl2830
EOF

# Unload immediately (or reboot) and replug the dongle
sudo rmmod dvb_usb_rtl28xxu 2>/dev/null || true
```

### Install SatDump
Download the latest Linux `.deb` release (or AppImage / build from source) from the official SatDump releases page:
- https://github.com/SatDump/SatDump/releases

Verify both tools work:
```bash
rtl_test -t
satdump --help
```

---

## 2. Dipole Kit Setup (137 MHz V-Dipole)

Using the RTL-SDR Blog V3 dipole kit:
1. Extend both telescoping arms to **~53 cm** each (quarter-wave for 137.5 MHz).
2. Spread the two arms to a **120° V**.
3. Mount the V **horizontally** (parallel to the ground), about 0.5–1.5 m above the ground, outdoors with a clear sky view.
4. Point the open/closed axis of the V **North–South** (polar-orbiting satellites fly N↔S).

---

## 3. Install & Configure `satgs`

```bash
cd sat-groundstation
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"

cp config.example.toml config.toml
# Edit config.toml to set your latitude, longitude, and elevation_m
```

---

## 4. Usage

Check drivers, binaries, and config:
```bash
.venv/bin/satgs -c config.toml doctor
```

Download fresh TLEs from CelesTrak and view upcoming passes:
```bash
.venv/bin/satgs -c config.toml sync-tles
.venv/bin/satgs -c config.toml predict --hours 48 --local
```

Check whether Meteor-M2-3 / M2-4 are currently on `137.9` or `137.1 MHz` in SatNOGS DB:
```bash
.venv/bin/satgs -c config.toml check-freq
```

Dry-run a manual capture (prints exact `rtl_sdr` / `satdump` commands without touching hardware):
```bash
.venv/bin/satgs -c config.toml capture "METEOR-M2 4" --duration 30 --dry-run
```

Run the continuous scheduler daemon:
```bash
.venv/bin/satgs -c config.toml daemon
```

Inspect captured pass history:
```bash
.venv/bin/satgs -c config.toml history
```

---

## 5. Run Automatically on Boot (`systemd`)

```bash
sudo cp deploy/satgs.service /etc/systemd/system/satgs@.service
sudo systemctl daemon-reload
sudo systemctl enable --now satgs@$USER
journalctl -u satgs@$USER -f
```

---

## Capture Output Layout

Each captured pass gets its own folder under `data/captures/<pass_id>/`:
```text
data/captures/20261229T181204Z_59051_METEOR_M2_4/
├── capture.log          # Full rtl_sdr + satdump stdout/stderr
├── pass_meta.json       # AOS/MAX/LOS, elevation, azimuth, N->S direction, images
└── decoded/             # SatDump output products & RGB/IR PNGs
```

