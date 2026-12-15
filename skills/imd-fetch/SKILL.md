---
name: imd-fetch
description: "Fetch India Meteorological Department (IMD) daily rainfall, gridded from rain gauges at 0.25° over India (1901 to the last full year), for a date range and optional region, as a weather-skills Zarr. No credentials needed. Use when a task needs gauge-based observed rainfall over India, e.g. for monsoon, agro-meteorological or forecast-verification work."
license: MIT
compatibility: Requires Python 3.12 and uv. Reads the public gs://sheerwater-public-datalake/imd-gridded-stations Zarr anonymously via gcsfs; no credentials required.
allowed-tools: Bash(uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py *)
metadata:
  version: "0.0.1"
  catalog-group: fetchers
  variables: "precip"
---

# imd-fetch

Reads IMD Pune's 0.25° daily gridded rainfall for India as one `precip` variable.

## Usage

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --start-time YYYY-MM-DD --end-time YYYY-MM-DD [--bbox N/W/S/E] -o OUT.zarr
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --probe-latest
```

### Arguments
- `--start-time`, `--end-time` — inclusive range of days, `YYYY-MM-DD`. A start before 1901-01-01 exits 2. Days after the archive's last day are left out, with a note on stderr; a range with none archived exits 1.
- `--bbox` — `N/W/S/E` inside 38.5N/66.5E/6.5N/100E. Omit for the whole India grid (129 × 135 cells). A box outside the grid exits 1.
- `--probe-latest` — print the archive's last day (`YYYY-MM-DD`) and exit. The archive is extended once a year, so it holds no recent days.
- `--output`, `-o` — output Zarr, overwritten.

### Output
`precip` on `(time, latitude, longitude)` in `mm day-1`, 0.25° cells, latitude ascending. Each time is a day at 00:00 holding the rainfall from 03 UTC (08:30 IST) that day to 03 UTC the next. Cells outside India are NaN.

### Notes
- The full grid is about 70 KB per day (about 3 GB for all years), so pass `--bbox` for long series.

### Example
```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --start-time 2024-06-01 --end-time 2024-09-30 \
  --bbox 22.1/72.6/15.6/80.9 -o imd_maharashtra.zarr
```
Writes the 2024 June–September monsoon daily rainfall over Maharashtra.

## Details

IMD interpolates daily gauge totals onto the grid (Pai et al. 2014, MAUSAM 65(1), 1–18; source files at https://www.imdpune.gov.in/cmpg/Griddata/Rainfall_25_NetCDF.html). Gauge density changes over time and is lowest before about 1950, so early decades are less reliable, especially in the north-east and the Himalaya. Ten edge cells that the source fills with 0 mm in every year but 2023 are NaN outside 2023.
