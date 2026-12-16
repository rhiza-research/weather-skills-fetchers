---
name: ndvi-fetch
description: "Fetch NOAA Climate Data Record daily NDVI (normalized difference vegetation index, global 0.05° grid, AVHRR 1981-2013 then VIIRS, about two days behind real time) with a per-pixel cloud, snow and water quality flag, for a date range and region from NOAA's public AWS bucket, as a weather-skills Zarr. No credentials needed. Use when a task needs satellite vegetation greenness, e.g. crop or pasture condition, green-up after rains, or NDVI anomalies."
license: MIT
compatibility: Requires Python 3.12 and uv. Reads public NetCDF files from noaa-cdr-ndvi-pds.s3.amazonaws.com over HTTPS; no credentials required.
allowed-tools: Bash(uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py *)
metadata:
  version: "0.0.1"
  catalog-group: fetchers
  variables: "ndvi ndvi_quality"
---

# ndvi-fetch

Reads daily NOAA CDR NDVI and its quality flag, fetching only the bytes the box needs.

## Usage

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --start-time YYYY-MM-DD --end-time YYYY-MM-DD [--bbox N/W/S/E] -o OUT.zarr
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --probe-latest
```

### Arguments
- `--start-time`, `--end-time` — inclusive range of days, `YYYY-MM-DD`. A start before 1981-06-24 exits 2. Days with no file are left out, with a note on stderr; a range with none exits 1.
- `--bbox` — `N/W/S/E`. Omit for the whole globe (about 55 MB per day).
- `--probe-latest` — print the latest published day (`YYYY-MM-DD`) and exit.
- `--output`, `-o` — output Zarr, overwritten.

### Output
On `(time, latitude, longitude)`, 0.05° cells, latitude ascending, one time per day:
- `ndvi` — NDVI (units `1`), NaN where there is no retrieval.
- `ndvi_quality` — CF flag: `0 clear`, `1 probably_clear` (VIIRS only), `2 cloud_or_shadow`, `3 snow_or_ice` (VIIRS only), `4 water`.
- `platform` on `time` — the satellite (`NOAA-07` … `NOAA-19`, `S-NPP`, `NOAA-20`).

### Notes
- A day is one or two overpasses, not a composite: cloud lowers NDVI and much of a rainy-season day is flagged `cloud_or_shadow`. Keep `ndvi_quality <= 1`, then take a maximum over 7–16 days (aggregate-temporal `max`) for a gap-free map.
- Sensor changes (AVHRR → VIIRS in 2014, and between NOAA satellites) shift NDVI slightly; compare anomalies within one `platform` era where possible.

### Example
```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --start-time 2025-05-26 --end-time 2025-06-01 \
  --bbox 5.5/33.9/-4.7/41.9 -o ndvi_kenya.zarr
```
Writes a week of daily NDVI and quality flags over Kenya at the end of the 2025 long rains.

## Details

NDVI is (NIR − red) / (NIR + red) from surface reflectance (Vermote et al.; https://doi.org/10.7289/V5ZG6QH9). Each file holds NDVI in 1200 × 2400 compressed chunks and QA uncompressed; the skill reads the HDF5 index, then only the chunks and QA rows inside the box, 8 days at a time. A week over Kenya is about 15 MB and takes about 30 s on a slow link.
