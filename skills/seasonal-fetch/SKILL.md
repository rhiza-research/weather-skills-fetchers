---
name: seasonal-fetch
description: "Fetch a seasonal forecast from an NMME model (CCSM4, CESM1, CanSIPS-IC4, CFSv2, GEOS-S2S, SPEAR) or a C3S system (ECMWF SEAS5.1, DWD GCFS2.2, Météo-France System 9) as the season mean of its monthly leads, for one init month or the same init month across hindcast years, over a region, as a weather-skills Zarr of precipitation or 2 m temperature with every ensemble member. No credentials needed. Use when a task needs seasonal model forecasts or hindcasts, for example to calibrate a seasonal outlook against observations."
license: MIT
compatibility: Requires Python 3.12 and uv. Reads the IRI Data Library's public OPeNDAP server (iridl.ldeo.columbia.edu), or its public Zarr mirror in gs://sheerwater-public-datalake/seasonal/iri; no credentials required.
allowed-tools: Bash(uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py *)
metadata:
  version: "0.0.1"
  catalog-group: fetchers
  variables: "precip, t2m"
---

# seasonal-fetch

Fetches one seasonal forecast system's forecast for an init month, or its hindcasts for that init month in a range of years, averaged over the target season's leads.

## Usage

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --model MODEL --date YYYY-MM-01 --target SEASON [--hindcast FIRST LAST] [--bbox N/W/S/E] [-v precip|t2m] -o OUT.zarr
```

### Arguments
- `--model` — one of the systems below. Required.
- `--date` — the init month, as its first day (`2026-12-01`). Required.
- `--target` — the season as consecutive month initials: `MAM`, `JJAS`, `OND`, `DJF`. It must start within the model's leads from `--date`. Required.
- `--hindcast` — `FIRST LAST`: fetch the `--date` month in each of these years instead of the forecast.
- `--bbox` — region. Default: the whole globe.
- `--variable`, `-v` — `precip` (default) or `t2m`.
- `--output`, `-o` — output Zarr path. Required.

| `--model` | Centre | Inits at IRI | Leads (months) |
|---|---|---|---|
| `ccsm4` | COLA-RSMAS CCSM4 | 1982 to now | 12 |
| `cesm1` | COLA-RSMAS CESM1 | 1982 to now | 12 |
| `cansips-ic4` | ECCC CanSIPS-IC4 | 1990 to now | 12 |
| `cfsv2` | NCEP CFSv2 | 1982 to now | 10 |
| `geos-s2s` | NASA GEOS-S2S | 1981 to now | 9 |
| `spear` | GFDL SPEAR | 1991 to now | 12 |
| `ecmwf-seas51` | ECMWF SEAS5.1 | 1981–2016 hindcast, 2022-11 to now | 6 |
| `dwd-gcfs2p2` | DWD GCFS2.2 | 1993–2023 hindcast, 2025-03 to now | 6 |
| `meteofrance-sys9` | Météo-France System 9 | 1993–2024 hindcast, 2025-04 to now | 6 |

### Output
- `precip` in `mm day-1` (the season's mean rate) or `t2m` in `degree_Celsius`, on dims `(step, number, latitude, longitude)` with a scalar `time` = the init; with `--hindcast`, `(time, step, number, latitude, longitude)`, one `time` per year.
- One `step`: the lead from `--date` to the season's first day, with `step_bounds` from that day to the day after the season ends. Variable attrs `target_season` and `init_month`.
- Every ensemble member on `number`. Hindcast and forecast ensembles can differ in size (SEAS5.1: 25 against 51).
- The model's native 1° grid, longitude `[-180, 180)`. Stamped `weather_skills_source=iri:<model>`.

### Notes
- Inits come from the Zarr mirror where it holds them and the request lies inside its box (40°N–40°S, 20°W–55°E; a box across the dateline never does); everything else, including the newest init month, comes from IRI.
- A model's newest month appears at IRI some days after the NMME delivery on the 8th, and not every model is on time. A missing init exits 1 and names the model's latest init. IRI lists some inits it holds no data for (SPEAR in parts of 2025–26); these count as missing.
- Hindcast years that span two of a model's streams with different ensemble sizes exit 2; narrow `--hindcast` to one stream's years.
- A season beyond the model's last lead exits 2.
- The model list and IRI stream layout follow ACCORD's [acmadDL](https://github.com/ACMAD-Niamey/acmadDL) (MIT, © accord-research).

### Example

```bash
uv run ${CLAUDE_SKILL_DIR}/scripts/fetch.py --model ccsm4 --date 2026-12-01 --target MAM --hindcast 1993 2016 --bbox 5/34/-5/42 -o ccsm4_mam_hindcast.zarr
```

Writes CCSM4's MAM rainfall over Kenya from each December start in 1993–2016: 24 inits, 10 members.
