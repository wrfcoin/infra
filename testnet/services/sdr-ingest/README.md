# SDR Ingest Service — Experimental RTL-SDR Weather Enrichment

> **Status**: EXPERIMENTAL. This service is an enrichment-only contributor, not a blockchain peer. It supplements the core 3-peer testnet with localized weather observations from RTL-SDR hardware.

## Overview

The SDR Ingest service captures RF-transmitted weather observations using an RTL-SDR dongle, normalizes the raw sensor data to WRF schema, and forwards normalized observations to the WRF ingestion endpoint. The service acts as a sensor client, not a network peer.

### Supported Protocols

- **Acurite** — 5n1 sensors (temperature, humidity, battery) — rtl_433 decoder `40`
- **Oregon Scientific** — WGR918/WGR968 and similar (temperature, humidity, pressure, wind) — decoder `12`
- **Fine Offset** — WH1080/WH1081 (temperature, humidity, wind, rain) — decoders `32` (OOK) and `155` (FSK)
- **Fine Offset 915 MHz** — WH24/WH65B arrays, including those sold as Ambient WS-2902 — decoder `78`,
  needs `SDR_FREQUENCY=915M`

Decoder numbers come from rtl_433's own protocol list (`rtl_433 -R help`, or the list in its README).
The live JSON names the decoder in `model` (for example `Acurite-5n1`, `Fineoffset-WHx080`); the
`SDR_PROTOCOLS` filter matches that name by prefix. Observations from other protocols are silently dropped.

## Hardware Requirements

### Minimum Setup

- **RTL-SDR dongle**: DVB-T USB stick (cost: $20–40)
  - Models: RTL2832U-based (e.g., NooElec NESDR Nano Plus, Nooelec NESDR SMArTee XTR)
  - Antenna: 433 MHz dipole or generic monopole
- **Raspberry Pi 4** or x86-64 Linux host (4GB+ RAM recommended)
- **Weatherproof enclosure** (optional, for outdoor deployment)

### Supported Platforms

- **Linux only** — rtl_433 requires libusb and kernel usbfs access
- **Windows/macOS** — not supported in production (rtl_433 support is experimental)
- **WSL2** — requires USB passthrough; see [WSL USB docs](https://learn.microsoft.com/en-us/windows/wsl/connect-usb)

## Usage

### Mode 1: Live RTL-SDR Hardware

```bash
docker-compose -f docker-compose.testnet.yml \
  --profile experimental up sdr-ingest
```

Assumes an RTL-SDR dongle is physically present on the host and accessible via `/dev/bus/usb`.

The service runs `rtl_433 -F json [-d <SDR_DEVICE>] -f <SDR_FREQUENCY> -R 40 -R 12 -R 32 -R 155 -R 78`.

#### One dongle per service

By default compose maps all of `/dev/bus/usb`, so with no `SDR_DEVICE` rtl_433 opens the first RTL dongle
it finds, which could be a dongle meant for something else (for example a 1090 MHz aircraft receiver).
With more than one dongle on the host:

1. Give each dongle its own serial (`rtl_eeprom -d <index> -s <serial>`, then re-plug it).
2. Set `SDR_DEVICE=:<serial>` for this service.
3. Narrow the device mapping to that dongle's node, found with `lsusb` (bus/device numbers):
   `SDR_USB_DEVICE=/dev/bus/usb/<bus>/<device>`. The device number changes when the dongle is re-plugged.

**Environment Variables** (optional):
- `WRF_INGEST_URL` — Target WRF endpoint (default: `http://localhost:8080/ingest`)
- `SDR_POLL_INTERVAL` — Seconds between rtl_433 polls (default: `5`)
- `SDR_PROTOCOLS` — Comma-separated allowed protocols (default: `acurite,oregon,fine_offset`)
- `SDR_OWNER_DEVICE_IDS` — **Required to forward anything.** Comma-separated `<model>:<id>` of your own
  stations, exactly as rtl_433 prints them (for example `Acurite-5n1:1234`). Default empty = forward
  nothing. Lines from any other device are dropped, even when the model is supported. Some sensors pick a
  new id after a battery change; update the list when that happens.
- `SDR_FREQUENCY` — Receive frequency, passed to rtl_433 as `-f` (default: `433.92M`). US Fine Offset /
  Ambient stations (WS-2902 class) transmit at `915M`. One frequency per instance: run a second instance
  with its own dongle to cover both bands.
- `SDR_DEVICE` — Which dongle rtl_433 opens, passed as `-d`: `:<serial>` (recommended; set a serial with
  `rtl_eeprom -s`) or an index such as `0`. Unset = the first dongle found.
- `SDR_DECODERS` — Comma-separated rtl_433 `-R` decoder numbers (default: `40,12,32,155,78`). Set it to
  empty to use rtl_433's default decoder set. `0` is refused, because `-R 0` disables every decoder.
- `SDR_USB_DEVICE` (compose only) — The USB device node mapped into the container (default: all of
  `/dev/bus/usb`).
- `LOG_LEVEL` — `debug|info|warn|error` (default: `info`)

### Mode 2: Fixture File (Development/Testing)

```bash
docker run -e SDR_FIXTURE_FILE=/app/fixtures/sample_rtl433.jsonl \
  sdr-ingest:latest
```

The service will read observations from the fixture file, keep only the devices in `SDR_OWNER_DEVICE_IDS`
(for the bundled fixture, for example `-e SDR_OWNER_DEVICE_IDS=5n1:12345`), normalize them, POST them to the
WRF endpoint, and exit.

## Troubleshooting

### Service won't start / rtl_433 not found

- Ensure rtl-sdr kernel module is loaded: `lsmod | grep rtl`
- Check USB permissions: `ls -la /dev/bus/usb/*/`
- On Linux, add user to `dialout` group: `sudo usermod -aG dialout $USER`

### No observations captured

- Verify rtl_433 works standalone: `rtl_433 -F json`
- Check antenna placement and orientation
- Ensure allowed protocol matches your sensors: `SDR_PROTOCOLS=acurite,* ...`

### Health check failing

```bash
curl http://localhost:9000/health
```

The service is healthy if:
1. At least one observation ingested successfully
2. Last successful ingest was within 2 minutes

## Architecture Notes

### Data Flow

```
[Hardware: RTL-SDR Sensor] 
        ↓ (RF 433 MHz)
[rtl_433 JSON stream]
        ↓
[Filter by protocol]
        ↓
[Normalize to WRF schema]
        ↓
[POST to WRF /ingest endpoint]
        ↓
[WRF storage/processing]
```

### WRF Schema Normalization

Each captured observation is normalized to this schema before submission:

```json
{
  "timestamp": "2026-04-11T16:00:00Z",
  "source": {
    "type": "sdr",
    "device_id": "sensor_model_id",
    "protocol": "Acurite|Oregon|Fine Offset",
    "rssi": -85
  },
  "observations": {
    "temperature_c": 22.5,
    "humidity": 65,
    "pressure_mb": null,
    "wind_speed_ms": null,
    "wind_direction_deg": null,
    "rain_mm": null,
    "battery": 1
  }
}
```

Unknown fields are omitted; protocol-specific fields are included when available.

### Trust and Limitations

- **No peer identity**: SDR observations are not signed and cannot be attributed to a specific WRFCoin peer. They are enrichment-only.
- **Local hardware only**: A compromised host or rtl_433 process can inject false observations.
- **Timestamp resolution**: Hardware timestamps are approximate; received time is used if not provided.
- **No replay protection**: Observations can be replayed; the WRF ingestion endpoint should apply deduplication by (device_id, timestamp) tuple.

### Neighbours' stations (owner ruling 2026-12-10)

rtl_433 also decodes nearby stations that belong to other people. Readings from those stations may be used
only as an **opt-in, local-only quality check** for the owner's own station (for example, "does my
temperature roughly agree with the station next door?"). They are **never submitted, published or paid**.
Only the owner's own station counts as an observation. The service enforces this: it forwards only the
devices listed in `SDR_OWNER_DEVICE_IDS` (exact model and id) and drops every other line, in both live and
fixture mode. The local comparison itself is not built yet; it must never use the forwarding path.

## Compose Profile Integration

The service is **gated behind the `experimental` profile** to keep it out of default testnet runs:

```yaml
sdr-ingest:
  profiles: ["experimental"]
  # ... rest of config
```

To activate: `docker-compose --profile experimental up`

## Next Steps (Future Work)

- [ ] Add geographic coordinates (latitude/longitude) to observations
- [ ] Support additional protocols (e.g., Ambient Weather, Davis Instruments)
- [ ] Implement buffering/retry logic for WRF endpoint downtime
- [ ] Add metrics export (Prometheus) for observation rate and ingestion latency
- [ ] Cross-reference rtl_433 observations with peer-submitted weather data for validation

## References

- [rtl_433 documentation](https://github.com/merbanan/rtl_433)
- [RTL-SDR getting started](https://www.rtl-sdr.com/about-rtl-sdr/)
- WRF Weather Schema: See `wrfcoin/core4/docs/weather-schema.md`
