# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "weather-skills-core>=0.4.2",
#   "h5py",
#   "fsspec",
#   "aiohttp",
# ]
# ///
"""Fetch NOAA CDR daily NDVI and a quality flag as a weather-skills Zarr."""

import re
import sys
import time
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

from weather_skills_core import DataError, UsageError, weather_skill
from weather_skills_core.cf import stamp_cf_attrs
from weather_skills_core.units import stamp_data_interval

# Auto-populated by the version-bump CI workflow. Do not edit manually.
_SKILL_VERSION = "0.0.1"

_BASE = "https://noaa-cdr-ndvi-pds.s3.amazonaws.com/"
_START = date(1981, 6, 24)
_NY, _NX, _RES = 3600, 7200, 0.05  # global grid, north-west corner first
_WORKERS, _RETRIES = 8, 3
_QUALITY = ["clear", "probably_clear", "cloud_or_shadow", "snow_or_ice", "water"]


def _keys(year: int) -> dict[date, str]:
    """{day: object key} for one year of the archive (AVHRR to 2013, VIIRS from 2014)."""
    with urllib.request.urlopen(f"{_BASE}?list-type=2&prefix=data/{year}/", timeout=60) as r:
        keys = re.findall(r"<Key>([^<]*_(\d{8})_c\d+\.nc)</Key>", r.read().decode())
    return {datetime.strptime(d, "%Y%m%d").date(): k for k, d in keys}


def _quality(qa, viirs: bool):
    """Collapse the sensor's QA bits into one _QUALITY index (later rules win)."""
    import numpy as np

    q = np.zeros(qa.shape, "int8")
    if viirs:  # bits 0-1 cloud state, 2 shadow, 3-5 land/water, 10 cloud, 15 snow/ice
        q[(qa & 3) == 1] = 1
        q[((qa & 3) >= 2) | (qa & 4 > 0) | (qa & 1024 > 0)] = 2
        q[qa & 32768 > 0] = 3
        q[np.isin(qa & 56, [16, 24, 40])] = 4
    else:  # AVHRR: bit 1 cloudy, 2 shadow, 3 water
        q[(qa & 6) > 0] = 2
        q[qa & 8 > 0] = 4
    return q


def _read_day(key: str, rows: slice, cols: slice):
    """(NDVI, QA) for rows x cols, fetching only the NDVI chunks and QA row spans they touch.

    NDVI is shuffle+deflate in 1200x2400 chunks; QA is contiguous int16. One small
    request reads the HDF5 index, then one batch of range requests reads the data.
    """
    import fsspec
    import h5py
    import numpy as np

    url, fs = _BASE + key, fsspec.filesystem("https")
    with h5py.File(fs.open(url, block_size=2**16, cache_type="blockcache")) as h:
        nd, qa = h["NDVI"], h["QA"]
        cy, cx = nd.chunks[1:]
        ky = range(rows.start // cy, (rows.stop - 1) // cy + 1)
        kx = range(cols.start // cx, (cols.stop - 1) // cx + 1)
        chunks = [nd.id.get_chunk_info_by_coord((0, j * cy, i * cx)) for j in ky for i in kx]
        qa_at, dt = qa.id.get_offset(), nd.dtype
    if qa_at is None or len(chunks) != len(ky) * len(kx):
        raise DataError(f"{key}: unexpected HDF5 layout (QA not contiguous or NDVI chunks missing)")
    width = cols.stop - cols.start
    starts = [c.byte_offset for c in chunks] + [
        qa_at + (r * _NX + cols.start) * 2 for r in range(rows.start, rows.stop)
    ]
    ends = [c.byte_offset + c.size for c in chunks] + [s + width * 2 for s in starts[len(chunks) :]]
    blobs = fs.cat_ranges([url] * len(starts), starts, ends)

    tiles = [
        np.frombuffer(zlib.decompress(b), "u1").reshape(dt.itemsize, -1).T.copy().view(dt)
        for b in blobs[: len(chunks)]
    ]
    mosaic = np.block(
        [
            [t.reshape(cy, cx) for t in tiles[n * len(kx) : (n + 1) * len(kx)]]
            for n in range(len(ky))
        ]
    )
    y0, x0 = ky[0] * cy, kx[0] * cx
    ndvi = mosaic[rows.start - y0 : rows.stop - y0, cols.start - x0 : cols.stop - x0]
    qa_bits = np.frombuffer(b"".join(blobs[len(chunks) :]), "<u2").reshape(-1, width)
    return ndvi, qa_bits


def _read_with_retry(args):
    for attempt in range(_RETRIES):
        try:
            return _read_day(*args)
        except (OSError, RuntimeError) as exc:
            if attempt == _RETRIES - 1:
                raise DataError(f"could not read {_BASE}{args[0]}: {exc}") from exc
            time.sleep(2**attempt)


@weather_skill(name="ndvi-fetch", version=_SKILL_VERSION)
@weather_skill.argument("--start-time", required=True)
@weather_skill.argument("--end-time", required=True)
@weather_skill.argument(
    "--bbox",
    help="N/W/S/E bounding box. Omit for the whole globe (about 55 MB per day).",
)
@weather_skill.argument(
    "--probe-latest",
    action="store_true",
    probe=True,
    help="Print the latest published day (YYYY-MM-DD) on stdout and exit.",
)
def fetch(start_time, end_time, bbox, probe_latest, **kwargs):
    """Fetch NOAA CDR daily NDVI and a quality flag as a weather-skills Zarr."""
    if probe_latest:
        year = datetime.now(UTC).year
        print(max(_keys(year) or _keys(year - 1)).isoformat())
        return

    import numpy as np
    import xarray as xr

    if start_time < _START:
        raise UsageError(f"--start-time {start_time} is before the NDVI CDR's first day {_START}.")

    lat = np.round(90 - _RES * (np.arange(_NY) + 0.5), 3)
    lon = np.round(-180 + _RES * (np.arange(_NX) + 0.5), 3)
    n, w, s, e = bbox if bbox is not None else (90, -180, -90, 180)
    in_lon = (lon >= w) & (lon <= e) if w <= e else (lon >= w) | (lon <= e)
    iy, ix = np.nonzero((lat >= s) & (lat <= n))[0], np.nonzero(in_lon)[0]
    if not iy.size or not ix.size:
        raise UsageError(f"--bbox {n}/{w}/{s}/{e} holds no 0.05° cell centre.")
    rows, cols = slice(iy[0], iy[-1] + 1), slice(ix[0], ix[-1] + 1)

    days = [start_time + timedelta(d) for d in range((end_time - start_time).days + 1)]
    keys = {}
    for year in sorted({d.year for d in days}):
        keys |= _keys(year)
    have = [d for d in days if d in keys]
    missing = [d for d in days if d not in keys]
    if not have:
        raise DataError(f"the NDVI CDR has no day in {start_time} -> {end_time}.")
    if missing:
        print(
            f"ndvi-fetch: no file for {len(missing)} day(s) ({missing[0]} .. {missing[-1]}); "
            "they are absent rows, not filled.",
            file=sys.stderr,
        )
    print(f"ndvi-fetch: reading {len(have)} day(s) from {_BASE}", file=sys.stderr)
    with ThreadPoolExecutor(_WORKERS) as pool:
        got = list(pool.map(_read_with_retry, [(keys[d], rows, cols) for d in have]))

    keep = ix - ix[0]  # a box across the antimeridian reads the full width; keep its columns
    raw = np.stack([g[0][:, keep] for g in got])
    ndvi = np.where(raw == -9999, np.nan, raw * np.float32(1e-4)).astype("float32")
    quality = np.stack(
        [_quality(g[1][:, keep], "VIIRS" in keys[d]) for d, g in zip(have, got, strict=True)]
    )
    platform = [keys[d].split("_")[3] for d in have]  # NOAA-07 .. NOAA-19, S-NPP, NOAA-20

    dims = ("time", "latitude", "longitude")
    out = xr.Dataset(
        {
            "ndvi": (
                dims,
                ndvi,
                {"units": "1", "long_name": "normalized difference vegetation index"},
            ),
            "ndvi_quality": (
                dims,
                quality,
                {
                    "long_name": "NDVI retrieval quality",
                    "flag_values": np.arange(len(_QUALITY), dtype="int8"),
                    "flag_meanings": " ".join(_QUALITY),
                },
            ),
        },
        coords={
            "time": np.array(have, dtype="datetime64[ns]"),
            "latitude": lat[iy],
            "longitude": lon[ix],
            "platform": ("time", platform),
        },
    ).sortby("latitude")
    out.attrs.update(
        Conventions="CF-1.13",
        source=_BASE,
        references="https://doi.org/10.7289/V5ZG6QH9",
        weather_skills_source="noaa-cdr-ndvi",
    )
    stamp_cf_attrs(out)
    return stamp_data_interval(out, period="1 day")


if __name__ == "__main__":
    fetch()
